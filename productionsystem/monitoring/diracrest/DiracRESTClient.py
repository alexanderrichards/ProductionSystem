"""
HTTP clients for the DIRAC environment API.

Record job configuration calls as JSON and send job or catalogue operations to
the DIRAC daemon. Context-manager helpers close their HTTP pools on exit.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from contextlib import AbstractContextManager
from typing import Generator, TypeAlias
from contextlib import contextmanager

import httpx

from productionsystem.config import getConfig
from productionsystem.http_utils import HTTPMethod, RESTClient

DEFAULT_API_URL = "http://localhost:18861"
REQUEST_TIMEOUT = 600
logger = logging.getLogger(__name__)


def _json_value(value):
    """
    Convert nested container values to JSON-compatible structures.

    Args:
        value (object): Value to convert; dictionary keys become strings and
                        tuples and sets become lists.

    Returns:
        object: JSON-compatible value with mappings, sequences, and set items converted recursively.
    """
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_value(item) for item in value]
    return value


class DiracAPIJob:
    """
    Record DIRAC Job method calls for execution by the DIRAC daemon.

    Public attribute access produces call recorders rather than contacting
    DIRAC. Submit the resulting payload with ``DiracAPIClient.submitJob``.

    Attributes:
        calls (list[dict]): Ordered method names and JSON-compatible arguments.
    """
    def __init__(self):
        """
        Initialize an empty collection of recorded DIRAC method calls.

        The job remains local until explicitly submitted through an API client.
        Each dynamically recorded call is appended in invocation order.
        """
        self.calls = []

    def __getattr__(self, method):
        """
        Create a recorder for an arbitrary public DIRAC job method.

        Args:
            method (str): Name of the method being requested.

        Returns:
            callable: A function that records the method invocation.

        Raises:
            AttributeError: If a private attribute is requested.
        """
        if method.startswith("_"):
            raise AttributeError(method)

        def record_call(*args, **kwargs):
            """
            Record a DIRAC method name and its supplied arguments.

            Args:
                *args: Positional arguments to record for the DIRAC method call.
                **kwargs: Keyword arguments to record for the DIRAC method call.

            Returns:
                None. Appends the recorded call to ``self.calls``.
            """
            self.calls.append({
                "method": method,
                "args": _json_value(args),
                "kwargs": _json_value(kwargs),
            })
            return None

        return record_call

    def as_payload(self):
        """
        Return the JSON representation consumed by the REST API.

        Returns:
            dict: Payload containing the recorded DIRAC job method calls.
        """
        return {"calls": self.calls}


# Need a compatability was of defining new type as DIRAC is still running python 3.11.
# TODO: Uncomment below if we can set Python 3.12 as the minimum version.
# type DiracAPIJobClass = type[DiracAPIJob]
DiracAPIJobClass: TypeAlias = type[DiracAPIJob]


class DiracAPIClient(AbstractContextManager):
    """
    Client for DIRAC job resources.

    Submit recorded jobs, query statuses, and request rescheduling, cancellation,
    or deletion. Responses retain DIRAC's ``OK`` and ``Value`` result envelope.
    """
    def __init__(self):
        """
        Initialize the DIRAC API client.

        Sets up logging and the underlying REST client.
        """
        self._logger = logger.getChild(self.__class__.__qualname__)
        api_base_url: str = getConfig("monitoring").get("dirac_api_url", "").rstrip("/")
        if not api_base_url:
            self._logger.warning("DIRAC API URL not configured, using default: %s", DEFAULT_API_URL)
            api_base_url = DEFAULT_API_URL
        self._client = RESTClient(api_base_url=api_base_url, raise_for_status=True)

    def __exit__(self, exc_type, exc_value, traceback):
        """
        Close the underlying REST client.

        Args:
            exc_type: Exception type if raised.
            exc_value: Exception value if raised.
            traceback: Traceback if an exception was raised.
        Returns:
            bool: False to propagate exceptions.
        """
        self.close()
        return False

    def close(self):
        """
        Close the underlying REST client.
        """
        self._client.close()

    def activeConnection(self):
        """
        Test the connection to the DIRAC API.

        Returns:
            bool: True when the health endpoint returns ``{"status": "ok"}``.
        """
        response = self._client.get("/health", timeout=REQUEST_TIMEOUT).json()
        if not isinstance(response, dict) or response.get("status") != 'ok':
            return False
        return True

    def submitJob(self, job: DiracAPIJob):
        """
        Submit a recorded DIRAC job.

        Args:
            job: Recorded DIRAC job definition to submit.

        Returns:
            dict: Decoded DIRAC submitJob response.
        """
        if not isinstance(job, DiracAPIJob):
            raise TypeError("job must be an instance of DiracAPIJob")
        return self._client.post("/jobs", json=_json_value(job.as_payload()), timeout=REQUEST_TIMEOUT).json()

    def getJobStatus(self, job_ids: Iterable[int]):
        """
        Return statuses for the supplied DIRAC job IDs.

        Args:
            job_ids: DIRAC job IDs whose statuses should be queried.

        Returns:
            dict: Decoded DIRAC status response with integer job-ID keys when successful.
        """
        result = self._client.post("/jobs/status",
                                   json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()
        if result.get("OK") and isinstance(result.get("Value"), dict):
            result["Value"] = {int(key): value for key, value in result["Value"].items()}
        return result

    def getJobParameters(self, job_ids: Iterable[int]):
        """
        Return parameters for the supplied DIRAC job IDs.

        Args:
            job_ids: DIRAC job IDs whose parameters should be queried.

        Returns:
            dict: Decoded DIRAC getJobParameters response.
        """
        return self._client.post("/jobs/parameters",
                                 json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def getJobAttributes(self, job_ids: Iterable[int]):
        """
        Return attributes for the supplied DIRAC job IDs.

        Args:
            job_ids: DIRAC job IDs whose attributes should be queried.

        Returns:
            dict: Decoded DIRAC getJobAttributes response.
        """
        return self._client.post("/jobs/attributes",
                                 json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def rescheduleJob(self, job_ids: Iterable[int]):
        """
        Reschedule the supplied DIRAC jobs.

        Args:
            job_ids: DIRAC job IDs to reschedule.

        Returns:
            dict: Decoded DIRAC rescheduleJob response.
        """
        return self._client.post("/jobs/reschedule",
                                 json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def killJob(self, job_ids: Iterable[int]):
        """
        Kill the supplied DIRAC jobs.

        Args:
            job_ids: DIRAC job IDs to kill.

        Returns:
            dict: Decoded DIRAC killJob response.
        """
        return self._client.post("/jobs/kill",
                                 json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def deleteJob(self, job_ids: Iterable[int]):
        """
        Delete the supplied DIRAC jobs.

        Args:
            job_ids: DIRAC job IDs to delete.

        Returns:
            dict: Decoded DIRAC deleteJob response.
        """
        # HTTPX’s delete() doesn’t accept json, Use request() instead of delete()
        return self._client.request(HTTPMethod.DELETE, "/jobs",
                                    json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()


class DiracCatalogueClient(AbstractContextManager):
    """
    Client for DIRAC catalogue resources.

    Route directory-listing calls through the REST service to a selected DIRAC
    RPC endpoint, using the shared JSON transport and connection pool.

    Attributes:
        _rpc_endpoint (str): Catalogue RPC service used for directory operations.
    """
    def __init__(self, rpc_endpoint: str):
        """
        Initialize a catalogue client.

        Args:
            rpc_endpoint (str): DIRAC RPC endpoint used for catalogue calls.
        """
        self._logger = logger.getChild(self.__class__.__qualname__)
        api_base_url: str = getConfig("monitoring").get("dirac_api_url", "").rstrip("/")
        if not api_base_url:
            self._logger.warning("DIRAC API URL not configured, using default: %s", DEFAULT_API_URL)
            api_base_url = DEFAULT_API_URL
        self._client = RESTClient(api_base_url=api_base_url, raise_for_status=True)
        self._rpc_endpoint = rpc_endpoint

    def __exit__(self, exc_type, exc_value, traceback):
        """
        Close the underlying REST client.

        Args:
            exc_type: Exception type if raised.
            exc_value: Exception value if raised.
            traceback: Traceback if an exception was raised.
        Returns:
            bool: False to propagate exceptions.
        """
        self.close()
        return False

    def close(self):
        """
        Close the underlying REST client.
        """
        self._client.close()

    def listDirectory(self, *args):
        """
        List a directory through the configured DIRAC RPC endpoint.

        Args:
            *args: Arguments passed to DIRAC ``listDirectory``.

        Returns:
            dict: Decoded DIRAC catalogue directory listing response.
        """
        return self._client.post("/catalogue/directories",
                                 json=_json_value({"rpc_endpoint": self._rpc_endpoint, "args": args}),
                                 timeout=REQUEST_TIMEOUT).json()

# The following context managers are strictly not necessary any more as DiracAPIClient and DiracCatalogueClient are
# now context managers themselves and can be used directly with the `with` statement.
# There are two reasons for retaining them:
# 1. They provide a consistent interface for code that already uses these context managers. i.e. backward compatibility.
# 2. As context managers crated using the @contextmanager decorator, they themselves can be used also as decorators
#    for functions.


@contextmanager
def dirac_rpc_client(rpc_endpoint: str) -> Generator[DiracCatalogueClient]:
    """
    Yield a DIRAC catalogue REST client.

    Args:
        rpc_endpoint (str): DIRAC RPC endpoint used for catalogue calls.

    Yields:
        DiracCatalogueClient: Client whose HTTP pool is closed on context exit,
                              including when the context body raises an exception.
    """
    with DiracCatalogueClient(rpc_endpoint) as client:
        yield client


@contextmanager
def dirac_api_client() -> Generator[DiracAPIClient]:
    """
    Yield a DIRAC job REST client.

    Yields:
        DiracAPIClient: Client for job and health operations. Its HTTP pool is
                        closed on context exit, including when the context body raises.
    """
    with DiracAPIClient() as client:
        yield client


@contextmanager
def dirac_api_job_client() -> Generator[tuple[DiracAPIClient, DiracAPIJobClass]]:
    """
    Yield a DIRAC job REST client and a job definition class.

    Yields:
        tuple[DiracAPIClient, DiracAPIJobClass]: Job client and local job recorder class. The client's HTTP
                                                 pool is closed when the context exits.
    """
    with DiracAPIClient() as client:
        yield client, DiracAPIJob

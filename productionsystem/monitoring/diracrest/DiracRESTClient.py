"""
HTTP clients for the DIRAC environment API.

Record job configuration calls as JSON and send job or catalogue operations to
the DIRAC daemon. Context-manager helpers close their HTTP pools on exit.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Generator, TypeAlias
from contextlib import contextmanager

import httpx

from productionsystem.config import getConfig

DEFAULT_API_URL = "http://dirac-daemon:18861"  # This should be localhost by default and picked up from environment var
REQUEST_TIMEOUT = 600
# _configured_api_url = None
logger = logging.getLogger(__name__)


# def configure_api_url(url):
#     """Set the default DIRAC API URL for this process."""
#     global _configured_api_url  # pylint: disable=global-statement
#     _configured_api_url = url.rstrip("/")


# def _api_url(url=None):
#     if url is not None:
#         return url.rstrip("/")
#     if _configured_api_url is not None:
#         return _configured_api_url
#     return getConfig("monitoring").get("dirac_api_url", DEFAULT_API_URL).rstrip("/")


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


from productionsystem.http_utils import RESTClient
class DiracRESTClient(RESTClient):
    """
    Shared HTTP transport for DIRAC REST clients.

    Resolve the base URL from monitoring configuration and own a reusable HTTPX
    connection pool. Call ``close`` when the client is no longer needed.

    Attributes:
        api_url (str): Configured service URL without a trailing slash.
        session (httpx.Client): HTTP client used for all requests.
    """
    def __init__(self):
        api_base_url = getConfig("monitoring").get("dirac_api_url", "").rstrip("/")
        if not api_base_url:
            logger.warning("DIRAC API URL not configured, using default: %s", DEFAULT_API_URL)
            api_base_url = DEFAULT_API_URL
        super().__init__(api_base_url=api_base_url, raise_for_status=True)


class DiracAPIClient(DiracRESTClient):
    """
    Client for DIRAC job resources.

    Submit recorded jobs, query statuses, and request rescheduling, cancellation,
    or deletion. Responses retain DIRAC's ``OK`` and ``Value`` result envelope.
    """
    def activeConnection(self):
        """
        Test the connection to the DIRAC API.

        Returns:
            bool: True when the health endpoint returns ``{"status": "ok"}``.
        """
        response = self.get("/health", timeout=REQUEST_TIMEOUT).json()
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
        return self.post("/jobs", json=_json_value(job.as_payload()), timeout=REQUEST_TIMEOUT).json()

    def getJobStatus(self, job_ids: Iterable[int]):
        """
        Return statuses for the supplied DIRAC job IDs.

        Args:
            job_ids: DIRAC job IDs whose statuses should be queried.

        Returns:
            dict: Decoded DIRAC status response with integer job-ID keys when successful.
        """
        result = self.post("/jobs/status", json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()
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
        return self.post("/jobs/parameters", json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def getJobAttributes(self, job_ids: Iterable[int]):
        """
        Return attributes for the supplied DIRAC job IDs.

        Args:
            job_ids: DIRAC job IDs whose attributes should be queried.

        Returns:
            dict: Decoded DIRAC getJobAttributes response.
        """
        return self.post("/jobs/attributes", json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def rescheduleJob(self, job_ids: Iterable[int]):
        """
        Reschedule the supplied DIRAC jobs.

        Args:
            job_ids: DIRAC job IDs to reschedule.

        Returns:
            dict: Decoded DIRAC rescheduleJob response.
        """
        return self.post("/jobs/reschedule", json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def killJob(self, job_ids: Iterable[int]):
        """
        Kill the supplied DIRAC jobs.

        Args:
            job_ids: DIRAC job IDs to kill.

        Returns:
            dict: Decoded DIRAC killJob response.
        """
        return self.post("/jobs/kill", json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()

    def deleteJob(self, job_ids: Iterable[int]):
        """
        Delete the supplied DIRAC jobs.

        Args:
            job_ids: DIRAC job IDs to delete.

        Returns:
            dict: Decoded DIRAC deleteJob response.
        """
        return self.delete("/jobs", json=_json_value({"job_ids": list(job_ids)}), timeout=REQUEST_TIMEOUT).json()


class DiracCatalogueClient(DiracRESTClient):
    """
    Client for DIRAC catalogue resources.

    Route directory-listing calls through the REST service to a selected DIRAC
    RPC endpoint, using the shared JSON transport and connection pool.

    Attributes:
        rpc_endpoint (str): Catalogue RPC service used for directory operations.
    """
    def __init__(self, rpc_endpoint: str):
        """
        Initialize a catalogue client.

        Args:
            rpc_endpoint (str): DIRAC RPC endpoint used for catalogue calls.
        """
        super().__init__(raise_for_status=True)
        self.rpc_endpoint = rpc_endpoint

    def listDirectory(self, *args):
        """
        List a directory through the configured DIRAC RPC endpoint.

        Args:
            *args: Arguments passed to DIRAC ``listDirectory``.

        Returns:
            dict: Decoded DIRAC catalogue directory listing response.
        """
        return self.post("/catalogue/directories",
                         json=_json_value({"rpc_endpoint": self.rpc_endpoint, "args": args})).json()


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
    client = DiracCatalogueClient(rpc_endpoint)
    try:
        yield client
    finally:
        client.close()


@contextmanager
def dirac_api_client() -> Generator[DiracAPIClient]:
    """
    Yield a DIRAC job REST client.

    Yields:
        DiracAPIClient: Client for job and health operations. Its HTTP pool is
        closed on context exit, including when the context body raises.
    """
    client = DiracAPIClient()
    try:
        yield client
    finally:
        client.close()


@contextmanager
def dirac_api_job_client() -> Generator[tuple[DiracAPIClient, DiracAPIJobClass]]:
    """
    Yield a DIRAC job REST client and a job definition class.

    Yields:
        tuple[DiracAPIClient, DiracAPIJobClass]: Job client and local job recorder
        class. The client's HTTP pool is closed when the context exits.
    """
    client = DiracAPIClient()
    try:
        yield client, DiracAPIJob
    finally:
        client.close()

"""
Tests for the DIRAC REST transport.

Use fake job, API, and catalogue implementations to check endpoint forwarding,
job recording, JSON conversion, and restoration of integer status keys.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import httpx
import pytest
from fastapi.testclient import TestClient

from productionsystem.monitoring.diracrest.DiracRESTClient import (
    DiracAPIClient,
    DiracAPIJob,
)


def test_import_does_not_initialize_configuration():
    result = subprocess.run(
        [sys.executable, "-c",
         "import productionsystem.monitoring.diracrest.DiracRESTClient; "
         "from productionsystem.config import ConfigSystem; ConfigSystem.setup()"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


class FakeJob:
    """
    Minimal DIRAC Job replacement.

    Attributes:
        name (str | None): Most recently assigned job name.
        sandbox (list[str] | None): Most recently assigned input sandbox.
    """
    def __init__(self):
        """
        Initialize a fake job with empty test state.

        Leave the name and sandbox unset until the recorded configuration calls
        are replayed by the endpoint under test.
        """
        self.name = None
        self.sandbox = None

    def setName(self, name):
        """
        Record the job name supplied by the API.

        Args:
            name (str): Job name to retain for assertions.
        """
        self.name = name

    def setInputSandbox(self, files):
        """
        Record the input sandbox supplied by the API.

        Args:
            files (list[str]): Input paths to retain for assertions.
        """
        self.sandbox = files


class FakeDirac:
    """
    Minimal DIRAC API replacement.

    Return deterministic DIRAC-style result envelopes for endpoint assertions.
    Keep the most recently submitted job as shared class state.

    Attributes:
        submitted_job (FakeJob | None): Last job accepted by ``submitJob``.
    """
    submitted_job = None

    def submitJob(self, job):
        """
        Record and accept a submitted fake job.

        Args:
            job (FakeJob): Configured job to retain for assertions.

        Returns:
            dict: Successful DIRAC result with the fixed job identifier 42.
        """
        type(self).submitted_job = job
        return {"OK": True, "Value": 42}

    def getJobStatus(self, job_ids):
        """
        Return a successful status response for each requested job.

        Args:
            job_ids (list[int]): Job identifiers whose statuses are requested.

        Returns:
            dict: Successful DIRAC result mapping each identifier to ``Done``.
        """
        return {"OK": True, "Value": {
            job_id: {"Status": "Done"} for job_id in job_ids
        }}

    def rescheduleJob(self, job_ids):
        """
        Return a successful rescheduling response.

        Args:
            job_ids (list[int]): Identifiers passed by the rescheduling endpoint.

        Returns:
            dict: Successful DIRAC result containing the unchanged identifiers.
        """
        return {"OK": True, "Value": job_ids}

    def killJob(self, job_ids):
        """
        Return a successful kill response.

        Args:
            job_ids (list[int]): Identifiers passed by the kill endpoint.

        Returns:
            dict: Successful DIRAC result containing the unchanged identifiers.
        """
        return {"OK": True, "Value": job_ids}

    def deleteJob(self, job_ids):
        """
        Return a successful deletion response.

        Args:
            job_ids (list[int]): Identifiers passed by the deletion endpoint.

        Returns:
            dict: Successful DIRAC result containing the unchanged identifiers.
        """
        return {"OK": True, "Value": job_ids}


class FakeRPCClient:
    """
    Minimal DIRAC catalogue client replacement.

    Retain the chosen endpoint and echo directory request arguments in a
    DIRAC-style result rather than contacting a catalogue.

    Attributes:
        endpoint (str): RPC service selected by the caller.
    """
    def __init__(self, endpoint):
        """
        Initialize the fake catalogue client.

        Args:
            endpoint (str): RPC service name to retain for assertions.
        """
        self.endpoint = endpoint

    def listDirectory(self, path, verbose):
        """
        Return the supplied directory arguments for assertions.

        Args:
            path (str): Directory path requested by the caller.
            verbose (bool): Verbosity flag supplied by the caller.

        Returns:
            dict: Successful DIRAC result with endpoint, path, and verbosity.
        """
        return {"OK": True, "Value": {
            "endpoint": self.endpoint,
            "path": path,
            "verbose": verbose,
        }}


@pytest.fixture
def dirac_app(monkeypatch):
    # Production imports DIRAC at module load, but these tests use fake APIs
    # and should not require a separate DIRAC installation merely to collect.
    for name in ("DIRAC", "DIRAC.Core", "DIRAC.Core.DISET", "DIRAC.Interfaces",
                 "DIRAC.Interfaces.API", "DIRAC.Core.DISET.RPCClient",
                 "DIRAC.Interfaces.API.Dirac", "DIRAC.Interfaces.API.Job"):
        module = ModuleType(name)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules["DIRAC.Core.DISET.RPCClient"].RPCClient = FakeRPCClient
    sys.modules["DIRAC.Interfaces.API.Dirac"].Dirac = FakeDirac
    sys.modules["DIRAC.Interfaces.API.Job"].Job = FakeJob
    path = Path(__file__).parents[1] / "productionsystem" / "monitoring" / "diracrest" / "DiracRESTServer.py"
    spec = importlib.util.spec_from_file_location("test_fake_dirac_server", path)
    server = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, server)
    spec.loader.exec_module(server)
    return server.create_app()


def test_server_exposes_job_and_catalogue_resources(dirac_app):
    """
    The FastAPI resources execute the corresponding DIRAC operations.

    Check job configuration replay, status response encoding, and catalogue
    argument forwarding through an in-process HTTP test client.
    """
    client = TestClient(dirac_app)

    response = client.post("/jobs", json={"calls": [
        {"method": "setName", "args": ["job-name"]},
        {"method": "setInputSandbox", "args": [["input.txt"]]},
    ]})
    assert response.status_code == 200
    assert response.json() == {"OK": True, "Value": 42}
    assert FakeDirac.submitted_job.name == "job-name"
    assert FakeDirac.submitted_job.sandbox == ["input.txt"]

    response = client.post("/jobs/status", json={"job_ids": [42]})
    assert response.json() == {"OK": True, "Value": {"42": {"Status": "Done"}}}

    response = client.post("/catalogue/directories", json={
        "rpc_endpoint": "DataManagement/FileCatalog",
        "args": ["/data", False],
    })
    assert response.json()["Value"] == {
        "endpoint": "DataManagement/FileCatalog",
        "path": "/data",
        "verbose": False,
    }


def test_server_rejects_unknown_job_methods(dirac_app):
    """
    Job definitions cannot invoke methods outside the Job API.

    Submit a private method name and check that the server rejects the
    definition with HTTP 400 rather than executing it.
    """
    client = TestClient(dirac_app)
    response = client.post("/jobs", json={"calls": [{"method": "_private"}]})
    assert response.status_code == 400


@pytest.mark.parametrize(
    ("method", "path"),
    (
        ("post", "/jobs/reschedule"),
        ("post", "/jobs/kill"),
        ("delete", "/jobs"),
    ),
)
def test_server_exposes_job_lifecycle_resources(method, path, dirac_app):
    """
    Lifecycle resources pass integer job IDs to DIRAC.

    Args:
        method (str): Parametrized HTTP method for the lifecycle operation.
        path (str): Corresponding rescheduling, kill, or deletion endpoint.
    """
    client = TestClient(dirac_app)
    response = client.request(method.upper(), path, json={"job_ids": [41, 42]})
    assert response.status_code == 200
    assert response.json() == {"OK": True, "Value": [41, 42]}


def test_client_serializes_jobs_and_restores_integer_status_keys(monkeypatch):
    """
    The HTTP client preserves the data shapes expected by monitoring.

    Inspect mocked outgoing JSON for recorded job calls, then check that
    successful status responses restore integer job identifiers.
    """
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"OK": True, "Value": {"42": {"Status": "Done"}}})

    monkeypatch.setattr("httpx._client.HTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = DiracAPIClient()

    job = DiracAPIJob()
    job.setName("job-name")
    job.setInputSandbox(("first", "second"))
    client.submitJob(job)

    assert requests[0].url.path == "/jobs"
    assert json.loads(requests[0].content) == {"calls": [
        {"method": "setName", "args": ["job-name"], "kwargs": {}},
        {"method": "setInputSandbox", "args": [["first", "second"]], "kwargs": {}},
    ]}

    assert client.getJobStatus({42})["Value"] == {42: {"Status": "Done"}}
    client.close()

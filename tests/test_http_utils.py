"""
Test HTTPX request arguments and X.509 TLS configuration.

Exercise TLS context construction and client integrations using a mocked
network transport while retaining HTTPX's real request validation.
"""

import importlib
import json
import ssl
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from productionsystem.api import JSI, LocalStatus
from productionsystem.http_utils import HTTPMethod, RESTClient, create_ssl_context
from productionsystem.suds_utils import HttpCertAuthenticated


@pytest.mark.parametrize("verify", [True, False])
def test_ssl_verification_flags(verify):
    """
    Check that the verification flag controls both TLS checks.

    Args:
        verify (bool): Parametrized server verification setting.
    """
    context = create_ssl_context(verify=verify)
    assert context.check_hostname is verify
    assert context.verify_mode == (ssl.CERT_REQUIRED if verify else ssl.CERT_NONE)


@pytest.mark.parametrize("directory", [False, True])
def test_custom_ca_paths(tmp_path, directory):
    """
    Check selection of CA directory and bundle arguments.

    Args:
        tmp_path (Path): Pytest directory used to construct a trust-store path.
        directory (bool): Whether to supply the existing directory or a filename.
    """
    path = tmp_path if directory else tmp_path / "ca.pem"
    with patch("productionsystem.http_utils.ssl.create_default_context") as factory:
        assert create_ssl_context(verify=str(path)) is factory.return_value
    factory.assert_called_once_with()
    factory.return_value.load_verify_locations.assert_called_once_with(
        **{"capath" if directory else "cafile": str(path)})


@pytest.mark.parametrize("verify", [True, False])
@pytest.mark.parametrize("cert", ["combined.pem", ("cert.pem", "key.pem"), None])
def test_client_certificate_loading(cert, verify):
    """
    Check optional combined and separate client credential loading.

    Args:
        cert (str | tuple[str, str] | None): Parametrized client credentials.
        verify (bool): Parametrized server verification setting.
    """
    with patch.object(ssl.SSLContext, "load_cert_chain", autospec=True) as load:
        create_ssl_context(cert, verify)
    if cert is None:
        load.assert_not_called()
    else:
        load.assert_called_once_with(*(cert if isinstance(cert, tuple) else (cert,)))


def test_invalid_tls_files_are_not_silently_ignored(tmp_path):
    """
    Check that missing credential and CA files raise filesystem errors.

    Args:
        tmp_path (Path): Pytest directory used to construct nonexistent paths.
    """
    with pytest.raises(OSError):
        create_ssl_context(cert=str(tmp_path / "missing.pem"), verify=False)
    with pytest.raises(OSError):
        create_ssl_context(verify=str(tmp_path / "missing-ca.pem"))


@pytest.fixture
def http_transport(monkeypatch):
    """
    Replace only the network layer, retaining real HTTPX argument validation.

    Args:
        monkeypatch (pytest.MonkeyPatch): Fixture replacing the HTTPX transport.

    Returns:
        list[httpx.Request]: Mutable list populated with intercepted requests.
    """
    requests = []

    def respond(request):
        """
        Capture an outgoing request and synthesize its JSON response.

        Args:
            request (httpx.Request): Request received by the mock transport.

        Returns:
            httpx.Response: Successful response with endpoint-specific test data.
        """
        requests.append(request)
        if request.url.path.endswith("/parametricjobs"):
            data = [{"id": 2}]
        elif request.url.path == "/api/requests/1":
            data = {"id": 1}
        else:
            data = []
        return httpx.Response(200, json=data)

    monkeypatch.setattr("httpx._client.HTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return requests


def test_jsi_gets_request_and_parametric_jobs(http_transport):
    """
    Check request retrieval and nested parametric-job endpoint paths.

    Args:
        http_transport (list[httpx.Request]): Fixture collecting outgoing requests.
    """
    client = JSI("https://example.test")
    assert client.get_requests() == []
    assert client.get_requests(1) == [{"id": 1, "parametricjobs": [{"id": 2}]}]
    assert [request.url.path for request in http_transport] == [
        "/api/requests", "/api/requests/1", "/api/requests/1/parametricjobs",
    ]


@pytest.mark.parametrize(
    ("method", "args", "verb", "body"),
    [
        ("create_request", ({"description": "test"},), "POST", {"request": {"description": "test"}}),
        ("modify_request_status", (1, LocalStatus.APPROVED), "PUT", "status=Approved"),
        ("approve_request", (1,), "PUT", "status=Approved"),
        ("mark_checked", (1,), "PUT", "status=Checked"),
        ("mark_closed", (1,), "PUT", "status=Closed"),
        ("delete_request", (1,), "DELETE", ""),
    ],
)
def test_jsi_write_methods_use_valid_httpx_arguments(http_transport, method, args, verb, body):
    """
    Check write-operation verbs, payloads, headers, and response buffering.

    Args:
        http_transport (list[httpx.Request]): Fixture collecting outgoing requests.
        method (str): Parametrized JSI method name.
        args (tuple): Positional arguments passed to the JSI method.
        verb (str): Expected HTTP method.
        body (dict | str): Expected JSON object or encoded form body.
    """
    response = getattr(JSI("https://example.test"), method)(*args)
    assert response.status_code == 200
    request, = http_transport
    assert request.method == verb
    if verb == "POST":
        assert json.loads(request.content) == body
    else:
        assert request.content.decode() == body
        if verb == "PUT":
            assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert response.is_closed


def test_jsi_configures_certificate_on_ssl_context(http_transport):
    """
    Check that JSI loads client credentials through the TLS context.

    Args:
        http_transport (list[httpx.Request]): Fixture preventing real HTTP traffic.
    """
    with patch.object(ssl.SSLContext, "load_cert_chain", autospec=True) as load:
        JSI("https://example.test", cert=("cert.pem", "key.pem")).get_requests()
    load.assert_called_once_with("cert.pem", "key.pem")


def test_suds_transport_uses_valid_httpx_arguments(http_transport):
    """
    Check buffered WSDL and SOAP responses and outgoing SOAP content.

    Args:
        http_transport (list[httpx.Request]): Fixture collecting outgoing requests.
    """
    transport = HttpCertAuthenticated(None, verify=False)
    try:
        request = SimpleNamespace(
            url="https://example.test/soap",
            message=b"<soap>payload</soap>",
            headers={"Content-Type": "text/xml"},
        )
        with transport.open(request) as body:
            assert body.read() == b"[]"
        reply = transport.send(request)
        assert reply.code == 200
        assert reply.message == b"[]"
        assert http_transport[-1].content == request.message
        assert http_transport[-1].headers["content-type"] == "text/xml"
    finally:
        transport._client.close()


def test_monitoring_health_check_uses_valid_httpx_arguments(http_transport):
    """
    Check monitoring health requests and persisted service states.

    Skip when POSIX daemon support is unavailable.

    Args:
        http_transport (list[httpx.Request]): Fixture collecting outgoing requests.
    """
    pytest.importorskip("fcntl", reason="The monitoring daemon requires POSIX daemonize support")
    module = importlib.import_module("productionsystem.monitoring.MonitoringDaemon")
    daemon = object.__new__(module.MonitoringDaemon)
    daemon.cert = ("cert.pem", "key.pem")
    daemon.verify = False
    daemon.logger = Mock()
    services = {
        name: SimpleNamespace(name=name, status=None, update=Mock())
        for name in ("DIRAC", "monitoringd")
    }
    with patch.object(module.Services, "get_services", return_value=list(services.values())), \
            patch.object(ssl.SSLContext, "load_cert_chain", autospec=True) as load:
        daemon.check_services()
    load.assert_called_once_with("cert.pem", "key.pem")
    assert services["DIRAC"].status == module.ServiceStatus.UP
    assert services["monitoringd"].status == module.ServiceStatus.UP
    assert str(http_transport[0].url) == "https://dirac.gridpp.ac.uk/DIRAC/"


def test_git_listing_uses_valid_httpx_arguments(http_transport):
    """
    Check provider query parameters and token authentication headers.

    Args:
        http_transport (list[httpx.Request]): Fixture collecting outgoing requests.
    """
    from productionsystem.git_client import GitClient

    listing = GitClient("https://example.test", "GITHUB", access_token="test-token")
    assert listing._json(listing._request("https://example.test/tags", params={"page": 2})) == []
    request, = http_transport
    assert request.url.params["page"] == "2"
    assert request.headers["authorization"] == "token test-token"


@pytest.mark.parametrize(("base", "path", "expected"), [
    ("https://example.test/api/v1/", "/items", "/api/v1/items"),
    ("https://example.test/api/v1", "items/", "/api/v1/items/"),
    ("https://example.test/", "/items", "/items"),
])
def test_rest_client_joins_base_url(base, path, expected):
    seen = []
    with RESTClient(api_base_url=base, transport=httpx.MockTransport(
            lambda request: (seen.append(request), httpx.Response(200))[1])) as client:
        client.get(path, params={"page": 2})
    assert seen[0].url.path == expected
    assert seen[0].url.params["page"] == "2"


def test_rest_client_accepts_httpx_and_enum_methods():
    seen = []
    with RESTClient(api_base_url="https://example.test/api/", transport=httpx.MockTransport(
            lambda request: (seen.append(request), httpx.Response(200))[1])) as client:
        client.request(method="GET", url="/items")
        client.request(HTTPMethod.POST, "/items", json={"item": 1})
        client.head("/items")
        client.options("/items")
    assert [request.method for request in seen] == ["GET", "POST", "HEAD", "OPTIONS"]
    assert all(request.url.path == "/api/items" for request in seen)
    assert json.loads(seen[1].content) == {"item": 1}


@pytest.mark.parametrize("raise_for_status", [True, False])
def test_rest_client_status_checking_with_inherited_methods(raise_for_status):
    with RESTClient(api_base_url="https://example.test", raise_for_status=raise_for_status,
                    transport=httpx.MockTransport(lambda request: httpx.Response(404))) as client:
        if raise_for_status:
            with pytest.raises(httpx.HTTPStatusError):
                client.head("/missing")
        else:
            assert client.head("/missing").status_code == 404


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_dirac_rest_uses_valid_httpx_arguments(http_transport, method):
    """
    Check DIRAC JSON conversion, HTTP verbs, and request timeout settings.

    Args:
        http_transport (list[httpx.Request]): Fixture collecting outgoing requests.
        method (str): Parametrized HTTP verb used for the DIRAC request.
    """
    from productionsystem.monitoring.diracrest.DiracRESTClient import DiracAPIClient, REQUEST_TIMEOUT

    client = DiracAPIClient()
    try:
        if method == "GET":
            assert client.activeConnection() is False
        elif method == "POST":
            assert client.killJob({1, 2}) == []
        else:
            assert client.deleteJob({1, 2}) == []
        request, = http_transport
        assert request.method == method
        if method != "GET":
            assert sorted(json.loads(request.content)["job_ids"]) == [1, 2]
        assert request.extensions["timeout"]["read"] == REQUEST_TIMEOUT
    finally:
        client.close()


def test_catalogue_client_constructs_and_sends_request(http_transport):
    from productionsystem.monitoring.diracrest.DiracRESTClient import dirac_rpc_client
    with dirac_rpc_client("DataManagement/FileCatalog") as client:
        assert client.listDirectory("/data", False) == []
    request, = http_transport
    assert request.method == "POST"
    assert request.url.path == "/catalogue/directories"
    assert json.loads(request.content) == {
        "rpc_endpoint": "DataManagement/FileCatalog", "args": ["/data", False]}

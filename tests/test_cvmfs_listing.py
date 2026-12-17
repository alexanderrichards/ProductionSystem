"""Tests for local and container-backed CVMFS directory listings."""

import importlib.util
from pathlib import Path
from threading import Thread

import httpx
import pytest
import typer
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from typer.testing import CliRunner


@pytest.fixture
def listing_service(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / "docker" / "cvmfs_listing.py"
    spec = importlib.util.spec_from_file_location("cvmfs_listing_service", script)
    service = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(service)
    monkeypatch.setattr(service, "ROOT", tmp_path)
    server = service.ThreadingHTTPServer(("127.0.0.1", 0), service.ListingHandler)
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        yield service, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("source", ["environment", "config"])
def test_internal_listing_and_webapp_contract(tmp_path, monkeypatch, listing_service, source):
    from productionsystem.apache_utils import get_verified_user
    from productionsystem.webapp.services import CVMFSDirectoryListing

    _, service_url = listing_service
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "v2").mkdir()
    (tmp_path / "repo" / "v1").mkdir()
    (tmp_path / "repo" / "file.txt").write_text("data")
    from productionsystem.config import ConfigSystem
    if source == "environment":
        monkeypatch.setenv("PS_CVMFS_LISTING_URL", service_url)
        monkeypatch.setattr(ConfigSystem, "__instance__", None)
        app = typer.Typer()

        @app.command()
        def initialize(ctx: typer.Context):
            ConfigSystem.setup(ctx)

        result = CliRunner().invoke(app, [])
        assert result.exit_code == 0, (result.output, result.exception)
    else:
        monkeypatch.delenv("PS_CVMFS_LISTING_URL", raising=False)
        monkeypatch.setitem(ConfigSystem.get_instance()._config, "cvmfs", {"listing_url": service_url})

    app = FastAPI()
    app.include_router(CVMFSDirectoryListing().router(), prefix="/cvmfs")
    client = TestClient(app)
    assert client.post("/cvmfs/repo", json={"regex": ".*"}).status_code == 401
    app.dependency_overrides[get_verified_user] = lambda: None
    response = client.post("/cvmfs/repo", json={
        "regex": r"(v\d+)", "type": "dirs", "sort": True, "sort-type": "versions"
    })
    assert response.status_code == 200
    assert response.json() == ["v1", "v2"]
    response = client.post("/cvmfs/repo", json={"regex": r".*\.txt", "type": "files"})
    assert response.json() == ["file.txt"]
    assert client.post("/cvmfs/missing", json={"regex": ".*"}).status_code == 404


def test_internal_listing_rejects_escaping_paths(tmp_path, listing_service):
    _, url = listing_service
    assert httpx.get(url + "/list", params={"path": "../outside"}).status_code == 400
    assert httpx.get(url + "/list", params={"path": "/etc"}).status_code == 400
    assert httpx.get(url + "/list", params={"path": "missing"}).status_code == 404


def test_internal_listing_rejects_symlink_outside_root(tmp_path, listing_service):
    service, _ = listing_service
    outside = tmp_path.parent / "outside"
    outside.mkdir(exist_ok=True)
    try:
        (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    with pytest.raises(ValueError):
        service.list_directory("link")


def test_service_rejects_invalid_repository_names(monkeypatch, listing_service):
    service, _ = listing_service
    monkeypatch.setenv("CVMFS_REPOSITORIES", "valid.example,../outside")
    with pytest.raises(ValueError):
        service.repositories()


def test_remote_failures_are_explicit(monkeypatch, listing_service):
    from productionsystem.config import ConfigSystem
    from productionsystem.webapp.services import CVMFSDirectoryListing

    _, service_url = listing_service
    config = ConfigSystem.get_instance()
    monkeypatch.setitem(config._config, "cvmfs", {"listing_url": service_url})
    listing = CVMFSDirectoryListing()
    with pytest.raises(HTTPException) as error:
        listing.post("../outside", None, {"regex": ".*"})
    assert error.value.status_code == 400
    monkeypatch.setitem(config._config, "cvmfs", {"listing_url": "http://127.0.0.1:1"})
    with pytest.raises(HTTPException) as error:
        listing.post("repo", None, {"regex": ".*"})
    assert error.value.status_code == 503


def test_local_mount_still_used_when_service_unconfigured(monkeypatch):
    from productionsystem.config import ConfigSystem
    from productionsystem.webapp.services import CVMFSDirectoryListing

    monkeypatch.setitem(ConfigSystem.get_instance()._config, "cvmfs", {})
    monkeypatch.setattr("os.walk", lambda path: iter([(path, ["v2", "v1"], ["file"])]))
    result = CVMFSDirectoryListing().post(
        "repo", None, {"regex": r"v\d+", "type": "dirs", "sort": True}
    )
    assert result == ["v1", "v2"]


def test_local_mount_rejects_escaping_paths(tmp_path, monkeypatch):
    import importlib
    from productionsystem.apache_utils import get_verified_user
    from productionsystem.config import ConfigSystem

    module = importlib.import_module("productionsystem.webapp.services.CVMFSListing")
    root = tmp_path / "cvmfs"
    root.mkdir()
    (root / "repo").mkdir()
    monkeypatch.setattr(module, "Path", lambda path: root if path == "/cvmfs" else Path(path))
    monkeypatch.setitem(ConfigSystem.get_instance()._config, "cvmfs", {})
    app = FastAPI()
    app.include_router(module.CVMFSDirectoryListing().router(), prefix="/cvmfs")
    app.dependency_overrides[get_verified_user] = lambda: None
    client = TestClient(app)
    assert client.post("/cvmfs/repo", json={"regex": ".*"}).status_code == 200
    assert client.post("/cvmfs/%2e%2e/outside", json={"regex": ".*"}).status_code == 400
    with pytest.raises(HTTPException) as error:
        module.CVMFSDirectoryListing().post(str(tmp_path), None, {"regex": ".*"})
    assert error.value.status_code == 400


def test_local_mount_rejects_symlink_outside_root(tmp_path, monkeypatch):
    import importlib
    from productionsystem.config import ConfigSystem

    module = importlib.import_module("productionsystem.webapp.services.CVMFSListing")
    root = tmp_path / "cvmfs"
    root.mkdir()
    try:
        (root / "link").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    monkeypatch.setattr(module, "Path", lambda path: root if path == "/cvmfs" else Path(path))
    monkeypatch.setitem(ConfigSystem.get_instance()._config, "cvmfs", {})
    with pytest.raises(HTTPException) as error:
        module.CVMFSDirectoryListing().post("link", None, {"regex": ".*"})
    assert error.value.status_code == 400

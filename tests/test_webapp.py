"""
Tests for the FastAPI-based webapp services (HTML pages + RESTful API).

Mount real service routers against an isolated SQLite database and substitute
the dummy administrator for certificate authentication.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.mark.parametrize(
    ("project", "encoded_project"),
    [
        ("group/project", "group%2Fproject"),
        ("luxzeplin/sim/production/macros_fastchain",
         "luxzeplin%2Fsim%2Fproduction%2Fmacros_fastchain"),
        ("group/a space/project+one", "group%2Fa%20space%2Fproject%2Bone"),
    ],
)
def test_gitlab_tag_listing_accepts_nested_projects(monkeypatch, project, encoded_project):
    """GitLab project paths are accepted and encoded as one API parameter."""
    from productionsystem.apache_utils import get_verified_user
    from productionsystem.webapp.services import GitSchema, GitTagListing

    listing = GitTagListing(api_base_url="https://git.example/api/v4/",
                            schema=GitSchema.GITLAB)
    calls = []

    def call_api(url):
        calls.append(url)
        return [{"name": "v1"}, {"name": "v2"}]

    monkeypatch.setattr(listing, "_call_api", call_api)
    app = FastAPI()
    app.include_router(listing.router(), prefix="/gittags")
    app.dependency_overrides[get_verified_user] = lambda: None
    response = TestClient(app).post(f"/gittags/{project}", json={"sort-reversed": True})

    assert response.status_code == 200
    assert response.json() == ["v2", "v1"]
    assert calls == [f"https://git.example/api/v4/projects/{encoded_project}/repository/tags"]


def test_github_tag_listing_keeps_two_segment_route(monkeypatch):
    """GitHub retains its existing two-segment tag route."""
    from productionsystem.apache_utils import get_verified_user
    from productionsystem.webapp.services import GitSchema, GitTagListing

    listing = GitTagListing(schema=GitSchema.GITHUB)
    monkeypatch.setattr(listing, "_call_api", lambda url: [{"ref": "refs/tags/v1"}])
    app = FastAPI()
    app.include_router(listing.router(), prefix="/gittags")
    app.dependency_overrides[get_verified_user] = lambda: None
    client = TestClient(app)

    response = client.post("/gittags/owner/project", json={})
    assert response.status_code == 200
    assert response.json() == ["v1"]
    assert client.post("/gittags/owner/group/project", json={}).status_code == 404


def test_gitlab_directory_listing_supports_nested_projects_and_legacy_paths(monkeypatch):
    """The new endpoint separates GitLab project and directory paths."""
    from productionsystem.apache_utils import get_verified_user
    from productionsystem.webapp.services import GitDirectoryListing, GitSchema

    listing = GitDirectoryListing(api_base_url="https://git.example/api/v4/",
                                  schema=GitSchema.GITLAB)
    calls = []

    def call_api(url, params):
        calls.append((url, params))
        return [{"name": "b.mac", "type": "blob"},
                {"name": "a.mac", "type": "blob"},
                {"name": "subdir", "type": "tree"}]

    monkeypatch.setattr(listing, "_call_api", call_api)
    app = FastAPI()
    app.include_router(listing.router(), prefix="/git")
    app.include_router(listing.project_router(), prefix="/gitlistings")
    client = TestClient(app)
    endpoint = "/gitlistings/luxzeplin/sim/production/macros_fastchain"

    assert client.post(endpoint, json={}).status_code == 401
    app.dependency_overrides[get_verified_user] = lambda: None
    response = client.post(endpoint, json={"path": "background", "tag": "v1",
                                           "type": "files", "sort": True})
    assert response.status_code == 200
    assert response.json() == ["a.mac", "b.mac"]
    assert calls[-1] == (
        "https://git.example/api/v4/projects/luxzeplin%2Fsim%2Fproduction%2Fmacros_fastchain/repository/tree",
        {"ref": "v1", "path": "background"},
    )

    assert client.post(endpoint, json={}).status_code == 200
    assert calls[-1][1] == {"ref": "master", "path": "/"}
    call_count = len(calls)
    assert client.post(endpoint, json={"path": None}).status_code == 400
    assert len(calls) == call_count

    response = client.post("/git/group/project/legacy/subdir", json={"tag": "v2"})
    assert response.status_code == 200
    assert calls[-1] == ("https://git.example/api/v4/projects/group%2Fproject/repository/tree",
                         {"ref": "v2", "path": "legacy/subdir"})


def test_github_project_listing_uses_body_path(monkeypatch):
    """GitHub project listings retain the two-segment repository route."""
    from productionsystem.apache_utils import get_verified_user
    from productionsystem.webapp.services import GitDirectoryListing, GitSchema

    listing = GitDirectoryListing(schema=GitSchema.GITHUB)
    calls = []

    def call_api(url, params):
        calls.append((url, params))
        return [{"name": "example.mac", "type": "file"}]

    monkeypatch.setattr(listing, "_call_api", call_api)
    app = FastAPI()
    app.include_router(listing.project_router(), prefix="/gitlistings")
    app.dependency_overrides[get_verified_user] = lambda: None
    client = TestClient(app)

    response = client.post("/gitlistings/owner/project", json={"path": "macros"})
    assert response.status_code == 200
    assert response.json() == ["example.mac"]
    assert calls[0][0].replace("\\", "/").endswith("/owner/project/contents/macros")
    assert calls[0][1] == {"ref": "master"}
    assert client.post("/gitlistings/owner/group/project", json={}).status_code == 404


def setup_database(url):
    """
    Point the session registry singleton at a fresh database.

    Args:
        url (str): SQLAlchemy URL used to initialize the replacement registry.
    """
    from productionsystem.sql.registry import SessionRegistry

    if vars(SessionRegistry).get("__instance__") is not None:
        delattr(SessionRegistry, "__instance__")
    SessionRegistry.setup(url)


@pytest.fixture
def app_and_db(tmp_path):
    """
    Build a FastAPI app wired with the real service routers, backed by a fresh sqlite DB.

    Args:
        tmp_path (Path): Pytest directory containing the isolated SQLite file.

    Returns:
        tuple[FastAPI, Users]: Application with dummy authentication and the
        seeded administrator, whose initial request is stored in the database.
    """
    from sqlalchemy.orm import make_transient

    from productionsystem.apache_utils import DUMMY_USER, get_dummy_user, get_verified_user
    from productionsystem.sql.models import Requests
    from productionsystem.sql.registry import managed_session
    from productionsystem.webapp.services import HTMLPageServer
    from productionsystem.webapp.services.RESTfulAPI import build_router

    setup_database("sqlite:///" + str(tmp_path / "webapp.db"))

    # DUMMY_USER is a shared module-level singleton (reused by every test in this file and by
    # production mock-mode code). Reset it to a transient state before persisting it into this
    # test's fresh database, otherwise it stays bound to whichever session/engine last saved it.
    make_transient(DUMMY_USER)
    with managed_session() as session:
        session.add(DUMMY_USER)
        session.flush()
        session.add(Requests(requester_id=DUMMY_USER.id, description="a request"))

    app = FastAPI()
    app.include_router(HTMLPageServer().router())
    app.include_router(build_router(), prefix="/api")
    app.dependency_overrides[get_verified_user] = get_dummy_user

    return app, DUMMY_USER


def test_index_page_renders(app_and_db):
    """
    The dashboard page renders successfully for a verified user.

    Args:
        app_and_db (tuple): Fixture containing the application and seeded user.
    """
    app, _ = app_and_db
    client = TestClient(app)
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_requests_list_keeps_enum_names_and_nested_requester(app_and_db):
    """
    The /api/requests endpoint returns enum names and a nested requester object.

    Args:
        app_and_db (tuple): Fixture containing the application and seeded user.
    """
    app, user = app_and_db
    client = TestClient(app)
    response = client.get("/api/requests")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["status"] == "Requested"
    assert payload[0]["requester"]["name"] == user.name


def test_requests_post_creates_request(app_and_db):
    """
    POSTing a new request creates a row visible via the list endpoint.

    Args:
        app_and_db (tuple): Fixture containing the application and seeded user.
    """
    app, _ = app_and_db
    client = TestClient(app)
    response = client.post("/api/requests", json={"request": {"description": "another request"}})
    assert response.status_code == 200
    response = client.get("/api/requests")
    assert len(response.json()) == 2


def test_requests_put_status_transition(app_and_db):
    """
    PUT can transition a request's status through the allowed states.

    Args:
        app_and_db (tuple): Fixture containing the application and seeded user.
    """
    app, _ = app_and_db
    client = TestClient(app)
    response = client.put("/api/requests/1", data={"status": "Approved"})
    assert response.status_code == 200
    response = client.get("/api/requests/1")
    assert response.json()["status"] == "Approved"


def test_requests_delete_marks_for_removal(app_and_db):
    """
    DELETE marks a request as REMOVING rather than deleting outright.

    Args:
        app_and_db (tuple): Fixture containing the application and seeded user.
    """
    app, _ = app_and_db
    client = TestClient(app)
    response = client.delete("/api/requests/1")
    assert response.status_code == 200
    response = client.get("/api/requests/1")
    assert response.json()["status"] == "Removing"


def test_services_requires_admin_and_lists(app_and_db):
    """
    The /api/services endpoint is reachable by the (admin) dummy user.

    Args:
        app_and_db (tuple): Fixture containing the application and seeded user.
    """
    app, _ = app_and_db
    client = TestClient(app)
    response = client.get("/api/services")
    assert response.status_code == 200
    assert response.json() == []


def test_users_list_returns_dummy_user(app_and_db):
    """
    The /api/users endpoint returns the seeded dummy user.

    Args:
        app_and_db (tuple): Fixture containing the application and seeded user.
    """
    app, user = app_and_db
    client = TestClient(app)
    response = client.get("/api/users")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["name"] == user.name

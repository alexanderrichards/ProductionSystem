"""Tests for the shared Git client."""
import httpx
import pytest
from git import Repo

from productionsystem.git_client import (
    GitAuthenticationError, GitClient, GitNotFoundError, GitSchema, GitUnavailableError,
    get_git_client, set_git_client,
)


def test_local_annotated_tag_and_exact_bytes(tmp_path):
    root = tmp_path / "repos"
    path = root / "group" / "project"
    path.mkdir(parents=True)
    repo = Repo.init(path)
    with repo.config_writer() as config:
        config.set_value("user", "name", "Test")
        config.set_value("user", "email", "test@example.test")
    (path / "dir").mkdir()
    (path / "dir" / "data.bin").write_bytes(b"\x00\xff\r\noriginal")
    repo.index.add(["dir/data.bin"])
    commit = repo.index.commit("first")
    repo.create_tag("annotated", message="annotated tag")
    (path / "dir" / "data.bin").write_bytes(b"modified")

    client = GitClient(str(root), "local")
    assert client.schema is GitSchema.LOCAL
    assert client.resolve_commit("group/project", "annotated") == commit.hexsha
    assert client.list_tags("group/project") == ["annotated"]
    assert client.list_directory("group/project", "dir", commit.hexsha) == [{"name": "data.bin", "type": "file"}]
    assert client.read_file("group/project", "dir/data.bin", commit.hexsha) == b"\x00\xff\r\noriginal"
    with pytest.raises(GitNotFoundError):
        client.resolve_commit("group/project", "missing")
    with pytest.raises(GitNotFoundError):
        client.read_file("group/project", "missing", commit.hexsha)
    with pytest.raises(ValueError):
        client.list_directory("group/project", "dir/data.bin", commit.hexsha)


def test_gitlab_pagination_encoded_project_and_raw_bytes(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        request = httpx.Request("GET", url, params=kwargs.get("params"))
        if url.endswith("/tags"):
            if kwargs["params"].get("page") == "2":
                return httpx.Response(200, json=[{"name": "v2"}], request=request)
            return httpx.Response(200, json=[{"name": "v1"}], headers={"X-Next-Page": "2"}, request=request)
        if url.endswith("/raw"):
            return httpx.Response(200, content=b"\x00\xff\r\n", request=request)
        if "/commits/" in url:
            return httpx.Response(200, json={"id": "a" * 40}, request=request)
        return httpx.Response(200, json=[{"type": "tree", "name": "sub"},
                                         {"type": "blob", "name": "a"}], request=request)

    monkeypatch.setattr(httpx, "get", get)
    client = GitClient("https://GIT.EXAMPLE:443/api/v4/", "gitlab", "private")
    assert client.api_base_url == "https://git.example/api/v4"
    assert client.list_tags("team/nested/repo") == ["v1", "v2"]
    assert client.resolve_commit("team/nested/repo", "tag/one") == "a" * 40
    assert client.list_directory("team/nested/repo", "/", "a" * 40) == [
        {"name": "sub", "type": "dir"}, {"name": "a", "type": "file"}]
    assert client.read_file("team/nested/repo", "dir/data.bin", "a" * 40) == b"\x00\xff\r\n"
    assert "%2F" in calls[0][0]
    assert calls[-1][1]["headers"]["Private-Token"] == "private"
    assert "dir%2Fdata.bin" in calls[-1][0]


def test_github_commit_tree_and_link_pagination(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        request = httpx.Request("GET", url, params=kwargs.get("params"))
        if "/tags" in url:
            if "page=2" in url:
                return httpx.Response(200, json=[{"name": "v2"}], request=request)
            return httpx.Response(200, json=[{"name": "v1"}],
                                  headers={"Link": '<https://api.example/repos/o/r/tags?page=2>; rel="next"'},
                                  request=request)
        if "/commits/" in url:
            return httpx.Response(200, json={"sha": "b" * 40,
                                             "commit": {"tree": {"sha": "root"}}}, request=request)
        if url.endswith("/root"):
            return httpx.Response(200, json={"tree": [{"path": "dir", "type": "tree", "sha": "child"}]}, request=request)
        if url.endswith("/child"):
            return httpx.Response(200, json={"tree": [{"path": "a", "type": "blob"}]}, request=request)
        return httpx.Response(200, content=b"\x00\xfe", request=request)

    monkeypatch.setattr(httpx, "get", get)
    client = GitClient("https://api.example/repos/", "GITHUB")
    assert client.list_tags("o/r") == ["v1", "v2"]
    assert client.resolve_commit("o/r", "annotated") == "b" * 40
    assert client.list_directory("o/r", "dir", "annotated") == [{"name": "a", "type": "file"}]
    assert client.read_file("o/r", "a.bin", "b" * 40) == b"\x00\xfe"
    assert len(calls) == 7


@pytest.mark.parametrize(("status", "error"), [(401, GitAuthenticationError), (403, GitAuthenticationError),
                                               (404, GitNotFoundError), (429, GitUnavailableError),
                                               (500, GitUnavailableError)])
def test_provider_errors_are_distinct_and_hide_tokens(monkeypatch, status, error):
    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(status, request=httpx.Request("GET", url)))
    client = GitClient("https://api.example/repos", "GITHUB", "secret-token")
    with pytest.raises(error) as failure:
        client.list_tags("o/r")
    assert "secret-token" not in str(failure.value)


@pytest.mark.parametrize(("status", "headers"), [
    (429, {}),
    (403, {"X-RateLimit-Remaining": "0"}),
    (403, {"Retry-After": "30"}),
])
def test_rate_limit_is_not_reported_as_authentication_failure(monkeypatch, status, headers):
    monkeypatch.setattr(httpx, "get", lambda url, **kw: httpx.Response(
        status, headers=headers, request=httpx.Request("GET", url)))
    with pytest.raises(GitUnavailableError, match="rate limit"):
        GitClient("https://api.example/repos", "GITHUB").list_tags("o/r")


def test_unsafe_pagination_does_not_send_token(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return httpx.Response(200, json=[], headers={"Link": '<https://evil.example/tags>; rel="next"'},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx, "get", get)
    with pytest.raises(GitUnavailableError):
        GitClient("https://api.example/repos", "GITHUB", "secret").list_tags("o/r")
    assert len(calls) == 1


def test_client_uses_only_explicit_settings(monkeypatch):
    monkeypatch.setenv("GIT_SCHEMA", "GITLAB")
    monkeypatch.setenv("GIT_API_BASE_URL", "https://git.example/api/v4")
    monkeypatch.setenv("GIT_PA_TOKEN", "environment-token")
    client = GitClient("https://API.example:443/repos/", "github", "")
    assert (client.schema, client.api_base_url, client.token) == (
        GitSchema.GITHUB, "https://api.example/repos", "")
    with pytest.raises(AttributeError):
        client.schema = "LOCAL"


def test_registry_requires_initialisation_and_is_shared_with_workers(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr("productionsystem.git_client._client", None)
    with pytest.raises(GitUnavailableError, match="initialised"):
        get_git_client()
    client = GitClient()
    set_git_client(client)
    with ThreadPoolExecutor(max_workers=1) as executor:
        assert executor.submit(get_git_client).result() is client

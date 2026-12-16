"""Provider-independent, read-only access to Git repositories."""
from __future__ import annotations

import logging
import os
import re
from enum import StrEnum
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import httpx
from git import GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo
from gitdb.exc import BadName


class GitError(Exception):
    """A Git operation failed."""


class GitNotFoundError(GitError):
    """The repository, reference, or path does not exist."""


class GitAuthenticationError(GitError):
    """The provider rejected the configured credentials."""


class GitUnavailableError(GitError):
    """The provider is unavailable or returned an invalid response."""

class GitSchema(StrEnum):
    """
    Git Schema Enum.

    Enum for describing different cloud git hosting APIs.
    """

    GITHUB = "GITHUB"
    GITLAB = "GITLAB"
    LOCAL = "LOCAL"

DEFAULT_GITLAB_API_BASE_URL = r"https://gitlab.com/api/v4"
DEFAULT_GITHUB_API_BASE_URL = r"https://api.github.com/repos"

class GitClient:
    """Read GitHub, GitLab, or local repositories without checking out files."""

    def __init__(self,
                 api_base_url: str = "https://api.github.com/repos",
                 schema: str | GitSchema = GitSchema.GITHUB,
                 access_token: str | None = None):
        self._logger = logging.getLogger(__name__).getChild(self.__class__.__name__)
        self._token = "" if access_token is None else access_token
        try:
            self._schema = schema if isinstance(schema, GitSchema) else GitSchema[schema.upper()]
        except (KeyError, AttributeError):
            raise ValueError("Unsupported Git schema") from None

        if self._schema is GitSchema.LOCAL:
            self._api_base_url = os.path.normcase(os.path.realpath(os.path.abspath(os.path.expanduser(api_base_url))))
        else:
            parts = urlsplit(api_base_url)
            if (parts.scheme.lower() not in ("http", "https") or not parts.hostname
                    or parts.username is not None or parts.password is not None
                    or parts.query or parts.fragment):
                raise ValueError("Invalid Git API base URL")
            host = parts.hostname.lower()
            if ":" in host:
                host = f"[{host}]"
            port = parts.port
            if port and (parts.scheme.lower(), port) not in (("http", 80), ("https", 443)):
                host += f":{port}"
            self._api_base_url = urlunsplit((parts.scheme.lower(), host, parts.path.rstrip("/"), "", ""))

    @property
    def schema(self) -> GitSchema:
        """Canonical provider name: GITHUB, GITLAB, or LOCAL."""
        return self._schema

    @property
    def api_base_url(self) -> str:
        """Canonical API base URL or absolute local repository root."""
        return self._api_base_url

    @property
    def token(self) -> str:
        """Access token for the Git provider."""
        return self._token

    def _project_url(self, project):
        if not isinstance(project, str) or not project or any(p in ("", ".", "..") for p in project.split("/")):
            raise ValueError("Invalid Git project")
        if self._schema is GitSchema.GITHUB:
            return self.api_base_url + "/" + "/".join(quote(p, safe="") for p in project.split("/"))
        return self.api_base_url + "/projects/" + quote(project, safe="")

    def _repo(self, project):
        self._project_url(project)
        root = self.api_base_url
        path = os.path.realpath(os.path.join(root, *project.split("/")))
        if os.path.commonpath((root, path)) != root:
            raise ValueError("Invalid Git project")
        try:
            return Repo(path)
        except NoSuchPathError as err:
            raise GitNotFoundError("Git repository not found") from err
        except InvalidGitRepositoryError as err:
            raise GitUnavailableError("Invalid Git repository") from err

    def _request(self, url, params=None, *, raw=False):
        headers = {}
        if self.token:
            if self._schema is GitSchema.GITHUB:
                headers["Authorization"] = "token " + self.token
            else:
                headers["Private-Token"] = self.token
        if raw and self._schema is GitSchema.GITHUB:
            headers["Accept"] = "application/vnd.github.raw+json"
        try:
            response = httpx.get(url, params=params, headers=headers, timeout=30, follow_redirects=False)
        except httpx.RequestError:
            raise GitUnavailableError("Git provider request failed") from None
        if response.status_code == 429 or (
                response.status_code == 403
                and (response.headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in response.headers)):
            raise GitUnavailableError("Git provider rate limit exceeded")
        if response.status_code in (401, 403):
            raise GitAuthenticationError("Git provider authentication failed")
        if response.status_code == 404:
            raise GitNotFoundError("Git repository, reference, or path not found")
        if response.status_code != 200:
            raise GitUnavailableError(f"Git provider returned HTTP {response.status_code}")
        return response

    def _json(self, response):
        try:
            return response.json()
        except (ValueError, UnicodeError):
            raise GitUnavailableError("Git provider returned invalid JSON") from None

    def _pages(self, url, params=None):
        params = dict(params or {}, per_page=100)
        seen = set()
        while url:
            if url in seen:
                raise GitUnavailableError("Git provider returned cyclic pagination")
            seen.add(url)
            response = self._request(url, params)
            page = self._json(response)
            if not isinstance(page, list):
                raise GitUnavailableError("Git provider returned invalid listing")
            yield from page
            next_url = response.links.get("next", {}).get("url")
            if not next_url and self._schema is GitSchema.GITLAB and response.headers.get("X-Next-Page"):
                page_number = response.headers["X-Next-Page"]
                if not page_number.isdigit():
                    raise GitUnavailableError("Git provider returned invalid pagination")
                params["page"] = page_number
                # The URL is unchanged for GitLab's page header.
                seen.remove(url)
                if (url, page_number) in seen:
                    raise GitUnavailableError("Git provider returned cyclic pagination")
                seen.add((url, page_number))
                continue
            if next_url:
                next_url = urljoin(url, next_url)
                base, target = urlsplit(self.api_base_url), urlsplit(next_url)
                if (target.scheme, target.netloc) != (base.scheme, base.netloc) or not target.path.startswith(base.path.rstrip("/") + "/"):
                    raise GitUnavailableError("Git provider returned unsafe pagination URL")
            url, params = next_url, None

    def list_tags(self, project) -> list[str]:
        if self._schema is GitSchema.LOCAL:
            return [tag.name for tag in self._repo(project).tags]
        base = self._project_url(project)
        url = base + ("/tags" if self._schema is GitSchema.GITHUB else "/repository/tags")
        try:
            return [item["name"] for item in self._pages(url)]
        except (KeyError, TypeError):
            raise GitUnavailableError("Git provider returned invalid tags") from None

    def resolve_commit(self, project, ref) -> str:
        if self._schema is GitSchema.LOCAL:
            try:
                return self._repo(project).commit(ref).hexsha
            except (ValueError, BadName, GitCommandError):
                raise GitNotFoundError("Git reference not found") from None
        base = self._project_url(project)
        encoded = quote(ref, safe="")
        url = base + (f"/commits/{encoded}" if self._schema is GitSchema.GITHUB else f"/repository/commits/{encoded}")
        result = self._json(self._request(url))
        try:
            sha = result["sha" if self._schema is GitSchema.GITHUB else "id"]
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
                raise ValueError
            return sha.lower()
        except (KeyError, TypeError, ValueError):
            raise GitUnavailableError("Git provider returned invalid commit") from None

    def _local_object(self, project, path, ref):
        try:
            tree = self._repo(project).commit(ref).tree
            return tree if not path.strip("/") else tree / path.strip("/")
        except (ValueError, BadName, GitCommandError, KeyError):
            raise GitNotFoundError("Git reference or path not found") from None

    def list_directory(self, project, path, ref) -> list[dict[str, str]]:
        if self._schema is GitSchema.LOCAL:
            tree = self._local_object(project, path, ref)
            if tree.type != "tree":
                raise ValueError("Git path is not a directory")
            return [{"name": item.name, "type": "dir" if item.type == "tree" else "file"}
                    for item in tree if item.type in ("tree", "blob")]
        base = self._project_url(project)
        if self._schema is GitSchema.GITHUB:
            commit = self._json(self._request(base + "/commits/" + quote(ref, safe="")))
            try:
                tree_sha = commit["commit"]["tree"]["sha"]
                components = [part for part in path.strip("/").split("/") if part]
                for component in components:
                    tree = self._json(self._request(base + "/git/trees/" + quote(tree_sha, safe="")))
                    entry = next((item for item in tree["tree"] if item["path"] == component), None)
                    if entry is None:
                        raise GitNotFoundError("Git path not found")
                    if entry["type"] != "tree":
                        raise ValueError("Git path is not a directory")
                    tree_sha = entry["sha"]
                tree = self._json(self._request(base + "/git/trees/" + quote(tree_sha, safe="")))
                if tree.get("truncated"):
                    raise GitUnavailableError("Git provider returned truncated directory listing")
                return [{"name": item["path"], "type": "dir" if item["type"] == "tree" else "file"}
                        for item in tree["tree"] if item["type"] in ("tree", "blob")]
            except (KeyError, TypeError):
                raise GitUnavailableError("Git provider returned invalid directory listing") from None
        else:
            url = base + "/repository/tree"
            listing = self._pages(url, {"ref": ref, "path": path})
            type_map = {"tree": "dir", "blob": "file"}
        try:
            return [{"name": item["name"], "type": type_map[item["type"]]}
                    for item in listing if item["type"] in type_map]
        except (KeyError, TypeError):
            raise GitUnavailableError("Git provider returned invalid directory listing") from None

    def read_file(self, project, path, ref) -> bytes:
        if self._schema is GitSchema.LOCAL:
            item = self._local_object(project, path, ref)
            if item.type != "blob":
                raise ValueError("Git path is not a file")
            return item.data_stream.read()
        base = self._project_url(project)
        if self._schema is GitSchema.GITHUB:
            url = base + "/contents/" + quote(path.strip("/"), safe="/")
        else:
            url = base + "/repository/files/" + quote(path.strip("/"), safe="") + "/raw"
        return self._request(url, {"ref": ref}, raw=True).content


_client: GitClient | None = None


def set_git_client(client: GitClient) -> None:
    """Register the owning daemon's client before starting request workers."""
    global _client
    _client = client


def get_git_client() -> GitClient:
    """Return this process's configured client, also shared by worker threads."""
    if _client is None:
        raise GitUnavailableError("Git client has not been initialised by the daemon")
    return _client

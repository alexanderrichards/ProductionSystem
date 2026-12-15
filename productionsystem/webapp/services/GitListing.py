"""
Github/lab Directory/Tag Listing Service.

Expose authenticated repository tag and directory listings through FastAPI.
Support GitHub, GitLab, and local checkouts with optional filtering and sorting.
"""
from __future__ import annotations

import logging
import re
from productionsystem.git_client import GitSchema

from fastapi import APIRouter, Body, HTTPException
from packaging.version import Version

from productionsystem.apache_utils import VerifiedUser
from productionsystem.git_client import GitClient, GitError, GitNotFoundError
from ._http import http_error_handle

# gitlab base url: https://lz-git.ua.edu/api/v4


SORT_TYPE_MAPPING = {None: None,
                     'versions': Version}


class GitListingBase:
    """
    Base Git Listing Service.

    Share provider configuration, authentication headers, and JSON request
    handling between tag and directory services. Local listings use the same
    configured base as a checkout root instead of an API URL.
    """
    def __init__(self,
                 api_base_url="https://api.github.com/repos",
                 schema=GitSchema.GITHUB,
                 access_token=''):
        """
        Initialise.

        Args:
            api_base_url (str): The base url for the cloud hosted git API. If using LOCAL schema,
                                This should be the path to the directory containing locally checked
                                out git repos with structure: api_base_url/owner/repo.
            schema (GitSchema): The type of schema to use.
            access_token (str): The personal access token for the git API. Note this is not needed
                                for LOCAL schema.

        """
        self._logger = logging.getLogger(__name__).getChild(self.__class__.__name__)
        self._client = GitClient(api_base_url, schema, access_token)


class GitTagListing(GitListingBase):
    """
    Github/lab Tag listing service.

    List tag names from the configured provider or local checkout. POST options
    select ascending or descending order and optional version-aware sorting.
    """
    def post(self, owner: str, repo: str, user: VerifiedUser, data: dict = Body(...)):
        """
        HTTP POST request handler.

        Args:
            owner: Repository owner or namespace.
            repo: Repository name.
            user: Verified user dependency required to access the endpoint.
            data: JSON body containing sort options for tag names.

        Returns:
            list[str]: Tag names, optionally sorted.
        """
        self._logger.debug("IN POST: owner=%r, repo=%r, data=%r" %
                           (owner, repo, data))
        sort = data.get("sort", False)
        if not isinstance(sort, bool):
            raise HTTPException(400,
                                "Bad type: sort parameter to be of type bool, got (%r, %s)"
                                % (sort, type(sort)))
        sort_reversed = data.get("sort-reversed", False)
        if not isinstance(sort_reversed, bool):
            raise HTTPException(400,
                                "Bad type: sort-reversed parameter to be of type bool, "
                                "got (%r, %s)" % (sort, type(sort)))
        if sort and sort_reversed:
            raise HTTPException(400,
                                "Bad request, can't set both sort and sort-reversed "
                                "parameters to True.")

        sort_type = data.get("sort-type", None)
        if sort_type not in SORT_TYPE_MAPPING:
            raise HTTPException(400,
                                "Bad type: expected sort-type to be one of %s, "
                                "got %s" % (list(SORT_TYPE_MAPPING),
                                            sort_type))
        sort_type = SORT_TYPE_MAPPING[sort_type]

        # Get tags.
        # ################
        with (http_error_handle(GitError, 503, "Git provider unavailable"),
              http_error_handle(GitNotFoundError, 404, "Git repository not found")):
            tags = self._client.list_tags(f"{owner}/{repo}")

        # Format output
        # #############
        output = list(tags)
        if sort or sort_reversed:
            output.sort(reverse=sort_reversed, key=sort_type)
        return output

    def router(self) -> APIRouter:
        """
        Build the router for this service.

        Returns:
            APIRouter: Router exposing the git tag listing endpoint.
        """
        router = APIRouter()
        if self._client.schema in (GitSchema.GITLAB, GitSchema.LOCAL):
            router.add_api_route("/{owner}/{repo:path}", self.post, methods=["POST"])
        else:
            router.add_api_route("/{owner}/{repo}", self.post, methods=["POST"])
        return router



class GitDirectoryListing(GitListingBase):
    """
    Github/lab Directory listing service.

    List files and directories at a requested repository reference. POST
    options constrain entry types, apply regular expressions, and control
    ordering for GitHub, GitLab, or local repository results.
    """
    def post(self, owner: str, repo: str, user: VerifiedUser, path: str = '/', data: dict = Body(...)):
        """
        HTTP POST request handler.

        Args:
            owner: Repository owner or namespace.
            repo: Repository name.
            path: Repository directory path to list.
            user: Verified user dependency required to access the endpoint.
            data: JSON body containing regex, type, ref/tag, and optional sort controls.
        
        Returns:
            list[str]: Matching repository directory and/or file names.
        """
        self._logger.debug("IN POST: owner=%r, repo=%r, path=%r, data=%r" %
                           (owner, repo, path, data))

        # Data sanity checking
        # ####################
        with http_error_handle(Exception, 400, "Bad RegEx"):
            regex = re.compile(data.get('regex', r'.*'))

        list_type = data.get('type', 'all').lower()
        if list_type not in ("dirs", "files", "all"):
            raise HTTPException(400,
                                "Bad type: expected one of ('dirs', 'files', 'all'), got %s"
                                % list_type)

        sort = data.get("sort", False)
        if not isinstance(sort, bool):
            raise HTTPException(400,
                                "Bad type: sort parameter to be of type bool, got (%r, %s)"
                                % (sort, type(sort)))
        sort_reversed = data.get("sort-reversed", False)
        if not isinstance(sort_reversed, bool):
            raise HTTPException(400,
                                "Bad type: sort-reversed parameter to be of type bool, "
                                "got (%r, %s)" % (sort, type(sort)))
        if sort and sort_reversed:
            raise HTTPException(400,
                                "Bad request, can't set both sort and sort-reversed "
                                "parameters to True.")

        sort_type = data.get("sort-type", None)
        if sort_type not in SORT_TYPE_MAPPING:
            raise HTTPException(400,
                                "Bad type: expected sort-type to be one of %s, "
                                "got %s" % (list(SORT_TYPE_MAPPING),
                                            sort_type))
        sort_type = SORT_TYPE_MAPPING[sort_type]

        tag = data.get("tag", "master")
        if not isinstance(tag, str):
            raise HTTPException(400,
                                "Bad type: expected tag to be of type str, "
                                "got (%r, %s)" % (tag, type(tag)))

        # List git directory
        # ##################
        with (http_error_handle(GitError, 503, "Git provider unavailable"),
              http_error_handle(GitNotFoundError, 404, "Git repository, reference or path not found"),
              http_error_handle(ValueError, 400, "Git path is not a directory")):
            listing = self._client.list_directory(f"{owner}/{repo}", path, tag)
        dirs = (item["name"] for item in listing if item["type"] == "dir")
        files = (item["name"] for item in listing if item["type"] == "file")

        # Format output
        # #############
        output = []
        if list_type in ('dirs', 'all'):
            for dir_ in dirs:
                match = regex.match(dir_)
                if match is not None:
                    output.append(match.group(len(match.groups())))
        if list_type in ('files', 'all'):
            for file_ in files:
                match = regex.match(file_)
                if match is not None:
                    output.append(match.group())

        if sort or sort_reversed:
            output.sort(reverse=sort_reversed, key=sort_type)
        return output

    def post_project(self, owner: str, repo: str, user: VerifiedUser, data: dict = Body(...)):
        """
        List a project directory specified in the request body.

        The path defaults to the repository root when omitted.
        """
        path = data.get("path", "/")
        if not isinstance(path, str):
            raise HTTPException(400,
                                "Bad type: expected path to be of type str, "
                                "got (%r, %s)" % (path, type(path)))
        return self.post(owner, repo, user, path=path, data=data)

    # this is for the old-style routing with path in the URL
    def router(self) -> APIRouter:
        """
        Build the router for this service.

        Returns:
            APIRouter: Router exposing the git directory listing endpoints.
        """
        router = APIRouter()
        router.add_api_route("/{owner}/{repo}", self.post, methods=["POST"])
        router.add_api_route("/{owner}/{repo}/{path:path}", self.post, methods=["POST"])
        return router

    def project_router(self) -> APIRouter:
        """Build the directory router with the path in the request body."""
        router = APIRouter()
        if self._client.schema in (GitSchema.GITLAB, GitSchema.LOCAL):
            router.add_api_route("/{owner}/{repo:path}", self.post_project, methods=["POST"])
        else:
            router.add_api_route("/{owner}/{repo}", self.post_project, methods=["POST"])
        return router

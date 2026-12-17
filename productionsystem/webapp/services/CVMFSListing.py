"""
CVMFS Directory Listing Service.

Provide authenticated directory listings from the mounted CVMFS tree, with
regular-expression filtering and optional name or version sorting.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import httpx
from fastapi import APIRouter, Body, HTTPException
from packaging.version import Version

from productionsystem.apache_utils import VerifiedUser
from productionsystem.config import getConfig
from ._http import http_error_handle


class CVMFSDirectoryListing(object):
    """
    CVMFS Directory listing service.

    Expose a POST route for paths below the CVMFS mount. Validate filtering and
    sorting options before returning matching file and directory names.

    Attributes:
        sort_type_map (dict): Supported sort modes and their key functions.
    """
    sort_type_map = {None: None,
                     'versions': Version}

    def post(self, path: str, user: VerifiedUser, data: dict = Body(...)):
        """
        HTTP POST request handler.

        Args:
            path: CVMFS path suffix below ``/cvmfs`` to list.
            user: Verified user dependency required to access the endpoint.
            data: JSON body containing regex, type, and optional sort controls.

        Returns:
            list[str]: Matching directory and/or file names from the CVMFS path.
        """
        with http_error_handle(KeyError, 400, "No regex key"):
            regex = data['regex']
        with http_error_handle(Exception, 400, "Bad RegEx"):
            regex = re.compile(regex)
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
        if sort_type not in CVMFSDirectoryListing.sort_type_map:
            raise HTTPException(400,
                                "Bad type: expected sort-type to be one of %s, "
                                "got %s" % (list(CVMFSDirectoryListing.sort_type_map),
                                            sort_type))
        sort_type = CVMFSDirectoryListing.sort_type_map[sort_type]

        target = os.path.join('/cvmfs', path)
        service_url = getConfig("cvmfs").get("listing_url", "")
        if service_url:
            try:
                with httpx.Client(timeout=10.0, trust_env=False) as client:
                    response = client.get(service_url.rstrip('/') + '/list', params={'path': path})
                if response.status_code == 404:
                    raise HTTPException(404, "Couldn't access '%s'" % target)
                if response.status_code == 400:
                    raise HTTPException(400, "Invalid CVMFS path")
                response.raise_for_status()
                listing = response.json()
                dirs, files = listing['dirs'], listing['files']
                if (not isinstance(dirs, list) or not isinstance(files, list)
                        or not all(isinstance(item, str) for item in dirs + files)):
                    raise ValueError("Invalid directory listing")
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as err:
                raise HTTPException(503, "CVMFS listing service unavailable") from err
        else:
            root = Path('/cvmfs').resolve()
            local_path = Path(path)
            target = (root / local_path).resolve()
            # protect from directory traversal attacks above /cvmfs and absolute paths
            if local_path.is_absolute() or '..' in local_path.parts or not target.is_relative_to(root):
                raise HTTPException(400, "Invalid CVMFS path")
            try:
                _, dirs, files = next(os.walk(target))
            except StopIteration:
                raise HTTPException(404, "Couldn't access '%s'" % target)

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

    def router(self) -> APIRouter:
        """
        Build the router for this service.

        Returns:
            APIRouter: Router exposing the CVMFS directory listing endpoint.
        """
        router = APIRouter()
        router.add_api_route("/{path:path}", self.post, methods=["POST"])
        return router

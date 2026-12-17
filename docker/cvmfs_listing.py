"""Internal directory listing service for the container's CVMFS mounts."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


ROOT = Path("/cvmfs")
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def repositories():
    names = [name.strip() for name in os.environ.get("CVMFS_REPOSITORIES", "").split(",")]
    if not all(REPOSITORY_NAME.fullmatch(name) for name in names):
        raise ValueError("CVMFS_REPOSITORIES must be a comma-separated list of repository names")
    return list(dict.fromkeys(["cvmfs-config.cern.ch", *names]))


def mount_repositories(names):
    settings = ("CVMFS_CLIENT_PROFILE", "CVMFS_HTTP_PROXY", "CVMFS_QUOTA_LIMIT")
    with open("/etc/cvmfs/default.local", "w", encoding="utf-8") as config:
        for key in settings:
            if os.environ.get(key):
                config.write(f"{key}={shlex.quote(os.environ[key])}\n")
    for name in names:
        target = ROOT / name
        target.mkdir(parents=True, exist_ok=True)
        subprocess.run(["mount", "-t", "cvmfs", name, str(target)], check=True)


def list_directory(path, root=None):
    if path.startswith("/") or ".." in path.split("/"):
        raise ValueError("Path must be relative to /cvmfs")
    if root is None:
        root = ROOT
    root = root.resolve(strict=True)
    target = (root / path).resolve(strict=True)
    if not target.is_relative_to(root):
        raise ValueError("Path must be below /cvmfs")
    dirs, files = [], []
    with os.scandir(target) as entries:
        for entry in entries:
            (dirs if entry.is_dir() else files).append(entry.name)
    return {"dirs": dirs, "files": files}


class ListingHandler(BaseHTTPRequestHandler):
    def respond(self, status, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/health":
            try:
                for name in repositories():
                    target = ROOT / name
                    if not os.path.ismount(target):
                        raise OSError(f"{target} is not mounted")
                    with os.scandir(target) as entries:
                        next(entries, None)
            except OSError as err:
                self.log_error("CVMFS health check failed: %s", err)
                self.respond(503, {"error": "CVMFS unavailable"})
                return
            self.respond(200, {"status": "ok"})
            return
        if url.path != "/list":
            self.respond(404, {"error": "Not found"})
            return
        params = parse_qs(url.query, keep_blank_values=True)
        if set(params) != {"path"} or len(params["path"]) != 1:
            self.respond(400, {"error": "Expected one path parameter"})
            return
        try:
            listing = list_directory(params["path"][0])
        except ValueError:
            self.respond(400, {"error": "Invalid path"})
        except (FileNotFoundError, NotADirectoryError):
            self.respond(404, {"error": "Directory not found"})
        except OSError as err:
            self.log_error("CVMFS directory listing failed: %s", err)
            self.respond(503, {"error": "CVMFS unavailable"})
        else:
            self.respond(200, listing)


if __name__ == "__main__":
    mount_repositories(repositories())
    ThreadingHTTPServer(("0.0.0.0", 8080), ListingHandler).serve_forever()

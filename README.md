# ProductionSystem
[![Documentation Status](https://readthedocs.org/projects/productionsystem/badge/?version=latest)](https://productionsystem.readthedocs.io/en/latest/?badge=latest)
---

The documentation for the RESTful API can be seen [here](https://petstore.swagger.io/?url=https://raw.githubusercontent.com/alexanderrichards/ProductionSystem/master/docs/openapi/openapi.yaml)

## DIRAC environment API

Communication from the monitoring daemon to the DIRAC environment daemon uses
an internal FastAPI service. Start both daemons with matching endpoints:

```shell
dirac-daemon.py start --api-host localhost --api-port 18861
monitoring-daemon.py start --dirac-api-url http://localhost:18861
```

The service binds to localhost by default. Its generated OpenAPI documentation
is available at `http://localhost:18861/docs` while the daemon is running.

## Git repositories

All processes share Git settings. Environment variables `GIT_SCHEMA` and
`GIT_API_BASE_URL` override the `[git]` configuration section; if absent,
the defaults are `GITHUB` and `https://api.github.com/repos`.
`GIT_SCHEMA` accepts `GITHUB`, `GITLAB`, or `LOCAL` (case-insensitive).
For LOCAL, the base is the directory containing the project paths.
Supply credentials only in `GIT_PA_TOKEN`; never store them in config files.

```ini
[git]
schema="GITLAB"
api_base_url="https://git.example/api/v4"
```

Both daemons accept `--git-schema`, `--git-api-base-url`, and `--git-token`.
Their classes read `[git]` and resolve each setting in this order: explicit
argument, environment variable, configuration value, provider default.
GitLab defaults to `https://gitlab.com/api/v4`; LOCAL requires an explicit root.
Keep provider settings identical in the webapp and monitoring processes.
Put shared Git settings in `[git]`, not the daemon-specific sections.

`WebApp` and `MonitoringDaemon` construct and register a process-local client
before request workers start. Listings share the webapp's client; job models
use `get_git_client()` during creation and submission. The registry is shared
by threads, not by separate processes, and raises `GitUnavailableError` if
accessed before initialisation. Standalone callers must register an explicit
client using `set_git_client()`. One provider is supported per process; configure
it at startup, not while requests are running.

`productionsystem.git_client.GitClient` lists tags and directory entries,
resolves references to full commit IDs, and reads file bytes at a reference.
Its read-only `schema` property is a `GitSchema` member and `api_base_url` is
a canonical string. The client itself reads no configuration or environment.
`GitNotFoundError`, `GitAuthenticationError`, and `GitUnavailableError`
subclass `GitError`. Request subclasses can override
`_create_parametric_jobs(cls, requester_id, validated_request_data)` to build
and return the job list once per request and share request-local state.

# ProductionSystem
[![Documentation Status](https://readthedocs.org/projects/productionsystem/badge/?version=latest)](https://productionsystem.readthedocs.io/en/latest/?badge=latest)
---

The documentation for the RESTful API can be seen [here](https://petstore.swagger.io/?url=https://raw.githubusercontent.com/alexanderrichards/ProductionSystem/master/docs/openapi/openapi.yaml)

## DIRAC environment API

Communication from the monitoring daemon to the DIRAC environment daemon uses
an internal FastAPI service. Start both daemons with matching endpoints:

```shell
dirac-daemon.py start --api-host localhost --api-port 18861
PS_MONITORING_DIRAC_API_URL=http://localhost:18861 monitoring-daemon.py start
```

The example binds the service to localhost. Its generated OpenAPI documentation
is available at `http://localhost:18861/docs` while the daemon is running.

## Git repositories

Git settings use `PS_GIT_SCHEMA` and `PS_GIT_API_BASE_URL` to
override the `[git]` configuration section; if absent,
the defaults are `GITHUB` and `https://api.github.com/repos`.
`PS_GIT_SCHEMA` selects `GITHUB`, `GITLAB`, or `LOCAL`.
For LOCAL, the base is the directory containing the project paths.
Prefer supplying credentials in `PS_GIT_ACCESS_TOKEN` rather than config files.

```ini
[git]
schema="GITLAB"
api_base_url="https://git.example/api/v4"
```

Both daemons accept `--git-schema`, `--git-api-base-url`, and `--git-access-token`.
The intended order is explicit argument, environment variable, configuration
value, CLI default. The CLI default is GitHub's URL regardless of the selected
provider: configure `api_base_url` explicitly for GitLab or LOCAL.
Keep provider settings identical in the webapp and monitoring processes.
Put shared Git settings in `[git]`, not the daemon-specific sections.

Webapp Git listing services construct clients using the webapp's configured
provider settings. Extensions can construct their own client from the same
resolved `[git]` section in either daemon:

```python
from productionsystem.config import ConfigSystem
from productionsystem.git_client import GitClient

git = ConfigSystem.get_instance().get_section("git")
client = GitClient(api_base_url=git["api_base_url"], schema=git["schema"],
                   access_token=git["access_token"])
```

`productionsystem.git_client.GitClient` lists tags and directory entries,
resolves references to full commit IDs, and reads file bytes at a reference.
Its read-only `schema` property is a `GitSchema` member and `api_base_url` is
a canonical string. The client itself reads no configuration or environment.
`GitNotFoundError`, `GitAuthenticationError`, and `GitUnavailableError`
subclass `GitError`. Request subclasses can override
`_create_parametric_jobs(cls, requester_id, validated_request_data)` to build
and return the job list once per request and share request-local state.

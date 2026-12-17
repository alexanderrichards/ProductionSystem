# Running the Production System with Docker Compose

This directory contains everything needed to run the full Production System stack with
[Docker Compose](https://docs.docker.com/compose/). Two ways of running it are supported:

- **Production mode** uses `compose.yaml` on its own. The Dockerfiles and the Production
  System code are both pulled from GitHub at build time.
- **Development mode** uses `compose.yaml` with `compose.dev.yaml` layered on top. The images
  are built from this directory, and your local checkout of the repository is mounted into
  the containers.

## Services

| Service             | Container name                       | Description                                                                                           |
|---------------------|--------------------------------------|-------------------------------------------------------------------------------------------------------|
| `mariadb`           | `productionsystem-mariadb`           | MariaDB database (exposed on host port `3306`).                                                       |
| `dirac-daemon`      | `productionsystem-dirac-daemon`      | DIRAC UI and the `dirac-daemon.py` service. Creates the VO proxy and syncs VOMS users on startup.     |
| `apache`            | `productionsystem-apache`            | HTTPS reverse proxy (host port `443`) that requires a client certificate and forwards to the webapp.  |
| `webapp`            | `productionsystem-webapp`            | The Production System web application.                                                                |
| `monitoring-daemon` | `productionsystem-monitoring-daemon` | Monitors and submits requests/jobs.                                                                   |
| `cvmfs`             | `productionsystem-cvmfs`             | Mounts CVMFS repositories and provides directory listings to the webapp.                              |

Services start in dependency order. `mariadb` and `dirac-daemon` must pass their health checks
before the services that depend on them start.

## Prerequisites

### 1. Docker with Compose v2 and BuildKit

You need a recent Docker Engine (or Docker Desktop) that includes the `docker compose`
plugin. BuildKit must be enabled (it is the default in current versions). The images use
build secrets, heredoc `RUN` blocks and Git build contexts, and all three need BuildKit.

### 2. Create the external database volume (required)

The MariaDB data volume is declared as `external` in `compose.yaml`. This means Compose
**will not create it for you**, and `docker compose up` will fail if it does not exist. Create
it once before the first run:

```bash
docker volume create productionsystem-mariadb-data
```

Because the volume is external, `docker compose down -v` does not delete it, so your database
survives the stack being torn down and rebuilt. To start again with an empty database, remove
the volume yourself (`docker volume rm productionsystem-mariadb-data`) and create it again.

### 3. Grid certificate

The DIRAC image needs your grid user certificate at build time, and the containers need it at
run time. The key **must be unencrypted**. If you only have an encrypted `userkey.pem`, make
an unencrypted copy:

```bash
openssl rsa -in ~/.globus/userkey.pem -out ~/.globus/userkey_unencrypted.pem
chmod 400 ~/.globus/userkey_unencrypted.pem
```

By default the stack looks for `~/.globus/usercert.pem` and `~/.globus/userkey_unencrypted.pem`.
To use other locations, set `GLOBUS_CERT` and `GLOBUS_KEY` in your `.env` file (see below).

### 4. CVMFS

Set `CVMFS_REPOSITORIES` in `.env` to the comma-separated repositories you need, for example
`sft.cern.ch,atlas.cern.ch`. The CVMFS service starts with the rest of the stack and does not
require a CVMFS installation on the host. In production mode, `GIT_BUILD_CONTEXT_REPO` and
`GIT_BUILD_CONTEXT_BRANCH` must point to a revision containing the CVMFS Dockerfile and
service, while `GIT_REPO` and `GIT_BRANCH` must point to a revision containing the webapp
listing client. Development mode uses the local checkout.

The CVMFS container mounts the configured repositories internally and serves directory
listings to the webapp; it does not provide a `/cvmfs`
filesystem to other containers. Existing authenticated `/cvmfs` requests continue to use
the webapp for filtering and sorting. The API has no published host port; only attach trusted
containers to its networks.

The Docker Engine's Linux host must provide `/dev/fuse` and permit FUSE mounts. The service
requires `SYS_ADMIN` and disables its AppArmor profile; review these privileges before use.
Docker Desktop and restrictive security policies may not support this setup; test on the
intended host. No shared mount or mount propagation setup is needed.

The default `CVMFS_CLIENT_PROFILE=single` is appropriate for a small deployment. Set
`CVMFS_HTTP_PROXY` to the site proxy when required; `DIRECT` should be used only for a few
clients. `CVMFS_QUOTA_LIMIT` sets the cache quota in MB. The `cvmfs-cache` volume persists
the cache across restarts. Repository configuration and public keys for non-standard
repositories must be supplied to the CVMFS client separately.

The monitoring daemon needs its own host mount only if a workload actually uses CVMFS
directly.

### 5. Environment file

Both modes read settings from a `.env` file in this directory, and Compose will fail if the
file is missing. Start from the example:

```bash
cp .env.example .env
```

then edit it. The available variables are:

| Variable                   | Default                                                 | Purpose                                                                       |
|----------------------------|---------------------------------------------------------|-------------------------------------------------------------------------------|
| `GLOBUS_CERT`              | `~/.globus/usercert.pem`                                | Path on the host to your grid user certificate.                               |
| `GLOBUS_KEY`               | `~/.globus/userkey_unencrypted.pem`                     | Path on the host to your **unencrypted** grid user key.                       |
| `GIT_BUILD_CONTEXT_REPO`   | `https://github.com/alexanderrichards/productionsystem.git` | Repository the `docker/` build context (Dockerfiles, configs) is fetched from. |
| `GIT_BUILD_CONTEXT_BRANCH` | `master`                                                | Branch of that repository to use as the build context.                        |
| `GIT_REPO`                 | `https://github.com/alexanderrichards/ProductionSystem.git` | Repository the Production System Python package is `pip install`ed from.     |
| `GIT_BRANCH`               | `master`                                                | Branch/tag/commit of the Production System to install.                        |
| `DIRAC_VERSION`            | `8.0.74`                                                | DIRAC version installed in the `dirac-daemon` image.                          |
| `PY_VERSION`               | `3.14.3-alpine3.23`                                     | `python` base image tag for the `webapp` and `monitoring-daemon` images.      |
| `MARIADB_USER`             | `lzprod`                                                | Database user.                                                                |
| `MARIADB_PASSWORD`         | `password`                                              | Database user's password.                                                     |
| `MARIADB_DATABASE`         | `lzprod`                                                | Database name.                                                                |
| `MARIADB_ROOT_PASSWORD`    | `rootpassword`                                          | MariaDB root password.                                                        |
| `CVMFS_REPOSITORIES`       | *(required)*                                            | Comma-separated CVMFS repositories to mount.                                  |
| `CVMFS_CLIENT_PROFILE`     | `single`                                                | CVMFS client profile.                                                         |
| `CVMFS_HTTP_PROXY`          | *(unset)*                                               | Site HTTP proxy, if required.                                                 |
| `CVMFS_QUOTA_LIMIT`         | `4000`                                                  | CVMFS cache quota in MB.                                                      |

Variables set in your shell take precedence over those in `.env`.

> **Note:** The `dburl` entries in `productionsystem.conf` (which is copied into the images)
> are built from `${MARIADB_USER}`, `${MARIADB_PASSWORD}` and `${MARIADB_DATABASE}`. These are
> filled in from each container's environment when the services start. `compose.yaml` passes
> the same `MARIADB_*` values to the database and to every service that connects to it, so
> changing the credentials in `.env` (or your shell) is enough. If one of these variables is
> missing, the services refuse to start with a `ConfigEnvironmentError` naming it.
>
> Compose itself processes `$` in `.env`. If the password contains `$`, wrap it in single
> quotes in `.env` (e.g. `MARIADB_PASSWORD='pa$word'`) so Compose doesn't treat it as a
> variable.

> **Windows note:** `${HOME}` may not be set in every Windows shell. Set `GLOBUS_CERT` and
> `GLOBUS_KEY` to absolute paths in `.env` to be safe.

## Production mode: building from GitHub

In this mode, run Compose with `compose.yaml` alone. For each service, Docker fetches the
`docker/` subdirectory of `GIT_BUILD_CONTEXT_REPO` at `GIT_BUILD_CONTEXT_BRANCH` and uses it as
the build context. The Production System itself is then installed into the images with
`pip install git+${GIT_REPO}@${GIT_BRANCH}`. You do not need a local checkout of the code; the
files in this directory are only needed for `compose.yaml`, `.env` and the helper scripts.

From this directory:

```bash
# Build the images and start the stack in the background
docker compose up -d --build

# Follow the logs from all services (or name one, e.g. `webapp`)
docker compose logs -f

# Stop and remove the containers (the external database volume is kept)
docker compose down
```

The Production System code is installed when the image is built. To pick up new commits on
the branch, rebuild without the cache:

```bash
docker compose build --no-cache
docker compose up -d
```

To run a different branch or a fork, set `GIT_REPO`/`GIT_BRANCH` (and, if the Docker files
themselves differ, `GIT_BUILD_CONTEXT_REPO`/`GIT_BUILD_CONTEXT_BRANCH`) in `.env` or on the
command line:

```bash
GIT_BRANCH=my-feature docker compose up -d --build
```

## Development mode: running from the local workspace

Development mode uses Compose's
[file merging](https://docs.docker.com/compose/how-tos/multiple-compose-files/merge/). Pass
both files with `-f`. Settings in `compose.dev.yaml` override or extend those in
`compose.yaml`:

```bash
docker compose -f compose.yaml -f compose.dev.yaml up -d --build
```

The override makes these changes:

- **Local build context:** every image is built from this `docker/` directory instead of
  GitHub, so local changes to the Dockerfiles and config files are used.
- **Development build targets:** `webapp` and `monitoring-daemon` are built from the
  `productionsystem_dev` stage, and `dirac-daemon` from the `dirac_daemon_dev` stage. These
  stages contain the base environment but **do not** install the Production System from
  GitHub.
- **Workspace mounted:** the repository root (`../`) is bind-mounted into each of these
  containers at `/root/ProductionSystem`.
- **Editable install at startup:** each container's command is wrapped in `install-local.sh`,
  which runs `pip install -e /root/ProductionSystem` in the container's Python environment
  before starting the daemon. All three daemons run with `--foreground` so they do not fork, and the
  `webapp` also runs with extra verbosity (`-vvv`).

The `mariadb` service is unchanged.

`compose-dev.sh` is a wrapper that saves typing the two `-f` options. It passes all of its
arguments to `docker compose`:

```bash
./compose-dev.sh up -d --build
./compose-dev.sh logs -f webapp
./compose-dev.sh down
```

(On Windows without a bash shell, use the full `docker compose -f compose.yaml -f compose.dev.yaml ...`
command instead.)

Because the code is mounted and installed in editable mode, you do not need to rebuild after
changing Python code. Restart the affected service so the daemon reloads it:

```bash
./compose-dev.sh restart webapp
```

You only need to rebuild (`./compose-dev.sh up -d --build`) after changing a Dockerfile,
`productionsystem.conf`, or another file that is copied into an image. You also need to
rebuild after changing a dependency that is only installed when the image is built.

> Don't mix the two modes' images without rebuilding. Both modes use the same project name
> (`productionsystem`), so the images and containers from one mode replace those from the
> other. Always pass `--build` when switching modes.

## Accessing the stack

- **Web application:** <https://localhost/>. Apache serves HTTPS on port `443` and **requires
  a client certificate**, so import your grid certificate into your browser. Apache's host
  certificate is a self-signed certificate created when the `dirac-daemon` image is built, so
  your browser will show a security warning the first time you visit.
- **Database:** MariaDB is exposed on `localhost:3306`. `db-connect.sh` opens a `mariadb`
  shell inside the container using the default credentials:

  ```bash
  ./db-connect.sh
  ```

## Volumes

| Volume                          | Purpose                                                                                                     |
|---------------------------------|-------------------------------------------------------------------------------------------------------------|
| `productionsystem-mariadb-data` | **External.** MariaDB data. You must create it yourself (see above), and Compose never deletes it.          |
| `grid-security`                 | Host certificate and trusted CAs. Filled from the `dirac-daemon` image on first run and shared with `apache` and `monitoring-daemon`. |
| `tmp-inputsandbox-dir`          | Shared `/tmp` between `dirac-daemon` and `monitoring-daemon` for job input sandboxes.                       |

`grid-security` is only filled when it is first created. If you rebuild the `dirac-daemon`
image and want the new host certificate or CA files, remove the volume and start the stack
again:

```bash
docker compose down
docker volume rm grid-security
docker compose up -d
```

## Troubleshooting

- **`external volume "productionsystem-mariadb-data" not found`:** create the volume (see
  [Create the external database volume](#2-create-the-external-database-volume-required)).
- **`env file .../.env not found`:** copy `.env.example` to `.env`.
- **The `dirac-daemon` build fails with `Missing usercert.pem` / `Missing userkey.pem`:**
  check that `GLOBUS_CERT`/`GLOBUS_KEY` point to files that exist and that the key is
  unencrypted.
- **CVMFS listings return 503:** check `docker compose ps` and `docker compose logs cvmfs`.
  Verify that the CVMFS container is connected to the outbound network, as well as `/dev/fuse`,
  mount privileges, repository
  names, proxy configuration and access to the repository servers.
- **Services stuck waiting to start:** check the health of `mariadb` and `dirac-daemon` with
  `docker compose ps` and `docker compose logs dirac-daemon`. The DIRAC daemon has to create
  a VO proxy before it reports healthy, which needs a valid grid certificate.

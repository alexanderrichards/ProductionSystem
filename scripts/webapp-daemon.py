#!/usr/bin/env python
# pylint: disable=invalid-name
"""
Script to start the Production web server.

Provide Typer start and stop commands, loading the configured web daemon and
optional template extensions. Mock startup resets the local request database.
"""
from __future__ import annotations

import os

import typer

from productionsystem.git_client import GitSchema, DEFAULT_GITHUB_API_BASE_URL
from productionsystem.cli import log_fds, setup_logging, stop_daemon, dotted_key
from productionsystem.config import ConfigSystem

app = typer.Typer(help="Run the Production web server.", no_args_is_help=True)
APP_NAME = "webapp-daemon"
DEFAULT_CONFIG = "~/.config/productionsystem/productionsystem.conf"
DEFAULT_PID_FILE = os.path.join(os.getcwd(), APP_NAME + ".pid")
DEFAULT_LOG_DIR = os.path.join(os.getcwd(), "log")


def stop(args, *, logger):
    """
    Stop the webapp.

    Args:
        args: Prepared CLI options containing PID file and web server settings.
        logger: Logger used for daemon lifecycle messages.
    """
    stop_daemon(args["pid_file"], logger)


def start(args, *, logger):
    """
    Start the webapp.

    Args:
        args: Prepared CLI options used to configure and start the web app.
        logger: Logger passed to the web app daemon.
    """
    # Force clean local DB for mock-mode
    ###########################################################################
    if args["mock_mode"]:
        dbpath = os.path.join(os.getcwd(), 'requests.db')
        args["dburl"] = "sqlite:///" + dbpath
        if os.path.exists(dbpath):
            os.remove(dbpath)

    config_system = ConfigSystem.get_instance()
    entry_point_map = config_system.entry_point_map
    git_config = config_system.get_section("git")

    # Load WebApp class.
    ###########################################################################
    WebApp = entry_point_map['webapp']['daemon'].load()
#    WebApp = config_instance.entry_point_map['webapp']['daemon'].load()
#    WebApp = pkg_resources.load_entry_point(config.getConfig('Plugins').get('webapp',
#                                                                            'productionsystem'),
#                                            'daemons',
#                                            'webapp')

    # Get extra jinja2 loader if present
    ###########################################################################
    extra_jinja2_loader = entry_point_map['webapp'].get('jinja2_loader')
    if extra_jinja2_loader is not None:
        extra_jinja2_loader = extra_jinja2_loader.load()

    # Daemon setup
    ###########################################################################
    WebApp(dburl=args["dburl"],
           socket_host=args["socket_host"],
           socket_port=args["socket_port"],
           thread_pool=args["thread_pool"],
           git_schema=git_config["schema"],
           git_access_token=git_config["access_token"],
           git_api_base_url=git_config["api_base_url"],
           extra_jinja2_loader=extra_jinja2_loader,
           mock_mode=args["mock_mode"],
           app=args["app_name"],
           pid=args["pid_file"],
           logger=logger,
           keep_fds=log_fds(),
           foreground=args["foreground"]).start()


def _run(ctx, action, log_to_file=False):
    """
    Run a web application daemon lifecycle action with parsed CLI values.

    Args:
        ctx: Typer context used when applying config-file defaults.
        values: Parsed command option values.
        action: Lifecycle function to execute after setup.
        log_to_file: If True, log to the rotating file (plus stderr in the
            foreground); if False, log to stderr only.
    """
    # values.pop("ctx", None)
    config = ConfigSystem.setup(cli_arg_context=ctx)
    logger = setup_logging(cli_arg_context=ctx, config=config, log_to_file=log_to_file)

    # # fix for the fact that git args are stored in git section of the config system
    # cli_section = config.get_section("Core")["app_name"].removesuffix("-daemon")
    # cli_args = config.get_section(cli_section)
    # if "git" not in config.config:  # neither from config file [git] section nor PS_GIT_* env var
    #     config.update_section("git", {
    #         "schema": cli_args["git_schema"],
    #         "api_base_url": cli_args["git_api_base_url"],
    #         "access_token": cli_args["git_access_token"]
    #     })
    # else:  # has come from config file [git] section or PS_GIT_* env var so just add CLI options on top.
    #     params_only = dict(set(ctx.params.items()) - set({p.name: p.default for p in ctx.command.params}.items()))
    #     # update the git section with CLI parameters
    #     config.update_section("git", {k.replace("git_", ""): v for k, v in params_only.items() if k.startswith("git_")})
    #     config.update_section(cli_section, {"git_" + k: v for k, v in config.get_section("git").items()})
    # action(args=config.get_section(cli_section), logger=logger)
    cli_section = config.get_section("Core")["app_name"].removesuffix("-daemon")
    action(args=config.get_section(cli_section), logger=logger)


@app.command("start", context_settings={"auto_envvar_prefix": "PS_WEBAPP"})
def start_command(
        ctx: typer.Context,
        verbose: int = typer.Option(0, "-v", "--verbose", count=True),
        log_dir: str = typer.Option(DEFAULT_LOG_DIR, "-l", "--log-dir"),
        dburl: str = typer.Option("sqlite:///" + os.path.join(os.getcwd(), "requests.db"), "-d", "--dburl"),
        socket_host: str = typer.Option("0.0.0.0", help="Host address to listen on."),
        socket_port: int = typer.Option(8080, help="Port to listen on."),
        thread_pool: int = typer.Option(8, help="Number of server threads."),
        git_schema: GitSchema = typer.Option(GitSchema.GITHUB, envvar="PS_GIT_SCHEMA", help="Git service schema."),
        git_api_base_url: str = typer.Option(DEFAULT_GITHUB_API_BASE_URL, envvar="PS_GIT_API_BASE_URL", help="Git API base URL."),
        git_access_token: str = typer.Option("", envvar="PS_GIT_ACCESS_TOKEN", help="Git API access token."),
        pid_file: str = typer.Option(DEFAULT_PID_FILE, "-p", "--pid-file"),
        config: str = typer.Option(DEFAULT_CONFIG, "-c", "--config"),
        foreground: bool = typer.Option(False, help="Run in the foreground without forking, and also log to stderr."),
        mock_mode: bool = typer.Option(False, help="Run with mock credentials and data."),
        extension: str | None = typer.Option(None, help="Activate an installed extension."),
):
    """
    Start the web server.

    Args:
        ctx: Typer context used when applying config-file defaults.
        verbose: Count of ``-v`` flags controlling log verbosity.
        log_dir: Directory for daemon log files.
        dburl: SQLAlchemy database URL used by the web app.
        socket_host: Host interface for the Uvicorn server.
        socket_port: TCP port for the Uvicorn server.
        thread_pool: Maximum concurrent Uvicorn connections.
        git_schema: Git provider schema name.
        git_api_base_url: Base URL or local root used by git listing services.
        git_access_token: Access token used by GitHub/GitLab listing services.
        pid_file: Path to the daemon PID file.
        config: Path to the ProductionSystem configuration file.
        foreground: If True, do not fork, and log to stderr as well as the log file.
        mock_mode: If True, reset and seed a local mock database.
        extension: Optional installed extension name to activate.
    """
    dotted_key(ctx, ["git_schema", "git_api_base_url", "git_access_token"])
    _run(ctx, start, log_to_file=True)


@app.command("stop", context_settings={"auto_envvar_prefix": "PS_WEBAPP"})
def stop_command(
        ctx: typer.Context,
        verbose: int = typer.Option(0, "-v", "--verbose", count=True),
        pid_file: str = typer.Option(DEFAULT_PID_FILE, "-p", "--pid-file"),
        config: str = typer.Option(DEFAULT_CONFIG, "-c", "--config"),
):
    """
    Stop the web server.

    Args:
        ctx: Typer context used when applying config-file defaults.
        verbose: Count of ``-v`` flags controlling log verbosity.
        pid_file: Path to the daemon PID file.
        config: Path to the ProductionSystem configuration file.
    """
    _run(ctx, stop)


if __name__ == '__main__':
    app()

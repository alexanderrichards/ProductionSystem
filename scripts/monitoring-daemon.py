#!/usr/bin/env python
# pylint: disable=invalid-name
"""
DB monitoring daemon.

Daemon that monitors the DB and creates Ganga jobs from new requests. It
also runs the Ganga monitoring loop to keep Ganga jobs up to date.
"""
from __future__ import annotations

import os

import typer

from productionsystem.git_client import GitSchema, DEFAULT_GITHUB_API_BASE_URL
from productionsystem.cli import log_fds, setup_logging, stop_daemon, dotted_key
from productionsystem.config import ConfigSystem

app = typer.Typer(help="Run the job monitoring daemon.", no_args_is_help=True)
APP_NAME = "monitoring-daemon"
DEFAULT_CONFIG = "~/.config/productionsystem/productionsystem.conf"
DEFAULT_PID_FILE = os.path.join(os.getcwd(), APP_NAME + ".pid")
DEFAULT_LOG_DIR = os.path.join(os.getcwd(), "log")


def stop(args, *, logger):
    """
    Stop the monitoring daemon.

    Args:
        args: Prepared CLI options containing PID file and monitoring settings.
        logger: Logger used for daemon lifecycle messages.
    """
    stop_daemon(args["pid_file"], logger)


def start(args, *, logger):
    """
    Start the monitoring daemon.

    Args:
        args: Prepared CLI options used to configure and start monitoring.
        logger: Logger passed to the monitoring daemon.
    """
    # Modify the verify arg based on trusted_cas path
    if args["trusted_cas"]:
        args["verify"] = os.path.expandvars(os.path.expanduser(args["trusted_cas"]))

    # Dynamic imports to module level
    ###########################################################################
    # Add the python src path to the sys.path for future imports
    # sys.path.append(lzprod_root)

    entry_point_map = ConfigSystem.get_instance().entry_point_map

    MonitoringDaemon = entry_point_map['monitoring']['daemon'].load()

    # Daemon setup
    ###########################################################################
    MonitoringDaemon(dburl=args["dburl"],
                     delay=args["frequency"],
                     cert=(args["cert"], args["key"]),
                     verify=args["verify"],
                     app=args["app_name"],
                     pid=args["pid_file"],
                     logger=logger,
                     keep_fds=log_fds(),
                     foreground=args["foreground"]).start()


def _run(ctx, action, log_to_file=False):
    """
    Run a monitoring daemon lifecycle action with parsed CLI values.
    
    Args:
        ctx: Typer context containing parsed command option values.
        action: Lifecycle function to execute after setup.
        log_to_file: If True, log to the rotating file (plus stderr in the
            foreground); if False, log to stderr only.
    """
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


@app.command("start", context_settings={"auto_envvar_prefix": "PS_MONITORING"})
def start_command(
        ctx: typer.Context,
        frequency: int = typer.Option(5, "-f", "--frequency", help="Polling frequency in minutes."),
        pid_file: str = typer.Option(DEFAULT_PID_FILE, "-p", "--pid-file"),
        log_dir: str = typer.Option(DEFAULT_LOG_DIR, "-l", "--log-dir"),
        config: str = typer.Option(DEFAULT_CONFIG, "-c", "--config"),
        cert: str = typer.Option(os.path.expanduser("~/.globus/usercert.pem")),
        key: str = typer.Option(os.path.expanduser("~/.globus/userkey.pem")),
        verbose: int = typer.Option(0, "-v", "--verbose", count=True),
        dburl: str = typer.Option("sqlite:///" + os.path.join(os.getcwd(), "requests.db"), "-d", "--dburl"),
        verify: bool = typer.Option(False, help="Verify the DIRAC server."),
        trusted_cas: str = typer.Option("", help="Trusted CA bundle or directory."),
        git_schema: GitSchema = typer.Option(GitSchema.GITHUB, envvar="PS_GIT_SCHEMA", help="Override the configured Git provider."),
        git_api_base_url: str = typer.Option(DEFAULT_GITHUB_API_BASE_URL, envvar="PS_GIT_API_BASE_URL", help="Override the configured Git API URL or local root."),
        git_access_token: str = typer.Option("", envvar="PS_GIT_ACCESS_TOKEN", help="Override the configured Git access token."),
        foreground: bool = typer.Option(False, help="Run in the foreground without forking, and also log to stderr."),
        extension: str | None = typer.Option(None, help="Activate an installed extension."),
):
    """
    Start the monitoring daemon.

    Args:
        ctx: Typer context used when applying config-file defaults.
        frequency: Monitoring polling interval in minutes.
        pid_file: Path to the daemon PID file.
        log_dir: Directory for daemon log files.
        config: Path to the ProductionSystem configuration file.
        cert: Client certificate path for DIRAC/VOMS HTTP calls.
        key: Client private-key path paired with ``cert``.
        verbose: Count of ``-v`` flags controlling log verbosity.
        dburl: SQLAlchemy database URL monitored by the daemon.
        verify: Whether to verify remote TLS certificates.
        trusted_cas: CA bundle or directory overriding ``verify`` when provided.
        git_schema: Optional Git provider override.
        git_api_base_url: Optional Git API URL or local directory override.
        git_access_token: Optional Git access token override.
        foreground: If True, do not fork, and log to stderr as well as the log file.
        extension: Optional installed extension name to activate.
    """
    dotted_key(ctx, ["git_schema", "git_api_base_url", "git_access_token"])
    _run(ctx, start, log_to_file=True)


@app.command("stop", context_settings={"auto_envvar_prefix": "PS_MONITORING"})
def stop_command(
        ctx: typer.Context,
        pid_file: str = typer.Option(DEFAULT_PID_FILE, "-p", "--pid-file"),
        verbose: int = typer.Option(0, "-v", "--verbose", count=True),
        config: str = typer.Option(DEFAULT_CONFIG, "-c", "--config"),
):
    """
    Stop the monitoring daemon.

    Args:
        ctx: Typer context used when applying config-file defaults.
        pid_file: Path to the daemon PID file.
        verbose: Count of ``-v`` flags controlling log verbosity.
        config: Path to the ProductionSystem configuration file.
    """
    _run(ctx, stop)


if __name__ == '__main__':
    app()

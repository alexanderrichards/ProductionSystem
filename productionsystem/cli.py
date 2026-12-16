"""
Shared helpers for ProductionSystem command-line applications.

Configure logging before starting or stopping application daemons.
"""
from __future__ import annotations

import logging
import os
from logging.handlers import TimedRotatingFileHandler
from pprint import pformat
import typer

from productionsystem.config import ConfigSystem
from productionsystem.utils import expand_path



def setup_logging(cli_arg_context: typer.Context, config: ConfigSystem, log_to_file=False):
    """
    Configure logging and return the application logger.

    Args:
        cli_arg_context: Typer context used to identify whether options came from defaults.
        log_to_file: If True, log to a rotating file in ``args.log_dir``, and also
            to stderr only when ``args.foreground`` is set (a forked process has no
            usable stderr). If False, log to stderr only, for short-lived commands.
            Whether the process forks is controlled separately by ``--foreground``.

    Returns:
        logging.Logger: Logger named for the running application.
    """
    app_name = config.get_section("Core")["app_name"]
    app_args = config.get_section(app_name.removesuffix("-daemon").removesuffix("-update"))
    level = max(logging.WARNING - 10 * (app_args["verbose"] or 0), logging.DEBUG)
    log_format = "[%(asctime)s] %(name)15s : %(levelname)8s : %(message)s"
    if log_to_file:
        log_dir = expand_path(app_args["log_dir"])
        if not os.path.isdir(log_dir):
            if os.path.exists(log_dir):
                raise ValueError("%s exists and is not a directory" % log_dir)
            os.makedirs(log_dir)
        # The log file is used whether or not the daemon forks; when it does fork,
        # log_fds() keeps this file's descriptor open in the child.
        handlers: list[logging.Handler] = [TimedRotatingFileHandler(os.path.join(log_dir, '%s.log' % app_name),
                                                                    when='midnight',
                                                                    backupCount=5)]

        # stderr only makes sense in the foreground: a forked daemon has its
        # stderr redirected to /dev/null by Daemonize.
        if app_args["foreground"]:
            handlers.append(logging.StreamHandler())
        root_logger = logging.getLogger()
        for handler in handlers:
            handler.setFormatter(logging.Formatter(log_format))
            root_logger.addHandler(handler)
        root_logger.setLevel(level)
    else:
        logging.basicConfig(level=level, format=log_format)

    # Handlers live on the root logger; this named logger has none of its own and
    # propagates its records up to them.
    logger = logging.getLogger(app_name)
    config_path = app_args['config']
    called_args = dict(set(cli_arg_context.params.items())
                       - set({p.name: p.default for p in cli_arg_context.command.params}.items()))
    logger.debug("Script called with args:\n%s", pformat(called_args))
    logger.debug("Config path: %s", config_path)
    if not os.path.exists(config_path):  # broken!
        logger.warning("Config file '%s' does not exist", config_path)
    logger.debug("Active config looks like:\n%s", pformat(config.config))
    logger.debug("Starting with entry point map:\n%s", pformat(config.entry_point_map))
    return logger

def dotted_key(ctx: typer.Context, keys: list[str]):
    """
    Convert certain CLI argument keys to dotted notation.

    Args:
        ctx: Typer context containing parsed command option values.
        keys: List of CLI argument keys to convert to dotted notation.

    Returns:
        dict: Updated context parameters with dotted keys for Git-related options.
    """
    for key in keys:
        if key in ctx.params:
            ctx.params[key.replace("_", ".", 1)] = ctx.params.pop(key)

    for param in ctx.command.params:
        if param.name in keys:
            param.name = param.name.replace("_", ".", 1)


def log_fds():
    """
    Return the file descriptors used by the root logger's handlers.

    Pass the result as ``Daemonize(keep_fds=...)`` so the daemonized child does
    not close the log file it inherited from the parent. Handlers are attached
    to the root logger by ``setup_logging``; the application logger it returns
    has none of its own and only propagates to the root.

    Returns:
        list[int]: Descriptors of handlers backed by a real OS-level stream.
    """
    fds = []
    # Use the root logger: setup_logging attaches handlers there, not to the app logger.
    for handler in logging.getLogger().handlers:
        # Only StreamHandler subclasses have .stream; e.g. NullHandler, SysLogHandler,
        # QueueHandler don't, so getattr avoids an AttributeError for those.
        stream = getattr(handler, "stream", None)
        # stream is None for FileHandler(delay=True) until its first emit; it will open
        # its file after the fork, so there is nothing to keep yet.
        if stream is None:
            continue
        try:
            fds.append(stream.fileno())
        except (AttributeError, OSError, ValueError):
            # In-memory streams (e.g. io.StringIO, pytest log capture) raise
            # io.UnsupportedOperation, closed streams raise ValueError. Neither has a
            # real fd for Daemonize to close, so skipping them is safe.
            continue
    return fds


def stop_daemon(pid_file, logger):
    """
    Stop a daemon identified by a PID file.

    Args:
        pid_file: Path containing the daemon process ID to stop.
        logger: Logger used to report stop progress and errors.

    Returns:
        None. Terminates the daemon process when a valid PID file is present.
    """
    import psutil  # pylint: disable=import-outside-toplevel

    if not os.path.exists(pid_file):
        logger.error("Pid file '%s' doesn't exist", pid_file)
        return

    try:
        with open(pid_file, 'r') as file_:
            pid = int(file_.read())
    except IOError as err:
        logger.error("Failed to open pid file: %s", err)
        return
    except ValueError as err:
        logger.error("Bad pid value in pidfile '%s': %s", pid_file, err)
        return

    if not psutil.pid_exists(pid):
        logger.warning("No process with pid: %d running", pid)
        return

    logger.info("Sending daemon SIGTERM...")
    daemon = psutil.Process(pid)
    daemon.terminate()
    try:
        daemon.wait(timeout=1)
    except psutil.TimeoutExpired:
        logger.warning("Daemon not responding, sending SIGKILL...")
        daemon.kill()
        try:
            daemon.wait(timeout=0)
        except psutil.TimeoutExpired:
            logger.warning("SIGKILL failed to remove the process!")
    logging.shutdown()

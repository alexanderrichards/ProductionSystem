"""
Shared helpers for ProductionSystem command-line applications.

Discover extension entry points, merge configuration with Typer options, and
configure logging before starting or stopping application daemons.
"""
from __future__ import annotations

import importlib.metadata as importmeta
import logging
import os
from logging.handlers import TimedRotatingFileHandler
from pprint import pformat
from types import SimpleNamespace

import typer

from productionsystem.config import ConfigSystem
from productionsystem.singleton import InstantiationError
from productionsystem.utils import expand_path

ENTRY_POINT_GROUPS = ('dbmodels', 'monitoring', 'webapp', 'webapp.services')


def load_entry_points():
    """
    Load ProductionSystem and extension entry points.

    Returns:
        tuple[dict, set[str]]: Entry-point mapping and names of installed extension projects.
    """
    discovered = {}
    entry_points = importmeta.entry_points()
    if isinstance(entry_points, dict):  # older Python 3.11 compatible code
        entry_points = [ep for group in entry_points.values() for ep in group]

    for entry_point in entry_points:
        if entry_point.group in ENTRY_POINT_GROUPS:
            project = entry_point.module.split('.')[0]
            discovered.setdefault(project, {}).setdefault(
                entry_point.group, {})[entry_point.name] = entry_point

    entry_point_map = discovered.get('productionsystem', {})
    projects = set(discovered).difference(('productionsystem',))
    for project in projects:
        entry_point_map.update(discovered[project])
    return entry_point_map, projects


def prepare_options(ctx, section, values, app_name):
    """
    Apply config-file defaults and initialize extension entry points.

    Args:
        ctx: Typer context used to identify whether options came from defaults.
        section: Config section whose values may override default CLI options.
        values: Mutable dictionary of parsed CLI option values.
        app_name: Application name added to the prepared runtime namespace.

    Returns:
        tuple: Prepared args namespace, original CLI values, config singleton, and loaded config path.
    """
    cli_values = dict(values)
    config_path = expand_path(values['config'])
    existing_config_path = config_path if os.path.exists(config_path) else None
    try:
        config_instance = ConfigSystem.setup(existing_config_path)
    except InstantiationError:
        config_instance = ConfigSystem.get_instance()
        if existing_config_path is not None:
            config_instance.read(existing_config_path)

    if existing_config_path is not None:
        for name, value in config_instance.get_section(section).items():
            if name in values and _is_default_source(ctx.get_parameter_source(name)):
                values[name] = value

    entry_point_map, projects = load_entry_points()
    extension = values.get('extension')
    if extension is not None and extension not in projects:
        choices = ", ".join(sorted(projects)) or "none installed"
        raise typer.BadParameter(
            "Unknown extension %r; available extensions: %s" % (extension, choices),
            param_hint="--extension",
        )
    config_instance.entry_point_map = entry_point_map
    values['app_name'] = app_name
    return SimpleNamespace(**values), cli_values, config_instance, existing_config_path


def _is_default_source(source):
    """
    Return whether a Typer parameter source represents its default value.

    Args:
        source: Parameter source reported by Typer, or None if unavailable.

    Returns:
        bool: True when Typer reports the parameter value came from its default.
    """
    return getattr(source, "name", None) == "DEFAULT"


def setup_logging(args, cli_values, config_instance, config_path, log_to_file=False):
    """
    Configure logging and return the application logger.

    Args:
        args: Prepared runtime options namespace.
        cli_values: Raw CLI option values before config-file overrides.
        config_instance: Active configuration singleton used for diagnostic logging.
        config_path: Loaded configuration file path, or None when no file exists.
        log_to_file: If True, log to a rotating file in ``args.log_dir``, and also
            to stderr only when ``args.foreground`` is set (a forked process has no
            usable stderr). If False, log to stderr only, for short-lived commands.
            Whether the process forks is controlled separately by ``--foreground``.

    Returns:
        logging.Logger: Logger named for the running application.
    """
    level = max(logging.WARNING - 10 * (args.verbose or 0), logging.DEBUG)
    log_format = "[%(asctime)s] %(name)15s : %(levelname)8s : %(message)s"
    if log_to_file:
        log_dir = expand_path(args.log_dir)
        if not os.path.isdir(log_dir):
            if os.path.exists(log_dir):
                raise ValueError(
                    "%s exists and is not a directory" % log_dir)
            os.makedirs(log_dir)
        # The log file is used whether or not the daemon forks; when it does fork,
        # log_fds() keeps this file's descriptor open in the child.
        handlers = [TimedRotatingFileHandler(
            os.path.join(log_dir, '%s.log' % args.app_name),
            when='midnight',
            backupCount=5,
        )]
        # stderr only makes sense in the foreground: a forked daemon has its
        # stderr redirected to /dev/null by Daemonize.
        if args.foreground:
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
    logger = logging.getLogger(args.app_name)
    logger.debug("Script called with args:\n%s", pformat(cli_values))
    if config_path is None:
        logger.warning("Config file '%s' does not exist", cli_values['config'])
    logger.debug("Active config looks like:\n%s", pformat(config_instance.config))
    logger.debug("Runtime args:\n%s", pformat(vars(args)))
    logger.debug("Starting with entry point map:\n%s",
                 pformat(config_instance.entry_point_map))
    return logger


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

"""
Tests for the Typer command-line applications.

Check help output, configuration precedence, model entry-point loading, and
database query and serialization behavior without starting daemons.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from typer.testing import CliRunner

SCRIPTS = Path(__file__).parents[1] / "scripts"


def load_script(name):
    """
    Load a hyphenated script as a Python module.

    Args:
        name (str): Filename beneath the repository's scripts directory.

    Returns:
        types.ModuleType: Executed module with its Typer application available.
    """
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "script_name",
    ("dirac-daemon.py", "monitoring-daemon.py", "webapp-daemon.py"),
)
def test_daemon_help_lists_start_and_stop_commands(script_name):
    """
    Daemon Typer applications expose their lifecycle commands.

    Args:
        script_name (str): Parametrized daemon script whose help is inspected.
    """
    result = CliRunner().invoke(load_script(script_name).app, ["--help"])
    assert result.exit_code == 0
    assert "start" in result.output
    assert "stop" in result.output


def test_userdb_help_lists_options():
    """
    The user database updater remains a single-command application.

    Invoke help without running synchronization and check that VOMS and trust
    configuration options remain discoverable.
    """
    result = CliRunner().invoke(load_script("userdb-update.py").app, ["--help"])
    assert result.exit_code == 0
    assert "--voms" in result.output
    assert "--trusted-cas" in result.output


@pytest.mark.parametrize("script", ["webapp-daemon.py", "monitoring-daemon.py"])
@pytest.mark.parametrize("explicit", [False, True])
def test_git_cli_options_are_optional_overrides(tmp_path, script, explicit):
    module = load_script(script)
    seen = {}

    def start(args, *, logger):
        seen.update(schema=args.git_schema, url=args.git_api_base_url, token=args.git_token)

    module.start = start
    config_path = tmp_path / "git.conf"
    section = "webapp" if script == "webapp-daemon.py" else "monitoring"
    config_path.write_text(f'[{section}]\ngit_schema="LOCAL"\ngit_token="old-token"\n', encoding="utf-8")
    options = ["start", "--config", str(config_path),
               "--foreground", "--log-dir", str(tmp_path / "log")]
    if explicit:
        options += ["--git-schema", "GITLAB", "--git-api-base-url", "https://git.example/api/v4",
                    "--git-token", "test-token"]
    result = CliRunner().invoke(module.app, options)
    assert result.exit_code == 0, result.output
    assert seen == ({"schema": "GITLAB", "url": "https://git.example/api/v4", "token": "test-token"}
                    if explicit else {"schema": None, "url": None, "token": None})


def test_config_file_values_override_command_defaults(tmp_path):
    """
    Config file values replace Typer defaults.

    Args:
        tmp_path (Path): Pytest directory holding the temporary INI file.
    """
    module = load_script("webapp-daemon.py")
    config = tmp_path / "productionsystem.conf"
    config.write_text(
        '[webapp]\ndburl="sqlite:///from-config.db"\nsocket_port=9999\n',
        encoding="utf-8",
    )
    seen = {}

    def fake_start(args, *, logger):
        """
        Capture the daemon start arguments for the test.

        Args:
            args (types.SimpleNamespace): Prepared daemon options to inspect.
            logger (logging.Logger): Lifecycle logger; unused by this stub.
        """
        seen["dburl"] = args.dburl
        seen["socket_port"] = args.socket_port

    module.start = fake_start
    result = CliRunner().invoke(
        module.app,
        ["start", "--config", str(config), "--foreground",
         "--log-dir", str(tmp_path / "log")],
    )
    assert result.exit_code == 0
    assert seen == {"dburl": "sqlite:///from-config.db", "socket_port": 9999}


def test_command_line_values_override_config_file(tmp_path):
    """
    Explicit command-line options keep precedence over config files.

    Args:
        tmp_path (Path): Pytest directory holding the temporary INI file.
    """
    module = load_script("webapp-daemon.py")
    config = tmp_path / "productionsystem.conf"
    config.write_text(
        '[webapp]\ndburl="sqlite:///from-config.db"\n',
        encoding="utf-8",
    )
    seen = {}

    def fake_start(args, *, logger):
        """
        Capture the daemon start arguments for the test.

        Args:
            args (types.SimpleNamespace): Prepared daemon options to inspect.
            logger (logging.Logger): Lifecycle logger; unused by this stub.
        """
        seen["dburl"] = args.dburl

    module.start = fake_start
    result = CliRunner().invoke(
        module.app,
        [
            "start",
            "--config",
            str(config),
            "--foreground",
            "--log-dir",
            str(tmp_path / "log"),
            "--dburl",
            "sqlite:///from-cli.db",
        ],
    )
    assert result.exit_code == 0
    assert seen == {"dburl": "sqlite:///from-cli.db"}


@pytest.mark.parametrize(
    ("foreground", "expected"),
    ((False, {"TimedRotatingFileHandler"}),
     (True, {"TimedRotatingFileHandler", "StreamHandler"})),
)
def test_daemon_logging_always_uses_file_and_stderr_only_in_foreground(
        tmp_path, foreground, expected):
    """
    Daemon logging always writes a rotating file; stderr is added only in the foreground.

    Args:
        tmp_path (Path): Pytest directory used as the log directory.
        foreground (bool): Whether the daemon was started with ``--foreground``.
        expected (set[str]): Handler class names expected on the root logger.
    """
    import logging
    from types import SimpleNamespace

    from productionsystem.cli import setup_logging
    from productionsystem.config import ConfigSystem

    args = SimpleNamespace(app_name="test-daemon", log_dir=str(tmp_path / "log"),
                           foreground=foreground, verbose=0)
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        setup_logging(args, {"config": "unused"}, ConfigSystem.get_instance(),
                      "unused", log_to_file=True)
        added = [h for h in root.handlers if h not in before]
        assert {type(h).__name__ for h in added} == expected
        assert (tmp_path / "log" / "test-daemon.log").exists()
    finally:
        for handler in root.handlers[:]:
            if handler not in before:
                root.removeHandler(handler)
                handler.close()


def test_model_entry_points_load_without_duplicate_mappers():
    """
    The daemon's real model entry points load with SQLAlchemy 2.

    Resolve model classes through discovered entry points and configure their
    mappers to expose duplicate registration or import-order failures.
    """
    from sqlalchemy.orm import configure_mappers

    from productionsystem.cli import load_entry_points
    from productionsystem.config import ConfigSystem

    entry_points, _ = load_entry_points()
    config = ConfigSystem.get_instance()
    config._config["Core"]["entry_point_map"] = entry_points  # pylint: disable=protected-access
    models = entry_points["dbmodels"]
    assert models["diracjobs"].load().__name__ == "DiracJobs"
    assert models["parametricjobs"].load().__name__ == "ParametricJobs"
    assert models["requests"].load().__name__ == "Requests"
    configure_mappers()


def setup_database(url):
    """
    Point the session registry singleton at a fresh database.

    Args:
        url (str): SQLAlchemy URL used to initialize the replacement registry.
    """
    from productionsystem.sql.registry import SessionRegistry

    if vars(SessionRegistry).get("__instance__") is not None:
        delattr(SessionRegistry, "__instance__")
    SessionRegistry.setup(url)


def test_service_queries_return_mapped_entities(tmp_path):
    """
    ORM helpers return model instances rather than SQLAlchemy rows.

    Args:
        tmp_path (Path): Pytest directory containing the isolated SQLite file.
    """
    from productionsystem.sql.enums import ServiceStatus
    from productionsystem.sql.models import Services

    database = "sqlite:///" + str(tmp_path / "services.db")
    setup_database(database)
    service = Services(name="monitoringd", status=ServiceStatus.UP)
    service.add()

    services = Services.get_services()
    assert services[0].name == "monitoringd"
    assert Services.get_services(service_name="monitoringd").name == "monitoringd"


def test_request_json_keeps_enum_names_and_nested_requester(tmp_path):
    """
    Serialised requests expose the requester object and enum names.

    Args:
        tmp_path (Path): Pytest directory containing the isolated SQLite file.
    """
    import json

    from productionsystem.cli import load_entry_points
    from productionsystem.config import ConfigSystem
    from productionsystem.sql.JSONTableEncoder import JSONTableEncoder
    from productionsystem.sql.models import Users
    from productionsystem.sql.registry import managed_session

    entry_points, _ = load_entry_points()
    config = ConfigSystem.get_instance()
    config._config["Core"]["entry_point_map"] = entry_points  # pylint: disable=protected-access
    Requests = entry_points["dbmodels"]["requests"].load()

    setup_database("sqlite:///" + str(tmp_path / "requests.db"))
    with managed_session() as session:
        user = Users(dn="/C=XX/OU=test/CN=Test User", ca="/C=XX/CN=Test CA",
                     email="test@example.com", suspended=False, admin=True)
        session.add(user)
        session.flush()
        session.add(Requests(requester_id=user.id, description="a request"))

    request = Requests.get(load_user=True)[0]
    payload = json.loads(json.dumps(request, cls=JSONTableEncoder))

    assert payload["requester"]["name"] == "Test User"
    assert payload["status"] == "Requested"

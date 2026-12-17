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


@pytest.fixture(autouse=True)
def isolate_cli_singleton(config, monkeypatch, request):
    # Each CLI invocation normally runs in a fresh process. Isolate that state
    # per test without weakening the production singleton's one-setup contract.
    from productionsystem.config import ConfigSystem
    if request.node.name not in ("test_service_queries_return_mapped_entities",
                                 "test_request_json_keeps_enum_names_and_nested_requester"):
        monkeypatch.setattr(ConfigSystem, "__instance__", None, raising=False)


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
    module.app.info.name = Path(name).stem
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
    assert "--extension" not in result.output


@pytest.mark.parametrize("script", ["webapp-daemon.py", "monitoring-daemon.py"])
@pytest.mark.parametrize("explicit", [False, True])
def test_git_cli_options_are_optional_overrides(tmp_path, script, explicit):
    from productionsystem.config import ConfigSystem

    module = load_script(script)
    seen = {}

    def start(args, *, logger):
        git = ConfigSystem.get_instance().get_section("git")
        seen.update(schema=git["schema"], url=git["api_base_url"], token=git["access_token"])

    module.start = start
    config_path = tmp_path / "git.conf"
    config_path.write_text('[git]\nschema="LOCAL"\naccess_token="old-token"\n', encoding="utf-8")
    options = ["start", "--config", str(config_path),
               "--foreground", "--log-dir", str(tmp_path / "log")]
    if explicit:
        options += ["--git-schema", "GITLAB", "--git-api-base-url", "https://git.example/api/v4",
                    "--git-access-token", "test-token"]
    result = CliRunner().invoke(module.app, options)
    assert result.exit_code == 0, result.output
    assert seen == ({"schema": "GITLAB", "url": "https://git.example/api/v4", "token": "test-token"}
                    if explicit else {"schema": "LOCAL", "url": "https://api.github.com/repos",
                                      "token": "old-token"})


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
        seen["dburl"] = args["dburl"]
        seen["socket_port"] = args["socket_port"]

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
        seen["dburl"] = args["dburl"]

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
    ("source", "expected"), [("default", 8080), ("file", 9000), ("environment", 9999),
                             ("cli-file", 8080), ("cli", 8080)])
def test_cli_precedence_including_explicit_default(tmp_path, monkeypatch, source, expected):
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = {}
    module.start = lambda args, **kwargs: seen.update(port=args["socket_port"], app=args["app_name"])
    path = tmp_path / "options.conf"
    if source != "default":
        path.write_text("[webapp]\nsocket_port=9000\n", encoding="utf-8")
    if source in ("environment", "cli"):
        monkeypatch.setenv("PS_WEBAPP_SOCKET_PORT", "9999")
    options = ["start", "--config", str(path)]
    if source in ("cli-file", "cli"):
        options += ["--socket-port", "8080"]
    result = CliRunner().invoke(module.app, options)
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == {"port": expected, "app": "webapp-daemon"}


def test_config_file_can_be_selected_by_environment(tmp_path, monkeypatch):
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = {}
    module.start = lambda args, **kwargs: seen.update(port=args["socket_port"])
    path = tmp_path / "options.conf"
    path.write_text("[webapp]\nsocket_port=9000\n", encoding="utf-8")
    monkeypatch.setenv("PS_WEBAPP_CONFIG", str(path))
    result = CliRunner().invoke(module.app, ["start"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == {"port": 9000}


@pytest.mark.parametrize(("extra", "expected"), [([], False), (["--foreground"], True)])
def test_boolean_environment_and_explicit_cli_precedence(tmp_path, monkeypatch, extra, expected):
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = {}
    module.start = lambda args, **kwargs: seen.update(foreground=args["foreground"])
    path = tmp_path / "options.conf"
    path.write_text("[webapp]\nforeground=True\n", encoding="utf-8")
    monkeypatch.setenv("PS_WEBAPP_FOREGROUND", "false")
    result = CliRunner().invoke(module.app, ["start", "--config", str(path), *extra])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == {"foreground": expected}


def test_false_mock_mode_environment_does_not_enable_mock_mode(tmp_path, monkeypatch):
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(args["mock_mode"])
    monkeypatch.setenv("PS_WEBAPP_MOCK_MODE", "false")
    result = CliRunner().invoke(module.app, ["start", "--config", str(tmp_path / "missing")])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == [False]
    assert seen[0] is False


def test_cli_default_overrides_invalid_lower_priority_environment(tmp_path, monkeypatch):
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(args["socket_port"])
    monkeypatch.setenv("PS_WEBAPP_SOCKET_PORT", "not-a-number")
    result = CliRunner().invoke(module.app, ["start", "--config", str(tmp_path / "missing"),
                                             "--socket-port", "8080"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == [8080]


def test_cli_boolean_overrides_invalid_lower_priority_environment(tmp_path, monkeypatch):
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(args["foreground"])
    path = tmp_path / "options.conf"
    path.write_text("[webapp]\nforeground=False\n", encoding="utf-8")
    monkeypatch.setenv("PS_WEBAPP_FOREGROUND", "invalid")
    result = CliRunner().invoke(module.app, ["start", "--config", str(path), "--foreground"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == [True]


@pytest.mark.parametrize(("value", "expected"), [("0", 0), ("-7", -7), ("12.34", 12.34),
                                                  ("not-an-integer", "not-an-integer")])
@pytest.mark.parametrize("file_has_value", [False, True])
def test_non_cli_environment_converts_integer_or_keeps_string(tmp_path, monkeypatch, value, expected, file_has_value):
    from productionsystem.config import getConfig
    module = load_script("monitoring-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(getConfig("parametricjobs").get("reschedules", 2))
    path = tmp_path / "options.conf"
    if file_has_value:
        path.write_text("[parametricjobs]\nreschedules=2\n", encoding="utf-8")
    monkeypatch.setenv("PS_PARAMETRICJOBS_RESCHEDULES", value)
    result = CliRunner().invoke(module.app, ["start", "--config", str(path)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == [expected]
    assert type(seen[0]) is type(expected)


def test_non_cli_environment_preserves_bool_and_converts_integer_strings(tmp_path, monkeypatch):
    from productionsystem.config import ConfigSystem
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(ConfigSystem.get_instance().get_section("custom"))
    path = tmp_path / "options.conf"
    path.write_text('[custom]\nenabled=True\nname="initial"\n', encoding="utf-8")
    monkeypatch.setenv("PS_CUSTOM_ENABLED", "false")
    monkeypatch.setenv("PS_CUSTOM_NAME", "123")
    result = CliRunner().invoke(module.app, ["start", "--config", str(path)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == [{"enabled": False, "name": 123}]
    assert seen[0]["enabled"] is False


def test_selected_extension_preserves_base_entries(tmp_path, monkeypatch):
    from importlib.metadata import EntryPoint
    from productionsystem.config import ConfigSystem
    entries = [
        EntryPoint("daemon", "productionsystem.webapp.WebApp:WebApp", "webapp"),
        EntryPoint("jinja2_loader", "chosen.templates:loader", "webapp"),
        EntryPoint("daemon", "other.daemon:WebApp", "webapp"),
    ]
    monkeypatch.setattr("productionsystem.config.importmeta.entry_points", lambda: entries)
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(ConfigSystem.get_instance().entry_point_map)
    result = CliRunner().invoke(module.app, ["start", "--config", str(tmp_path / "missing"),
                                             "--extension", "chosen"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen[0]["webapp"]["daemon"].module == "productionsystem.webapp.WebApp"
    assert seen[0]["webapp"]["jinja2_loader"].module == "chosen.templates"
    monkeypatch.setattr(ConfigSystem, "__instance__", None)
    result = CliRunner().invoke(module.app, ["start", "--config", str(tmp_path / "missing")])
    assert result.exit_code == 0, (result.output, result.exception)
    assert set(seen[1]["webapp"]) == {"daemon"}
    assert seen[1]["webapp"]["daemon"].module == "productionsystem.webapp.WebApp"


def test_dirac_stop_can_select_config_by_environment(tmp_path, monkeypatch):
    module = load_script("dirac-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.stop = lambda args, **kwargs: seen.append(args["pid_file"])
    path = tmp_path / "dirac.conf"
    path.write_text('[dirac]\npid_file="from-config.pid"\n', encoding="utf-8")
    monkeypatch.setenv("PS_DIRAC_CONFIG", str(path))
    result = CliRunner().invoke(module.app, ["stop"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == ["from-config.pid"]


def test_environment_first_underscore_separates_section_and_option(tmp_path, monkeypatch):
    from productionsystem.config import ConfigSystem
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(ConfigSystem.get_instance().get_section("foo"))
    path = tmp_path / "options.conf"
    path.write_text('[foo_bar]\nvalue=1\n[foo]\nbar_value=3\n', encoding="utf-8")
    monkeypatch.setenv("PS_FOO_BAR_VALUE", "2")
    result = CliRunner().invoke(module.app, ["start", "--config", str(path)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == [{"bar_value": 2}]


def test_unrecognized_non_cli_boolean_environment_is_left_as_string(tmp_path, monkeypatch):
    from productionsystem.config import ConfigSystem

    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(ConfigSystem.get_instance().get_section("custom")["enabled"])
    path = tmp_path / "options.conf"
    path.write_text("[custom]\nenabled=True\n", encoding="utf-8")
    monkeypatch.setenv("PS_CUSTOM_ENABLED", "invalid")
    result = CliRunner().invoke(module.app, ["start", "--config", str(path)])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == ["invalid"]


def test_invalid_cli_environment_value_is_rejected(tmp_path, monkeypatch):
    module = load_script("webapp-daemon.py")
    monkeypatch.setenv("PS_WEBAPP_SOCKET_PORT", "invalid")
    result = CliRunner().invoke(module.app, ["start", "--config", str(tmp_path / "missing")])
    assert result.exit_code != 0
    assert "SOCKET_PORT" in result.output or "socket-port" in result.output


def test_repeated_commands_reject_second_setup(tmp_path):
    from productionsystem.config import getConfig
    from productionsystem.singleton import InstantiationError

    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(getConfig("parametricjobs").get("reschedules", 2))
    path = tmp_path / "options.conf"
    path.write_text("[parametricjobs]\nreschedules=7\n", encoding="utf-8")
    runner = CliRunner()
    first = runner.invoke(module.app, ["start", "--config", str(path)])
    second = runner.invoke(module.app, ["start", "--config", str(tmp_path / "missing")])
    assert first.exit_code == 0, (first.output, first.exception)
    assert isinstance(second.exception, InstantiationError)
    assert seen == [7]


def test_invalid_extension_does_not_leak_file_values(tmp_path):
    from productionsystem.config import getConfig

    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(getConfig("parametricjobs").get("reschedules", 2))
    path = tmp_path / "invalid.conf"
    path.write_text('[webapp]\nextension="not-installed"\n[parametricjobs]\nreschedules=7\n',
                    encoding="utf-8")
    runner = CliRunner()
    first = runner.invoke(module.app, ["start", "--config", str(path)])
    second = runner.invoke(module.app, ["start", "--config", str(tmp_path / "missing")])
    assert first.exit_code != 0
    assert second.exit_code == 0, (second.output, second.exception)
    assert seen == [2]


def test_git_section_and_environment_reach_webapp(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from productionsystem.config import ConfigSystem
    from productionsystem.git_client import GitSchema

    seen = {}

    class FakeWebApp:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(ConfigSystem, "_load_entry_points", lambda self, extension=None: ({
        "webapp": {"daemon": SimpleNamespace(load=lambda: FakeWebApp)}}, set()))
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    path = tmp_path / "options.conf"
    path.write_text('[git]\nschema="LOCAL"\napi_base_url="file-root"\naccess_token="file-token"\n',
                    encoding="utf-8")
    monkeypatch.setenv("PS_GIT_SCHEMA", "GITHUB")
    monkeypatch.setenv("PS_GIT_API_BASE_URL", "https://env.example/api/v4")
    result = CliRunner().invoke(module.app, ["start", "--config", str(path), "--git-schema", "GITLAB"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert (seen["git_schema"], seen["git_api_base_url"], seen["git_access_token"]) == (
        GitSchema.GITLAB, "https://env.example/api/v4", "file-token")


@pytest.mark.parametrize(
    ("config_text", "environment", "options", "expected"),
    [
        ("", {}, [], ("GITHUB", "https://api.github.com/repos", "")),
        ("", {"PS_GIT_ACCESS_TOKEN": "123"}, [], ("GITHUB", "https://api.github.com/repos", "123")),
        ('[git]\nschema="GITLAB"\n', {}, [], ("GITLAB", "https://api.github.com/repos", "")),
        ('[git]\nschema="LOCAL"\n', {"PS_GIT_SCHEMA": "GITLAB"},
         ["--git-schema", "GITHUB"], ("GITHUB", "https://api.github.com/repos", "")),
        ('[git]\nschema="LOCAL"\napi_base_url="file-root"\naccess_token="file-token"\n',
         {}, [], ("LOCAL", "file-root", "file-token")),
        ('[git]\nschema="LOCAL"\napi_base_url="file-root"\naccess_token="file-token"\n',
         {"PS_GIT_SCHEMA": "GITHUB", "PS_GIT_API_BASE_URL": "https://env.example",
          "PS_GIT_ACCESS_TOKEN": "env-token"},
         ["--git-schema", "GITLAB", "--git-access-token", "cli-token"],
         ("GITLAB", "https://env.example", "cli-token")),
    ],
)
def test_webapp_git_defaults_and_handoff(tmp_path, monkeypatch, config_text, environment, options, expected):
    from types import SimpleNamespace
    from productionsystem.config import ConfigSystem

    monkeypatch.delattr(ConfigSystem, "__instance__")
    for key in ("PS_GIT_SCHEMA", "PS_GIT_API_BASE_URL", "PS_GIT_ACCESS_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    seen = {}

    class FakeWebApp:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def start(self):
            pass

    monkeypatch.setattr(ConfigSystem, "_load_entry_points", lambda self, extension=None: ({
        "webapp": {"daemon": SimpleNamespace(load=lambda: FakeWebApp)}}, set()))
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    path = tmp_path / "options.conf"
    path.write_text(config_text, encoding="utf-8")
    result = CliRunner().invoke(
        module.app, ["start", "--config", str(path), *options], prog_name="webapp-daemon.py")
    assert result.exit_code == 0, (result.output, result.exception)
    assert (seen["git_schema"], seen["git_api_base_url"], seen["git_access_token"]) == expected
    git = ConfigSystem.get_instance().get_section("git")
    assert (git["schema"], git["api_base_url"], git["access_token"]) == expected


@pytest.mark.parametrize(
    ("config_text", "options", "expected"),
    [
        ("", [], ("GITHUB", "https://api.github.com/repos", "")),
        ('[git]\nschema="LOCAL"\napi_base_url="file-root"\naccess_token="file-token"\n',
         ["--git-schema", "GITLAB", "--git-access-token", "cli-token"],
         ("GITLAB", "file-root", "cli-token")),
    ],
)
def test_monitoring_uses_shared_git_settings(tmp_path, monkeypatch, config_text, options, expected):
    from productionsystem.config import ConfigSystem

    monkeypatch.delattr(ConfigSystem, "__instance__")
    for key in ("PS_GIT_SCHEMA", "PS_GIT_API_BASE_URL", "PS_GIT_ACCESS_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    module = load_script("monitoring-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(ConfigSystem.get_instance().get_section("git"))
    path = tmp_path / "options.conf"
    path.write_text(config_text, encoding="utf-8")
    result = CliRunner().invoke(
        module.app, ["start", "--config", str(path), *options], prog_name="monitoring-daemon.py")
    assert result.exit_code == 0, (result.output, result.exception)
    assert (seen[0]["schema"], seen[0]["api_base_url"], seen[0]["access_token"]) == expected


@pytest.mark.parametrize("script", ["webapp-daemon.py", "monitoring-daemon.py", "dirac-daemon.py"])
@pytest.mark.parametrize("command", ["start", "stop"])
def test_daemon_actions_receive_runtime_options(tmp_path, script, command):
    module = load_script(script)
    module.setup_logging = lambda **kwargs: None
    seen = {}
    setattr(module, command, lambda args, **kwargs: seen.update(pid=args["pid_file"], app=args["app_name"]))
    result = CliRunner().invoke(module.app, [command, "--config", str(tmp_path / "missing"),
                                            "--pid-file", str(tmp_path / "daemon.pid")])
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == {"pid": str(tmp_path / "daemon.pid"), "app": module.APP_NAME}


@pytest.mark.parametrize("source", ["file", "environment", "cli"])
def test_extension_is_validated_from_all_sources(tmp_path, monkeypatch, source):
    from productionsystem.config import ConfigSystem

    monkeypatch.delattr(ConfigSystem, "__instance__")
    from importlib.metadata import EntryPoint
    monkeypatch.setattr("productionsystem.config.importmeta.entry_points",
                        lambda: [EntryPoint("daemon", "known.module:object", "webapp")])
    monkeypatch.delenv("PS_WEBAPP_EXTENSION", raising=False)
    module = load_script("webapp-daemon.py")
    path = tmp_path / "options.conf"
    extension = "unknown" if source == "file" else "known"
    path.write_text(f'[webapp]\nextension="{extension}"\n', encoding="utf-8")
    options = ["start", "--config", str(path)]
    if source == "environment":
        monkeypatch.setenv("PS_WEBAPP_EXTENSION", "unknown")
    elif source == "cli":
        options += ["--extension", "unknown"]
    result = CliRunner().invoke(module.app, options, prog_name="webapp-daemon.py")
    assert result.exit_code != 0
    assert "--extension" in result.output
    assert "Unknown extension 'unknown'" in result.output


@pytest.mark.parametrize("environment", [False, True])
def test_valid_cli_extension_overrides_invalid_lower_priority_sources(tmp_path, monkeypatch, environment):
    from productionsystem.config import ConfigSystem

    monkeypatch.delattr(ConfigSystem, "__instance__")
    from importlib.metadata import EntryPoint
    monkeypatch.setattr("productionsystem.config.importmeta.entry_points",
                        lambda: [EntryPoint("daemon", "known.module:object", "webapp")])
    monkeypatch.delenv("PS_WEBAPP_EXTENSION", raising=False)
    if environment:
        monkeypatch.setenv("PS_WEBAPP_EXTENSION", "unknown")
    module = load_script("webapp-daemon.py")
    module.setup_logging = lambda **kwargs: None
    seen = []
    module.start = lambda args, **kwargs: seen.append(args["extension"])
    path = tmp_path / "options.conf"
    path.write_text('[webapp]\nextension="unknown"\n', encoding="utf-8")
    result = CliRunner().invoke(
        module.app, ["start", "--config", str(path), "--extension", "known"],
        prog_name="webapp-daemon.py")
    assert result.exit_code == 0, (result.output, result.exception)
    assert seen == ["known"]


def test_userdb_uses_configured_trust_store(tmp_path, monkeypatch):
    from types import SimpleNamespace

    module = load_script("userdb-update.py")
    module.setup_logging = lambda **kwargs: __import__("logging").getLogger("test-userdb")
    seen = []

    class FakeClient:
        def __init__(self, url, *, cert, verify, **kwargs):
            seen.append(verify)
            self.service = SimpleNamespace(getVOName=lambda: "test", listMembers=lambda name: [],
                                           getGridmapUsers=lambda: [])

    models = SimpleNamespace(Users=object, Requests=object, ParametricJobs=object, DiracJobs=object)
    imports = {"productionsystem.sql.registry": SimpleNamespace(),
               "productionsystem.suds_utils": SimpleNamespace(CertClient=FakeClient),
               "productionsystem.sql.models": models}
    monkeypatch.setattr(module, "importlib", SimpleNamespace(import_module=imports.__getitem__))
    path = tmp_path / "options.conf"
    path.write_text('[userdb]\ntrusted_cas="trust-store"\n', encoding="utf-8")
    result = CliRunner().invoke(module.app, ["--config", str(path)], prog_name="userdb-update")
    assert result.exit_code == 1
    assert seen == ["trust-store", "trust-store"]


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
    sections = {
        "Core": {"app_name": "test-daemon", "app_section": "test", "config_path": None},
        "test": {"log_dir": str(tmp_path / "log"), "foreground": foreground,
                 "verbose": 0, "config": "unused"},
    }
    config = SimpleNamespace(get_section=sections.__getitem__, config={}, entry_point_map={})
    context = SimpleNamespace(params={}, command=SimpleNamespace(params=[]),
                              get_parameter_source=lambda name: None)
    root = logging.getLogger()
    before = list(root.handlers)
    try:
        setup_logging(context, config, log_to_file=True)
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

    from productionsystem.config import ConfigSystem

    config = ConfigSystem.get_instance()
    entry_points, _ = config._load_entry_points()
    config._config["Core"]["entry_point_map"] = entry_points  # pylint: disable=protected-access
    models = entry_points["dbmodels"]
    from productionsystem.sql.models import DiracJobs
    assert DiracJobs.__name__ == "DiracJobs"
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

    from productionsystem.config import ConfigSystem
    from productionsystem.sql.JSONTableEncoder import JSONTableEncoder
    from productionsystem.sql.models import Users
    from productionsystem.sql.registry import managed_session

    config = ConfigSystem.get_instance()
    entry_points, _ = config._load_entry_points()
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

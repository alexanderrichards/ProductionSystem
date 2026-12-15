"""Tests for environment-variable expansion in the configuration system."""
import pytest

from productionsystem.config import ConfigEnvironmentError, ConfigSystem


def _read(tmp_path, body, section="envtest"):
    """Write ``body`` under ``[section]`` to a temp config, read it and return that section."""
    config_file = tmp_path / "productionsystem.conf"
    config_file.write_text("[%s]\n%s\n" % (section, body))
    config = ConfigSystem.get_instance()  # pylint: disable=no-member
    config.read(str(config_file))
    return config.get_section(section)


@pytest.fixture(autouse=True)
def _db_env(monkeypatch):
    monkeypatch.setenv("PS_TEST_USER", "lzprod")
    monkeypatch.setenv("PS_TEST_PASSWORD", 'p$a"ss\\word')
    monkeypatch.setenv("PS_TEST_DB", "lzprod")
    monkeypatch.delenv("PS_TEST_UNSET", raising=False)


def test_dburl_expanded_from_environment(tmp_path):
    section = _read(tmp_path, 'dburl = "mysql+pymysql://${PS_TEST_USER}:${PS_TEST_PASSWORD}'
                              '@mariadb/${PS_TEST_DB}"')
    # The password contains $, a quote and a backslash: all are inserted verbatim.
    assert section["dburl"] == 'mysql+pymysql://lzprod:p$a"ss\\word@mariadb/lzprod'


def test_unset_variable_raises(tmp_path):
    with pytest.raises(ConfigEnvironmentError, match=r"PS_TEST_UNSET.*\[envtest\] dburl"):
        _read(tmp_path, 'dburl = "mysql+pymysql://${PS_TEST_UNSET}@mariadb/db"')


@pytest.mark.parametrize("value", ['"${PS_TEST_USER"', '"${}"', '"${1BAD}"'])
def test_malformed_placeholder_raises(tmp_path, value):
    with pytest.raises(ConfigEnvironmentError, match="Malformed"):
        _read(tmp_path, "dburl = %s" % value)


def test_password_keys_not_expanded(tmp_path):
    section = _read(tmp_path, 'db_password = "${PS_TEST_UNSET}$$x"\nPassword = "a$b"')
    assert section["db_password"] == "${PS_TEST_UNSET}$$x"
    assert section["Password"] == "a$b"


def test_dollar_escapes_and_lone_dollars(tmp_path):
    section = _read(tmp_path, 'dburl = "mysql://u:pa$$${PS_TEST_USER}$word@h/d"\n'
                              'literal = "$${PS_TEST_UNSET}"')
    assert section["dburl"] == "mysql://u:pa$lzprod$word@h/d"
    assert section["literal"] == "${PS_TEST_UNSET}"


def test_nested_and_non_string_values(tmp_path):
    section = _read(tmp_path, 'urls = ["${PS_TEST_DB}", ("${PS_TEST_USER}",)]\n'
                              'mapping = {"k": "${PS_TEST_USER}"}\n'
                              'frequency = 5\nverify = True')
    assert section["urls"] == ["lzprod", ("lzprod",)]
    assert section["mapping"] == {"k": "lzprod"}
    assert section["frequency"] == 5
    assert section["verify"] is True


def test_non_cli_environment_override_is_typed_without_config_key(monkeypatch):
    config = ConfigSystem.get_instance()
    monkeypatch.setenv("PS_PARAMETRICJOBS_RESCHEDULES", "0")
    assert config.get_value("parametricjobs", "reschedules", 2) == 0
    monkeypatch.setenv("PS_PARAMETRICJOBS_RESCHEDULES", "invalid-secret")
    with pytest.raises(ConfigEnvironmentError, match="PS_PARAMETRICJOBS_RESCHEDULES.*int") as error:
        config.get_value("parametricjobs", "reschedules", 2)
    assert "invalid-secret" not in str(error.value)


def test_environment_name_collision_is_reported(monkeypatch):
    config = ConfigSystem.get_instance()
    monkeypatch.setattr(config, "_environment_names", {})
    config.get_value("foo-bar", "value", "")
    with pytest.raises(ConfigEnvironmentError, match="PS_FOO_BAR_VALUE"):
        config.get_value("foo_bar", "value", "")


def test_setup_accepts_configuration_file(tmp_path, monkeypatch):
    path = tmp_path / "options.conf"
    path.write_text("[standalone]\ncount=3\n", encoding="utf-8")
    monkeypatch.delattr(ConfigSystem, "__instance__")
    config = ConfigSystem.setup(str(path))
    assert config.get_section("standalone") == {"count": 3}


def test_git_environment_applies_to_standalone_configuration(monkeypatch):
    config = ConfigSystem.get_instance()
    monkeypatch.setenv("PS_ARG_GIT_SCHEMA", "GITLAB")
    monkeypatch.setitem(config._config, "git", {"schema": "GITHUB"})
    monkeypatch.setattr(config, "_explicit_cli", set())
    assert config.get_section("git")["schema"] == "GITLAB"


def test_update_supports_mapping_and_original_forms(monkeypatch):
    config = ConfigSystem.get_instance()
    monkeypatch.setitem(config._config, "update_test", {})
    config.update({"update_test": {"mapping": 1}})
    config.update("update_test", "positional", 2)
    config.update(section="update_test", key="keyword", value=None)
    assert config.get_section("update_test") == {
        "mapping": 1, "positional": 2, "keyword": None}

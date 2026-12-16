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

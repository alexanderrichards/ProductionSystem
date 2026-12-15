"""
Configuration System Module.

Load INI values as Python literals into a process-wide configuration singleton.
Accessors return copies so callers cannot mutate stored sections indirectly.

String values may reference environment variables as ``${NAME}``. Write ``$$``
for a literal ``$``; any other ``$`` is left as it is. Values of keys whose name
contains ``password`` are never expanded, so they may contain ``$`` freely.
"""
from __future__ import annotations

import ast
import configparser
import logging
import os
import re
from collections import defaultdict
from copy import deepcopy
from os.path import abspath, expanduser, expandvars, realpath

from .singleton import singleton

# Matches, in order of preference: an escaped dollar ``$$``, a well-formed
# ``${NAME}`` placeholder, or any other ``${`` (a malformed placeholder).
_ENV_PLACEHOLDER = re.compile(r"\$(?:(?P<escape>\$)|\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<bad>\{))")


class ConfigEnvironmentError(ValueError):
    """
    Environment expansion error.

    Raised when a config value references an environment variable that is not
    set, or contains a malformed ``${...}`` placeholder.
    """


def _is_password_key(key):
    """
    Return whether a config key holds a password and so must not be expanded.

    Args:
        key: Config option name.

    Returns:
        bool: True if the key name contains ``password`` (case-insensitive).
    """
    return "password" in key.lower()


def _expand_string(value, section, key):
    """
    Substitute ``${NAME}`` placeholders in a string from the environment.

    Substituted values are inserted verbatim and not scanned again, so an
    environment variable's value may itself contain ``$``.

    Args:
        value: String to expand.
        section: Config section, for error messages.
        key: Config option name, for error messages.

    Returns:
        str: The expanded string.

    Raises:
        ConfigEnvironmentError: If a referenced variable is unset or a
            placeholder is malformed.
    """
    missing = []
    malformed = False

    def replace(match):
        nonlocal malformed
        if match.group("escape"):
            return "$"
        name = match.group("name")
        if name is None:
            malformed = True
            return match.group(0)
        if name not in os.environ:
            missing.append(name)
            return match.group(0)
        return os.environ[name]

    expanded = _ENV_PLACEHOLDER.sub(replace, value)
    if malformed:
        raise ConfigEnvironmentError(
            "Malformed environment placeholder in [%s] %s: %r. Use ${NAME}, "
            "or $$ for a literal '$'." % (section, key, value))
    if missing:
        raise ConfigEnvironmentError(
            "Environment variable(s) %s referenced by [%s] %s are not set."
            % (", ".join(sorted(set(missing))), section, key))
    return expanded


def _expand_env(value, section, key):
    """
    Expand environment placeholders in a parsed config value.

    Strings are expanded; lists, tuples and dict values are expanded
    recursively. Other types are returned unchanged.

    Args:
        value: Value produced by ``ast.literal_eval``.
        section: Config section, for error messages.
        key: Config option name, for error messages.

    Returns:
        object: The value with placeholders substituted.

    Raises:
        ConfigEnvironmentError: See ``_expand_string``.
    """
    if isinstance(value, str):
        return _expand_string(value, section, key)
    if isinstance(value, (list, tuple)):
        return type(value)(_expand_env(item, section, key) for item in value)
    if isinstance(value, dict):
        return {k: _expand_env(v, section, key) for k, v in value.items()}
    return value


def _parse_value(raw, section, key):
    """
    Parse a raw INI value as a Python literal and expand environment variables.

    Expansion is applied after parsing so that substituted values containing
    quotes or backslashes cannot break the literal.

    Args:
        raw: Raw value string from ConfigParser.
        section: Config section the value belongs to.
        key: Config option name.

    Returns:
        object: The parsed (and, unless a password key, expanded) value.
    """
    value = ast.literal_eval(raw)
    if _is_password_key(key):
        return value
    return _expand_env(value, section, key)


@singleton
class ConfigSystem(object):
    """
    Config system singleton.

    Merge parsed configuration files into section dictionaries and retain the
    extension entry-point map. Use ``setup`` or ``get_instance`` to access the
    singleton rather than constructing it directly.
    """
    def __init__(self, configs=None):
        """
        Initialise.

        Args:
            configs: Optional config filename or iterable of filenames to read immediately.
        """
        self._config = defaultdict(dict)
        self._logger = logging.getLogger(__name__)
        if configs is not None:
            self.read(configs)

    @property
    def config(self):
        """
        Get the current state of the configuration.

        Returns:
            dict: Deep copy of the current configuration mapping.
        """
        return dict(deepcopy(self._config))

    @property
    def sections(self):
        """
        Get list of sections.

        Returns:
            list[str]: Names of loaded configuration sections.
        """
        return list(self._config)

    @property
    def entry_point_map(self):
        """
        Return the entry point map.

        Returns:
            dict | None: Deep copy of the configured extension entry-point map.
        """
        return deepcopy(self._config['Core'].get("entry_point_map"))

    @entry_point_map.setter
    def entry_point_map(self, map):
        """
        Set the entry point map (one time only).

        Args:
            map: Entry-point mapping discovered from installed projects.
        """
        if self._config['Core'].get("entry_point_map") is not None:
            self._logger.warning("Can not re-set entry_point_map once it's been set.")
        else:
            self._config['Core']['entry_point_map'] = map

    def get_section(self, section):
        """
        Return a given section.

        Args:
            section: Configuration section name to copy.

        Returns:
            dict: Deep copy of the requested section values.
        """
        return deepcopy(self._config[section])

    def update_section(self, section, updates):
        """
        Update a given section with new values.

        Args:
            section (str): Configuration section name to update.
            updates (dict): Key-value pairs to update in the section.
        """
        # As self._config is a defaultdict(dict), no need to check for section existence as referrencing it will automatically create the section if it doesn't exist.
        self._config[section].update(updates)

    def update(self, section, key, value):
        """
        Update a specific key in a given section.

        Args:
            section (str): Configuration section name to update.
            key (str): Key within the section to update.
            value: Value to set for the specified key.
        """
        self._config[section][key] = value

    def read(self, filenames, ignore_errors=False):
        """
        Initialise the configuration system.

        Args:
            filenames: Config filename or iterable of filenames to load.
            ignore_errors: If True, log unreadable or invalid files and continue.

        Returns:
            None. Updates the in-memory configuration from parsed files.

        Raises:
            IOError: If a file cannot be opened and ``ignore_errors`` is False.
            configparser.Error: If a file cannot be parsed and ``ignore_errors`` is False.
            ConfigEnvironmentError: If a value references an unset environment
                variable or has a malformed ``${...}`` placeholder.
        """
        config_parser = configparser.ConfigParser()
        config_parser.optionxform = str

        if isinstance(filenames, str):
            filenames = [filenames]
        filenames = {abspath(realpath(expanduser(expandvars(filename))))
                     for filename in filenames}

        for filename in filenames:
            try:
                with open(filename, 'r') as config_file:
                    config_parser.read_file(config_file)
                self._logger.debug("Read config file: %s", filename)
            except IOError:
                self._logger.warning("Failed to open config file: %r", filename)
                if not ignore_errors:
                    raise
            except configparser.Error:
                self._logger.warning("Failed to read config file: %r", filename)
                if not ignore_errors:
                    raise

        for section in config_parser.sections():
            self._config[section].update((key, _parse_value(val, section, key))
                                         for key, val in config_parser.items(section))


def getConfig(section):  # pylint: disable=invalid-name
    """
    Get config helper function.

    Return the config for the given section.

    Args:
        section (str): Configuration section to retrieve.

    Returns:
        dict: A copy of the section configuration.
    """
    return ConfigSystem.get_instance().get_section(section)  # pylint: disable=no-member


def resolve_git_settings(config, *, schema=None, api_base_url=None, token=None):
    """Resolve explicit overrides, environment, section values, then defaults."""
    from .git_client import DEFAULT_GITHUB_API_BASE_URL, DEFAULT_GITLAB_API_BASE_URL, GitSchema

    schema = schema if schema is not None else os.environ.get("GIT_SCHEMA", config.get("schema", "GITHUB"))
    try:
        schema = schema if isinstance(schema, GitSchema) else GitSchema[schema.upper()]
    except (KeyError, AttributeError):
        raise ValueError("Unsupported Git schema") from None
    default_url = DEFAULT_GITLAB_API_BASE_URL if schema is GitSchema.GITLAB else DEFAULT_GITHUB_API_BASE_URL
    if schema is GitSchema.LOCAL:
        default_url = None
    api_base_url = api_base_url if api_base_url is not None else os.environ.get(
        "GIT_API_BASE_URL", config.get("api_base_url", default_url))
    if api_base_url is None:
        raise ValueError("LOCAL Git provider requires an API base directory")
    token = token if token is not None else os.environ.get("GIT_PA_TOKEN", config.get("access_token", ""))
    return api_base_url, schema, token

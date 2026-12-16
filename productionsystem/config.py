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
import importlib.metadata as importmeta
from os.path import abspath, expanduser, expandvars, realpath
from typing import Any

import typer

from .singleton import singleton, InstantiationError
from .utils import expand_path

# Matches, in order of preference: an escaped dollar ``$$``, a well-formed
# ``${NAME}`` placeholder, or any other ``${`` (a malformed placeholder).
_ENV_PLACEHOLDER = re.compile(r"\$(?:(?P<escape>\$)|\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)\}|(?P<bad>\{))")
_ENV_VAR_REGEX = re.compile(r"PS_(?P<match_section>[^_]+)_(?P<match_option>.*)")
_ENTRY_POINT_GROUPS = ('dbmodels', 'monitoring', 'webapp', 'webapp.services')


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
    def __init__(self, cli_arg_context: typer.Context | None = None):
        self._config: dict[str, dict[str, Any]] = defaultdict(dict)
        self._logger = logging.getLogger(__name__)
        if cli_arg_context is not None:
            app_name = cli_arg_context.command_path.split()[0].removesuffix(".py")
            app_config_section = app_name.removesuffix("-daemon").removesuffix("-update")

            params_only = {}
            default_only = {}
            for arg, value in cli_arg_context.params.items():
                match cli_arg_context.get_parameter_source(arg.replace(".", "_", 1)).name:
                    case "COMMANDLINE":
                        params_only[arg] = value
                    case "DEFAULT":
                        default_only[arg] = value

            # install CLI defaults
            for key, value in default_only.items():
                if "." in key:
                    section, subkey = key.split(".", 1)
                    self._config[section][subkey] = value
                else:
                    self._config[app_config_section][key] = value
            # self._config[app_config_section] = default_only.copy()

            # read configuration file
            if ((raw_config_path := cli_arg_context.params.get('config')) is not None
               and os.path.exists((config_path := expand_path(raw_config_path)))):
                self.read(config_path)

            # read environment variables matching the pattern PS_<SECTION>_<OPTION> and update the config accordingly

            env_var_map = defaultdict(dict)
            for env_var, env_val in os.environ.items():
                if (match := _ENV_VAR_REGEX.match(env_var)):
                    env_var_map[match.group("match_section").lower()][match.group("match_option").lower()] = env_val
            self.update(env_var_map)

            # update the section with CLI parameters
            for key, value in params_only.items():
                if "." in key:
                    section, subkey = key.split(".", 1)
                    self._config[section][subkey] = value
                else:
                    self._config[app_config_section][key] = value
            extension = self._config[app_config_section].get("extension")
            entry_point_map, _ = self._load_entry_points(extension)
            self.entry_point_map = entry_point_map

            # Add app name to core but daemonize apps require app_name in their section
            self.update_option(app_config_section, "app_name", app_name)
            self.update_option("Core", "app_name", app_name)

    def _load_entry_points(self, extension=None):
        """
        Discover base entry points and optionally overlay one selected extension.

        Args:
            extension: Top-level module name of the selected extension, or None.

        Returns:
            tuple[dict, set[str]]: Entry-point mapping and names of installed extension projects.

        Raises:
            typer.BadParameter: If the requested extension was not discovered.
        """
        discovered = {}
        entry_points = importmeta.entry_points()

        # older Python 3.11 compatible code
        if isinstance(entry_points, dict):
            entry_points = [ep for group in entry_points.values() for ep in group]
        # #################################

        for entry_point in entry_points:
            if entry_point.group in _ENTRY_POINT_GROUPS:
                project = entry_point.module.split('.')[0]
                discovered.setdefault(project, {}).setdefault(
                    entry_point.group, {})[entry_point.name] = entry_point

        entry_point_map = {group: entries.copy()
                           for group, entries in discovered.get('productionsystem', {}).items()}
        projects = set(discovered).difference(('productionsystem',))
        if extension is not None:
            if extension not in projects:
                choices = ", ".join(sorted(projects)) or "none installed"
                raise typer.BadParameter("Unknown extension %r; available extensions: %s" % (extension, choices),
                                         param_hint="--extension")
            # Override individual entry points, not whole groups: an extension
            # that supplies only a template loader must retain the base daemon.
            for group, entries in discovered[extension].items():
                entry_point_map.setdefault(group, {}).update(entries)
        return entry_point_map, projects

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

    def update_section(self, section: str, updates: dict[str, Any]):
        """
        Update a given section with new values.

        Args:
            section (str): Configuration section name to update.
            updates (dict): Key-value pairs to update in the section.
        """
        # As self._config is a defaultdict(dict), no need to check for section existence as referrencing it will
        # automatically create the section if it doesn't exist.
        self._config[section].update(updates)

    def update_option(self, section: str, key: str, value: Any):
        """
        Update a specific key in a given section.

        Args:
            section (str): Configuration section name to update.
            key (str): Key within the section to update.
            value: Value to set for the specified key.
        """
        self._config[section][key] = value

    def update(self, updates: dict[str, dict[str, Any]]):
        """
        Update multiple sections with new values.

        Args:
            updates (dict): Dictionary where keys are section names and values are dictionaries of key-value pairs to update.
        """
        for section, section_updates in updates.items():
            self.update_section(section, section_updates)

    # def setup_from_cli_args(self, section: str, arg_names: list[str], cli_args: dict[str, Any], default_map: dict[str, Any]):
    #     if not isinstance(section, str):
    #         raise TypeError("section must be a string.")
    #     if not isinstance(default_map, dict):
    #         raise TypeError("default_map must be a dictionary.")
    #     if not isinstance(cli_args, dict):
    #         raise TypeError("cli_args must be a dictionary.")

    #     self._config[section] = default_map.copy()
    #     config_path = expand_path(cli_args.get('config', "~/.config/productionsystem/productionsystem.conf"))
    
    #     if os.path.exists(config_path):
    #         self.read(config_path)

    #     import re
    #     rr = re.compile(r"PS_(?P<match_section>[^_]+)_(?P<match_option>.*)")
    #     env_var_map = defaultdict(dict)
    #     for env_var, env_val in os.environ.items():
    #         if (match := rr.match(env_var)):
    #             env_var_map[match.group("match_section").lower()][match.group("match_option").lower()] = env_val
    #     self.update(env_var_map)
    #     self.update_section(section, cli_args)


    #     entry_point_map, projects = load_entry_points()
    #     extension = cli_args.get('extension')
    #     if extension is not None and extension not in projects:
    #         choices = ", ".join(sorted(projects)) or "none installed"
    #         raise typer.BadParameter(
    #             "Unknown extension %r; available extensions: %s" % (extension, choices),
    #             param_hint="--extension",
    #         )
    #     self.entry_point_map = entry_point_map
    #     cli_args['app_name'] = app_name
  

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


# def resolve_git_settings(config, *, schema=None, api_base_url=None, token=None):
#     """Resolve explicit overrides, environment, section values, then defaults."""
#     from .git_client import DEFAULT_GITHUB_API_BASE_URL, DEFAULT_GITLAB_API_BASE_URL, GitSchema

#     schema = schema if schema is not None else os.environ.get("GIT_SCHEMA", config.get("schema", "GITHUB"))
#     try:
#         schema = schema if isinstance(schema, GitSchema) else GitSchema[schema.upper()]
#     except (KeyError, AttributeError):
#         raise ValueError("Unsupported Git schema") from None
#     default_url = DEFAULT_GITLAB_API_BASE_URL if schema is GitSchema.GITLAB else DEFAULT_GITHUB_API_BASE_URL
#     if schema is GitSchema.LOCAL:
#         default_url = None
#     api_base_url = api_base_url if api_base_url is not None else os.environ.get(
#         "GIT_API_BASE_URL", config.get("api_base_url", default_url))
#     if api_base_url is None:
#         raise ValueError("LOCAL Git provider requires an API base directory")
#     token = token if token is not None else os.environ.get("GIT_PA_TOKEN", config.get("access_token", ""))
#     return api_base_url, schema, token

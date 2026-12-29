"""Checks the app's parameters mapping and turns its short names into full AWS names:

    shared:  {short: "name"}      -> /<env>/shared/name
    app:     {short: "name"}      -> /<env>/<app_prefix>/name
    custom:  {short: "path/name"} -> /<env>/path/name   (leading "/" optional)
    secrets: {short: "path/name"} -> /<env>/path/name in Secrets Manager

Every problem is collected and reported in one error, before any AWS call.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypedDict

from .constants import SECRET_DATA_TYPES, SECRET_MAX_NAME_LENGTH, SSM_DATA_TYPES, SSM_MAX_DEPTH, SSM_MAX_NAME_LENGTH
from .errors import InvalidMappingError

_NAME = re.compile(r"[a-zA-Z0-9_.\-/]+")
_SECRET_NAME = re.compile(r"[a-zA-Z0-9_.\-/+=@]+")
_SEGMENT = re.compile(r"[a-zA-Z0-9_.-]+")

GROUPS = ("shared", "app", "custom", "secrets")
_MAPPING_KEYS = ("app_prefix", *GROUPS)
_ENTRY_KEYS = ("name", "required", "default", "data_type")
_SECRET_ENTRY_KEYS = ("name", "required", "data_type", "required_keys")
_ALIASES = {
    "app-prefix": "app_prefix",
    "appPrefix": "app_prefix",
    "data-type": "data_type",
    "dataType": "data_type",
    "required-keys": "required_keys",
    "requiredKeys": "required_keys",
}
"""Other spellings, so Python and Node.js apps can share one JSON mapping."""


class _Name(TypedDict):
    name: str


class ParameterEntry(_Name, total=False):
    required: bool
    default: Any
    data_type: str


class SecretEntry(_Name, total=False):
    required: bool
    data_type: str
    required_keys: Sequence[str]


class ParameterMapping(TypedDict, total=False):
    """Optional annotation for your mapping, so editors and type checkers can check it."""

    app_prefix: str
    shared: Mapping[str, str | ParameterEntry]
    app: Mapping[str, str | ParameterEntry]
    custom: Mapping[str, str | ParameterEntry]
    secrets: Mapping[str, str | SecretEntry]


@dataclass(frozen=True)
class ResolvedEntry:
    short_name: str
    name: str
    """Full SSM or secret name."""
    group: str
    required: bool = False
    has_default: bool = False
    default: Any = None
    data_type: str | None = None
    """Declared in the mapping. SSM's wins online. Always set for a secret."""
    required_keys: tuple[str, ...] = ()


def _show(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=repr)


def _resolve_aliases(options: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The options with this package's spelling, and a problem for each one given in two spellings."""
    problems = []
    spelling: dict[str, str] = {}
    for given in options:
        first = spelling.setdefault(_ALIASES.get(given, given), given)
        if first != given:
            problems.append(f'has both "{first}" and "{given}": use one')
    return {key: options[given] for key, given in spelling.items()}, problems


def _is_segment(value: object) -> bool:
    return isinstance(value, str) and _SEGMENT.fullmatch(value) is not None


def _check_data_type(entry: Mapping[str, Any], allowed: Sequence[str]) -> list[str]:
    data_type = entry.get("data_type")
    if data_type is None or data_type in allowed:
        return []
    return [f"has unknown data_type {_show(data_type)} (expected one of: {', '.join(allowed)})"]


def _check_entry(entry: Mapping[str, Any]) -> list[str]:
    problems = []
    for key in entry:
        if key == "optional":
            problems.append(
                'unknown option "optional": parameters are optional by default, '
                'mark required ones with "required": True'
            )
        elif key not in _ENTRY_KEYS:
            problems.append(f'unknown option "{key}" (expected: {", ".join(_ENTRY_KEYS)})')
    if not isinstance(entry.get("required", False), bool):
        problems.append('"required" must be True or False')
    if entry.get("required") is True and "default" in entry:
        problems.append('can\'t be both "required" and have a "default" (the default would never be used)')
    return problems + _check_data_type(entry, SSM_DATA_TYPES)


def _check_secret_entry(entry: Mapping[str, Any]) -> list[str]:
    problems = []
    for key, value in entry.items():
        if key == "default" or (key == "required" and value is not True):
            problems.append(f'can\'t have "{key}": {_show(value)}: secrets are always required')
        elif key not in _SECRET_ENTRY_KEYS:
            problems.append(f'unknown option "{key}" (expected: name, data_type, required_keys)')
    problems += _check_data_type(entry, SECRET_DATA_TYPES)
    if "required_keys" in entry:
        keys = entry["required_keys"]
        if not isinstance(keys, (list, tuple)) or not keys or not all(isinstance(key, str) and key for key in keys):
            problems.append('"required_keys" must be a non-empty list of key names')
        if entry.get("data_type") == "text":
            problems.append('can have "required_keys" only when the secret is JSON')
    return problems


def _check_name(group: str, name: object) -> str | None:
    is_secret = group == "secrets"
    kind = "secret name" if is_secret else "SSM name"
    if not isinstance(name, str) or not (_SECRET_NAME if is_secret else _NAME).fullmatch(name):
        allowed = "_ . - / + = @" if is_secret else "_ . - /"
        return f"has invalid {kind} {_show(name)} (allowed: letters, digits, {allowed})"
    if group != "custom" and name.startswith("/"):
        return f'{kind} must not start with "/" (the path is added for you)'
    if "//" in name.lstrip("/") or name.endswith("/"):
        return f'{kind} must not contain "//" or end with "/"'
    return None


def _check_limits(group: str, full_name: str) -> str | None:
    if group == "secrets":
        too_long = len(full_name) > SECRET_MAX_NAME_LENGTH
        return f"secret name is longer than {SECRET_MAX_NAME_LENGTH} characters" if too_long else None
    if len(full_name) > SSM_MAX_NAME_LENGTH:
        return f"SSM name is longer than {SSM_MAX_NAME_LENGTH} characters"
    if full_name.count("/") > SSM_MAX_DEPTH:
        return f"SSM name is deeper than {SSM_MAX_DEPTH} levels"
    return None


def _check_shape(mapping: Mapping[str, Any]) -> list[str]:
    """Problems with the mapping's top-level keys and app_prefix."""
    problems = [
        f'unknown key "{key}" (expected: {", ".join(_MAPPING_KEYS)})' for key in mapping if key not in _MAPPING_KEYS
    ]
    app_prefix = mapping.get("app_prefix")
    # Only needed when there are app parameters, but must be valid if given
    if (mapping.get("app") or app_prefix is not None) and not _is_segment(app_prefix):
        problems.append(f"invalid app_prefix {_show(app_prefix)} (allowed: letters, digits, _ . -)")
    return problems


def resolve_names(env: str, mapping: Mapping[str, Any]) -> dict[str, ResolvedEntry]:
    """Check the mapping and resolve every short name, in mapping order.

    Raises TypeError or ValueError for a bad ``env`` or ``mapping``, and InvalidMappingError listing every problem.
    """
    if not _is_segment(env):
        error = ValueError if isinstance(env, str) else TypeError
        raise error(f"Invalid env {_show(env)} (allowed: letters, digits, _ . -)")
    if not isinstance(mapping, Mapping):
        raise TypeError("Provide parameters: a dict with app_prefix, shared, app, custom and secrets.")

    mapping, problems = _resolve_aliases(mapping)
    base_path = {
        "shared": f"/{env}/shared/",
        "app": f"/{env}/{mapping.get('app_prefix')}/",
        "custom": f"/{env}/",
        "secrets": f"/{env}/",
    }
    problems += _check_shape(mapping)
    resolved: dict[str, ResolvedEntry] = {}
    for group in GROUPS:
        entries = mapping.get(group)
        if entries is None:
            continue
        if not isinstance(entries, Mapping):
            problems.append(f'{group}: must be a dict of {{short_name: "ssm-name"}}')
            continue
        for short_name, raw in entries.items():
            if not isinstance(short_name, str) or not short_name.strip():
                problems.append(f"{group}: short name {_show(short_name)} must be a non-empty string")
                continue
            entry, spelling_problems = _resolve_aliases(raw if isinstance(raw, Mapping) else {"name": raw})
            is_secret = group == "secrets"
            name = entry.get("name")
            name_problem = _check_name(group, name)
            full_name = base_path[group] + str(name).lstrip("/")
            entry_problems = [
                *spelling_problems,
                name_problem or _check_limits(group, full_name),
                *(_check_secret_entry(entry) if is_secret else _check_entry(entry)),
            ]
            problems += [f'{group}: "{short_name}" {problem}' for problem in entry_problems if problem]

            if short_name in resolved:
                problems.append(f'short name "{short_name}" is used in both {resolved[short_name].group} and {group}')
            required_keys = entry.get("required_keys")
            resolved[short_name] = ResolvedEntry(
                short_name=short_name,
                name=full_name,
                group=group,
                required=is_secret or entry.get("required") is True,
                has_default="default" in entry,
                default=entry.get("default"),
                data_type=entry.get("data_type") or ("json" if is_secret else None),
                required_keys=tuple(required_keys) if isinstance(required_keys, (list, tuple)) else (),
            )
    if not resolved and not problems:
        problems.append("no parameters: add at least one to shared, app, custom or secrets")
    if problems:
        raise InvalidMappingError(problems)
    return resolved

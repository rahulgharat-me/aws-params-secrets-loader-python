"""Local overrides: values from code or environment variables that replace what AWS holds, for example to use
local services during development. They are converted and checked exactly like the AWS value would be."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple

from .constants import DEFAULT_ENV_OVERRIDE_PREFIX
from .errors import InvalidMappingError


class Override(NamedTuple):
    text: str
    source: str
    """``code`` or ``env``."""


def env_variable_name(short_name: str, prefix: str = DEFAULT_ENV_OVERRIDE_PREFIX) -> str:
    """``mysql-host`` -> ``CONFIG_OVERRIDE_MYSQL_HOST``."""
    return prefix + re.sub(r"[^A-Z0-9]", "_", short_name.upper())


def _to_parameter_text(value: object) -> str | None:
    """The text SSM would hold for a value, or None if it can't be an SSM value."""
    if isinstance(value, str):
        return value
    if isinstance(value, (bool, int, float, dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return None
    return None


def collect_overrides(
    short_names: Iterable[str], overrides: Mapping[str, Any] | None, env_overrides: bool | str
) -> dict[str, Override]:
    """Overrides for the mapped short names. Those in code win over environment variables."""
    if overrides is not None and not isinstance(overrides, Mapping):
        raise TypeError("overrides must be a dict of {short_name: value}.")
    if not isinstance(env_overrides, bool) and not (
        isinstance(env_overrides, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", env_overrides)
    ):
        raise TypeError('env_overrides must be True, False, or an env variable prefix such as "MYAPP_".')

    problems: list[str] = []
    collected: dict[str, Override] = {}
    known = set(short_names)

    if env_overrides:
        prefix = DEFAULT_ENV_OVERRIDE_PREFIX if env_overrides is True else env_overrides
        used_by: dict[str, str] = {}
        for short_name in short_names:
            variable = env_variable_name(short_name, prefix)
            if variable in used_by:
                problems.append(
                    f'short names "{used_by[variable]}" and "{short_name}" both use env variable {variable}'
                )
                continue
            used_by[variable] = short_name
            if variable in os.environ:
                collected[short_name] = Override(os.environ[variable], "env")

    for short_name, value in (overrides or {}).items():
        if short_name not in known:
            problems.append(f'override "{short_name}" is not a short name in the mapping')
            continue
        text = _to_parameter_text(value)
        if text is None:
            problems.append(f'override "{short_name}" must be a string, number, boolean, dict or list')
            continue
        collected[short_name] = Override(text, "code")

    if problems:
        raise InvalidMappingError(problems)
    return collected

"""Converts SSM values, which are always strings, by their SSM data type, and secrets by the mapping's.

SSM rules follow the formats SSM accepts on save:
https://docs.aws.amazon.com/systems-manager/latest/userguide/parameter-store-data-types.html

Errors never include the value: it may be a decrypted secret. They are raised outside ``except`` blocks,
because Python would otherwise attach the original error, which can hold the whole input.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Sequence
from typing import Any, NoReturn

from .utils.frozen import freeze

_BOOLEANS = {"true": True, "True": True, "TRUE": True, "1": True, "false": False, "False": False, "FALSE": False}
_BOOLEANS["0"] = False
_INTEGER = re.compile(r"-?(0|[1-9][0-9]*)")
# float() alone also accepts "1_000", "nan" and "inf"
_FLOAT = re.compile(r"\s*[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?\s*")
_INVALID = object()


class ConversionError(ValueError):
    """A reason that never includes the value."""


def _reject_constant(name: str) -> NoReturn:
    raise ValueError("NaN and Infinity are not JSON")


def _parse_json(text: str) -> Any:
    """The parsed, read-only value, or ``_INVALID``."""
    try:
        return freeze(json.loads(text, parse_constant=_reject_constant))
    except (ValueError, RecursionError):
        return _INVALID


def _boolean(value: str) -> bool:
    if value not in _BOOLEANS:
        raise ConversionError("not a valid boolean")
    return _BOOLEANS[value]


def _integer(value: str) -> int:
    # Length first: int() refuses very long strings with an error of its own
    if len(value) > 11 or not _INTEGER.fullmatch(value) or not -(2**31) <= int(value) < 2**31:
        raise ConversionError("not a valid 32-bit integer")
    return int(value)


def _float(value: str) -> float:
    if not _FLOAT.fullmatch(value) or not math.isfinite(float(value)):
        raise ConversionError("not a valid float")
    return float(value)


def _json(value: str) -> Any:
    parsed = _parse_json(value)
    if parsed is _INVALID:
        raise ConversionError("not valid JSON")
    return parsed


# Every other data type stays a string. On purpose: jsonc (needs a parser that allows comments),
# binary ("0011") and aws:account:id, whose leading zeros matter.
_CONVERTERS: dict[str, Callable[[str], Any]] = {
    "boolean": _boolean,
    "integer": _integer,
    "float": _float,
    "json": _json,
}


def convert_value(value: str, data_type: str | None) -> Any:
    """Convert one value by its SSM data type. Raises :class:`ConversionError`."""
    converter = _CONVERTERS.get(data_type or "text")
    return converter(value) if converter else value


def convert_secret(text: str, data_type: str, required_keys: Sequence[str] = ()) -> Any:
    """``json`` gives the read-only object as stored, ``text`` the text as it is. Raises :class:`ConversionError`."""
    if data_type == "text":
        return text
    parsed = _parse_json(text)
    if not isinstance(parsed, dict):
        raise ConversionError('not a JSON object (if it is plain text, set data_type: "text")')
    missing = [key for key in required_keys if parsed.get(key) is None]
    if missing:
        raise ConversionError(f"missing required key(s): {', '.join(missing)}")
    return parsed

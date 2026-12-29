"""Errors raised by this package. Each has a stable ``code``. No error ever includes a value."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, NamedTuple


class InvalidValue(NamedTuple):
    name: str
    data_type: str
    reason: str


class UnavailableSecret(NamedTuple):
    name: str
    reason: str


def _bullets(lines: Sequence[str]) -> str:
    return "".join(f"\n  {line}" for line in lines)


class AwsParamsSecretsLoaderError(Exception):
    """Base class of every error this package defines."""

    code = "ERR_AWS_PARAMS_SECRETS_LOADER"
    _init_args: tuple[Any, ...]

    def __new__(cls, *args: Any) -> AwsParamsSecretsLoaderError:
        self = super().__new__(cls, *args)
        self._init_args = args
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        # Pickle would otherwise rebuild it from the message, breaking errors sent between processes
        return type(self), self._init_args


class InvalidMappingError(AwsParamsSecretsLoaderError):
    """The parameters mapping or the overrides break a rule. Checked before any AWS call."""

    code = "ERR_INVALID_MAPPING"

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__(f"Invalid parameters mapping:{_bullets(problems)}")
        self.problems = list(problems)


class ParametersNotFoundError(AwsParamsSecretsLoaderError):
    """One or more required parameters don't exist in SSM."""

    code = "ERR_PARAMETERS_NOT_FOUND"

    def __init__(self, names: Sequence[str]) -> None:
        super().__init__(f"Parameters not found: {', '.join(names)}")
        self.names = list(names)


class InvalidValueError(AwsParamsSecretsLoaderError):
    """One or more values don't match their data type."""

    code = "ERR_INVALID_VALUE"

    def __init__(self, failures: Sequence[InvalidValue]) -> None:
        lines = [f"{name} ({data_type}): {reason}" for name, data_type, reason in failures]
        super().__init__(f"Parameter values don't match their data type:{_bullets(lines)}")
        self.failures = list(failures)


class SecretsUnavailableError(AwsParamsSecretsLoaderError):
    """One or more secrets can't be read: missing, denied, or not text."""

    code = "ERR_SECRETS_UNAVAILABLE"

    def __init__(self, failures: Sequence[UnavailableSecret]) -> None:
        super().__init__(f"Secrets unavailable:{_bullets([f'{name}: {reason}' for name, reason in failures])}")
        self.failures = list(failures)


class LoadConflictError(AwsParamsSecretsLoaderError):
    """``load`` was called again with a different ``env`` or mapping."""

    code = "ERR_LOAD_CONFLICT"


class NotLoadedError(AwsParamsSecretsLoaderError):
    """A value was read before loading finished."""

    code = "ERR_NOT_LOADED"

    def __init__(self) -> None:
        super().__init__("Parameters not loaded yet: call load_parameters() at startup first.")


class UnknownParameterError(AwsParamsSecretsLoaderError):
    """A value was read or refreshed by a short name that isn't in the mapping."""

    code = "ERR_UNKNOWN_PARAMETER"

    def __init__(self, short_name: str) -> None:
        super().__init__(f'Unknown parameter "{short_name}": add it to the parameters mapping')
        self.short_name = short_name

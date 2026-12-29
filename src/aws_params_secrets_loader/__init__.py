"""Load AWS SSM Parameter Store values and Secrets Manager secrets once at startup, then read them anywhere by
short name.

    load_parameters(env="prod", parameters=PARAMETERS)   # once, at startup
    get_parameter("db-host").reveal()                    # anywhere
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from .errors import (
    AwsParamsSecretsLoaderError,
    InvalidMappingError,
    InvalidValueError,
    LoadConflictError,
    NotLoadedError,
    ParametersNotFoundError,
    SecretsUnavailableError,
    UnknownParameterError,
)
from .mapping import ParameterMapping
from .secret import Secret
from .store import LoadOptions, ParameterStore, RefreshStatus, create_parameter_store

if TYPE_CHECKING:
    from typing_extensions import Unpack

__all__ = [
    "AwsParamsSecretsLoaderError",
    "InvalidMappingError",
    "InvalidValueError",
    "LoadConflictError",
    "LoadOptions",
    "NotLoadedError",
    "ParameterMapping",
    "ParameterStore",
    "ParametersNotFoundError",
    "RefreshStatus",
    "Secret",
    "SecretsUnavailableError",
    "UnknownParameterError",
    "create_parameter_store",
    "get_parameter",
    "get_refresh_status",
    "has_parameter",
    "load_parameters",
    "load_parameters_async",
    "refresh_parameters",
    "refresh_parameters_async",
    "stop_parameter_refresh",
]

_default_store = create_parameter_store()


def load_parameters(**options: Unpack[LoadOptions]) -> None:
    """Load the process-wide store. See :meth:`ParameterStore.load`."""
    _default_store.load(**options)


async def load_parameters_async(**options: Unpack[LoadOptions]) -> None:
    """:func:`load_parameters` for ``async`` code such as FastAPI."""
    await _default_store.load_async(**options)


def get_parameter(short_name: str) -> Secret[Any]:
    """A value as a Secret: ``get_parameter("db-host").reveal()``. Never blocks, so it is safe in ``async`` code."""
    return _default_store.get(short_name)


def has_parameter(short_name: str) -> bool:
    """Whether the short name has a value."""
    return _default_store.has(short_name)


def refresh_parameters(names: str | Sequence[str] | None = None) -> None:
    """Download again, then replace the values in one step. See :meth:`ParameterStore.refresh`."""
    _default_store.refresh(names)


async def refresh_parameters_async(names: str | Sequence[str] | None = None) -> None:
    """:func:`refresh_parameters` for ``async`` code such as FastAPI."""
    await _default_store.refresh_async(names)


def stop_parameter_refresh() -> None:
    """Stop background refreshes. Values stay available."""
    _default_store.stop()


def get_refresh_status() -> RefreshStatus:
    """How loads and full refreshes are doing, for health checks."""
    return _default_store.refresh_status()

"""A wrapper that keeps sensitive values out of logs and error reports."""

from __future__ import annotations

from typing import Any, Generic, NoReturn, TypeVar

T_co = TypeVar("T_co", covariant=True)
_MASK = "****"


class Secret(Generic[T_co]):
    """Holds a sensitive value. Printing or formatting it gives ``****``; only :meth:`reveal` returns the value."""

    __slots__ = ("__value",)

    def __init__(self, value: T_co) -> None:
        object.__setattr__(self, "_Secret__value", value)

    def reveal(self) -> T_co:
        """The real value. Call it only where the value is used, and never log the result."""
        value: T_co = object.__getattribute__(self, "_Secret__value")
        return value

    def __repr__(self) -> str:
        return f"Secret({_MASK})"

    def __str__(self) -> str:
        return _MASK

    def __format__(self, spec: str) -> str:
        return format(_MASK, spec)

    def __setattr__(self, name: str, value: object) -> NoReturn:
        raise AttributeError("a Secret can't be changed")

    def __delattr__(self, name: str) -> NoReturn:
        raise AttributeError("a Secret can't be changed")

    def __copy__(self) -> Secret[T_co]:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Secret[T_co]:
        return self

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        raise TypeError("a Secret can't be pickled: the value would be written in clear")

"""Turns the ``logger`` option into a logger with all four levels that never raises."""

from __future__ import annotations

import logging
from typing import Any, Literal

LoggerOption = Any | Literal[False] | None


class SafeLogger:
    """Calls the app's logger, ignoring missing methods and errors: a broken logger must never fail a load."""

    def __init__(self, target: LoggerOption = None) -> None:
        # Compared with None: a logger object may be falsy
        self._target = logging.getLogger("aws_params_secrets_loader") if target is None else target

    def _log(self, level: str, message: str) -> None:
        try:
            method = getattr(self._target, level, None)
            if callable(method):
                method(message)
        except Exception:  # noqa: S110 - nowhere left to report it
            pass

    def debug(self, message: str) -> None:
        self._log("debug", message)

    def info(self, message: str) -> None:
        self._log("info", message)

    def warning(self, message: str) -> None:
        self._log("warning", message)

    def error(self, message: str) -> None:
        self._log("error", message)

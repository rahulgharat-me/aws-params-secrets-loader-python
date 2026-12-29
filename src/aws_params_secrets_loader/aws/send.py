"""Sends one AWS request with a hard deadline, so a load or refresh always finishes."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import wait
from typing import Any

from .. import constants
from ..utils.threads import run_in_thread


def send_with_deadline(method: Callable[..., Any], **request: Any) -> Any:
    """The client's timeouts cover each attempt. This covers everything else that could wait forever: your own
    client without timeouts, a stalled response, or a stuck credentials provider."""
    future = run_in_thread(lambda: method(**request))
    if not wait([future], timeout=constants.REQUEST_DEADLINE).done:
        raise TimeoutError(f"{constants.LOG_PREFIX} no answer from AWS within {constants.REQUEST_DEADLINE:g}s")
    return future.result()

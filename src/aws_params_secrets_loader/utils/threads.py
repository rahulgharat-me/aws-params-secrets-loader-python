"""Thread helpers. ThreadPoolExecutor isn't used: it makes the app wait for stuck requests when it exits."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_EXCEPTION, Future, wait
from typing import TypeVar

T = TypeVar("T")


def run_in_thread(work: Callable[[], T]) -> Future[T]:
    """Run ``work`` in a daemon thread. The future can't be cancelled, since several callers may share it."""
    future: Future[T] = Future()
    future.set_running_or_notify_cancel()

    def run() -> None:
        try:
            result = work()
        except BaseException as error:
            future.set_exception(error)
        else:
            future.set_result(result)

    threading.Thread(target=run, name="aws-params-secrets-loader", daemon=True).start()
    return future


def run_with_limit(tasks: Sequence[Callable[[], T]], limit: int) -> list[T]:
    """Run tasks with at most ``limit`` at once, keeping their order. After a failure no new task starts."""
    results: dict[int, T] = {}
    pending = iter(enumerate(tasks))
    lock = threading.Lock()
    failed = threading.Event()

    def worker() -> None:
        while not failed.is_set():
            with lock:
                index, task = next(pending, (-1, None))
            if task is None:
                return
            try:
                results[index] = task()
            except BaseException:
                failed.set()
                raise

    futures = [run_in_thread(worker) for _ in range(min(limit, len(tasks)))]
    for future in wait(futures, return_when=FIRST_EXCEPTION).done:
        future.result()
    return [results[index] for index in range(len(tasks))]


def chunk(items: Sequence[T], size: int) -> list[Sequence[T]]:
    return [items[start : start + size] for start in range(0, len(items), size)]

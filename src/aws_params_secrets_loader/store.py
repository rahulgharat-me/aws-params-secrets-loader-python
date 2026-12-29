"""The parameter store: loads a mapping once, serves values by short name, and refreshes them without a moment
where values are unavailable.

Every load and refresh runs in its own thread and gives a Future. The regular methods wait for it, the ``_async``
ones await it, so Flask and FastAPI share the same code and a slow AWS call never blocks an event loop.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, TypedDict

from .aws.client import AwsClients
from .constants import (
    DEFAULT_MAX_CONCURRENCY,
    LOG_PREFIX,
    MAX_REFRESH_INTERVAL,
    MIN_REFRESH_INTERVAL,
    NAMED_REFRESH_GAP,
)
from .errors import LoadConflictError, NotLoadedError, UnknownParameterError
from .logger import LoggerOption, SafeLogger
from .secret import Secret
from .snapshot import FetchOptions, Snapshot, load_snapshot
from .utils.frozen import same_value
from .utils.threads import run_in_thread

if TYPE_CHECKING:
    from typing_extensions import Required, Unpack

OnChange = Callable[[list[str]], Awaitable[object] | object]


class LoadOptions(TypedDict, total=False):
    """Options of ``load`` and ``load_async``."""

    env: Required[str]
    """First segment of every path, e.g. "prod"."""
    parameters: Required[Mapping[str, Any]]
    refresh_interval: float | None
    """Seconds between background refreshes. Off when omitted."""
    on_change: OnChange | None
    """Called after a refresh with the short names whose value changed. Async only with ``load_async``."""
    overrides: Mapping[str, Any] | None
    env_overrides: bool | str
    offline: bool
    client: Any
    client_config: Mapping[str, Any] | None
    secrets_client: Any


@dataclass(frozen=True)
class RefreshStatus:
    """How full loads and refreshes are doing. Refreshes by name don't count."""

    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    consecutive_failures: int = 0
    last_error: str | None = None


@dataclass(frozen=True)
class _Settings:
    """What the current load was started with."""

    env: str
    parameters: Mapping[str, Any]
    refresh_interval: float | None = None
    on_change: OnChange | None = None
    overrides: Mapping[str, Any] | None = None
    env_overrides: bool | str = False
    offline: bool = False
    client: Any = None
    client_config: Mapping[str, Any] | None = None
    secrets_client: Any = None
    loop: asyncio.AbstractEventLoop | None = None
    """Where an async on_change runs."""

    def check(self) -> None:
        interval = self.refresh_interval
        if interval is not None and (
            isinstance(interval, bool)
            or not isinstance(interval, (int, float))
            or not MIN_REFRESH_INTERVAL <= interval <= MAX_REFRESH_INTERVAL
        ):
            raise ValueError(
                f"refresh_interval must be a number of at least {MIN_REFRESH_INTERVAL} and at most "
                f"{MAX_REFRESH_INTERVAL} (seconds, about 24.8 days)."
            )
        if not isinstance(self.offline, bool):
            raise TypeError("offline must be True or False.")
        if self.on_change is not None and not callable(self.on_change):
            raise TypeError("on_change must be a function.")
        if self.loop is None and inspect.iscoroutinefunction(self.on_change):
            raise TypeError("an async on_change needs load_parameters_async() (or store.load_async()).")


@dataclass(frozen=True)
class _Values:
    """Replaced as a whole, never changed, so reads need no lock."""

    values: dict[str, Secret[Any]]
    absent: frozenset[str]


_NO_VALUE: Secret[None] = Secret(None)

# One lock for every store, so it can be held while the process forks. Held only for quick state changes:
# never while calling AWS, the logger or the app.
_lock = threading.Lock()
_stores: weakref.WeakSet[ParameterStore] = weakref.WeakSet()


class ParameterStore:
    """An independent store with its own clients, values and load state. Thread-safe.

    Creating one never calls AWS: clients are created on the first load.
    """

    def __init__(
        self,
        *,
        client: Any = None,
        client_config: Mapping[str, Any] | None = None,
        secrets_client: Any = None,
        logger: LoggerOption = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ) -> None:
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1:
            raise ValueError("max_concurrency must be a positive integer.")
        self._own_aws = self._aws = AwsClients(client, client_config, secrets_client)
        self._logger = SafeLogger(logger)
        self._max_concurrency = max_concurrency
        self._generation = 0  # Bumped by clear(), so a fetch started before it can't install stale values after it
        self._fetch_count = 0  # Numbers each fetch in the order they start
        self._timer: threading.Event | None = None
        self._reset()
        with _lock:
            _stores.add(self)

    def _reset(self) -> None:
        self._settings: _Settings | None = None
        self._loading: Future[None] | None = None
        self._refreshing: Future[None] | None = None
        self._named_refreshes: list[tuple[frozenset[str], Future[None]]] = []
        self._named_refresh_times: dict[str, float] = {}
        self._installed_from: dict[str, int] = {}  # Short name -> the fetch its current value came from
        self._current: _Values | None = None
        self._status = RefreshStatus()

    # Public API

    def load(self, **options: Unpack[LoadOptions]) -> None:
        """Fetch, check and convert every mapped parameter. See :class:`LoadOptions`.

        Runs once: concurrent and later calls with the same env and mapping object share the result. A failed load
        is forgotten, so calling again retries.
        """
        self._start_load(_Settings(**options)).result()

    async def load_async(self, **options: Unpack[LoadOptions]) -> None:
        """:meth:`load`, without blocking the event loop."""
        settings = _Settings(**options, loop=asyncio.get_running_loop())
        await asyncio.wrap_future(self._start_load(settings))

    def refresh(self, names: str | Sequence[str] | None = None) -> None:
        """Download again, then replace the values in one step. If it fails, the previous values stay.

        ``names``: a short name or a list of them, all when omitted. A list refreshed less than 5 seconds ago is
        not fetched again. Concurrent calls share one request. In ``async`` code use :meth:`refresh_async`.
        """
        self._check_not_in_loop()
        self._start_refresh(names).result()

    async def refresh_async(self, names: str | Sequence[str] | None = None) -> None:
        """:meth:`refresh`, without blocking the event loop."""
        await asyncio.wrap_future(self._start_refresh(names))

    def get(self, short_name: str) -> Secret[Any]:
        """A value, read with ``.reveal()``. One that isn't set (not in SSM, no default) holds ``None``."""
        current = self._loaded()
        if short_name in current.values:
            return current.values[short_name]
        if short_name in current.absent:
            return _NO_VALUE
        raise UnknownParameterError(short_name)

    def has(self, short_name: str) -> bool:
        """Whether the short name has a value, from AWS, an override or its default."""
        return short_name in self._loaded().values

    def keys(self) -> list[str]:
        """Every short name that has a value."""
        return list(self._loaded().values)

    def is_loaded(self) -> bool:
        """Whether loading has finished. Never raises."""
        return self._current is not None

    def refresh_status(self) -> RefreshStatus:
        """How full loads and refreshes are doing, for health checks. Never raises."""
        return self._status

    def stop(self) -> None:
        """Stop background refreshes. Values stay available."""
        with _lock:
            self._stop_timer()

    def clear(self) -> None:
        """Stop refreshes and forget everything, so ``load`` can run again with any env or mapping."""
        with _lock:
            self._stop_timer()
            self._generation += 1
            self._reset()

    # Loading

    def _loaded(self) -> _Values:
        current = self._current
        if current is None:
            raise NotLoadedError
        return current

    def _start_load(self, settings: _Settings) -> Future[None]:
        with _lock:
            if self._loading and self._settings:
                # Another env or mapping would otherwise silently get the first one's values
                loaded = self._settings
                if loaded.env != settings.env:
                    raise LoadConflictError(f'Parameters already loaded for env "{loaded.env}", not "{settings.env}"')
                if loaded.parameters is not settings.parameters:
                    raise LoadConflictError("Parameters already loaded with a different mapping")
                return self._loading

            settings.check()
            given = AwsClients(settings.client, settings.client_config, settings.secrets_client)
            if given.is_configured and self._own_aws.is_configured:
                raise TypeError("AWS settings are already set in create_parameter_store().")
            self._aws = given if given.is_configured else self._own_aws

            generation, number = self._generation, self._next_fetch()

            def work() -> None:
                try:
                    self._track(generation, lambda: self._fetch("Loaded", settings, generation, number))
                except BaseException:
                    with _lock:
                        if generation == self._generation:
                            self._loading = self._settings = None
                    raise
                with _lock:
                    if generation == self._generation and settings.refresh_interval:
                        self._start_timer(settings.refresh_interval)

            self._loading = self._run(work)
            self._settings = settings
            return self._loading

    def _next_fetch(self) -> int:
        self._fetch_count += 1
        return self._fetch_count

    @staticmethod
    def _run(work: Callable[[], None]) -> Future[None]:
        def run() -> None:
            try:
                work()
            except BaseException as error:
                # Error trackers record the local variables of every frame, and these frames hold revealed values
                error.__traceback__ = None
                failure = error
            else:
                return
            raise failure.with_traceback(None)

        return run_in_thread(run)

    def _track(self, generation: int, work: Callable[[], list[str]]) -> list[str]:
        """Run a full load or refresh, recording the outcome for refresh_status()."""

        def record(**changes: Any) -> None:
            with _lock:
                if generation == self._generation:
                    self._status = replace(self._status, **changes)

        try:
            changed = work()
        except BaseException as error:
            record(
                last_failure_at=datetime.now(timezone.utc),
                consecutive_failures=self._status.consecutive_failures + 1,
                last_error=str(error),
            )
            raise
        record(last_success_at=datetime.now(timezone.utc), consecutive_failures=0, last_error=None)
        return changed

    def _fetch(
        self, verb: str, settings: _Settings, generation: int, number: int, only: Sequence[str] | None = None
    ) -> list[str]:
        """Fetch, then install the values in one step, unless clear() was called meanwhile.

        Returns the short names whose value changed.
        """
        aws, started = self._aws, time.monotonic()
        options = FetchOptions(
            env=settings.env,
            mapping=settings.parameters,
            get_client=lambda service: aws.get(service, self._logger),
            logger=self._logger,
            max_concurrency=self._max_concurrency,
            overrides=settings.overrides,
            env_overrides=settings.env_overrides,
            offline=settings.offline,
        )
        snapshot = load_snapshot(options, only)
        with _lock:
            if generation != self._generation:
                return []
            changed = self._install(snapshot, number)
            if only:
                self._named_refresh_times.update(dict.fromkeys(only, started))
        self._log_snapshot(verb, snapshot)
        return changed

    def _install(self, snapshot: Snapshot, number: int) -> list[str]:
        """Replace the fetched values, keeping any that a fetch started later has already installed."""
        values = dict(self._current.values) if self._current else {}
        absent = set(self._current.absent) if self._current else set()
        changed = []
        for short_name in (*snapshot.values, *snapshot.absent):
            if self._installed_from.get(short_name, 0) > number:
                continue
            self._installed_from[short_name] = number
            old, new = values.get(short_name), snapshot.values.get(short_name)
            if not same_value(old and old.reveal(), new and new.reveal()):
                changed.append(short_name)
            if new is not None:
                values[short_name] = new
                absent.discard(short_name)
            else:
                values.pop(short_name, None)
                absent.add(short_name)
        self._current = _Values(values, frozenset(absent))
        return changed

    def _log_snapshot(self, verb: str, snapshot: Snapshot) -> None:
        """Names only, never values. Overrides are a warning, so they can't go unnoticed."""
        line = f"{LOG_PREFIX} {verb} {len(snapshot.values)} parameter(s): {', '.join(snapshot.values)}"
        if snapshot.defaulted:
            line += f"; defaults used: {', '.join(snapshot.defaulted)}"
        if snapshot.absent:
            line += f"; not set: {', '.join(snapshot.absent)}"
        self._logger.info(line)
        if snapshot.overridden:
            self._logger.warning(
                f"{LOG_PREFIX} Using local overrides instead of SSM for: {', '.join(snapshot.overridden)}"
            )
        if snapshot.data_type_mismatches:
            self._logger.warning(
                f"{LOG_PREFIX} data_type in the mapping differs from SSM, SSM's is used: "
                f"{', '.join(snapshot.data_type_mismatches)}"
            )

    # Refreshing

    def _check_not_in_loop(self) -> None:
        """Waiting on the event loop's own thread would block the async on_change it is waiting for, forever."""
        settings = self._settings
        if settings is None or settings.loop is None or not inspect.iscoroutinefunction(settings.on_change):
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            return
        if running is settings.loop:
            raise RuntimeError("in async code, use await refresh_parameters_async() (or store.refresh_async()).")

    def _start_refresh(self, names: str | Sequence[str] | None) -> Future[None]:
        if self._loading is None:
            raise NotLoadedError
        if names is None:
            return self._start_full_refresh()
        wanted = [names] if isinstance(names, str) else names
        valid = isinstance(wanted, (list, tuple, set, frozenset)) and all(isinstance(name, str) for name in wanted)
        if not valid or not wanted:
            raise TypeError("refresh takes a short name, a non-empty list of short names, or nothing for all.")
        return self._start_named_refresh(list(dict.fromkeys(wanted)))

    def _start_full_refresh(self) -> Future[None]:
        with _lock:
            settings = self._settings
            if self._loading is None or settings is None:
                raise NotLoadedError
            if self._current is None:
                return self._loading  # The first load is still running: its values are the newest
            if self._refreshing:
                return self._refreshing
            generation, number = self._generation, self._next_fetch()

            def work() -> None:
                try:
                    changed = self._track(generation, lambda: self._fetch("Refreshed", settings, generation, number))
                finally:
                    # Before on_change, so a slow or stuck one never blocks the next refresh
                    with _lock:
                        if generation == self._generation:
                            self._refreshing = None
                self._notify(settings, changed)

            self._refreshing = self._run(work)
            return self._refreshing

    def _start_named_refresh(self, names: list[str]) -> Future[None]:
        with _lock:
            settings, loading, current = self._settings, self._loading, self._current
            if loading is None or settings is None:
                raise NotLoadedError
            if current is None:

                def wait_for_load() -> None:
                    loading.result()
                    self._check_known(names, self._loaded())

                return self._run(wait_for_load)  # Its values are the newest

            self._check_known(names, current)
            # Shared or skipped only as a whole list, so names that belong together never get mixed versions
            for in_flight, future in self._named_refreshes:
                if in_flight.issuperset(names):
                    return future
            oldest = min(self._named_refresh_times.get(name, float("-inf")) for name in names)
            skip = time.monotonic() - oldest < NAMED_REFRESH_GAP
            if not skip:
                generation, number = self._generation, self._next_fetch()
                key = frozenset(names)

                def work() -> None:
                    try:
                        changed = self._fetch("Refreshed", settings, generation, number, names)
                    finally:
                        with _lock:
                            if generation == self._generation:
                                self._named_refreshes = [item for item in self._named_refreshes if item[0] != key]
                    self._notify(settings, changed)

                future = self._run(work)
                self._named_refreshes.append((key, future))
                return future

        self._logger.debug(
            f"{LOG_PREFIX} Skipped refresh of {', '.join(names)}: refreshed less than {NAMED_REFRESH_GAP:g}s ago"
        )
        done: Future[None] = Future()
        done.set_result(None)
        return done

    @staticmethod
    def _check_known(names: Sequence[str], current: _Values) -> None:
        for name in names:
            if name not in current.values and name not in current.absent:
                raise UnknownParameterError(name)

    def _notify(self, settings: _Settings, changed: list[str]) -> None:
        """Tell the app what changed. Never raises: the new values are already in place."""
        if settings.on_change is None or not changed:
            return
        try:
            result = settings.on_change(changed)
            if inspect.iscoroutine(result):
                if settings.loop is None or settings.loop.is_closed():
                    result.close()
                    raise RuntimeError("the event loop it was loaded in is gone")
                asyncio.run_coroutine_threadsafe(result, settings.loop).result()
        except BaseException as error:
            self._logger.error(f"{LOG_PREFIX} on_change failed: {error}")

    # Background refresh. Both timer methods need the lock.

    def _start_timer(self, interval: float) -> None:
        if self._timer:
            return
        stop = self._timer = threading.Event()

        def log_failure(future: Future[None]) -> None:
            error = future.exception()
            if error:
                self._logger.warning(f"{LOG_PREFIX} Background refresh failed, keeping the previous values: {error}")

        def run() -> None:
            while not stop.wait(interval):
                try:
                    self._start_full_refresh().add_done_callback(log_failure)
                except NotLoadedError:
                    return
                except Exception as error:  # For example, no thread could be started: try again next time
                    self._logger.warning(f"{LOG_PREFIX} Background refresh failed: {error}")

        threading.Thread(target=run, name="aws-params-secrets-loader-refresh", daemon=True).start()

    def _stop_timer(self) -> None:
        if self._timer:
            self._timer.set()
        self._timer = None

    def _after_fork(self) -> None:
        """Threads don't survive a fork (gunicorn --preload), so restart the timer and forget work in flight."""
        self._own_aws.forget_created()
        self._aws.forget_created()
        self._refreshing = None
        self._named_refreshes = []
        if self._current is None:
            self._loading = self._settings = None
        if self._settings:
            self._settings = replace(self._settings, loop=None)
            if self._timer and self._settings.refresh_interval:
                self._timer = None
                self._start_timer(self._settings.refresh_interval)


def _after_fork_in_child() -> None:
    global _lock
    _lock = threading.Lock()
    with _lock:
        for store in list(_stores):
            store._after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=lambda: _lock.acquire(),
        after_in_parent=lambda: _lock.release(),
        after_in_child=_after_fork_in_child,
    )


def create_parameter_store(
    *,
    client: Any = None,
    client_config: Mapping[str, Any] | None = None,
    secrets_client: Any = None,
    logger: LoggerOption = None,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
) -> ParameterStore:
    """Create an independent :class:`ParameterStore`."""
    return ParameterStore(
        client=client,
        client_config=client_config,
        secrets_client=secrets_client,
        logger=logger,
        max_concurrency=max_concurrency,
    )

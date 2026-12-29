"""Fetches and checks every mapped parameter, producing either a report (for the CLI) or a snapshot of values
(for the store). Shared, so both apply exactly the same rules."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from .aws.fetch import get_parameters_by_name, get_secrets_by_name
from .constants import DEFAULT_MAX_CONCURRENCY
from .convert import ConversionError, convert_secret, convert_value
from .errors import (
    InvalidValue,
    InvalidValueError,
    ParametersNotFoundError,
    SecretsUnavailableError,
    UnavailableSecret,
)
from .logger import SafeLogger
from .mapping import ResolvedEntry, resolve_names
from .overrides import Override, collect_overrides
from .secret import Secret
from .utils.frozen import freeze
from .utils.threads import run_with_limit

ReportEntry = dict[str, str]
"""Never includes a value. Keys:

short_name, name
status: found, override, default (not in SSM, default used), absent (not in SSM), missing (not in SSM and required),
    unavailable (a secret that can't be read) or invalid (the value doesn't match its data type)
source: "secrets-manager", for secrets only
data_type: the one used: SSM's, or else the mapping's, or else "text"
declared_data_type: the mapping's, when it differs from SSM's
override_source: "code" or "env"
reason: why it is invalid or unavailable
"""


@dataclass(frozen=True)
class FetchOptions:
    env: str
    mapping: Mapping[str, Any]
    get_client: Callable[[str], Any]
    """Gives the client for "ssm" or "secretsmanager". Called only when there is something to fetch."""
    logger: SafeLogger
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    overrides: Mapping[str, Any] | None = None
    env_overrides: bool | str = False
    offline: bool = False


@dataclass(frozen=True)
class Inspection:
    entries: list[ResolvedEntry]
    report: list[ReportEntry]
    values: dict[str, Any]
    """Short name -> value, for every "found" and "override" entry."""
    failures: list[InvalidValue]


@dataclass(frozen=True)
class Snapshot:
    values: dict[str, Secret[Any]] = field(default_factory=dict)
    absent: list[str] = field(default_factory=list)
    defaulted: list[str] = field(default_factory=list)
    overridden: list[str] = field(default_factory=list)
    data_type_mismatches: list[str] = field(default_factory=list)


@dataclass
class _Fetched:
    parameters: dict[str, dict[str, Any]] = field(default_factory=dict)
    type_only: dict[str, dict[str, Any]] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    unavailable: dict[str, str] = field(default_factory=dict)

    def data_type(self, name: str) -> str | None:
        parameter = self.parameters.get(name) or self.type_only.get(name) or {}
        return parameter.get("DataType")


def _fetch(entries: list[ResolvedEntry], overrides: Mapping[str, Override], options: FetchOptions) -> _Fetched:
    """Fetch each name once. Overridden parameters are fetched without decryption, only for their data type."""
    fetched = _Fetched()
    if options.offline:
        return fetched
    # Kept apart: a secret and an SSM parameter may have the same full name
    secrets = {entry.name: None for entry in entries if entry.group == "secrets" and entry.short_name not in overrides}
    ssm = [entry for entry in entries if entry.group != "secrets"]
    with_values = {entry.name: None for entry in ssm if entry.short_name not in overrides}
    type_only = {entry.name: None for entry in ssm if entry.name not in with_values}

    limits: dict[str, Any] = {"logger": options.logger, "max_concurrency": options.max_concurrency}
    # Clients first, so a configuration problem is reported before any request
    ssm_client = options.get_client("ssm") if ssm else None
    secrets_client = options.get_client("secretsmanager") if secrets else None

    def fetch_parameters() -> None:
        fetched.parameters = get_parameters_by_name(list(with_values), client=ssm_client, **limits)

    def fetch_types() -> None:
        fetched.type_only = get_parameters_by_name(list(type_only), client=ssm_client, with_decryption=False, **limits)

    def fetch_secrets() -> None:
        fetched.texts, fetched.unavailable = get_secrets_by_name(list(secrets), client=secrets_client, **limits)

    work = [(with_values, fetch_parameters), (type_only, fetch_types), (secrets, fetch_secrets)]
    tasks = [task for names, task in work if names]
    run_with_limit(tasks, len(tasks))
    return fetched


def inspect_parameters(options: FetchOptions, only: Collection[str] | None = None) -> Inspection:
    """Fetch and check, without raising on missing or invalid parameters.

    ``only``: short names to fetch, all when None. The whole mapping is still checked.
    """
    resolved = resolve_names(options.env, options.mapping)
    overrides = collect_overrides(resolved, options.overrides, options.env_overrides)
    entries = [entry for entry in resolved.values() if only is None or entry.short_name in only]
    fetched = _fetch(entries, overrides, options)
    values: dict[str, Any] = {}
    failures: dict[InvalidValue, None] = {}

    def convert(entry: ResolvedEntry, item: ReportEntry, data_type: str, work: Callable[[], Any]) -> ReportEntry:
        """Convert the value, or record why it can't be."""
        override = overrides.get(entry.short_name)
        item = {**item, "status": "override" if override else "found", "data_type": data_type}
        if override:
            item["override_source"] = override.source
        try:
            values[entry.short_name] = work()
        except ConversionError as error:
            reason = str(error)
            if override:
                reason += f" (override from {'env variable' if override.source == 'env' else 'code'})"
            failures[InvalidValue(entry.name, data_type, reason)] = None
            item.update(status="invalid", reason=reason)
        return item

    def report_secret(entry: ResolvedEntry) -> ReportEntry:
        item = {"short_name": entry.short_name, "name": entry.name, "source": "secrets-manager"}
        override = overrides.get(entry.short_name)
        text = override.text if override else fetched.texts.get(entry.name)
        if text is None:
            reason = fetched.unavailable.get(entry.name, "offline, and no override")
            return {**item, "status": "unavailable", "reason": reason}
        data_type = entry.data_type or "json"
        return convert(entry, item, data_type, partial(convert_secret, text, data_type, entry.required_keys))

    def report_parameter(entry: ResolvedEntry) -> ReportEntry:
        item = {"short_name": entry.short_name, "name": entry.name}
        override = overrides.get(entry.short_name)
        parameter = fetched.parameters.get(entry.name)
        if override:
            text = override.text
        elif parameter:
            text = parameter["Value"]
        else:
            return {**item, "status": "default" if entry.has_default else "missing" if entry.required else "absent"}

        ssm_data_type = fetched.data_type(entry.name)
        # Offline and real runs would convert differently
        if entry.data_type and ssm_data_type and entry.data_type != ssm_data_type:
            item["declared_data_type"] = entry.data_type
        data_type = ssm_data_type or entry.data_type or "text"
        return convert(entry, item, data_type, partial(convert_value, text, data_type))

    report = [report_secret(entry) if entry.group == "secrets" else report_parameter(entry) for entry in entries]
    return Inspection(entries, report, values, list(failures))


def load_snapshot(options: FetchOptions, only: Collection[str] | None = None) -> Snapshot:
    """Fetch, check and convert. Raises ParametersNotFoundError, SecretsUnavailableError or InvalidValueError."""
    inspection = inspect_parameters(options, only)
    report = inspection.report

    missing = dict.fromkeys(item["name"] for item in report if item["status"] == "missing")
    if missing:
        raise ParametersNotFoundError(list(missing))
    unavailable = {item["name"]: item["reason"] for item in report if item["status"] == "unavailable"}
    if unavailable:
        raise SecretsUnavailableError([UnavailableSecret(name, reason) for name, reason in unavailable.items()])
    if inspection.failures:
        raise InvalidValueError(inspection.failures)

    snapshot = Snapshot()
    for entry, item in zip(inspection.entries, report, strict=True):
        short_name, status = entry.short_name, item["status"]
        if status == "absent":
            snapshot.absent.append(short_name)
        elif status == "default":
            snapshot.values[short_name] = Secret(freeze(entry.default))
            snapshot.defaulted.append(short_name)
        else:
            snapshot.values[short_name] = Secret(inspection.values[short_name])
            if status == "override":
                snapshot.overridden.append(short_name)
        if "declared_data_type" in item:
            snapshot.data_type_mismatches.append(
                f"{short_name} (mapping: {item['declared_data_type']}, SSM: {item['data_type']})"
            )
    return snapshot

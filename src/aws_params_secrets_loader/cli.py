"""``aws-params-secrets-loader check`` verifies, before a deploy, that every parameter and secret in a mapping exists
and has a valid value. It prints names, paths and data types, never values."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .aws.client import AwsClients
from .logger import SafeLogger
from .snapshot import FetchOptions, ReportEntry, inspect_parameters

USAGE = """Usage: aws-params-secrets-loader check --env <env> --mapping <file> [options]

Checks that every parameter and secret in the mapping exists and has a valid value.
Prints names and data types only, never values.

Options:
  --env <env>          Environment, the first segment of every path (e.g. prod)
  --mapping <file>     Python file with the mapping in PARAMETERS (or <file>:<VARIABLE>), or a .json file
  --region <region>    AWS region (default: AWS_DEFAULT_REGION or the profile's region)
  --profile <profile>  AWS profile from ~/.aws (default: AWS_PROFILE)
  --strict             Also fail when a parameter that isn't required is not in SSM
                       (one with a default is still fine)
  --json               Print the report as JSON
  -h, --help           Show this help

Exit codes: 0 all good, 1 problems found or AWS error, 2 wrong usage.
Parameters are optional unless the mapping marks them "required": True. Secrets are always required."""

_PROBLEMS = ("missing", "unavailable", "invalid")


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        raise _UsageError(message)


def _parse(argv: Sequence[str]) -> argparse.Namespace:
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("command", nargs="?")
    for option in ("--env", "--mapping", "--region", "--profile"):
        parser.add_argument(option)
    for flag in ("--strict", "--json"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("-h", "--help", action="store_true")
    return parser.parse_args(argv)


def _load_mapping(location: str) -> Any:
    file, separator, variable = location.rpartition(":")
    if not separator or not variable.isidentifier() or Path(location).is_file():
        file, variable = location, "PARAMETERS"
    path = Path(file).resolve()
    if path.suffix == ".json":
        return json.loads(path.read_text(encoding="utf-8"))
    spec = importlib.util.spec_from_file_location("_aws_params_secrets_loader_mapping", path)
    if spec is None or spec.loader is None or not path.is_file():
        raise ValueError(f"Can't read the mapping {file}: expected an existing .py or .json file")
    # So the mapping can import modules from its own folder and from where the command runs
    sys.path[:0] = [str(path.parent), os.getcwd()]
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, variable):
        raise ValueError(f"{file} has no variable {variable}: use --mapping {file}:<VARIABLE>")
    return getattr(module, variable)


def _is_problem(entry: ReportEntry, strict: bool) -> bool:
    """A declared data_type that SSM disagrees with is always a problem."""
    return "declared_data_type" in entry or entry["status"] in _PROBLEMS or (strict and entry["status"] == "absent")


def _describe(entry: ReportEntry) -> str:
    data_type = entry.get("data_type")
    if "declared_data_type" in entry:
        return f'{data_type}, but the mapping says data_type "{entry["declared_data_type"]}"'
    return {
        "found": f"secret, {data_type}" if "source" in entry else str(data_type),
        "override": f"{data_type}, local override",
        "default": "not in SSM, default used",
        "absent": "not in SSM, not set",
        "missing": "NOT FOUND",
        "unavailable": f"SECRET UNAVAILABLE: {entry.get('reason')}",
        "invalid": f"INVALID {data_type}: {entry.get('reason')}",
    }[entry["status"]]


def _format_table(report: list[ReportEntry], strict: bool) -> str:
    short_width = max(len(entry["short_name"]) for entry in report)
    name_width = max(len(entry["name"]) for entry in report)
    lines = []
    for entry in report:
        symbol = "✖" if _is_problem(entry, strict) else "•" if entry["status"] in ("default", "absent") else "✔"
        names = f"{entry['short_name']:<{short_width}}  {entry['name']:<{name_width}}"
        lines.append(f"{symbol} {names}  {_describe(entry)}")
    return "\n".join(lines)


def _summarize(report: list[ReportEntry], strict: bool) -> str:
    statuses = [entry["status"] for entry in report]
    problems = sum(_is_problem(entry, strict) for entry in report)
    counts = [("using default", statuses.count("default")), ("not set", statuses.count("absent"))]
    counts.append(("problem(s)", problems))
    parts = [f"{statuses.count('found')} found", *(f"{count} {label}" for label, count in counts if count)]
    return f"{'✖' if problems else '✔'} {len(report)} parameter(s): {', '.join(parts)}"


def run(
    argv: Sequence[str],
    *,
    client: Any = None,
    secrets_client: Any = None,
    out: Callable[[str], object] = print,
    err: Callable[[str], object] = lambda line: print(line, file=sys.stderr),
) -> int:
    """Run the command and return its exit code. The clients and outputs can be replaced in tests."""
    try:
        args = _parse(argv)
    except _UsageError as error:
        err(f"{error}\n\n{USAGE}")
        return 2
    if args.help:
        out(USAGE)
        return 0
    if args.command != "check" or not args.env or not args.mapping:
        err(USAGE)
        return 2

    try:
        config = {"region_name": args.region, "profile_name": args.profile}
        created = AwsClients(client_config={key: value for key, value in config.items() if value})
        given = {"ssm": client, "secretsmanager": secrets_client}
        silent = SafeLogger(False)
        report = inspect_parameters(
            FetchOptions(
                env=args.env,
                mapping=_load_mapping(args.mapping),
                get_client=lambda service: given[service] or created.get(service, silent),
                logger=silent,
            )
        ).report
    except Exception as error:
        # Mapping errors, credentials, permissions, network: messages never contain values
        err(f"✖ {error}")
        return 1

    if args.json:
        out(json.dumps(report, indent=2))
    else:
        out(f"{_format_table(report, args.strict)}\n\n{_summarize(report, args.strict)}")
    return 1 if any(_is_problem(entry, args.strict) for entry in report) else 0


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")  # type: ignore[union-attr] # Consoles that can't print ✔
    sys.exit(run(sys.argv[1:]))

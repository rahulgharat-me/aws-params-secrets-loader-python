import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import FakeSecrets, FakeSsm

from aws_params_secrets_loader.cli import run

FIXTURE = str(Path(__file__).parent / "fixtures" / "parameters.py")
GOOD = {"/prod/shared/db-host": "db.internal", "/prod/billing/max-retries": ("3", "integer")}


def check(*args, data=None, secrets=None, mapping=FIXTURE):
    return cli("check", "--env", "prod", "--mapping", mapping, *args, data=data, secrets=secrets)


def cli(*args, data=None, secrets=None):
    out, err = [], []
    ssm = FakeSsm(GOOD if data is None else data)
    code = run(args, client=ssm, secrets_client=FakeSecrets(secrets or {}), out=out.append, err=err.append)
    return code, "\n".join(out), "\n".join(err)


def test_passes_when_every_required_parameter_is_valid():
    code, out, _ = check()
    assert code == 0
    lines = [" ".join(line.split()) for line in out.splitlines()]
    assert lines == [
        "✔ db-host /prod/shared/db-host text",
        "✔ max-retries /prod/billing/max-retries integer",
        "• timeout /prod/billing/timeout not in SSM, default used",
        "• beta /prod/billing/beta not in SSM, not set",
        "",
        "✔ 4 parameter(s): 2 found, 1 using default, 1 not set",
    ]


def test_fails_listing_every_problem_never_values():
    code, out, _ = check(data={"/prod/billing/max-retries": ("secret-ish", "integer")})
    assert code == 1
    assert "NOT FOUND" in out
    assert "INVALID integer: not a valid 32-bit integer" in out
    assert "2 problem(s)" in out
    assert "secret-ish" not in out


def test_strict_fails_on_unset_parameters():
    code, out, _ = check("--strict")
    assert code == 1
    assert "✖ beta" in out
    assert "• timeout" in out


def test_fails_when_the_data_type_differs():
    code, out, _ = check(mapping=f"{FIXTURE}:TYPED", data={"/prod/billing/max-retries": "3"})
    assert code == 1
    assert 'text, but the mapping says data_type "integer"' in out


def test_checks_secrets():
    denied = {"ErrorCode": "AccessDeniedException", "Message": "not authorized"}
    code, out, _ = check(mapping=f"{FIXTURE}:SECRETS", secrets={"/prod/mysql/app": "hidden", "/prod/stripe": denied})
    assert code == 1
    assert "INVALID json: " in out
    assert "SECRET UNAVAILABLE: AccessDeniedException: not authorized" in out
    assert "SECRET UNAVAILABLE: not found" in out
    assert "hidden" not in out
    good = {"/prod/mysql/app": "{}", "/prod/stripe": "x", "/prod/gone": "{}"}
    code, out, _ = check(mapping=f"{FIXTURE}:SECRETS", secrets=good)
    assert code == 0
    assert "secret, json" in out


def test_json_output_and_json_mapping():
    code, out, _ = check("--json", mapping=FIXTURE.replace(".py", ".json"))
    assert code == 0
    assert json.loads(out) == [
        {"short_name": "db-host", "name": "/prod/shared/db-host", "status": "found", "data_type": "text"}
    ]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--env", "bad/env", "--mapping", FIXTURE), "Invalid env"),
        (("--env", "prod", "--mapping", f"{FIXTURE}:NOPE"), "no variable NOPE"),
        (("--env", "prod", "--mapping", "nope.py"), "expected an existing"),
    ],
)
def test_mapping_errors_exit_with_1(args, message):
    code, _, err = cli("check", *args)
    assert code == 1
    assert message in err


@pytest.mark.parametrize(
    "args", [(), ("check",), ("check", "--env", "a"), ("x", "--env", "a", "--mapping", "b"), ("--no",)]
)
def test_wrong_usage_exits_with_2(args):
    code, _, err = cli(*args)
    assert code == 2
    assert "Usage: aws-params-secrets-loader check" in err


def test_runs_as_a_module():
    result = subprocess.run(
        [sys.executable, "-m", "aws_params_secrets_loader", "--help"], capture_output=True, text=True
    )
    assert result.returncode == 0
    assert "Usage: aws-params-secrets-loader check" in result.stdout

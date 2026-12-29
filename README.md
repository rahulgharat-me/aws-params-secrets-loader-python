# aws-params-secrets-loader

Load your app's configuration and secrets from **AWS Systems Manager (SSM) Parameter Store** and **AWS Secrets Manager** once at startup, then read any value, anywhere in your code, by a short name. Works with Flask, FastAPI, Django and plain scripts.

```python
load_parameters(env="prod", parameters=PARAMETERS)  # once, at startup
host = get_parameter("db-host").reveal()  # anywhere
```

- **Fails fast at startup.** The whole mapping is checked before AWS is called. Every missing required parameter or badly typed value is reported in one error, so a broken deploy stops immediately.
- **One way to read everything.** SSM parameters and Secrets Manager secrets share one mapping and one `get_parameter`.
- **Regular and async.** Use `load_parameters` in Flask and `load_parameters_async` in FastAPI. A slow AWS call never blocks the event loop.
- **Typed values.** Values come back as `bool`, `int`, `float`, dicts, lists or strings, following each parameter's SSM data type.
- **Hard to leak.** Every value is wrapped in a `Secret` that prints as `****`. Logs and errors contain names, never values.
- **Refresh without downtime.** New values are downloaded first and swapped in at once. If anything fails, the previous values stay.
- **Local overrides and offline mode.** Replace values during development, or run with no AWS at all.
- **Pre-deploy check.** `aws-params-secrets-loader check` finds a missing parameter in CI, before the release does.

## Contents

1. [Requirements and install](#requirements-and-install)
2. [Quick start](#quick-start)
3. [Flask](#flask)
4. [FastAPI](#fastapi)
5. [The parameters mapping](#the-parameters-mapping)
6. [Secrets Manager](#secrets-manager)
7. [Reading values](#reading-values)
8. [Data types](#data-types)
9. [How loading works](#how-loading-works)
10. [Refreshing values](#refreshing-values)
11. [Local overrides and offline mode](#local-overrides-and-offline-mode)
12. [AWS credentials and region](#aws-credentials-and-region)
13. [API reference](#api-reference)
14. [Checking parameters before a deploy](#checking-parameters-before-a-deploy)
15. [IAM permissions](#iam-permissions)
16. [Logging](#logging)
17. [Errors and troubleshooting](#errors-and-troubleshooting)
18. [Testing your app](#testing-your-app)
19. [Limits, timeouts and security](#limits-timeouts-and-security)
20. [Coming from the Node.js package](#coming-from-the-nodejs-package)
21. [Development](#development)

## Requirements and install

Python 3.10 or later. `boto3` 1.34 or later is installed with the package.

```sh
pip install aws-params-secrets-loader
```

## Quick start

### 1. Create the parameters in AWS

Here the environment is `dev` and the app is called `billing`:

```sh
# Shared by several apps: /<env>/shared/...
aws ssm put-parameter --name /dev/shared/mysql-host --type String --value "db.internal"

# This app only: /<env>/<app_prefix>/...
aws ssm put-parameter --name /dev/billing/max-retries --type String --data-type integer --value "3"

# Anywhere else under the environment: /<env>/...
aws ssm put-parameter --name /dev/integrations/stripe-key --type SecureString --value "sk_test_123"

# A secret in Secrets Manager. The name starts with a slash
aws secretsmanager create-secret --name /dev/mysql/billing --secret-string '{"username":"app","password":"s3cr3t"}'
```

### 2. Describe which parameters your app reads

List every parameter in one file, each under a **short name** your code will use:

```python
# parameters.py
PARAMETERS = {
    "app_prefix": "billing",
    "shared": {
        "mysql-host": {"name": "mysql-host", "required": True},  # /<env>/shared/mysql-host
    },
    "app": {
        "max-retries": {"name": "max-retries", "default": 3},  # /<env>/billing/max-retries
    },
    "custom": {
        "stripe-key": {"name": "integrations/stripe-key", "required": True},  # /<env>/integrations/stripe-key
    },
    "secrets": {
        "mysql-db": {"name": "mysql/billing"},  # /<env>/mysql/billing in Secrets Manager
    },
}
```

### 3. Load once at startup, read anywhere

```python
# main.py
import os
import sys

from aws_params_secrets_loader import get_parameter, load_parameters
from parameters import PARAMETERS

try:
    load_parameters(env=os.environ["APP_ENV"], parameters=PARAMETERS)
except Exception as error:
    sys.exit(f"Startup failed: {error}")

retries = get_parameter("max-retries").reveal()  # 3, an int
password = get_parameter("mysql-db").reveal()["password"]
```

```sh
APP_ENV=dev AWS_PROFILE=my-profile AWS_REGION=us-east-1 python main.py
```

Code that needs a value must run **after** loading. Create things like database pools inside a function, not at the top of a module that is imported earlier.

## Flask

Load before creating the app, so it never starts with missing config:

```python
# app.py
import os

import requests
from aws_params_secrets_loader import get_parameter, load_parameters, refresh_parameters
from flask import Flask
from parameters import PARAMETERS


def call_api():
    key = get_parameter("api-key").reveal()  # read on every call
    return requests.get("https://api.example.com/orders", headers={"Authorization": f"Bearer {key}"}, timeout=10)


def create_app():
    load_parameters(env=os.environ["APP_ENV"], parameters=PARAMETERS, refresh_interval=300)
    app = Flask(__name__)

    @app.get("/orders")
    def orders():
        response = call_api()
        if response.status_code == 401:  # the key was rotated
            refresh_parameters("api-key")
            response = call_api()  # one retry only
        return response.json()

    return app
```

```sh
gunicorn "app:create_app()"
```

**With `gunicorn --preload`**, the values are loaded once in the main process and every worker gets them. Background refresh restarts by itself in each worker, and each worker opens its own AWS connections. If you pass your own `client`, it is shared as it is, so prefer `client_config` with `--preload`.

## FastAPI

Load in the app's `lifespan`, and use the `_async` functions, which don't block the event loop:

```python
# app.py
import os
from contextlib import asynccontextmanager

import httpx
from aws_params_secrets_loader import get_parameter, load_parameters_async, refresh_parameters_async
from fastapi import FastAPI
from parameters import PARAMETERS


@asynccontextmanager
async def lifespan(app: FastAPI):
    await load_parameters_async(env=os.environ["APP_ENV"], parameters=PARAMETERS, refresh_interval=300)
    yield


app = FastAPI(lifespan=lifespan)


async def call_api():
    key = get_parameter("api-key").reveal()  # never waits, so it has no async version
    async with httpx.AsyncClient() as client:
        return await client.get("https://api.example.com/orders", headers={"Authorization": f"Bearer {key}"})


@app.get("/orders")
async def orders():
    response = await call_api()
    if response.status_code == 401:  # the key was rotated
        await refresh_parameters_async("api-key")
        response = await call_api()  # one retry only
    return response.json()
```

| Where | Load | Refresh | Read |
|---|---|---|---|
| Flask, Django, scripts, FastAPI `def` endpoints | `load_parameters` | `refresh_parameters` | `get_parameter` |
| `async def` code | `await load_parameters_async` | `await refresh_parameters_async` | `get_parameter` |

Both kinds use the same store. Calling `refresh_parameters()` inside `async def` stops every other request until AWS answers, so use the async one there.

## The parameters mapping

The group a parameter is in decides its full name:

| Group | You write | Full name (`env="prod"`, `app_prefix="billing"`) | Use it for |
|---|---|---|---|
| `shared` | `"mysql-host"` | `/prod/shared/mysql-host` | Values several apps read |
| `app` | `"max-retries"` | `/prod/billing/max-retries` | Values only this app reads |
| `custom` | `"integrations/stripe-key"` | `/prod/integrations/stripe-key` | Any other path under the environment |
| `secrets` | `"mysql/billing"` | `/prod/mysql/billing` in Secrets Manager | Secrets |

An entry is the name alone, or a dict with options:

| Entry | In SSM | Missing from SSM |
|---|---|---|
| `"name"` or `{"name": "name"}` | its value | `.reveal()` gives `None`; `has_parameter()` is `False` |
| `{"name": "name", "required": True}` | its value | **loading fails** |
| `{"name": "name", "default": 30}` | its value | `30`; `has_parameter()` is `True` |

- **Parameters are optional unless marked required.** Mark connection settings and keys required, or a typo in a name gives `None` instead of failing at startup.
- A default is used as written, so write `30`, not `"30"`.
- Optional only means the parameter may be **missing**. If it exists with an invalid value, loading still fails.
- `data_type` is for [overrides in offline mode](#offline-mode).

**Rules**, all checked before AWS is called and reported together:

- Short names must be unique across all groups. Two short names may point to the same SSM name, which is fetched once.
- Only the keys and options shown here are allowed, so a typo such as `"requred"` is caught.
- `env` and `app_prefix` may use letters, digits, `_`, `.` and `-`. Names may also use `/`, and secret names `+`, `=` and `@`.
- Names must not contain `//` or end with `/`, and only `custom` names may start with `/`.

For help from your editor and type checker, annotate the mapping:

```python
from aws_params_secrets_loader import ParameterMapping

PARAMETERS: ParameterMapping = {...}
```

### One JSON file for Python and Node.js

The mapping can be a JSON file, shared with apps that use the [Node.js package](#coming-from-the-nodejs-package) 1.1.0 or later:

```json
{
  "app-prefix": "billing",
  "shared": { "mysql-host": { "name": "mysql-host", "required": true } },
  "app": { "port": { "name": "port", "data-type": "integer" } },
  "secrets": { "mysql-db": { "name": "mysql/billing", "required-keys": ["username", "password"] } }
}
```

```python
import json
from pathlib import Path

PARAMETERS = json.loads(Path(__file__).with_name("parameters.json").read_text())
```

```js
const parameters = require("./parameters.json"); // Node.js
```

`app-prefix`, `data-type` and `required-keys` are the same as `app_prefix`, `data_type` and `required_keys`. The Node.js names (`appPrefix`, `dataType`, `requiredKeys`) work too. Giving one option in two spellings is an error.

The check command reads the file as well: `--mapping parameters.json`. JSON can't hold comments, and an unknown key such as `"_comment"` is rejected.

## Secrets Manager

Add **one entry per secret**. You get its JSON object, with the keys exactly as stored:

```python
"secrets": {
    "mysql-db": {"name": "mysql/billing", "required_keys": ["username", "password"]},
    "stripe-key": {"name": "stripe/key", "data_type": "text"},  # plain text, not JSON
}
```

```python
mysql = get_parameter("mysql-db").reveal()
mysql["username"], mysql["password"]
```

- **Every secret is required.** If one is missing or access is denied, loading fails with an error listing every such secret and the reason.
- **Names start with a slash.** To Secrets Manager, `/prod/mysql/billing` and `prod/mysql/billing` are different secrets. Create yours with the slash.
- **`required_keys`** stops the startup when a key is missing or `null`. Without it, a missing key is an ordinary `KeyError` when your code reads it. Secrets that AWS creates for RDS use `username`, not `user`.
- Anything that isn't a JSON object fails the load, unless you set `"data_type": "text"`. Binary secrets are not supported.

## Reading values

`get_parameter(short_name)` returns a `Secret`. Call `.reveal()` where the value is used, and never log the result:

```python
password = get_parameter("stripe-key")

print(password)  # ****
f"{password}"  # '****'
repr(password)  # 'Secret(****)'
password.reveal()  # 'sk_test_123'
```

- `json.dumps` and `pickle` **raise an error** for a `Secret`, so it can't be sent anywhere by accident.
- Reading before loading has finished, or a short name that isn't in the mapping, raises an error instead of giving `None`.
- Dicts and lists from JSON are **read-only**, so no module can change shared config. They work with `json.dumps` and `**` like normal ones. To change one, copy it first with `copy.deepcopy(value)`.

## Data types

SSM returns every value as text. It is converted by the parameter's data type, set with `--data-type` when you create it:

| SSM data type | Python value | Accepted |
|---|---|---|
| `boolean` | `bool` | `true`, `True`, `TRUE`, `1`, `false`, `False`, `FALSE`, `0` |
| `integer` | `int` | 32-bit, without leading zeros or `+` |
| `float` | `float` | Any finite number, such as `1.5` or `1e3` |
| `json` | dict, list, `str`, number, `bool` or `None` | Valid JSON |
| everything else (`text`, `url`, `jsonc`, `binary`, `aws:account:id`, ...) | `str` | Unchanged |

If a value doesn't match, loading fails and names every bad parameter, never its value:

```
Parameter values don't match their data type:
  /prod/billing/max-retries (integer): not a valid 32-bit integer
```

## How loading works

- **Once.** Later calls, and calls made while it is running, share the first result, so AWS is called once.
- **All or nothing.** If anything is missing or invalid, nothing is loaded. The next call tries again.
- **Same arguments.** Calling again with another `env`, or a different mapping object, raises `LoadConflictError`. Import the mapping from one module so every caller passes the same object.

## Refreshing values

A refresh **downloads first, then replaces the values in one step**. Reads keep giving the previous values meanwhile, and if anything fails those values stay and the error is raised.

```python
refresh_parameters()  # everything
refresh_parameters("api-key")  # one value, for example after a 401
refresh_parameters(["mysql-user", "mysql-password"])  # values that belong together
```

- Calls at the same time share one request, so many 401s at once call AWS once.
- Names refreshed less than **5 seconds** ago are not fetched again, and the call succeeds. This stops a key that is really wrong from using up your account's SSM quota. A failed refresh can be retried at once, and a full refresh is never skipped.
- **Retry only once** after a 401, as in the [Flask](#flask) and [FastAPI](#fastapi) examples.

### In the background

Off by default. Pass `refresh_interval`, in **seconds** (from `1` to `2147483`):

```python
load_parameters(env="prod", parameters=PARAMETERS, refresh_interval=300)  # every 5 minutes
```

A failed background refresh logs a warning, keeps the previous values and tries again next time. It never stops your app from exiting. `stop_parameter_refresh()` turns it off.

Every process refreshes on its own, and the SSM quota is shared by the whole account and region, so every few minutes is plenty.

### Reacting to a change with `on_change`

A database pool created with the old password keeps using it. `on_change` tells you what changed, so you can rebuild it:

```python
def on_change(changed: list[str]) -> None:
    global pool
    if "mysql-db" in changed:
        old, pool = pool, create_pool()  # reads the new password with get_parameter()
        old.close()


load_parameters(env="prod", parameters=PARAMETERS, refresh_interval=300, on_change=on_change)
```

- It is called after any refresh that changed a value, not for the first load. The refresh call waits for it.
- If it raises, the error is logged and the new values stay.
- It runs in a **background thread**. With `load_parameters_async` it can be an `async def` function, which runs in your app's event loop: use that for async pools such as `asyncpg`.

### Health checks

```python
@app.get("/health")
def health():
    failures = get_refresh_status().consecutive_failures
    return {"consecutive_failures": failures}, 503 if failures >= 3 else 200  # Flask
```

`get_refresh_status()` has `last_success_at` and `last_failure_at` (`datetime` in UTC, or `None`), `consecutive_failures` and `last_error`. It covers loads and full refreshes, not refreshes by name. Don't return `last_error` from a public endpoint: it can contain AWS account IDs.

## Local overrides and offline mode

Overrides replace what AWS holds, for example to use a local database. They are off unless you pass them:

```python
load_parameters(env="dev", parameters=PARAMETERS, overrides={"mysql-host": "localhost"})
```

Or from environment variables, named `CONFIG_OVERRIDE_` plus the short name in upper case:

```python
load_parameters(env="dev", parameters=PARAMETERS, env_overrides=True)  # or your own prefix: "MYAPP_"
```

```sh
CONFIG_OVERRIDE_MYSQL_HOST=localhost CONFIG_OVERRIDE_MAX_RETRIES=5 python main.py
```

- An override is converted and checked by the parameter's **data type in SSM**, like the real value. The real value is never decrypted.
- An override for a secret replaces the whole secret: a dict in code, or JSON in the variable.
- Overrides in code win over environment variables.
- Every load and refresh logs a **warning** naming the overridden parameters, so one can't reach production unnoticed.

### Offline mode

`offline=True` makes no AWS calls and needs no credentials. Values come only from overrides and defaults:

```python
load_parameters(env="dev", parameters=PARAMETERS, offline=True, env_overrides=True)
```

SSM can't be asked for data types, so add `data_type` to entries whose override should be converted: `{"name": "port", "data_type": "integer"}`. Without it an override stays a string. Required parameters and secrets need an override.

Online, SSM's data type always wins. If the mapping's differs, loading logs a warning and the [check command](#checking-parameters-before-a-deploy) fails.

## AWS credentials and region

The package creates standard boto3 clients, so **every boto3 credential method works** with no code: environment variables, `AWS_PROFILE`, SSO, and IAM roles on Lambda, ECS, EKS and EC2.

To set them in code, pass `client_config`. It takes the arguments of `boto3.client()`, plus `profile_name`:

```python
load_parameters(env="prod", parameters=PARAMETERS, client_config={"region_name": "ap-south-1"})
load_parameters(env="dev", parameters=PARAMETERS, client_config={"profile_name": "my-profile"})
load_parameters(env="dev", parameters=PARAMETERS, client_config={"endpoint_url": "http://localhost:4566"})  # LocalStack
```

Or pass your own clients, for example to read from another account with an assumed role:

```python
load_parameters(
    env="prod",
    parameters=PARAMETERS,
    client=session.client("ssm"),
    secrets_client=session.client("secretsmanager"),  # only if the mapping has secrets
)
```

The region is the first of: `region_name`, `AWS_DEFAULT_REGION`, `AWS_REGION`, the profile's region.

**Never put access keys in source code.** Prefer roles, SSO and profiles.

## API reference

| Function | Description |
|---|---|
| `load_parameters(**options)` | Fetch, check and convert everything. |
| `await load_parameters_async(**options)` | The same, for async code. |
| `get_parameter(short_name)` | The value, as a `Secret`. |
| `has_parameter(short_name)` | Whether it has a value. |
| `refresh_parameters(names=None)` | Download again. `names`: a short name, a list of them, or nothing for all. |
| `await refresh_parameters_async(names=None)` | The same, for async code. |
| `stop_parameter_refresh()` | Stop background refreshes. |
| `get_refresh_status()` | See [Health checks](#health-checks). |
| `create_parameter_store(...)` | An independent store, see below. |

**Load options**, all passed by name:

| Option | Default | Description |
|---|---|---|
| `env` | required | First part of every path, such as `"prod"` |
| `parameters` | required | [The mapping](#the-parameters-mapping) |
| `refresh_interval` | off | Seconds between [background refreshes](#in-the-background) |
| `on_change` | none | Called with the names that [changed](#reacting-to-a-change-with-on_change) |
| `overrides`, `env_overrides` | none | [Local overrides](#local-overrides-and-offline-mode) |
| `offline` | `False` | [No AWS calls](#offline-mode) |
| `client`, `client_config`, `secrets_client` | created for you | [AWS settings](#aws-credentials-and-region) |

### Several stores in one process

```python
store = create_parameter_store(
    client_config={"region_name": "eu-west-1"},  # or client and secrets_client
    logger=False,  # see Logging
    max_concurrency=5,  # requests at once per service, default 10
)
store.load(env="prod", parameters=OTHER_PARAMETERS)
store.get("name").reveal()
```

A store has `load`, `load_async`, `refresh`, `refresh_async`, `get`, `has`, `stop` and `refresh_status`, which work like the functions above, plus `keys()` (short names that have a value), `is_loaded()` and `clear()` (forget everything, mainly for tests). Stores are safe to use from several threads.

## Checking parameters before a deploy

Checks a mapping against AWS without starting your app:

```sh
aws-params-secrets-loader check --env prod --mapping parameters.py
```

```
✔ mysql-host   /prod/shared/mysql-host         hostname
✔ mysql-db     /prod/mysql/billing             secret, json
• max-retries  /prod/billing/max-retries       not in SSM, default used
✖ stripe-key   /prod/integrations/stripe-key   NOT FOUND

✖ 4 parameter(s): 2 found, 1 using default, 1 problem(s)
```

It prints names and data types, **never values**.

| Option | Description |
|---|---|
| `--env` | Environment. Required. |
| `--mapping` | A Python file with the mapping in `PARAMETERS`, or `file.py:VARIABLE`, or a `.json` file. Required. The Python file is run. |
| `--region`, `--profile` | AWS region and profile |
| `--strict` | Also fail when an optional parameter without a default is not in SSM |
| `--json` | Print the report as JSON |

**Exit codes:** `0` all good, `1` something is wrong or AWS failed, `2` wrong options. For example, in GitHub Actions:

```yaml
- run: aws-params-secrets-loader check --env prod --mapping parameters.py
```

## IAM permissions

Replace the region, account ID and paths, and leave out the secrets statements if you have none:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadConfig",
      "Effect": "Allow",
      "Action": "ssm:GetParameters",
      "Resource": [
        "arn:aws:ssm:us-east-1:123456789012:parameter/prod/shared/*",
        "arn:aws:ssm:us-east-1:123456789012:parameter/prod/billing/*",
        "arn:aws:ssm:us-east-1:123456789012:parameter/prod/integrations/*"
      ]
    },
    {
      "Sid": "BatchReadSecrets",
      "Effect": "Allow",
      "Action": "secretsmanager:BatchGetSecretValue",
      "Resource": "*"
    },
    {
      "Sid": "ReadSecrets",
      "Effect": "Allow",
      "Action": "secretsmanager:GetSecretValue",
      "Resource": "arn:aws:secretsmanager:us-east-1:123456789012:secret:/prod/mysql/billing-*"
    }
  ]
}
```

- `BatchGetSecretValue` on `*` gives no access by itself: each secret also needs `GetSecretValue`.
- The ending `-*` is needed because AWS adds random characters to every secret's ARN.
- SecureStrings and secrets encrypted with your own KMS key also need `kms:Decrypt` on that key.
- Give each environment's role only its own paths, so a dev deploy can never read prod secrets.

## Logging

Messages go to the standard `logging` logger `aws_params_secrets_loader`. They contain names, never values:

```
INFO    [aws-params-secrets-loader] Loaded 12 parameter(s): mysql-host, ...; defaults used: max-retries; not set: beta
INFO    [aws-params-secrets-loader] Refreshed 1 parameter(s): api-key
WARNING [aws-params-secrets-loader] Background refresh failed, keeping the previous values: ...
WARNING [aws-params-secrets-loader] Using local overrides instead of SSM for: mysql-host
WARNING [aws-params-secrets-loader] Throttled on GetParameters: Rate exceeded
ERROR   [aws-params-secrets-loader] on_change failed: ...
```

Python hides `INFO` messages until you turn them on, for example with `logging.basicConfig(level=logging.INFO)`.

`create_parameter_store(logger=...)` takes any object with `debug`, `info`, `warning` and `error` methods, or `False` for no logs. A logger that fails never stops your app.

## Errors and troubleshooting

Every error this package defines extends `AwsParamsSecretsLoaderError` and has a stable `code`:

| Class | `code` | Extra | Raised when |
|---|---|---|---|
| `InvalidMappingError` | `ERR_INVALID_MAPPING` | `problems` | The mapping or an override breaks a rule |
| `ParametersNotFoundError` | `ERR_PARAMETERS_NOT_FOUND` | `names` | Required parameters don't exist |
| `InvalidValueError` | `ERR_INVALID_VALUE` | `failures` (`name`, `data_type`, `reason`) | Values don't match their data type |
| `SecretsUnavailableError` | `ERR_SECRETS_UNAVAILABLE` | `failures` (`name`, `reason`) | Secrets are missing, denied or not text |
| `LoadConflictError` | `ERR_LOAD_CONFLICT` | | Loaded again with another `env` or mapping |
| `NotLoadedError` | `ERR_NOT_LOADED` | | A value is read before loading finished |
| `UnknownParameterError` | `ERR_UNKNOWN_PARAMETER` | `short_name` | The short name isn't in the mapping |

Invalid options raise `TypeError` or `ValueError`. AWS errors are the ones boto3 raises.

| Message | Fix |
|---|---|
| `Invalid env null` or `""` | The variable you read `env` from is not set |
| `Parameters not found: /prod/...` | Create them, or check the name, region and account |
| `not a JSON object` | Fix the secret's JSON, or set `"data_type": "text"` |
| `Unable to locate credentials` | See [AWS credentials](#aws-credentials-and-region); for SSO, run `aws sso login` |
| `You must specify a region` | Set `AWS_REGION` |
| `AccessDeniedException` | See [IAM permissions](#iam-permissions) |
| `TimeoutError`, `ConnectTimeoutError`, `ReadTimeoutError` | AWS didn't answer: often a private subnet without a NAT gateway or VPC endpoint |
| `in async code, use await refresh_parameters_async()` | With an `async` `on_change`, a regular refresh inside `async def` would wait forever |

Errors from a load or refresh have a short traceback on purpose: error trackers such as Sentry record local variables, and the frames left out hold real values.

## Testing your app

Use offline mode, with a new store in each test:

```python
from aws_params_secrets_loader import create_parameter_store


def test_reads_the_host():
    store = create_parameter_store(logger=False)
    store.load(
        env="test",
        parameters={"shared": {"mysql-host": {"name": "mysql-host", "required": True}}},
        offline=True,
        overrides={"mysql-host": "localhost"},
    )
    assert store.get("mysql-host").reveal() == "localhost"
```

## Limits, timeouts and security

- **Requests:** 10 parameters or 20 secrets per request, sent in parallel. 30 parameters take 3 requests.
- **Timeouts:** 5 seconds to connect and 5 to answer per attempt, at most 3 attempts, and 30 seconds in total per request. Change them with `client_config={"config": botocore.config.Config(read_timeout=2)}`. With your own `client`, only the 30 second limit applies.
- **Don't turn on botocore's `DEBUG` logs in production:** boto3 itself then logs full AWS responses, including decrypted values.
- `Secret` prevents accidental leaks. It can't stop code already running inside your process from reading a value.

## Coming from the Node.js package

This does the same job as [`@rahulbuilds/aws-params-secrets-loader`](https://www.npmjs.com/package/@rahulbuilds/aws-params-secrets-loader) 1.0.1. The AWS paths, rules, error codes and `CONFIG_OVERRIDE_*` variables are the same. The differences:

| | Node.js | Python |
|---|---|---|
| Names | `appPrefix`, `dataType`, `requiredKeys` | `app_prefix`, `data_type`, `required_keys`; both [can use](#one-json-file-for-python-and-nodejs) `app-prefix`, `data-type`, `required-keys` |
| Refresh interval | milliseconds | seconds |
| A value that isn't set | `undefined` | `None` |
| A `Secret` in JSON | `"****"` | raises `TypeError` |
| Default log output | `console` | `logging` |
| Secrets Manager | extra SDK package | included with `boto3` |
| `check --json` keys | `shortName` | `short_name` |

## Development

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install --upgrade pip
pip install -e . --group dev

ruff check . && ruff format --check . && mypy && pytest   # tests need no AWS
python -m build                                           # builds the package into dist/
```

| Path in `src/aws_params_secrets_loader/` | Responsibility |
|---|---|
| `__init__.py` | Public API and the process-wide store |
| `store.py` | Load once, serve values, refresh |
| `snapshot.py` | Fetch, check and convert; shared by the store and the CLI |
| `mapping.py`, `overrides.py`, `convert.py` | Names, local overrides, data types |
| `secret.py`, `errors.py`, `logger.py` | The `Secret` wrapper, errors, logging |
| `cli.py` | The `check` command |
| `aws/` | AWS clients, batched requests and the 30 second limit |

## License

MIT, see [LICENSE](LICENSE).

"""Fetches parameters from SSM and secrets from Secrets Manager in batches, with bounded concurrency."""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import Any

from ..constants import LOG_PREFIX, SECRETS_BATCH_SIZE, SSM_BATCH_SIZE
from ..logger import SafeLogger
from ..utils.threads import chunk, run_with_limit
from .send import send_with_deadline


def get_parameters_by_name(
    names: Sequence[str], *, client: Any, logger: SafeLogger, max_concurrency: int, with_decryption: bool = True
) -> dict[str, dict[str, Any]]:
    """Full name -> SSM parameter, for every name found. Pass ``with_decryption=False`` when only the data type
    is needed: the secret is then never downloaded in clear."""
    if not names:
        return {}
    batches = chunk(names, SSM_BATCH_SIZE)
    logger.debug(f"{LOG_PREFIX} Fetching {len(names)} parameter(s) in {len(batches)} request(s)")
    responses = run_with_limit(
        [
            partial(send_with_deadline, client.get_parameters, Names=list(batch), WithDecryption=with_decryption)
            for batch in batches
        ],
        max_concurrency,
    )
    return {parameter["Name"]: parameter for response in responses for parameter in response.get("Parameters", [])}


def _fetch_secrets_batch(client: Any, names: Sequence[str]) -> tuple[list[Any], list[Any]]:
    """Fetch one batch, following NextToken: AWS may split a large response."""
    secrets: list[Any] = []
    errors: list[Any] = []
    request: dict[str, Any] = {"SecretIdList": list(names)}
    while True:
        response = send_with_deadline(client.batch_get_secret_value, **request)
        secrets += response.get("SecretValues", [])
        errors += response.get("Errors", [])
        if not response.get("NextToken"):
            return secrets, errors
        request["NextToken"] = response["NextToken"]


def _describe_error(error: dict[str, str]) -> str:
    code = error.get("ErrorCode")
    return "not found" if code == "ResourceNotFoundException" else f"{code}: {error.get('Message')}"


def get_secrets_by_name(
    names: Sequence[str], *, client: Any, logger: SafeLogger, max_concurrency: int
) -> tuple[dict[str, str], dict[str, str]]:
    """``(texts, unavailable)``: full name -> secret text, and full name -> why there is none.
    Every name is in one of them."""
    batches = chunk(names, SECRETS_BATCH_SIZE)
    logger.debug(f"{LOG_PREFIX} Fetching {len(names)} secret(s) in {len(batches)} request(s)")
    responses = run_with_limit([partial(_fetch_secrets_batch, client, batch) for batch in batches], max_concurrency)

    texts: dict[str, str] = {}
    unavailable: dict[str, str] = {}
    for secrets, errors in responses:
        for secret in secrets:
            if isinstance(secret.get("SecretString"), str):
                texts[secret["Name"]] = secret["SecretString"]
            else:
                unavailable[secret["Name"]] = "it is a binary secret, only text is supported"
        for error in errors:
            unavailable[error["SecretId"]] = _describe_error(error)
    for name in names:
        if name not in texts:
            unavailable.setdefault(name, "not returned by Secrets Manager (missing, or access denied)")
    return texts, unavailable

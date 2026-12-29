"""Creates the AWS clients and logs throttling."""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from typing import Any

from ..constants import ATTEMPT_TIMEOUT, LOG_PREFIX, MAX_ATTEMPTS
from ..logger import SafeLogger


def create_client(service: str, client_config: Mapping[str, Any] | None = None) -> Any:
    """A boto3 client with this package's timeouts and retries, unless ``client_config["config"]`` changes them."""
    # Imported on first use: boto3 is slow to import and isn't needed offline
    import boto3
    from botocore.config import Config

    options = dict(client_config or {})
    defaults = Config(
        connect_timeout=ATTEMPT_TIMEOUT,
        read_timeout=ATTEMPT_TIMEOUT,
        retries={"total_max_attempts": MAX_ATTEMPTS, "mode": "adaptive"},
    )
    config = options.pop("config", None)
    # Its own session: boto3's default one isn't thread-safe
    session = boto3.Session(profile_name=options.pop("profile_name", None))
    # Other AWS SDKs read AWS_REGION, boto3 only AWS_DEFAULT_REGION. None: the profile's region
    if not options.get("region_name") and not os.environ.get("AWS_DEFAULT_REGION"):
        options["region_name"] = os.environ.get("AWS_REGION")
    return session.client(service, config=defaults.merge(config) if config else defaults, **options)


def add_throttle_logging(client: Any, service: str, logger: SafeLogger) -> None:
    """Log a warning on every throttled attempt. Clients without botocore events (test doubles) are skipped."""
    events = getattr(getattr(client, "meta", None), "events", None)
    if events is None:
        return

    def on_attempt(response: Any = None, operation: Any = None, **_: Any) -> None:
        parsed = response[1] if response else {}
        error = parsed.get("Error", {})
        status = parsed.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if error.get("Code") == "ThrottlingException" or status == 429:
            name = getattr(operation, "name", service)
            logger.warning(f"{LOG_PREFIX} Throttled on {name}: {error.get('Message')}")

    # The unique id makes registering again on the same client do nothing
    events.register(f"needs-retry.{service}", on_attempt, unique_id="aws-params-secrets-loader-throttle")


class AwsClients:
    """The clients a store uses: the app's own, or ones created on first use."""

    def __init__(self, client: Any = None, client_config: Mapping[str, Any] | None = None, secrets_client: Any = None):
        if client is not None and client_config is not None:
            raise TypeError("Pass either client or client_config, not both.")
        self.is_configured = not (client is None and client_config is None and secrets_client is None)
        self._given = {"ssm": client, "secretsmanager": secrets_client}
        self._config = client_config
        self.forget_created()

    def forget_created(self) -> None:
        """Drop created clients. A forked process must not share the parent's connections."""
        self._created: dict[str, Any] = {}
        self._lock = threading.Lock()

    def get(self, service: str, logger: SafeLogger) -> Any:
        client = self._given[service]
        if client is None:
            with self._lock:
                client = self._created.get(service)
                if client is None:
                    client = self._created[service] = create_client(service, self._config)
        add_throttle_logging(client, service, logger)
        return client

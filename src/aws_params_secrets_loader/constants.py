"""Fixed values used across the package: AWS service limits and package defaults."""

LOG_PREFIX = "[aws-params-secrets-loader]"

SSM_BATCH_SIZE = 10
"""Most names SSM accepts in one GetParameters request."""

SECRETS_BATCH_SIZE = 20
"""Most secrets Secrets Manager accepts in one BatchGetSecretValue request."""

SECRET_MAX_NAME_LENGTH = 512
SSM_MAX_NAME_LENGTH = 1011
SSM_MAX_DEPTH = 15

SECRET_DATA_TYPES = ("json", "text")

DEFAULT_MAX_CONCURRENCY = 10
"""Requests in flight per service. Stays under the SSM quota (40/second, shared per account and region)."""

MAX_ATTEMPTS = 3
ATTEMPT_TIMEOUT = 5
"""Seconds to connect, and to answer, per attempt. boto3's own default is 60."""

REQUEST_DEADLINE = 30.0
"""Longest one request may take in total, with every retry, in seconds."""

MIN_REFRESH_INTERVAL = 1
MAX_REFRESH_INTERVAL = 2147483
"""Seconds (about 24.8 days), the same range as the Node.js package."""

NAMED_REFRESH_GAP = 5.0
"""Seconds after a successful refresh by name before the same name is fetched again. An app that refreshes
on every 401 would otherwise spend the account-wide SSM quota when a key is really wrong."""

DEFAULT_ENV_OVERRIDE_PREFIX = "CONFIG_OVERRIDE_"

SSM_DATA_TYPES = (
    "text",
    "aws:ec2:image",
    "aws:ssm:integration",
    "aws:region",
    "aws:account:id",
    "boolean",
    "integer",
    "float",
    "binary",
    "hostname",
    "email",
    "ipv4-address",
    "ipv6-address",
    "url",
    "json",
    "jsonc",
)

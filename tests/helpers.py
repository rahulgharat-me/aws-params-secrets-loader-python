"""Stand-ins for the boto3 clients that serve values from memory."""

import threading


class FakeSsm:
    """Serves GetParameters from ``data``: full SSM name -> value, or (value, data type)."""

    def __init__(self, data, on_send=None):
        self.data = data
        self.on_send = on_send
        self.calls = []
        self.decrypted = []

    def get_parameters(self, Names, WithDecryption):
        self.calls.append(Names)
        self.decrypted.append(WithDecryption)
        found = []
        for name in Names:
            if name in self.data:
                value = self.data[name]
                value, data_type = value if isinstance(value, tuple) else (value, "text")
                found.append({"Name": name, "Value": value, "DataType": data_type})
        if self.on_send:
            self.on_send(Names)  # After reading the values, so a held response is an old one
        return {"Parameters": found, "InvalidParameters": [name for name in Names if name not in self.data]}


class FakeSecrets:
    """Serves BatchGetSecretValue from ``data``: full name -> text, a dict to fail with, bytes, or None to leave out."""

    def __init__(self, data, on_send=None, page_size=20):
        self.data = data
        self.on_send = on_send
        self.page_size = page_size
        self.calls = []

    def batch_get_secret_value(self, SecretIdList, NextToken="0"):
        self.calls.append(SecretIdList)
        if self.on_send:
            self.on_send(SecretIdList)
        start, end = int(NextToken), int(NextToken) + self.page_size
        response = {"SecretValues": [], "Errors": []}
        for name in SecretIdList[start:end]:
            missing = {"ErrorCode": "ResourceNotFoundException", "Message": "can't find"}
            secret = self.data.get(name, missing)
            if isinstance(secret, dict):
                response["Errors"].append({"SecretId": name, **secret})
            elif isinstance(secret, bytes):
                response["SecretValues"].append({"Name": name, "SecretBinary": secret})
            elif secret is not None:
                response["SecretValues"].append({"Name": name, "SecretString": secret})
        if end < len(SecretIdList):
            response["NextToken"] = str(end)
        return response


class Lines:
    """A logger that keeps what it is given."""

    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda message: self.lines.append((level, message))

    def of(self, level):
        return [message for name, message in self.lines if name == level]


class Gate:
    """Holds a request: ``entered`` is set when one arrives, and it waits for ``open()``."""

    def __init__(self):
        self.entered = threading.Event()
        self._open = threading.Event()

    def __call__(self, names):
        self.entered.set()
        assert self._open.wait(10)

    def open(self):
        self._open.set()


MAPPING = {
    "app_prefix": "billing",
    "shared": {"db-host": {"name": "db-host", "required": True}},
    "app": {
        "max-retries": {"name": "max-retries", "required": True},
        "flags": {"name": "flags", "required": True},
    },
    "custom": {"addons-key": {"name": "/addons/key", "required": True}},
}
HOST = "/dev/shared/db-host"
KEY = "/dev/addons/key"


def make_data():
    return {
        HOST: "db.internal",
        "/dev/billing/max-retries": ("3", "integer"),
        "/dev/billing/flags": ('{"beta":true}', "json"),
        KEY: "s3cr3t",
    }

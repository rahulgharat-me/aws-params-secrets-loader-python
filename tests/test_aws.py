"""With real boto3 clients, against a local server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from botocore.config import Config
from botocore.exceptions import ClientError, ReadTimeoutError
from helpers import FakeSsm, Lines

from aws_params_secrets_loader import constants, create_parameter_store
from aws_params_secrets_loader.aws.client import create_client

KEYS = {"region_name": "us-east-1", "aws_access_key_id": "x", "aws_secret_access_key": "x"}
PARAMETERS = {"shared": {"a": "a"}}


@pytest.fixture
def server():
    """Set ``server.reply`` to a function: (operation, request) -> (status, response)."""
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if server.reply is None:
                done.wait(10)  # Never answers
                return
            status, response = server.reply(self.headers["X-Amz-Target"].split(".")[1], request)
            body = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.reply = None
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    done.set()
    server.shutdown()
    server.server_close()


def test_loads_from_both_services(server):
    def reply(operation, request):
        if operation == "GetParameters":
            assert request["WithDecryption"] is True
            return 200, {"Parameters": [{"Name": "/dev/shared/a", "Value": "3", "DataType": "integer"}]}
        assert operation == "BatchGetSecretValue"
        return 200, {"SecretValues": [{"Name": "/dev/db", "SecretString": '{"password":"p"}'}]}

    server.reply = reply
    store = create_parameter_store(logger=False)
    config = {**KEYS, "endpoint_url": server.url}
    store.load(env="dev", parameters={**PARAMETERS, "secrets": {"db": "db"}}, client_config=config)
    assert store.get("a").reveal() == 3
    assert store.get("db").reveal() == {"password": "p"}


def test_a_throttled_request_is_logged_and_retried(server):
    calls = []

    def reply(operation, request):
        calls.append(operation)
        if len(calls) == 1:
            return 400, {"__type": "ThrottlingException", "message": "Rate exceeded"}
        return 200, {"Parameters": []}

    server.reply = reply
    log = Lines()
    store = create_parameter_store(logger=log, client_config={**KEYS, "endpoint_url": server.url})
    store.load(env="dev", parameters=PARAMETERS)
    assert len(calls) == 2
    assert log.of("warning") == ["[aws-params-secrets-loader] Throttled on GetParameters: Rate exceeded"]


def test_an_aws_error_is_passed_through(server):
    server.reply = lambda *_: (400, {"__type": "AccessDeniedException", "message": "no ssm:GetParameters"})
    store = create_parameter_store(logger=False, client_config={**KEYS, "endpoint_url": server.url})
    with pytest.raises(ClientError, match="no ssm:GetParameters"):
        store.load(env="dev", parameters=PARAMETERS)


def test_a_silent_network_times_out(server):
    config = Config(read_timeout=0.1, retries={"total_max_attempts": 1})
    store = create_parameter_store(logger=False)
    with pytest.raises(ReadTimeoutError):
        store.load(
            env="dev", parameters=PARAMETERS, client_config={**KEYS, "endpoint_url": server.url, "config": config}
        )
    # A retry can use other AWS settings
    store.load(env="dev", parameters=PARAMETERS, client=FakeSsm({"/dev/shared/a": "x"}))
    assert store.get("a").reveal() == "x"


def test_client_defaults_and_changes():
    for service in ("ssm", "secretsmanager"):
        config = create_client(service, KEYS).meta.config
        assert (config.connect_timeout, config.read_timeout) == (5, 5)
        assert config.retries["mode"] == "adaptive"
        assert config.retries["total_max_attempts"] == 3
    changed = create_client("ssm", {**KEYS, "config": Config(read_timeout=2)}).meta.config
    assert (changed.connect_timeout, changed.read_timeout) == (5, 2)


def test_gives_up_at_the_deadline_so_later_refreshes_still_run(monkeypatch):
    ssm = FakeSsm({"/dev/shared/a": "1"})
    store = create_parameter_store(client=ssm, logger=False)
    store.load(env="dev", parameters=PARAMETERS)
    monkeypatch.setattr(constants, "REQUEST_DEADLINE", 0.05)
    stuck = threading.Event()
    ssm.on_send = lambda _: stuck.wait(10)
    with pytest.raises(TimeoutError, match="no answer from AWS within"):
        store.refresh()
    stuck.set()
    ssm.on_send = None
    ssm.data["/dev/shared/a"] = "2"
    store.refresh()
    assert store.get("a").reveal() == "2"


def test_aws_settings_go_in_one_place():
    with pytest.raises(TypeError, match="already set in create_parameter_store"):
        create_parameter_store(client=FakeSsm({})).load(env="dev", parameters=PARAMETERS, client_config={})
    with pytest.raises(TypeError, match="either client or client_config"):
        create_parameter_store().load(env="dev", parameters=PARAMETERS, client=FakeSsm({}), client_config={})


def test_reads_aws_region_like_other_sdks(monkeypatch, tmp_path):
    config = tmp_path / "config"
    config.write_text("[default]\nregion = sa-east-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    assert create_client("ssm").meta.region_name == "sa-east-1"
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    assert create_client("ssm").meta.region_name == "ap-south-1"
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    assert create_client("ssm").meta.region_name == "eu-west-1"
    assert create_client("ssm", {"region_name": "us-east-1"}).meta.region_name == "us-east-1"

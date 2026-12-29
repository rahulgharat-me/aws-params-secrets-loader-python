import pytest
from helpers import FakeSecrets, FakeSsm

from aws_params_secrets_loader import (
    InvalidValueError,
    ParametersNotFoundError,
    SecretsUnavailableError,
    create_parameter_store,
)

MYSQL = "/dev/mysql/app"
MAPPING = {"secrets": {"mysql-db": {"name": "mysql/app"}}}


def setup(secrets=None, parameters=None, **hooks):
    secrets_client = FakeSecrets({MYSQL: '{"host":"h","password":"s3cr3t"}'} if secrets is None else secrets, **hooks)
    ssm = FakeSsm(parameters or {})
    return create_parameter_store(client=ssm, secrets_client=secrets_client, logger=False), secrets_client, ssm


def test_returns_the_whole_object_read_only():
    store, _, ssm = setup()
    store.load(env="dev", parameters=MAPPING)
    assert store.get("mysql-db").reveal() == {"host": "h", "password": "s3cr3t"}
    assert str(store.get("mysql-db")) == "****"
    with pytest.raises(TypeError):
        store.get("mysql-db").reveal()["host"] = "x"
    assert ssm.calls == []


def test_a_secret_and_a_parameter_may_have_the_same_full_name():
    store, _, _ = setup(parameters={MYSQL: "from ssm"})
    store.load(env="dev", parameters={"custom": {"plain": "mysql/app"}, **MAPPING})
    assert store.get("plain").reveal() == "from ssm"
    assert store.get("mysql-db").reveal()["password"] == "s3cr3t"


def test_text_secrets_and_values_that_are_not_objects():
    store, _, _ = setup({"/dev/stripe": "{not json"})
    store.load(env="dev", parameters={"secrets": {"stripe": {"name": "stripe", "data_type": "text"}}})
    assert store.get("stripe").reveal() == "{not json"
    store, _, _ = setup({MYSQL: "sk_live_1"})
    with pytest.raises(InvalidValueError, match=r"/dev/mysql/app \(json\)") as caught:
        store.load(env="dev", parameters=MAPPING)
    assert "sk_live_1" not in str(caught.value)


def test_lists_every_unavailable_secret():
    store, _, _ = setup(
        {
            "/dev/denied": {"ErrorCode": "AccessDeniedException", "Message": "not authorized"},
            "/dev/binary": b"\x01",
            "/dev/dropped": None,
            "/dev/good": "{}",
        }
    )
    names = ["missing", "denied", "binary", "dropped", "good"]
    with pytest.raises(SecretsUnavailableError) as caught:
        store.load(env="dev", parameters={"secrets": {name: name for name in names}})
    reasons = dict(caught.value.failures)
    assert reasons["/dev/missing"] == "not found"
    assert reasons["/dev/denied"] == "AccessDeniedException: not authorized"
    assert "binary" in reasons["/dev/binary"]
    assert "not returned" in reasons["/dev/dropped"]
    assert len(reasons) == 4


def test_batches_by_20_each_once_and_follows_next_token():
    names = [f"s{i}" for i in range(45)]
    store, client, _ = setup({f"/dev/{name}": "{}" for name in names})
    store.load(env="dev", parameters={"secrets": {**{name: name for name in names}, "again": "s0"}})
    assert sorted(map(len, client.calls)) == [5, 20, 20]
    store, _, _ = setup({"/dev/a": '{"n":1}', "/dev/b": '{"n":2}'}, page_size=1)
    store.load(env="dev", parameters={"secrets": {"a": "a", "b": "b"}})
    assert store.get("b").reveal() == {"n": 2}


def test_refresh_replaces_the_whole_secret_and_keeps_it_on_failure():
    store, client, _ = setup()
    store.load(env="dev", parameters=MAPPING)
    client.data[MYSQL] = '{"user":"app2","password":"rotated"}'
    store.refresh("mysql-db")
    assert store.get("mysql-db").reveal() == {"user": "app2", "password": "rotated"}
    del client.data[MYSQL]
    with pytest.raises(SecretsUnavailableError):
        store.refresh()
    assert store.get("mysql-db").reveal()["password"] == "rotated"


def test_overrides_replace_the_secret_without_fetching_it():
    store, client, _ = setup()
    store.load(env="dev", parameters=MAPPING, overrides={"mysql-db": {"host": "localhost"}})
    assert store.get("mysql-db").reveal() == {"host": "localhost"}
    assert client.calls == []
    with pytest.raises(InvalidValueError, match="override from code"):
        setup()[0].load(env="dev", parameters=MAPPING, overrides={"mysql-db": "oops"})
    with pytest.raises(SecretsUnavailableError, match="offline, and no override"):
        setup()[0].load(env="dev", parameters=MAPPING, offline=True)


def test_required_keys():
    mapping = {"secrets": {"db": {"name": "mysql/app", "required_keys": ["host", "port"]}}}
    with pytest.raises(InvalidValueError, match=r"missing required key\(s\): port"):
        setup()[0].load(env="dev", parameters=mapping)


def test_missing_parameters_are_reported_when_secrets_fail_too():
    with pytest.raises(ParametersNotFoundError):
        setup({})[0].load(env="dev", parameters={"shared": {"a": {"name": "a", "required": True}}, **MAPPING})

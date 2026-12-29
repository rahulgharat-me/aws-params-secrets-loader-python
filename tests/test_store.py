import logging
import os
import threading
import time

import pytest
from helpers import HOST, KEY, MAPPING, FakeSecrets, FakeSsm, Gate, Lines, make_data

from aws_params_secrets_loader import (
    InvalidMappingError,
    InvalidValueError,
    LoadConflictError,
    NotLoadedError,
    ParametersNotFoundError,
    RefreshStatus,
    UnknownParameterError,
    create_parameter_store,
)
from aws_params_secrets_loader import store as store_module
from aws_params_secrets_loader.utils.threads import run_in_thread


def fails(*_):
    raise ConnectionError("network")


@pytest.fixture
def ssm():
    return FakeSsm(make_data())


@pytest.fixture
def store(ssm):
    store = create_parameter_store(client=ssm, logger=False)
    yield store
    store.clear()


@pytest.fixture
def loaded(store, ssm):
    store.load(env="dev", parameters=MAPPING)
    ssm.calls.clear()
    return store


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(store_module.time, "monotonic", lambda: now[0])
    return now


def new_store(data, **options):
    return create_parameter_store(client=FakeSsm(data), **{"logger": False, **options})


def wait_until(check):
    deadline = time.time() + 5
    while not check():
        assert time.time() < deadline, "timed out"
        time.sleep(0.005)


# Loading


def test_validates_its_options():
    for bad in (0, 1.5, True, "1"):
        with pytest.raises(ValueError, match="max_concurrency"):
            create_parameter_store(max_concurrency=bad)
    with pytest.raises(TypeError, match="either client or client_config"):
        create_parameter_store(client=object(), client_config={})
    with pytest.raises(TypeError, match="refresh_intervall"):
        create_parameter_store().load(env="dev", parameters=MAPPING, refresh_intervall=5)


def test_loads_and_converts_every_group(store):
    store.load(env="dev", parameters=MAPPING)
    assert store.get("db-host").reveal() == "db.internal"
    assert store.get("max-retries").reveal() == 3
    assert store.get("flags").reveal() == {"beta": True}
    assert store.get("addons-key").reveal() == "s3cr3t"
    assert sorted(store.keys()) == ["addons-key", "db-host", "flags", "max-retries"]
    assert store.has("db-host")
    assert not store.has("typo")
    with pytest.raises(UnknownParameterError, match='"typo"'):
        store.get("typo")


def test_reading_before_loading_fails(store):
    for read in (lambda: store.get("a"), lambda: store.has("a"), store.keys, store.refresh, lambda: store.refresh("a")):
        with pytest.raises(NotLoadedError):
            read()
    assert not store.is_loaded()


def test_fetches_once_for_concurrent_and_later_loads(store, ssm):
    gate = ssm.on_send = Gate()
    loads = [run_in_thread(lambda: store.load(env="dev", parameters=MAPPING)) for _ in range(5)]
    assert gate.entered.wait(5)
    waiting = [run_in_thread(lambda: store.refresh()), run_in_thread(lambda: store.refresh("db-host"))]
    unknown = run_in_thread(lambda: store.refresh("nope"))
    time.sleep(0.05)
    gate.open()
    for future in loads + waiting:
        future.result(5)
    assert isinstance(unknown.exception(5), UnknownParameterError)
    store.load(env="dev", parameters=MAPPING)
    assert len(ssm.calls) == 1


def test_rejects_another_env_or_mapping(loaded):
    with pytest.raises(LoadConflictError, match='already loaded for env "dev", not "prod"'):
        loaded.load(env="prod", parameters=MAPPING)
    with pytest.raises(LoadConflictError, match="different mapping"):
        loaded.load(env="dev", parameters=dict(MAPPING))
    loaded.clear()
    assert not loaded.is_loaded()
    loaded.load(env="dev", parameters=dict(MAPPING))


def test_a_failed_load_can_be_retried(store, ssm):
    ssm.on_send = fails
    with pytest.raises(ConnectionError, match="network"):
        store.load(env="dev", parameters=MAPPING)
    assert not store.is_loaded()
    ssm.on_send = None
    store.load(env="dev", parameters=MAPPING)


def test_lists_every_missing_required_parameter():
    with pytest.raises(ParametersNotFoundError) as caught:
        new_store({}).load(env="dev", parameters=MAPPING)
    assert sorted(caught.value.names) == sorted(make_data())


def test_batches_by_10_and_fetches_a_shared_name_once():
    names = [f"p{i}" for i in range(25)]
    ssm = FakeSsm({f"/dev/shared/{name}": name for name in names})
    store = create_parameter_store(client=ssm, logger=False)
    store.load(env="dev", parameters={"shared": {**{name: name for name in names}, "alias": "p0"}})
    assert sorted(map(len, ssm.calls)) == [5, 10, 10]
    assert store.get("alias").reveal() == "p0"


def test_respects_max_concurrency():
    lock, active, peak = threading.Lock(), [0], [0]

    def on_send(_):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with lock:
            active[0] -= 1

    ssm = FakeSsm({}, on_send)
    store = create_parameter_store(client=ssm, logger=False, max_concurrency=2)
    store.load(env="dev", parameters={"shared": {f"p{i}": f"p{i}" for i in range(60)}})
    assert peak[0] == 2
    assert len(ssm.calls) == 6


def test_defaults_and_unset_parameters():
    mapping = {
        "shared": {
            "timeout": {"name": "timeout", "default": 30},
            "limits": {"name": "limits", "default": {"max": 5}},
            "beta": "beta",
            "present": {"name": "present", "default": "unused"},
        }
    }
    log = Lines()
    store = new_store({"/dev/shared/present": "from-ssm"}, logger=log)
    store.load(env="dev", parameters=mapping)
    assert store.get("timeout").reveal() == 30
    assert store.get("present").reveal() == "from-ssm"
    assert store.get("beta").reveal() is None
    assert not store.has("beta")
    with pytest.raises(TypeError):
        store.get("limits").reveal()["max"] = 6
    mapping["shared"]["limits"]["default"]["max"] = 6  # The app's own dict isn't frozen, and changes nothing
    assert store.get("limits").reveal() == {"max": 5}
    assert "defaults used: timeout, limits; not set: beta" in log.of("info")[0]


def test_an_optional_parameter_with_an_invalid_value_fails():
    with pytest.raises(InvalidValueError):
        new_store({"/dev/shared/a": ("maybe", "boolean")}).load(env="dev", parameters={"shared": {"a": "a"}})


# Refreshing


def test_refresh_downloads_first_then_replaces(loaded, ssm):
    ssm.data[HOST] = "db2"
    gate = ssm.on_send = Gate()
    refreshes = [run_in_thread(loaded.refresh) for _ in range(5)]
    assert gate.entered.wait(5)
    assert loaded.get("db-host").reveal() == "db.internal"
    time.sleep(0.05)
    gate.open()
    for refresh in refreshes:
        refresh.result(5)
    assert loaded.get("db-host").reveal() == "db2"
    assert len(ssm.calls) == 1


def test_a_failed_refresh_keeps_the_values(loaded, ssm):
    ssm.on_send = fails
    with pytest.raises(ConnectionError):
        loaded.refresh()
    ssm.on_send = None
    del ssm.data[HOST]
    with pytest.raises(ParametersNotFoundError):
        loaded.refresh()
    assert loaded.get("db-host").reveal() == "db.internal"


@pytest.mark.parametrize("names", [None, "db-host"])
def test_ignores_a_refresh_that_finishes_after_clear(loaded, ssm, names):
    gate = ssm.on_send = Gate()
    refresh = run_in_thread(lambda: loaded.refresh(names))
    assert gate.entered.wait(5)
    loaded.clear()
    gate.open()
    refresh.result(5)
    assert not loaded.is_loaded()


def test_refresh_by_name_replaces_only_those(loaded, ssm):
    ssm.data[HOST], ssm.data[KEY] = "db2", "rotated"
    loaded.refresh("addons-key")
    assert ssm.calls == [[KEY]]
    assert (loaded.get("addons-key").reveal(), loaded.get("db-host").reveal()) == ("rotated", "db.internal")
    loaded.refresh(["db-host", "addons-key", "db-host"])
    assert ssm.calls[1] == [HOST, KEY]
    assert loaded.get("db-host").reveal() == "db2"


def test_refresh_by_name_failure_can_be_retried_at_once(loaded, ssm):
    ssm.data[KEY] = "rotated"
    ssm.on_send = fails
    with pytest.raises(ConnectionError):
        loaded.refresh("addons-key")
    assert loaded.get("addons-key").reveal() == "s3cr3t"
    ssm.on_send = None
    loaded.refresh("addons-key")
    assert loaded.get("addons-key").reveal() == "rotated"


def test_refresh_rejects_bad_names_before_calling_aws(loaded, ssm):
    for names in ("nope", ["db-host", "nope"]):
        with pytest.raises(UnknownParameterError):
            loaded.refresh(names)
    for names in ([], 5, [5]):
        with pytest.raises(TypeError):
            loaded.refresh(names)
    assert ssm.calls == []


def test_concurrent_refreshes_by_name_share_one_request(loaded, ssm):
    gate = ssm.on_send = Gate()
    refreshes = [run_in_thread(lambda: loaded.refresh("addons-key")) for _ in range(50)]
    assert gate.entered.wait(5)
    time.sleep(0.05)
    gate.open()
    for refresh in refreshes:
        refresh.result(5)
    assert len(ssm.calls) == 1


def test_skips_aws_within_5_seconds_of_a_refresh_by_name(loaded, ssm, clock):
    loaded.refresh("addons-key")
    ssm.data[KEY] = "rotated"
    clock[0] += 4.9
    loaded.refresh("addons-key")
    assert loaded.get("addons-key").reveal() == "s3cr3t"
    loaded.refresh(["db-host", "addons-key"])  # The whole list, as one of them wasn't refreshed
    assert ssm.calls == [[KEY], [HOST, KEY]]
    ssm.data[KEY] = "again"
    clock[0] += 5
    loaded.refresh("addons-key")
    assert loaded.get("addons-key").reveal() == "again"
    ssm.calls.clear()
    loaded.refresh()  # Never skipped
    assert len(ssm.calls) == 1


def test_an_older_full_refresh_never_replaces_a_newer_value(loaded, ssm):
    ssm.data[HOST] = "db2"
    gate = ssm.on_send = Gate()
    full = run_in_thread(loaded.refresh)
    assert gate.entered.wait(5)
    ssm.on_send = None
    ssm.data[KEY] = "rotated"
    loaded.refresh("addons-key")
    gate.open()
    full.result(5)
    assert (loaded.get("addons-key").reveal(), loaded.get("db-host").reveal()) == ("rotated", "db2")


def test_an_optional_parameter_removed_and_added_back(clock):
    data = {"/dev/shared/beta": "on"}
    store = new_store(data)
    store.load(env="dev", parameters={"shared": {"beta": "beta"}})
    del data["/dev/shared/beta"]
    store.refresh("beta")
    assert not store.has("beta")
    data["/dev/shared/beta"] = "on"
    clock[0] += 6
    store.refresh("beta")
    assert store.get("beta").reveal() == "on"


@pytest.mark.parametrize("interval", [0, 0.5, True, "60", 30 * 24 * 60 * 60, float("nan")])
def test_rejects_a_bad_refresh_interval(store, ssm, interval):
    with pytest.raises(ValueError, match="refresh_interval"):
        store.load(env="dev", parameters=MAPPING, refresh_interval=interval)
    assert ssm.calls == []


def test_background_refresh_keeps_values_on_failure_and_stops(ssm, monkeypatch):
    monkeypatch.setattr(store_module, "MIN_REFRESH_INTERVAL", 0.01)
    log = Lines()
    store = create_parameter_store(client=ssm, logger=log)
    store.load(env="dev", parameters=MAPPING, refresh_interval=0.02)
    ssm.data[HOST] = "db2"
    wait_until(lambda: store.get("db-host").reveal() == "db2")
    ssm.on_send = fails
    wait_until(lambda: log.of("warning"))
    assert "Background refresh failed, keeping the previous values: network" in log.of("warning")[0]
    assert store.get("db-host").reveal() == "db2"
    store.stop()
    time.sleep(0.05)
    calls = len(ssm.calls)
    time.sleep(0.1)
    assert len(ssm.calls) == calls


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_background_refresh_continues_in_forked_workers(ssm, monkeypatch):
    """gunicorn --preload loads in the parent process, then forks its workers."""
    monkeypatch.setattr(store_module, "MIN_REFRESH_INTERVAL", 0.01)
    store = create_parameter_store(client=ssm, logger=False)
    store.load(env="dev", parameters=MAPPING, refresh_interval=0.05)
    gate = ssm.on_send = Gate()
    assert gate.entered.wait(5)  # Fork while a refresh is running
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            ssm.on_send = None
            ssm.data[HOST] = "db2"
            wait_until(lambda: store.get("db-host").reveal() == "db2")
            ssm.data[HOST] = "db3"
            store.refresh()
            code = 0 if store.get("db-host").reveal() == "db3" else 2
        finally:
            os._exit(code)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
    gate.open()
    store.clear()


# on_change


def test_on_change_gets_the_changed_names(ssm):
    secrets = FakeSecrets({"/dev/mysql/app": '{"password":"p1"}'})
    store = create_parameter_store(client=ssm, secrets_client=secrets, logger=False)
    seen = []
    store.load(
        env="dev",
        parameters={**MAPPING, "secrets": {"mysql-db": "mysql/app"}},
        on_change=lambda names: seen.append((names, store.get("mysql-db").reveal()["password"])),
    )
    store.refresh()
    assert seen == []
    secrets.data["/dev/mysql/app"] = '{"password":"p2"}'
    ssm.data["/dev/billing/max-retries"] = ("4", "integer")
    store.refresh()
    assert seen == [(["max-retries", "mysql-db"], "p2")]
    secrets.data["/dev/mysql/app"] = '{"password":"p3"}'
    store.refresh("mysql-db")
    assert seen[1] == (["mysql-db"], "p3")


def test_on_change_failure_is_only_logged(ssm):
    log = Lines()
    store = create_parameter_store(client=ssm, logger=log)
    store.load(env="dev", parameters=MAPPING, on_change=fails)
    ssm.data[HOST] = "db2"
    store.refresh()
    assert store.get("db-host").reveal() == "db2"
    assert "on_change failed: network" in log.of("error")[0]


def test_on_change_can_refresh_and_a_stuck_one_blocks_nothing(store, ssm):
    calls = []
    release = threading.Event()

    def on_change(names):
        calls.append(names)
        if len(calls) == 1:
            store.refresh()
        else:
            release.wait(10)

    store.load(env="dev", parameters=MAPPING, on_change=on_change)
    ssm.data[HOST] = "db2"
    store.refresh()
    ssm.data[HOST] = "db3"
    stuck = run_in_thread(store.refresh)
    wait_until(lambda: len(calls) == 2)
    ssm.data[HOST] = "db4"
    later = run_in_thread(store.refresh)
    wait_until(lambda: store.get("db-host").reveal() == "db4")
    release.set()
    stuck.result(5)
    later.result(5)


def test_on_change_must_be_a_function(store):
    with pytest.raises(TypeError, match="on_change must be a function"):
        store.load(env="dev", parameters=MAPPING, on_change="x")

    async def on_change(names):
        pass

    with pytest.raises(TypeError, match="load_parameters_async"):
        store.load(env="dev", parameters=MAPPING, on_change=on_change)


# Health and logging


def test_refresh_status(store, ssm):
    assert store.refresh_status() == RefreshStatus()
    ssm.on_send = fails
    with pytest.raises(ConnectionError):
        store.load(env="dev", parameters=MAPPING)
    assert store.refresh_status().consecutive_failures == 1
    ssm.on_send = None
    store.load(env="dev", parameters=MAPPING)
    success = store.refresh_status()
    assert success.last_success_at.tzinfo is not None
    assert (success.consecutive_failures, success.last_error) == (0, None)
    ssm.on_send = fails
    for _ in range(2):
        with pytest.raises(ConnectionError):
            store.refresh()
    with pytest.raises(ConnectionError):
        store.refresh("db-host")  # Not counted
    status = store.refresh_status()
    assert (status.consecutive_failures, status.last_error) == (2, "network")
    assert status.last_success_at == success.last_success_at
    store.clear()
    assert store.refresh_status() == RefreshStatus()


def test_logs_names_never_values(ssm):
    log = Lines()
    store = create_parameter_store(client=ssm, logger=log)
    store.load(env="dev", parameters=MAPPING)
    store.refresh("addons-key")
    store.refresh("addons-key")
    text = str(log.lines)
    assert "Loaded 4 parameter(s): db-host" in text
    assert "Refreshed 1 parameter(s): addons-key" in text
    assert "Skipped refresh of addons-key" in text
    assert "s3cr3t" not in text


def test_uses_the_standard_logging_module_by_default(ssm, caplog):
    with caplog.at_level(logging.INFO, "aws_params_secrets_loader"):
        create_parameter_store(client=ssm).load(env="dev", parameters=MAPPING)
    assert "Loaded 4 parameter(s)" in caplog.text


def test_a_broken_or_partial_logger_fails_nothing(ssm):
    class Broken:
        info = debug = warning = error = staticmethod(fails)

    for logger in (Broken(), object()):
        store = create_parameter_store(client=ssm, logger=logger)
        store.load(env="dev", parameters=MAPPING, overrides={"db-host": "x"}, on_change=fails)
        store.refresh()
        assert store.refresh_status().consecutive_failures == 0


# Overrides and offline mode

OVERRIDE_MAPPING = {
    "shared": {
        "host": "host",
        "port": "port",
        "flags": "flags",
        "secret": {"name": "secret", "required": True},
        "not-in-ssm": "not-in-ssm",
    }
}


def override_data():
    return {
        "/dev/shared/host": ("db.internal", "hostname"),
        "/dev/shared/port": ("3306", "integer"),
        "/dev/shared/flags": ('{"beta":false}', "json"),
        "/dev/shared/secret": "real-secret",
    }


def load_with(data, mapping=OVERRIDE_MAPPING, logger=False, **options):
    store = new_store(data, logger=logger)
    store.load(env="dev", parameters=mapping, **options)
    return store


def test_overrides_are_converted_by_the_ssm_data_type():
    log = Lines()
    overrides = {"port": 5432, "flags": {"beta": True}, "host": "localhost", "not-in-ssm": 42}
    store = load_with(override_data(), logger=log, overrides=overrides)
    assert store.get("port").reveal() == 5432
    assert store.get("flags").reveal() == {"beta": True}
    assert store.get("host").reveal() == "localhost"
    assert store.get("secret").reveal() == "real-secret"
    assert store.get("not-in-ssm").reveal() == "42"
    store.refresh()
    assert store.get("host").reveal() == "localhost"
    warnings = log.of("warning")
    assert len(warnings) == 2
    assert "Using local overrides instead of SSM for: host, port, flags, not-in-ssm" in warnings[0]
    assert "localhost" not in str(warnings)


def test_an_invalid_override_fails_without_showing_it():
    with pytest.raises(InvalidValueError) as caught:
        load_with(override_data(), overrides={"port": "not-a-port"})
    assert "/dev/shared/port (integer): not a valid 32-bit integer (override from code)" in str(caught.value)
    assert "not-a-port" not in str(caught.value)


def test_overridden_parameters_are_never_decrypted():
    ssm = FakeSsm(override_data())
    store = create_parameter_store(client=ssm, logger=False)
    store.load(env="dev", parameters=OVERRIDE_MAPPING, overrides={"secret": "local", "flags": {}})
    requests = {decrypted: names for decrypted, names in zip(ssm.decrypted, ssm.calls, strict=True)}
    assert sorted(requests[False]) == ["/dev/shared/flags", "/dev/shared/secret"]
    assert "/dev/shared/secret" not in requests[True]


def test_env_variable_overrides(monkeypatch):
    monkeypatch.setenv("CONFIG_OVERRIDE_PORT", "1111")
    monkeypatch.setenv("CONFIG_OVERRIDE_HOST", "env-host")
    monkeypatch.setenv("MYAPP_PORT", "2222")
    store = load_with(override_data(), env_overrides=True, overrides={"host": "code-host"})
    assert (store.get("port").reveal(), store.get("host").reveal()) == (1111, "code-host")
    assert load_with(override_data(), env_overrides="MYAPP_").get("port").reveal() == 2222
    assert load_with(override_data()).get("port").reveal() == 3306


def test_rejects_bad_overrides():
    for overrides, message in (({"prot": "1"}, 'override "prot" is not a short name'), ({"port": None}, "must be a")):
        with pytest.raises(InvalidMappingError, match=message):
            load_with(override_data(), overrides=overrides)
    for options in ({"overrides": "x"}, {"env_overrides": "1bad"}, {"env_overrides": None}, {"offline": "yes"}):
        with pytest.raises(TypeError):
            load_with(override_data(), **options)
    with pytest.raises(InvalidMappingError, match="both use env variable CONFIG_OVERRIDE_DB_HOST"):
        load_with({}, {"shared": {"db-host": "a", "db_host": "b"}}, env_overrides=True)


def test_offline_makes_no_aws_calls():
    mapping = {
        "shared": {
            "port": {"name": "port", "data_type": "integer"},
            "host": "host",
            "timeout": {"name": "timeout", "default": 30},
            "unset": "unset",
        }
    }
    store = create_parameter_store(client=object(), logger=False)  # Any call on it would fail
    store.load(env="dev", parameters=mapping, offline=True, overrides={"port": "5432", "host": "42"})
    store.refresh()
    values = [store.get(name).reveal() for name in ("port", "host", "timeout", "unset")]
    assert values == [5432, "42", 30, None]
    with pytest.raises(InvalidValueError, match="override from code"):
        load_with({}, mapping, offline=True, overrides={"port": "abc"})
    with pytest.raises(ParametersNotFoundError):
        load_with({}, {"shared": {"a": {"name": "a", "required": True}}}, offline=True)


def test_ssm_data_type_wins_with_a_warning():
    mapping = {"shared": {"port": {"name": "port", "data_type": "integer"}}}
    log = Lines()
    assert load_with({"/dev/shared/port": "3306"}, mapping, log).get("port").reveal() == "3306"
    assert "SSM's is used: port (mapping: integer, SSM: text)" in log.of("warning")[0]
    assert load_with({}, mapping, overrides={"port": "8080"}).get("port").reveal() == 8080

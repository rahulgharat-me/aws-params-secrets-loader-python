"""The same package in Flask (regular calls) and FastAPI (async calls)."""

import asyncio
import threading
import time
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from flask import Flask
from helpers import HOST, KEY, MAPPING, FakeSsm, Gate, Lines, make_data

import aws_params_secrets_loader as loader


@pytest.fixture
def ssm():
    yield FakeSsm(make_data())
    loader._default_store.clear()


def test_flask_app_retries_once_with_a_rotated_key(ssm):
    loader.load_parameters(env="dev", parameters=MAPPING, client=ssm)
    ssm.data[KEY] = "rotated"
    app = Flask(__name__)

    @app.get("/")
    def index():
        before = loader.get_parameter("addons-key").reveal()
        loader.refresh_parameters("addons-key")
        return {"before": before, "after": loader.get_parameter("addons-key").reveal()}

    assert app.test_client().get("/").json == {"before": "s3cr3t", "after": "rotated"}
    assert loader.has_parameter("db-host")
    assert loader.get_refresh_status().consecutive_failures == 0
    loader.stop_parameter_refresh()


def test_fastapi_app_with_an_async_on_change(ssm):
    changes = []

    async def on_change(names):
        await asyncio.sleep(0)
        changes.append((names, asyncio.get_running_loop()))

    @asynccontextmanager
    async def lifespan(app):
        await loader.load_parameters_async(env="dev", parameters=MAPPING, client=ssm, on_change=on_change)
        yield

    app = FastAPI(lifespan=lifespan)

    @app.get("/")
    async def index():
        ssm.data[KEY] = "rotated"
        await loader.refresh_parameters_async("addons-key")
        # on_change has finished, in the app's own event loop
        assert changes == [(["addons-key"], asyncio.get_running_loop())]
        return {"key": loader.get_parameter("addons-key").reveal()}

    with TestClient(app) as client:
        assert client.get("/").json() == {"key": "rotated"}


def test_the_event_loop_keeps_running_during_a_refresh(ssm):
    async def main():
        await loader.load_parameters_async(env="dev", parameters=MAPPING, client=ssm)
        ssm.calls.clear()
        gate = ssm.on_send = Gate()
        threads = threading.active_count()
        refreshes = [asyncio.create_task(loader.refresh_parameters_async("addons-key")) for _ in range(100)]
        while not gate.entered.is_set():
            await asyncio.sleep(0)
        assert threading.active_count() - threads < 10  # Waiting takes no thread
        refreshes[0].cancel()  # A client that disconnects doesn't fail the others
        await asyncio.sleep(0)
        gate.open()
        results = await asyncio.gather(*refreshes, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1:] == [None] * 99
        assert len(ssm.calls) == 1

    asyncio.run(main())


def test_errors_reach_async_callers(ssm):
    async def main():
        with pytest.raises(loader.NotLoadedError):
            await loader.refresh_parameters_async()
        del ssm.data[HOST]
        with pytest.raises(loader.ParametersNotFoundError):
            await loader.load_parameters_async(env="dev", parameters=MAPPING, client=ssm)

    asyncio.run(main())


def test_a_regular_refresh_that_would_deadlock_is_refused(ssm):
    async def on_change(names):
        pass

    async def main():
        await loader.load_parameters_async(env="dev", parameters=MAPPING, client=ssm, on_change=on_change)
        with pytest.raises(RuntimeError, match="refresh_parameters_async"):
            loader.refresh_parameters()

    asyncio.run(main())


def test_an_async_on_change_after_its_loop_has_closed_is_only_logged(ssm):
    log = Lines()
    store = loader.create_parameter_store(client=ssm, logger=log)

    async def on_change(names):
        pass

    asyncio.run(store.load_async(env="dev", parameters=MAPPING, on_change=on_change))
    ssm.data[HOST] = "db2"
    store.refresh()
    assert store.get("db-host").reveal() == "db2"
    assert "event loop it was loaded in is gone" in log.of("error")[0]


def test_reads_never_wait_for_a_refresh(ssm):
    loader.load_parameters(env="dev", parameters=MAPPING, client=ssm)
    gate = ssm.on_send = Gate()
    thread = threading.Thread(target=loader.refresh_parameters)
    thread.start()
    assert gate.entered.wait(5)
    started = time.perf_counter()
    assert loader.get_parameter("db-host").reveal() == "db.internal"
    assert time.perf_counter() - started < 1
    gate.open()
    thread.join(5)

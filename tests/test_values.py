"""Conversion, read-only values, Secret and errors."""

import copy
import json
import pickle
import traceback

import pytest

import aws_params_secrets_loader as package
from aws_params_secrets_loader import Secret
from aws_params_secrets_loader.convert import ConversionError, convert_secret, convert_value
from aws_params_secrets_loader.errors import InvalidValue
from aws_params_secrets_loader.utils.frozen import freeze, same_value


@pytest.mark.parametrize(
    ("text", "data_type", "expected"),
    [
        *[(text, "boolean", True) for text in ("true", "True", "TRUE", "1")],
        *[(text, "boolean", False) for text in ("false", "False", "FALSE", "0")],
        ("-42", "integer", -42),
        ("2147483647", "integer", 2147483647),
        ("-2147483648", "integer", -2147483648),
        ("1.5", "float", 1.5),
        ("1e3", "float", 1000.0),
        ('{"a":{"b":[1]}}', "json", {"a": {"b": [1]}}),
        ("null", "json", None),
        *[("0011", kind, "0011") for kind in ("text", "jsonc", "binary", "aws:account:id", "url", None, "future")],
    ],
)
def test_converts_by_data_type(text, data_type, expected):
    value = convert_value(text, data_type)
    assert value == expected
    assert type(value) is type(expected) or isinstance(value, dict)


@pytest.mark.parametrize(
    ("text", "data_type"),
    [
        ("yes", "boolean"),
        *[(text, "integer") for text in ("01", "+1", "1.0", "1_0", "2147483648", "-2147483649", "", "1\n", "9" * 5000)],
        *[(text, "float") for text in ("", " ", "inf", "Infinity", "nan", "1_000", "1e999", "abc")],
        *[(text, "json") for text in ("{secret", "NaN", "[Infinity]", "[" * 200_000)],
    ],
)
def test_rejects_values_that_do_not_match(text, data_type):
    with pytest.raises(ConversionError) as caught:
        convert_value(text, data_type)
    assert "secret" not in str(caught.value)
    # json's own error holds the whole input, and error trackers follow the chain
    assert caught.value.__context__ is None


def test_a_secret_must_be_a_json_object_unless_text():
    assert convert_secret("{not json", "text") == "{not json"
    for text in ("sk_live", '{"password":"sk_live', "12345", '["sk_live"]', "null"):
        with pytest.raises(ConversionError, match='data_type: "text"'):
            convert_secret(text, "json")
    with pytest.raises(ConversionError, match=r"missing required key\(s\): port, user$"):
        convert_secret('{"host":"h","port":null}', "json", ["host", "port", "user"])


def test_json_values_are_read_only_but_still_ordinary_dicts_and_lists():
    value = freeze({"a": {"b": [1, 2]}})
    for change in (
        lambda: value.update(a=1),
        lambda: value["a"].pop("b"),
        lambda: value["a"]["b"].append(3),
        lambda: value.__setitem__("a", 1),
        lambda: value.__ior__({"c": 1}),
        lambda: value["a"]["b"].__iadd__([3]),
        lambda: value["a"]["b"].sort(),
    ):
        with pytest.raises(TypeError, match="read-only"):
            change()
    assert json.dumps(value) == '{"a": {"b": [1, 2]}}'
    for clone in (copy.deepcopy(value), pickle.loads(pickle.dumps(value))):
        clone["a"]["b"].append(3)
        assert clone == {"a": {"b": [1, 2, 3]}}


def test_same_value_compares_types():
    assert same_value({"a": [1, None]}, {"a": [1, None]})
    for a, b in ((1, True), (1, 1.0), ([1], [1, 2]), ({"a": 1}, {"a": True}), ("1", 1), (None, "")):
        assert not same_value(a, b)


def test_secret_never_shows_its_value():
    secret = Secret("s3cr3t")
    assert secret.reveal() == "s3cr3t"
    shown = [str(secret), repr(secret), f"{secret}", f"{secret:>10}", "%s" % secret, repr({"a": [secret]})]  # noqa: UP031
    assert all("****" in text and "s3cr3t" not in text for text in shown)
    assert copy.deepcopy({"a": secret})["a"] is secret
    assert not hasattr(secret, "__dict__")
    with pytest.raises(AttributeError):
        secret.value = 1
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    with pytest.raises(TypeError):
        json.dumps({"a": secret})


def test_errors_survive_pickle_with_their_details():
    error = pickle.loads(pickle.dumps(package.ParametersNotFoundError(["/a", "/b"])))
    assert (error.names, str(error)) == (["/a", "/b"], "Parameters not found: /a, /b")
    error = pickle.loads(pickle.dumps(package.InvalidValueError([InvalidValue("/a", "json", "bad")])))
    assert error.failures[0].reason == "bad"
    assert pickle.loads(pickle.dumps(package.NotLoadedError())).code == "ERR_NOT_LOADED"
    assert pickle.loads(pickle.dumps(package.LoadConflictError("x"))).args == ("x",)


def test_a_failed_load_leaves_no_values_in_the_traceback():
    from helpers import FakeSsm

    store = package.create_parameter_store(
        client=FakeSsm({"/dev/shared/a": "s3cr3t", "/dev/shared/b": ("bad", "integer")}), logger=False
    )
    with pytest.raises(package.InvalidValueError) as caught:
        store.load(env="dev", parameters={"shared": {"a": "a", "b": "b"}})
    trace = traceback.TracebackException.from_exception(caught.value, capture_locals=True)
    # This test's own frame holds the value, so look at the package's frames only
    frames = [frame for frame in trace.stack if "test_values" not in frame.filename]
    assert frames
    assert "s3cr3t" not in str([frame.locals for frame in frames])

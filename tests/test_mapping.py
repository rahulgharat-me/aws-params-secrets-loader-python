import pytest

from aws_params_secrets_loader import InvalidMappingError
from aws_params_secrets_loader.mapping import resolve_names


def test_builds_the_full_name_for_every_group():
    names = resolve_names(
        "prod",
        {
            "app_prefix": "web",
            "shared": {"a": "a"},
            "app": {"b": "x/b"},
            "custom": {"c": "tools/c", "d": "/tools/d"},
            "secrets": {"e": "mysql/app", "f": {"name": "a_b+c=d.e@f-1", "required": True}},
        },
    )
    assert {short: entry.name for short, entry in names.items()} == {
        "a": "/prod/shared/a",
        "b": "/prod/web/x/b",
        "c": "/prod/tools/c",
        "d": "/prod/tools/d",
        "e": "/prod/mysql/app",
        "f": "/prod/a_b+c=d.e@f-1",
    }
    assert names["e"].required
    assert names["e"].data_type == "json"


def test_app_prefix_is_needed_only_with_app_parameters():
    resolve_names("dev", {"shared": {"a": "a"}})
    with pytest.raises(InvalidMappingError, match="app_prefix"):
        resolve_names("dev", {"app": {"a": "a"}})


def test_reports_every_problem_at_once():
    mapping = {"app_prefix": "a/b", "shard": {}, "shared": {"x": "/abs", "y": "bad name"}, "app": {"x": "ok"}}
    with pytest.raises(InvalidMappingError) as caught:
        resolve_names("dev", mapping)
    assert caught.value.code == "ERR_INVALID_MAPPING"
    assert len(caught.value.problems) == 5
    for part in ('unknown key "shard"', "app_prefix", "must not start", "invalid SSM name", "used in both"):
        assert part in str(caught.value)


@pytest.mark.parametrize("env", ["", "a/b", "has space", "dev\n", None, 1])
def test_rejects_a_bad_env(env):
    with pytest.raises((TypeError, ValueError), match="Invalid env"):
        resolve_names(env, {"shared": {"a": "a"}})


@pytest.mark.parametrize("mapping", [None, [], "x"])
def test_rejects_a_mapping_that_is_not_a_dict(mapping):
    with pytest.raises(TypeError):
        resolve_names("dev", mapping)


def test_parameters_are_optional_unless_marked():
    names = resolve_names(
        "dev", {"shared": {"a": "a", "b": {"name": "b", "required": True}, "c": {"name": "c", "default": None}}}
    )
    assert [(e.required, e.has_default) for e in names.values()] == [(False, False), (True, False), (False, True)]


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"name": "a", "requred": True}, 'unknown option "requred"'),
        ({"name": "a", "optional": True}, "optional by default"),
        ({"name": "a", "required": "yes"}, '"required" must be True or False'),
        ({"name": "a", "default": 1, "required": True}, 'can\'t be both "required"'),
        ({"name": "a", "data_type": "int"}, 'unknown data_type "int"'),
        ({"required": True}, "invalid SSM name null"),
        (42, "invalid SSM name 42"),
        ("a\n", "invalid SSM name"),
    ],
)
def test_rejects_bad_entries(entry, message):
    with pytest.raises(InvalidMappingError, match=message):
        resolve_names("dev", {"shared": {"a": entry}})


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"name": "a", "required": False}, "secrets are always required"),
        ({"name": "a", "default": 1}, "secrets are always required"),
        ({"name": "a", "key": "password"}, 'unknown option "key"'),
        ({"name": "a", "data_type": "integer"}, r'unknown data_type "integer" \(expected one of: json, text\)'),
        ({"name": "/dev/a"}, 'must not start with "/"'),
        ({"name": "a//b"}, '"//"'),
        ({"name": "has space"}, "invalid secret name"),
        ({"name": "x" * 520}, "longer than 512"),
        ({"name": "a", "required_keys": []}, "non-empty list"),
        ({"name": "a", "required_keys": "host"}, "non-empty list"),
        ({"name": "a", "required_keys": [1]}, "non-empty list"),
        ({"name": "a", "required_keys": [""]}, "non-empty list"),
        ({"name": "a", "required_keys": ["a"], "data_type": "text"}, "only when the secret is JSON"),
    ],
)
def test_rejects_bad_secret_entries(entry, message):
    with pytest.raises(InvalidMappingError, match=message):
        resolve_names("dev", {"secrets": {"a": entry}})


@pytest.mark.parametrize("group", ["shared", "app", "custom"])
def test_a_short_name_cannot_be_used_in_two_groups(group):
    with pytest.raises(InvalidMappingError, match=f'"a" is used in both {group} and secrets'):
        resolve_names("dev", {"app_prefix": "web", group: {"a": "a"}, "secrets": {"a": "a"}})


@pytest.mark.parametrize(
    ("mapping", "message"),
    [
        ({}, "at least one"),
        ({"shared": []}, "must be a dict"),
        ({"custom": {"a": "x//y"}}, '"//"'),
        ({"custom": {"a": "x/"}}, 'end with "/"'),
        ({"custom": {"a": "/"}}, 'end with "/"'),
        ({"shared": {" ": "a"}}, "non-empty string"),
        ({"shared": {1: "a"}}, "non-empty string"),
        ({"custom": {"a": "/".join("abcdefghijklmno")}}, "deeper than 15"),
        ({"custom": {"a": "x" * 1010}}, "longer than 1011"),
    ],
)
def test_enforces_name_rules_and_limits(mapping, message):
    with pytest.raises(InvalidMappingError, match=message):
        resolve_names("dev", mapping)


@pytest.mark.parametrize(
    ("app_prefix", "data_type", "required_keys"),
    [("app-prefix", "data-type", "required-keys"), ("appPrefix", "dataType", "requiredKeys")],
)
def test_accepts_the_spellings_of_a_shared_json_file(app_prefix, data_type, required_keys):
    mapping = {
        app_prefix: "web",
        "app": {"port": {"name": "port", data_type: "integer"}},
        "secrets": {"db": {"name": "db", required_keys: ["host"]}, "key": {"name": "key", data_type: "text"}},
    }
    names = resolve_names("dev", mapping)
    assert (names["port"].name, names["port"].data_type) == ("/dev/web/port", "integer")
    assert names["db"].required_keys == ("host",)
    assert names["key"].data_type == "text"
    with pytest.raises(InvalidMappingError, match='unknown data_type "int"'):
        resolve_names("dev", {"shared": {"a": {"name": "a", data_type: "int"}}})


def test_rejects_two_spellings_of_one_option():
    mapping = {
        "appPrefix": "a",
        "app-prefix": "b",
        "app": {"x": {"name": "x", "data-type": "json", "data_type": "text"}},
    }
    with pytest.raises(InvalidMappingError) as caught:
        resolve_names("dev", mapping)
    assert caught.value.problems == [
        'has both "appPrefix" and "app-prefix": use one',
        'app: "x" has both "data-type" and "data_type": use one',
    ]

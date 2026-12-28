"""Tests for core/config.py — pure functions and CLI main()."""

import io
import json
import os
import stat
from pathlib import Path

import pytest

from core.config import (
    _format_output,
    _parse_value,
    delete_value,
    get_value,
    load_config,
    main,
    migrate_yaml_config,
    parse_yaml_config,
    save_config,
    set_value,
)


@pytest.fixture(autouse=True)
def _mock_sleep(monkeypatch):
    sleep_calls = []
    monkeypatch.setattr("time.sleep", lambda s: sleep_calls.append(s))
    return sleep_calls


# ---------------------------------------------------------------------------
# Pure function tests
# ---------------------------------------------------------------------------


class TestParseValue:
    def test_true(self):
        assert _parse_value("true") is True

    def test_true_mixed_case(self):
        assert _parse_value("True") is True

    def test_false(self):
        assert _parse_value("false") is False

    def test_false_mixed_case(self):
        assert _parse_value("FALSE") is False

    def test_integer(self):
        assert _parse_value("42") == 42

    def test_negative_integer(self):
        assert _parse_value("-7") == -7

    def test_string(self):
        assert _parse_value("hello") == "hello"

    def test_float_stays_string(self):
        assert _parse_value("3.14") == "3.14"


class TestFormatOutput:
    def test_none(self):
        assert _format_output(None) == ""

    def test_dict(self):
        assert _format_output({"a": 1}) == '{"a": 1}'

    def test_list(self):
        assert _format_output([1, 2]) == "[1, 2]"

    def test_bool_true(self):
        assert _format_output(True) == "true"

    def test_bool_false(self):
        assert _format_output(False) == "false"

    def test_int(self):
        assert _format_output(42) == "42"

    def test_string(self):
        assert _format_output("hello") == "hello"


class TestGetValue:
    def test_simple_key(self):
        assert get_value({"a": 1}, "a") == 1

    def test_nested_key(self):
        cfg = {"backend": {"target": "phoenix"}}
        assert get_value(cfg, "backend.target") == "phoenix"

    def test_missing_key(self):
        assert get_value({"a": 1}, "b") is None

    def test_missing_nested_key(self):
        assert get_value({"a": {"b": 1}}, "a.c") is None

    def test_partial_path_non_dict(self):
        assert get_value({"a": "scalar"}, "a.b") is None


class TestSetValue:
    def test_creates_nested_path(self):
        cfg = {}
        set_value(cfg, "a.b.c", 42)
        assert cfg == {"a": {"b": {"c": 42}}}

    def test_overwrites_existing(self):
        cfg = {"a": {"b": 1}}
        set_value(cfg, "a.b", 2)
        assert cfg["a"]["b"] == 2

    def test_creates_intermediate_dicts(self):
        cfg = {"a": "old"}
        set_value(cfg, "a.b", 1)
        assert cfg == {"a": {"b": 1}}

    def test_returns_config(self):
        cfg = {}
        result = set_value(cfg, "x", 1)
        assert result is cfg


class TestDeleteValue:
    def test_removes_key(self):
        cfg = {"a": 1, "b": 2}
        delete_value(cfg, "a")
        assert cfg == {"b": 2}

    def test_removes_nested_key(self):
        cfg = {"a": {"b": 1, "c": 2}}
        delete_value(cfg, "a.b")
        assert cfg == {"a": {"c": 2}}

    def test_missing_key_noop(self):
        cfg = {"a": 1}
        delete_value(cfg, "b")
        assert cfg == {"a": 1}

    def test_non_dict_parent(self):
        cfg = {"a": "scalar"}
        delete_value(cfg, "a.b")
        assert cfg == {"a": "scalar"}

    def test_returns_config(self):
        cfg = {"a": 1}
        result = delete_value(cfg, "a")
        assert result is cfg


# ---------------------------------------------------------------------------
# save_config / load_config
# ---------------------------------------------------------------------------


class TestSaveConfig:
    def test_writes_valid_json(self, tmp_path):
        path = tmp_path / "config.json"
        save_config({"a": 1}, config_path=str(path))
        data = json.loads(path.read_text())
        assert data == {"a": 1}

    def test_creates_parent_dirs(self, tmp_path):
        path = tmp_path / "sub" / "dir" / "config.json"
        save_config({"x": "y"}, config_path=str(path))
        assert path.exists()

    def test_permissions_600(self, tmp_path):
        path = tmp_path / "config.json"
        save_config({}, config_path=str(path))
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode == 0o600


class TestLoadConfig:
    def test_missing_file_returns_empty(self, tmp_path):
        assert load_config(str(tmp_path / "nope.json")) == {}

    def test_empty_file_returns_empty(self, tmp_path):
        path = tmp_path / "empty.json"
        path.write_text("")
        assert load_config(str(path)) == {}

    def test_null_file_returns_empty(self, tmp_path):
        path = tmp_path / "null.json"
        path.write_text("null")
        assert load_config(str(path)) == {}

    def test_loads_valid_json(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"a": 1}, indent=2))
        assert load_config(str(path)) == {"a": 1}

    def test_non_mapping_raises(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text('["item1", "item2"]')
        with pytest.raises(ValueError, match="not a JSON mapping"):
            load_config(str(path))

    def test_malformed_json_raises(self, tmp_path):
        path = tmp_path / "bad.json"
        path.write_text("{not valid json")
        with pytest.raises(ValueError, match="Malformed JSON"):
            load_config(str(path))


# ---------------------------------------------------------------------------
# CLI main() tests
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_config(tmp_harness_dir, sample_config, monkeypatch):
    """Patch core.config.CONFIG_FILE to the tmp harness config path."""
    config_path = str(tmp_harness_dir / "config.json")
    monkeypatch.setattr("core.config.CONFIG_FILE", config_path)
    return config_path


class TestMainGet:
    def test_get_existing_key(self, cli_config, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["config.py", "get", "harnesses.claude-code.target"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert capsys.readouterr().out.strip() == "phoenix"

    def test_get_nonexistent_key(self, cli_config, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["config.py", "get", "nonexistent.key"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert capsys.readouterr().out.strip() == ""

    def test_get_missing_arg(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py", "get"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1


class TestMainSet:
    def test_set_value(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py", "set", "harnesses.codex.collector.port", "9999"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        data = json.loads(Path(cli_config).read_text())
        assert data["harnesses"]["codex"]["collector"]["port"] == 9999

    def test_set_missing_args(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py", "set", "key"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1


class TestMainDelete:
    def test_delete_key(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py", "delete", "harnesses.codex"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        data = json.loads(Path(cli_config).read_text())
        assert "codex" not in data["harnesses"]

    def test_delete_missing_arg(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py", "delete"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1


class TestMainDump:
    def test_dump_prints_json(self, cli_config, monkeypatch, capsys):
        monkeypatch.setattr("sys.argv", ["config.py", "dump"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        output = capsys.readouterr().out
        data = json.loads(output)
        assert data["harnesses"]["claude-code"]["target"] == "phoenix"


class TestMainExists:
    def test_exists_when_present(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py", "exists"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0

    def test_exists_when_missing(self, tmp_harness_dir, monkeypatch):
        missing = str(tmp_harness_dir / "no_such_config.json")
        monkeypatch.setattr("core.config.CONFIG_FILE", missing)
        monkeypatch.setattr("sys.argv", ["config.py", "exists"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1


class TestMainWrite:
    def test_write_from_stdin(self, cli_config, monkeypatch):
        input_json = json.dumps({"new_key": "new_value"}, indent=2)
        monkeypatch.setattr("sys.stdin", io.StringIO(input_json))
        monkeypatch.setattr("sys.argv", ["config.py", "write"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        data = json.loads(Path(cli_config).read_text())
        assert data == {"new_key": "new_value"}

    def test_write_empty_stdin(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        monkeypatch.setattr("sys.argv", ["config.py", "write"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        data = json.loads(Path(cli_config).read_text())
        assert data == {}

    def test_write_non_mapping_fails(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.stdin", io.StringIO('["item"]'))
        monkeypatch.setattr("sys.argv", ["config.py", "write"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1


class TestMainEdgeCases:
    def test_no_args(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1

    def test_unknown_command(self, cli_config, monkeypatch):
        monkeypatch.setattr("sys.argv", ["config.py", "bogus"])
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1


# ---------------------------------------------------------------------------
# parse_yaml_config
# ---------------------------------------------------------------------------


class TestParseYamlConfig:
    def test_empty_string(self):
        assert parse_yaml_config("") == {}

    def test_whitespace_only(self):
        assert parse_yaml_config("   \n  \n\t\n") == {}

    def test_full_config_roundtrips(self):
        text = (
            "harnesses:\n"
            "  claude-code:\n"
            "    project_name: claude-code\n"
            "    target: arize\n"
            "    endpoint: https://otlp.arize.com\n"
            "    api_key: sk-abc123\n"
            "    space_id: space-42\n"
        )
        assert parse_yaml_config(text) == {
            "harnesses": {
                "claude-code": {
                    "project_name": "claude-code",
                    "target": "arize",
                    "endpoint": "https://otlp.arize.com",
                    "api_key": "sk-abc123",
                    "space_id": "space-42",
                }
            }
        }

    def test_top_level_scalar_string(self):
        assert parse_yaml_config("user_id: someone") == {"user_id": "someone"}

    def test_logging_block_bools(self):
        text = "logging:\n  prompts: true\n  tool_details: false\n"
        result = parse_yaml_config(text)
        assert result["logging"]["prompts"] is True
        assert result["logging"]["tool_details"] is False

    def test_attributes_int_and_bool(self):
        text = "attributes:\n  session: 42\n  enabled: true\n"
        result = parse_yaml_config(text)
        assert result["attributes"]["session"] == 42
        assert isinstance(result["attributes"]["session"], int)
        assert result["attributes"]["enabled"] is True

    def test_double_quoted_value_with_colon(self):
        result = parse_yaml_config('note: "a: b"')
        assert result["note"] == "a: b"

    def test_single_quoted_value_with_doubled_quote(self):
        result = parse_yaml_config("name: 'it''s fine'")
        assert result["name"] == "it's fine"

    def test_comments_and_blank_lines_ignored(self):
        text = (
            "# leading comment\n"
            "\n"
            "user_id: someone\n"
            "   # indented comment\n"
            "\n"
            "logging:\n"
            "  prompts: true\n"
        )
        assert parse_yaml_config(text) == {
            "user_id": "someone",
            "logging": {"prompts": True},
        }

    def test_url_value_preserved_verbatim(self):
        result = parse_yaml_config("endpoint: https://otlp.arize.com:443/v1")
        assert result["endpoint"] == "https://otlp.arize.com:443/v1"


# ---------------------------------------------------------------------------
# migrate_yaml_config
# ---------------------------------------------------------------------------


class TestMigrateYamlConfig:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("{}\n", {}),
            ("harnesses: {}\n", {"harnesses": {}}),
            ("harnesses:\n  claude-code: {}\n", {"harnesses": {"claude-code": {}}}),
        ],
    )
    def test_empty_mappings_from_legacy_writer_are_preserved(self, tmp_path, text, expected):
        yaml_path = tmp_path / "config.yaml"
        json_path = tmp_path / "config.json"
        yaml_path.write_text(text)
        assert migrate_yaml_config(yaml_path, json_path) is True
        assert json.loads(json_path.read_text()) == expected
        assert yaml_path.with_name("config.yaml.bak").read_text() == text

    @pytest.mark.parametrize("text", ["not yaml", "harnesses: [claude-code]\n"])
    @pytest.mark.parametrize("strict", [False, True])
    def test_invalid_legacy_inventory_is_not_migrated(self, tmp_path, text, strict):
        yaml_path = tmp_path / "config.yaml"
        json_path = tmp_path / "config.json"
        yaml_path.write_text(text)
        if strict:
            with pytest.raises(ValueError):
                migrate_yaml_config(yaml_path, json_path, strict=True)
        else:
            assert migrate_yaml_config(yaml_path, json_path) is False
        assert yaml_path.read_text() == text
        assert not json_path.exists()

    def test_happy_path(self, tmp_path, monkeypatch):
        yaml_path = tmp_path / "config.yaml"
        json_path = tmp_path / "config.json"
        yaml_path.write_text(
            "harnesses:\n"
            "  claude-code:\n"
            "    project_name: claude-code\n"
            "    target: arize\n"
            "    endpoint: https://otlp.arize.com\n"
            "    api_key: sk-abc123\n"
            "user_id: someone\n"
        )
        monkeypatch.setattr("core.config.CONFIG_FILE", json_path)
        monkeypatch.setattr("core.config.CONFIG_FILE_YAML", yaml_path)

        assert migrate_yaml_config() is True

        assert json.loads(json_path.read_text()) == {
            "harnesses": {
                "claude-code": {
                    "project_name": "claude-code",
                    "target": "arize",
                    "endpoint": "https://otlp.arize.com",
                    "api_key": "sk-abc123",
                }
            },
            "user_id": "someone",
        }
        assert (tmp_path / "config.yaml.bak").exists()
        assert not yaml_path.exists()
        mode = stat.S_IMODE(os.stat(json_path).st_mode)
        assert mode == 0o600

    def test_noop_when_json_exists(self, tmp_path, monkeypatch):
        yaml_path = tmp_path / "config.yaml"
        json_path = tmp_path / "config.json"
        yaml_path.write_text("user_id: from_yaml\n")
        json_path.write_text(json.dumps({"user_id": "from_json"}))
        monkeypatch.setattr("core.config.CONFIG_FILE", json_path)
        monkeypatch.setattr("core.config.CONFIG_FILE_YAML", yaml_path)

        assert migrate_yaml_config() is False
        assert json.loads(json_path.read_text()) == {"user_id": "from_json"}
        assert yaml_path.exists()
        assert not (tmp_path / "config.yaml.bak").exists()

    def test_noop_when_no_yaml(self, tmp_path, monkeypatch):
        yaml_path = tmp_path / "config.yaml"
        json_path = tmp_path / "config.json"
        monkeypatch.setattr("core.config.CONFIG_FILE", json_path)
        monkeypatch.setattr("core.config.CONFIG_FILE_YAML", yaml_path)

        assert migrate_yaml_config() is False
        assert not json_path.exists()

    def test_fail_soft_on_parse_error(self, tmp_path, monkeypatch):
        yaml_path = tmp_path / "config.yaml"
        json_path = tmp_path / "config.json"
        yaml_path.write_text("user_id: someone\n")
        monkeypatch.setattr("core.config.CONFIG_FILE", json_path)
        monkeypatch.setattr("core.config.CONFIG_FILE_YAML", yaml_path)

        def _boom(_text):
            raise ValueError("bad parse")

        monkeypatch.setattr("core.config.parse_yaml_config", _boom)

        assert migrate_yaml_config() is False
        assert yaml_path.exists()
        assert not json_path.exists()


class TestMainMigrate:
    def test_migrate_creates_json(self, tmp_path, monkeypatch, capsys):
        yaml_path = tmp_path / "config.yaml"
        json_path = tmp_path / "config.json"
        yaml_path.write_text("user_id: someone\n")
        monkeypatch.setattr("core.config.CONFIG_FILE", json_path)
        monkeypatch.setattr("core.config.CONFIG_FILE_YAML", yaml_path)
        monkeypatch.setattr("sys.argv", ["config.py", "migrate"])

        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert json_path.exists()
        assert json.loads(json_path.read_text()) == {"user_id": "someone"}

    def test_migrate_noop_exits_zero(self, tmp_path, monkeypatch):
        json_path = tmp_path / "config.json"
        yaml_path = tmp_path / "config.yaml"
        monkeypatch.setattr("core.config.CONFIG_FILE", json_path)
        monkeypatch.setattr("core.config.CONFIG_FILE_YAML", yaml_path)
        monkeypatch.setattr("sys.argv", ["config.py", "migrate"])

        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert not json_path.exists()


class TestReadJsonFile:
    def test_ok(self, tmp_path):
        from core.config import read_json_file

        path = tmp_path / "a.json"
        path.write_text('{"a": 1}')
        assert read_json_file(path) == ({"a": 1}, "ok")

    def test_missing(self, tmp_path):
        from core.config import read_json_file

        assert read_json_file(tmp_path / "nope.json") == (None, "missing")

    @pytest.mark.parametrize("text", ["{broken", "\xff"])
    def test_unreadable(self, tmp_path, text):
        from core.config import read_json_file

        path = tmp_path / "a.json"
        path.write_bytes(text.encode("latin-1"))
        assert read_json_file(path) == (None, "unreadable")

    def test_directory_is_unreadable(self, tmp_path):
        from core.config import read_json_file

        assert read_json_file(tmp_path) == (None, "unreadable")


class TestJsonField:
    @pytest.mark.parametrize(
        "data, keys, expected",
        [
            ({"a": {"b": 2}}, ("a", "b"), (2, "ok")),
            ({"a": {"b": None}}, ("a", "b"), (None, "ok")),
            ({"a": {}}, ("a", "b"), (None, "missing")),
            ({}, ("a", "b"), (None, "missing")),
            ({"a": []}, ("a", "b"), (None, "unreadable")),
            ([], ("a",), (None, "unreadable")),
            ({"a": 1}, (), ({"a": 1}, "ok")),
        ],
    )
    def test_walk(self, data, keys, expected):
        from core.config import json_field

        assert json_field(data, *keys) == expected

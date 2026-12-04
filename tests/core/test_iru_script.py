"""scripts/iru_script.py, with the Iru API mocked."""

from __future__ import annotations

import importlib.util
import io
import urllib.error

import pytest

from tests._pyproject import REPO_ROOT

_spec = importlib.util.spec_from_file_location("iru_script", REPO_ROOT / "scripts" / "iru_script.py")
iru_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(iru_script)

INSTALL_SH = REPO_ROOT / "scripts" / "mdm" / "macos" / "install.sh"
REPO = INSTALL_SH.read_text()
SECRET = "sk-live # with spaces"
ENV = {"IRU_API_URL": "https://iru.example/", "IRU_SCRIPT_ID": "abc", "IRU_API_TOKEN": "tok-secret"}


def _live(**values: str) -> str:
    lines, start, end, _ = iru_script.parse_settings(REPO)
    out = []
    for line in lines[start:end]:
        key = line.split("=", 1)[0]
        if key in values:
            rest = line.split('"', 2)[2]
            line = f'{key}="{values[key]}"{rest}'
        out.append(line)
    return "".join(lines[:start] + out + lines[end:])


def _settings(script: str) -> dict[str, str]:
    return iru_script.parse_settings(script)[3]


def test_live_values_kept_version_forced_and_comments_kept():
    live = _live(API_KEY=SECRET, HARNESSES="claude-code cursor", PACKAGE_VERSION="0.1.0")
    body, dropped = iru_script.build_body(REPO, live, "0.2.0")
    s = _settings(body)
    assert s["API_KEY"] == SECRET
    assert s["HARNESSES"] == "claude-code cursor"
    assert s["PACKAGE_VERSION"] == "0.2.0"
    assert dropped == []
    assert "# ARIZE_API_KEY: Arize API key (never printed)" in body


def test_repo_only_setting_keeps_repo_value_and_live_only_is_dropped():
    repo = REPO.replace('API_KEY=""', 'NEW_ONE="repo default"\nAPI_KEY=""', 1)
    live = REPO.replace('API_KEY=""', 'OLD_ONE="x"\nAPI_KEY=""', 1)
    body, dropped = iru_script.build_body(repo, live, "0.2.0")
    s = _settings(body)
    assert s["NEW_ONE"] == "repo default"
    assert "OLD_ONE" not in s
    assert dropped == ["OLD_ONE"]


def test_escaped_quotes_carry_over():
    body, _ = iru_script.build_body(REPO, _live(SPACE_ID=r"a \"b\" c"), "0.2.0")
    assert _settings(body)["SPACE_ID"] == r"a \"b\" c"


def test_unchanged_result_equals_live():
    live = _live(API_KEY=SECRET, PACKAGE_VERSION="0.2.0")
    assert iru_script.build_body(REPO, live, "0.2.0")[0] == live


@pytest.mark.parametrize("script", ["#!/bin/bash\necho hi\n", ""])
def test_missing_settings_block_is_an_error(script):
    with pytest.raises(iru_script.ScriptError, match="no Settings block"):
        iru_script.build_body(REPO, script, "0.2.0")


def test_missing_version_line_is_an_error():
    repo = "\n".join(line for line in REPO.splitlines() if not line.startswith("PACKAGE_VERSION="))
    with pytest.raises(iru_script.ScriptError, match="no PACKAGE_VERSION line"):
        iru_script.build_body(repo, REPO, "0.2.0")


@pytest.mark.parametrize("bad", ['API_KEY="$(id)"', "API_KEY=unquoted", 'API_KEY="a"b"'])
def test_unparsable_setting_is_an_error_without_its_value(bad):
    live = REPO.replace('API_KEY=""', bad, 1)
    with pytest.raises(iru_script.ScriptError) as e:
        iru_script.build_body(REPO, live, "0.2.0")
    assert bad not in str(e.value)
    assert "line" in str(e.value)


class FakeIru:
    def __init__(self, script: str):
        self.script = script
        self.calls: list[tuple[str, str]] = []
        self.store = True

    def __call__(self, method, url, token, body=None):
        assert token == "tok-secret"
        self.calls.append((method, url))
        if method == "PATCH":
            assert set(body) == {"script"}
            if self.store:
                self.script = body["script"]
            return {}
        return {"script": self.script}


@pytest.fixture
def fake(monkeypatch):
    f = FakeIru(_live(API_KEY=SECRET, PACKAGE_VERSION="0.1.0"))
    monkeypatch.setattr(iru_script, "_request", f)
    return f


def _run(capsys, version="0.2.0", env=ENV, install_sh=INSTALL_SH):
    code = iru_script.run(version, install_sh, dict(env))
    out = capsys.readouterr().out
    assert SECRET not in out and "tok-secret" not in out
    return code, out


def test_updates_and_verifies(fake, capsys):
    code, out = _run(capsys)
    assert code == 0 and "updated to 0.2.0" in out
    assert [m for m, _ in fake.calls] == ["GET", "PATCH", "GET"]
    assert fake.calls[0][1] == "https://iru.example/api/v1/library/custom-scripts/abc"
    assert _settings(fake.script)["API_KEY"] == SECRET


def test_unchanged_skips_patch(fake, capsys):
    fake.script = _live(API_KEY=SECRET, PACKAGE_VERSION="0.2.0")
    code, out = _run(capsys)
    assert code == 0 and "not updated" in out
    assert [m for m, _ in fake.calls] == ["GET"]


def test_update_not_applied_fails(fake, capsys):
    fake.store = False
    with pytest.raises(iru_script.ScriptError, match="does not set PACKAGE_VERSION"):
        _run(capsys)


@pytest.mark.parametrize("version", ["0.2.0rc1", "0.2.0a1", "0.2.0b2", "0.2.0.dev3"])
def test_prerelease_skips_before_token_check(fake, capsys, version):
    code, out = _run(capsys, version=version, env={})
    assert code == 0 and "pre-release" in out
    assert fake.calls == []


def test_post_release_is_stable(fake, capsys):
    assert _run(capsys, version="0.2.0.post1")[0] == 0
    assert fake.calls


def test_no_token_succeeds_without_calls(fake, capsys):
    code, out = _run(capsys, env={**ENV, "IRU_API_TOKEN": ""})
    assert code == 0 and "IRU_API_TOKEN is not set" in out
    assert fake.calls == []


@pytest.mark.parametrize("missing", ["IRU_API_URL", "IRU_SCRIPT_ID"])
def test_missing_variable_fails_before_calls(fake, capsys, missing):
    with pytest.raises(iru_script.ScriptError, match=missing):
        _run(capsys, env={**ENV, missing: ""})
    assert fake.calls == []


def test_tag_without_install_sh_fails_before_calls(fake, capsys, tmp_path):
    with pytest.raises(iru_script.ScriptError, match="no install.sh"):
        _run(capsys, install_sh=tmp_path / "install.sh")
    assert fake.calls == []


def test_tag_without_version_line_fails_before_calls(fake, capsys, tmp_path):
    p = tmp_path / "install.sh"
    p.write_text(REPO.replace('PACKAGE_VERSION=""', 'OTHER=""', 1))
    with pytest.raises(iru_script.ScriptError, match="no PACKAGE_VERSION line"):
        _run(capsys, install_sh=p)
    assert fake.calls == []


@pytest.mark.parametrize("response", [{}, {"script": ""}, {"script": None}])
def test_fetch_without_script_fails(fake, capsys, response, monkeypatch):
    monkeypatch.setattr(iru_script, "_request", lambda *a, **k: response)
    with pytest.raises(iru_script.ScriptError, match="has no script"):
        _run(capsys)


def test_main_prints_error_and_exits_1(fake, capsys, monkeypatch):
    for k, v in {**ENV, "IRU_SCRIPT_ID": ""}.items():
        monkeypatch.setenv(k, v)
    assert iru_script.main(["0.2.0", str(INSTALL_SH)]) == 1
    assert "::error::IRU_SCRIPT_ID not set" in capsys.readouterr().out


def _raise(exc):
    def urlopen(req, timeout):
        assert req.get_header("Authorization") == "Bearer tok-secret"
        assert timeout == 30
        raise exc

    return urlopen


@pytest.mark.parametrize(
    ("exc", "message"),
    [
        (urllib.error.HTTPError("u", 503, "x", {}, io.BytesIO()), "HTTP 503"),
        (urllib.error.URLError(ConnectionRefusedError()), "ConnectionRefusedError"),
        (TimeoutError(), "TimeoutError"),
    ],
)
def test_request_errors_name_status_or_transport(monkeypatch, exc, message):
    monkeypatch.setattr(iru_script, "_open", _raise(exc))
    with pytest.raises(iru_script.ScriptError, match=message) as e:
        iru_script._request("GET", "https://iru.example/x", "tok-secret")
    assert "tok-secret" not in str(e.value)


def test_request_sends_json_patch(monkeypatch):
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen.update(method=req.get_method(), body=req.data, ctype=req.get_header("Content-type"))
        return Resp(b"{}")

    monkeypatch.setattr(iru_script, "_open", urlopen)
    assert iru_script._request("PATCH", "https://iru.example/x", "t", {"script": "s"}) == {}
    assert seen == {"method": "PATCH", "body": b'{"script": "s"}', "ctype": "application/json"}


@pytest.mark.parametrize("filler", ["\n", "# IT note\n", "  \n"])
def test_blank_or_comment_inside_live_block_keeps_later_values(filler):
    live = _live(API_KEY=SECRET, HARNESSES="claude-code").replace("HARNESSES=", f"{filler}HARNESSES=", 1)
    body, dropped = iru_script.build_body(REPO, live, "0.2.0")
    assert _settings(body)["HARNESSES"] == "claude-code"
    assert _settings(body)["API_KEY"] == SECRET
    assert dropped == []


def test_indented_live_setting_carries_over():
    live = _live(HARNESSES="cursor").replace('HARNESSES="cursor"', '  HARNESSES="cursor"', 1)
    assert _settings(iru_script.build_body(REPO, live, "0.2.0")[0])["HARNESSES"] == "cursor"


def test_block_ends_before_the_fallback_lines():
    s = _settings(REPO)
    assert "PACKAGE_VERSION" in s and "LOG_TOOL_CONTENT" in s
    assert "PACKAGE" not in s and "UV_VERSION" not in s


def test_run_logs_dropped_name_without_value(fake, capsys):
    fake.script = fake.script.replace('API_KEY="', f'OLD_ONE="{SECRET}"\nAPI_KEY="', 1)
    code, out = _run(capsys)
    assert code == 0
    assert "::notice::dropped setting OLD_ONE" in out


def test_redirect_is_not_followed():
    import http.server
    import threading

    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, self.headers.get("Authorization")))
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/start"
        with pytest.raises(iru_script.ScriptError, match="HTTP 302"):
            iru_script._request("GET", url, "tok-secret")
    finally:
        server.shutdown()
    assert [p for p, _ in hits] == ["/start"]

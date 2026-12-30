"""zhiwen 启动预检：后端未启动时给出明确指引，而不是进 REPL 后报连接错误。"""

from __future__ import annotations

import sys

import pytest

import cli_agent
from cli import http as cli_http


def test_check_backend_none_on_connection_error(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(cli_http, "http_json", boom)
    assert cli_http.check_backend("http://127.0.0.1:9") is None


def test_check_backend_returns_health_payload(monkeypatch):
    monkeypatch.setattr(cli_http, "http_json", lambda *a, **k: {"status": "ok"})
    assert cli_http.check_backend("http://127.0.0.1:8000") == {"status": "ok"}


def test_auth_headers_prefers_env_then_token_file(monkeypatch, tmp_path):
    token_file = tmp_path / ".api_token"
    monkeypatch.setattr(cli_http, "_api_token_files", lambda: [str(token_file)])
    monkeypatch.setenv("ZHIWEN_API_TOKEN", "env-token")
    assert cli_http.auth_headers() == {"Authorization": "Bearer env-token"}
    monkeypatch.delenv("ZHIWEN_API_TOKEN", raising=False)
    assert cli_http.auth_headers() == {}
    token_file.write_text("\ufefffile-token\n", encoding="utf-8")
    assert cli_http.auth_headers() == {"Authorization": "Bearer file-token"}


def test_maybe_prompt_workspace_trust_skips_non_tty(monkeypatch):
    called = []
    monkeypatch.setattr(cli_http, "http_json", lambda *a, **k: called.append(a))

    class _Stdin:
        def isatty(self):
            return False

    monkeypatch.setattr(sys, "stdin", _Stdin())
    cli_http.maybe_prompt_workspace_trust("http://127.0.0.1:8000", ".")
    assert called == []


def test_main_exits_with_startup_hint_when_backend_down(monkeypatch, capsys):
    monkeypatch.setattr(cli_agent, "check_backend", lambda base: None)
    monkeypatch.setattr(sys, "argv", ["cli_agent.py"])
    with pytest.raises(SystemExit) as exc:
        cli_agent.main()
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "后端未启动或不可达" in out
    assert "start_all.bat" in out

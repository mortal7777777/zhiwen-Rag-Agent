"""权限模型 v2 · Phase 1：CLI /permissions 命令展示与撤销（无网络/无后端）。"""

from __future__ import annotations

from cli import commands


def test_show_permissions_prints_mode_rules_and_audit(monkeypatch, capsys):
    calls = []

    def fake_http(base_url, method, path, body=None, timeout=120):
        calls.append((method, path))
        if path.startswith("/api/settings/permission-rules") and method == "GET":
            return {
                "summary": {
                    "mode": "auto",
                    "execution_env": "host",
                    "bypass_host_warning": False,
                },
                "rules": [
                    {
                        "id": "r1",
                        "effect": "allow",
                        "scope": "workspace",
                        "matcher": {
                            "kind": "command",
                            "program": "pytest",
                            "args_prefix": ["-q"],
                        },
                        "expires_at": "2027-01-01T00:00:00+08:00",
                    }
                ],
                "legacy_allowlist": {
                    "total": 2,
                    "convertible": [{"command": "git status"}],
                    "skipped": [{"command": "ls", "reason": "过于宽泛"}],
                },
            }
        if path.startswith("/api/settings/permission-audit"):
            return {
                "decisions": [
                    {
                        "ts": "2026-12-23T10:00:00+08:00",
                        "decision": "ask",
                        "tool": "bash",
                        "policy_source": "external_side_effect",
                        "reason": "对外副作用",
                    }
                ]
            }
        return {}

    monkeypatch.setattr(commands, "http_json", fake_http)
    commands.show_permissions("http://x", "")
    out = capsys.readouterr().out
    assert "权限模式：auto" in out
    assert "pytest -q" in out
    assert "r1" in out
    assert "旧命令白名单：2 条" in out
    assert "external_side_effect" in out
    assert ("GET", "/api/settings/permission-rules") in calls
    assert any(p.startswith("/api/settings/permission-audit") for _, p in calls)


def test_show_permissions_revoke_calls_delete(monkeypatch, capsys):
    calls = []

    def fake_http(base_url, method, path, body=None, timeout=120):
        calls.append((method, path))
        return {"ok": True}

    monkeypatch.setattr(commands, "http_json", fake_http)
    commands.show_permissions("http://x", "revoke r1")
    assert calls == [
        ("DELETE", "/api/settings/permission-rules/r1"),
    ]
    assert "已撤销规则：r1" in capsys.readouterr().out


def test_show_permissions_bypass_host_warning(monkeypatch, capsys):
    monkeypatch.setattr(
        commands,
        "http_json",
        lambda *a, **k: {
            "summary": {
                "mode": "bypass",
                "execution_env": "host",
                "bypass_host_warning": True,
            },
            "rules": [],
            "legacy_allowlist": {"total": 0},
        },
    )
    commands.show_permissions("http://x", "audit")
    out = capsys.readouterr().out
    assert "Bypass 在 host 下等价本机用户权限" in out

"""SearXNG 状态探测 / 容器启停 / 设置接口（全部外部依赖 mock，不需要 Docker 与网络）。"""

from __future__ import annotations

import app.api.fs as fs_api
import app.searxng_control as sc
from app.api import settings as settings_api


def _probe_result(reachable: bool, error: str = "") -> dict:
    return {"reachable": reachable, "status_code": 200 if reachable else 0, "error": error}


def _fake_docker(monkeypatch, handler):
    calls: list[list[str]] = []

    def fake(args, timeout=0):
        calls.append(list(args))
        return handler(args)

    monkeypatch.setattr(sc, "_run_docker", fake)
    return calls


def test_status_reachable_skips_docker(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(True))
    monkeypatch.setattr(
        sc, "_docker_exe", lambda: (_ for _ in ()).throw(AssertionError("可达时不应探测 Docker"))
    )
    out = sc.status("http://127.0.0.1:8888/")
    assert out["reachable"] is True
    assert out["reason"] == "reachable"
    assert out["base_url"] == "http://127.0.0.1:8888"


def test_status_no_url(monkeypatch):
    out = sc.status("  ")
    assert out["reason"] == "no_url"
    assert out["can_start"] is False


def test_status_no_docker(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: None)
    out = sc.status("http://127.0.0.1:8888")
    assert out["reason"] == "no_docker"
    assert out["docker"]["installed"] is False
    assert out["can_start"] is False
    assert "Docker" in out["hint"]


def test_status_engine_down_windows_can_start(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")
    monkeypatch.setattr(sc, "_IS_WINDOWS", True)
    _fake_docker(monkeypatch, lambda args: (1, "", "error during connect"))
    out = sc.status("http://127.0.0.1:8888")
    assert out["reason"] == "engine_down"
    assert out["can_start"] is True


def test_status_no_container(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")
    _fake_docker(monkeypatch, lambda args: (0, "29.9.3" if args[0] == "info" else "", ""))
    out = sc.status("http://127.0.0.1:8888")
    assert out["reason"] == "no_container"
    assert out["container"] is None
    assert out["can_start"] is True


def test_status_container_stopped(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")

    def handler(args):
        if args[0] == "info":
            return 0, "29.9.3", ""
        return 0, "zhiwen-searxng	searxng/searxng:latest	Exited (0) 2 hours ago", ""

    _fake_docker(monkeypatch, handler)
    out = sc.status("http://127.0.0.1:8888")
    assert out["reason"] == "container_stopped"
    assert out["container"]["name"] == "zhiwen-searxng"
    assert out["container"]["running"] is False
    assert out["can_start"] is True


def test_status_container_running_but_unreachable(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")

    def handler(args):
        if args[0] == "info":
            return 0, "29.9.3", ""
        return 0, "my-searxng	searxng/searxng:latest	Up 2 minutes", ""

    _fake_docker(monkeypatch, handler)
    out = sc.status("http://localhost:8888")
    assert out["reason"] == "unreachable"
    assert out["container"]["running"] is True
    assert out["can_start"] is False
    # 未发布宿主端口（compose 旧配置）时给出重建提示
    assert "没有发布宿主端口" in out["hint"]


def test_status_unreachable_with_published_port(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")

    def handler(args):
        if args[0] == "info":
            return 0, "29.9.3", ""
        return 0, "zhiwen-searxng\tsearxng/searxng:latest\tUp 2 minutes\t127.0.0.1:8888->8888/tcp", ""

    _fake_docker(monkeypatch, handler)
    out = sc.status("http://localhost:8888")
    assert out["reason"] == "unreachable"
    assert out["container"]["ports"] == "127.0.0.1:8888->8888/tcp"
    assert "没有发布宿主端口" not in out["hint"]


def test_find_container_ignores_unrelated_names(monkeypatch):
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")
    _fake_docker(
        monkeypatch,
        lambda args: (0, "redis-cache|redis:7|Up 1 hour\npgvector|pgvector/pg16|Exited (0)", ""),
    )
    assert sc.find_container() is None


def test_start_already_running_skips_docker(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(True))
    monkeypatch.setattr(
        sc, "_ensure_engine", lambda: (_ for _ in ()).throw(AssertionError("不应探测 Docker"))
    )
    out = sc.start("http://127.0.0.1:8888")
    assert out["ok"] is True
    assert out["action"] == "already_running"


def test_start_creates_container_and_waits_health(monkeypatch):
    state = {"created": False}
    probes = iter([False, True])
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(next(probes)))
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")

    def handler(args):
        if args[0] == "info":
            return 0, "29.9.3", ""
        if args[0] == "ps":
            if not state["created"]:
                return 0, "", ""
            return 0, "zhiwen-searxng	searxng/searxng:latest	Up 1 second", ""
        if args[0] == "run":
            state["created"] = True
            return 0, "container-id", ""
        return 1, "", "unexpected"

    calls = _fake_docker(monkeypatch, handler)
    out = sc.start("http://127.0.0.1:8888", wait_seconds=5)
    assert out["ok"] is True
    assert out["action"] == "created"
    assert out["reachable"] is True
    run_calls = [c for c in calls if c[0] == "run"]
    assert run_calls, "应按固定模板创建容器"
    assert "zhiwen-searxng" in run_calls[0]
    assert "8888:8888" in run_calls[0]


def test_start_stops_on_docker_start_failure(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: "docker.exe")

    def handler(args):
        if args[0] == "info":
            return 0, "29.9.3", ""
        if args[0] == "ps":
            return 0, "zhiwen-searxng	searxng/searxng:latest	Exited (1) 1 hour ago", ""
        if args[0] == "start":
            return 1, "", "boom"
        return 1, "", "unexpected"

    _fake_docker(monkeypatch, handler)
    out = sc.start("http://127.0.0.1:8888", wait_seconds=1)
    assert out["ok"] is False
    assert out["reason"] == "start_failed"
    assert "boom" in out["error"]


def test_start_without_docker(monkeypatch):
    monkeypatch.setattr(sc, "probe", lambda base, timeout=3: _probe_result(False, "refused"))
    monkeypatch.setattr(sc, "_docker_exe", lambda: None)
    out = sc.start("http://127.0.0.1:8888", wait_seconds=1)
    assert out["ok"] is False
    assert out["reason"] == "no_docker"


# ---------------- 容器代理注入（2026-12-07） ----------------


def test_create_args_injects_host_proxy_and_no_proxy(monkeypatch):
    """SEARXNG_PROXY 注入容器；回环地址改写成 host.docker.internal，国内引擎直连。"""
    monkeypatch.setenv("SEARXNG_PROXY", "http://127.0.0.1:7890")
    monkeypatch.delenv("SEARXNG_NO_PROXY", raising=False)
    args = sc._create_args()
    assert "HTTP_PROXY=http://host.docker.internal:7890" in args
    assert "HTTPS_PROXY=http://host.docker.internal:7890" in args
    no_proxy = next(arg for arg in args if arg.startswith("NO_PROXY="))
    for host in ("baidu.com", "sogou.com", "cn.bing.com"):
        assert host in no_proxy


def test_create_args_falls_back_to_system_proxy(monkeypatch):
    """未显式配置时沿用宿主机系统代理（Clash 7890），并做容器地址翻译。"""
    monkeypatch.delenv("SEARXNG_PROXY", raising=False)
    monkeypatch.setattr("app.network.system_proxy", lambda: "127.0.0.1:7890")
    args = sc._create_args()
    assert "HTTPS_PROXY=http://host.docker.internal:7890" in args


def test_create_args_proxy_can_be_disabled(monkeypatch):
    monkeypatch.setenv("SEARXNG_PROXY", "off")
    args = sc._create_args()
    assert not any(
        arg.startswith(("HTTP_PROXY=", "HTTPS_PROXY=", "NO_PROXY=")) for arg in args
    )


# ---------------- 设置接口 ----------------


def _stub_settings(monkeypatch, values):
    monkeypatch.setattr(settings_api, "load_overrides", lambda db: None)
    monkeypatch.setattr(settings_api, "get_settings", lambda: object())
    monkeypatch.setattr(
        settings_api, "effective", lambda settings, key: values.get(key)
    )


def test_get_search_status_non_searxng_skips_probe(monkeypatch):
    _stub_settings(
        monkeypatch,
        {"web_search_provider": "duckduckgo", "searxng_base_url": "http://localhost:8888"},
    )
    monkeypatch.setattr(
        sc, "status", lambda base: (_ for _ in ()).throw(AssertionError("不应探测"))
    )
    out = settings_api.get_search_status(db=object())
    assert out["provider"] == "duckduckgo"
    assert out["reason"] == "not_searxng"


def test_get_search_status_includes_chain_and_provider_health(monkeypatch):
    _stub_settings(
        monkeypatch,
        {
            "web_search_provider": "exa",
            "web_search_provider_chain": "exa,searxng,duckduckgo",
            "searxng_base_url": "http://localhost:8888",
            "exa_api_key": "",
            "tavily_api_key": "",
        },
    )
    monkeypatch.setattr(
        sc, "status", lambda base: (_ for _ in ()).throw(AssertionError("非 searxng 不应探测"))
    )
    out = settings_api.get_search_status(db=object())
    assert out["provider"] == "exa"
    assert out["chain"] == ["exa", "searxng", "duckduckgo"]
    assert out["providers"]["exa"]["available"] is True
    assert "免 Key" in out["providers"]["exa"]["note"]
    assert out["providers"]["searxng"]["available"] is True
    assert out["providers"]["duckduckgo"]["available"] is True


def test_get_search_status_passthrough(monkeypatch):
    _stub_settings(
        monkeypatch,
        {"web_search_provider": "searxng", "searxng_base_url": "http://localhost:8888"},
    )
    monkeypatch.setattr(
        sc,
        "status",
        lambda base: {"base_url": base, "reachable": True, "reason": "reachable", "can_start": False},
    )
    out = settings_api.get_search_status(db=object())
    assert out["provider"] == "searxng"
    assert out["reachable"] is True


def test_start_searxng_endpoint_gated_and_returns_status(monkeypatch):
    _stub_settings(
        monkeypatch,
        {"web_search_provider": "searxng", "searxng_base_url": "http://localhost:8888"},
    )
    guarded = []
    monkeypatch.setattr(
        fs_api, "require_local_or_token", lambda request: guarded.append(request)
    )
    monkeypatch.setattr(
        sc,
        "start",
        lambda base: {"ok": True, "action": "started", "reachable": True, "base_url": base},
    )
    sentinel = object()
    out = settings_api.start_searxng(request=sentinel, db=object())
    assert guarded == [sentinel]
    assert out["provider"] == "searxng"
    assert out["ok"] is True
    assert out["action"] == "started"


class _AgentStub:
    def refresh(self):
        pass

    def refresh_chat_only(self):
        pass


class _ServiceStub:
    def refresh(self):
        pass

    def refresh_chat_only(self):
        pass


def _stub_put(monkeypatch, state):
    monkeypatch.setattr(settings_api, "get_settings", lambda: object())
    monkeypatch.setattr(settings_api, "effective", lambda settings, key: state.get(key))

    def save(db, updates, settings=None):
        state.update(updates)
        return dict(state)

    monkeypatch.setattr(settings_api, "save_overrides", save)


def test_put_returns_search_status_on_searxng_transition(monkeypatch):
    state = {
        "web_search_provider": "duckduckgo",
        "searxng_base_url": "http://localhost:8888",
    }
    _stub_put(monkeypatch, state)
    monkeypatch.setattr(
        settings_api,
        "_search_status_payload",
        lambda provider, base: {"provider": provider, "reachable": False, "probe": True},
    )
    out = settings_api.update_settings(
        {"updates": {"web_search_provider": "searxng"}},
        request=None,
        db=object(),
        agent=_AgentStub(),
        service=_ServiceStub(),
    )
    assert out["ok"] is True
    assert out["search_status"]["probe"] is True


def test_put_skips_search_status_when_provider_unchanged(monkeypatch):
    state = {
        "web_search_provider": "searxng",
        "searxng_base_url": "http://localhost:8888",
    }
    _stub_put(monkeypatch, state)
    monkeypatch.setattr(
        settings_api,
        "_search_status_payload",
        lambda provider, base: (_ for _ in ()).throw(AssertionError("不应探测")),
    )
    out = settings_api.update_settings(
        {"updates": {"web_search_max_results": 8}},
        request=None,
        db=object(),
        agent=_AgentStub(),
        service=_ServiceStub(),
    )
    assert out["search_status"] is None

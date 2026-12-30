"""扩展服务 Supervisor 单测：不启动真实 OpenSearch / OCR 进程。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import extension_supervisor as sup_mod
from app import runtime_config
from app.capabilities import capability_enabled
from app.extension_supervisor import (
    ExtensionSupervisor,
    in_container,
    notify_capability_changed,
    resolve_java_home,
    resolve_opensearch_home,
    supervision_enabled,
)


def _settings(tmp_path: Path, **attrs):
    base = dict(
        meta_dir=tmp_path / "meta",
        data_dir=tmp_path / "data",
        opensearch_url="http://127.0.0.1:19200",
        paddle_ocr_url="http://127.0.0.1:18090",
        paddle_ocr_lazy_start=True,
        paddle_ocr_prewarm_on_start=False,
        paddle_ocr_device="cpu",
        paddle_ocr_idle_timeout_s=600,
        paddle_ocr_pages_per_process=300,
    )
    base.update(attrs)
    return SimpleNamespace(**base)


def _set_caps(monkeypatch, **caps):
    monkeypatch.setattr(runtime_config, "_overrides", dict(caps))


# ---------------------------------------------------------------- 部署开关 / 路径


def test_supervision_enabled_explicit_env():
    assert supervision_enabled({"ZHIWEN_SUPERVISE_EXTENSIONS": "0"}) is False
    assert supervision_enabled({"ZHIWEN_SUPERVISE_EXTENSIONS": "false"}) is False
    assert supervision_enabled({"ZHIWEN_SUPERVISE_EXTENSIONS": "1"}) is True
    assert supervision_enabled({"ZHIWEN_SUPERVISE_EXTENSIONS": "TRUE"}) is True


def test_supervision_enabled_defaults_local_on_container_off(monkeypatch):
    monkeypatch.setattr(sup_mod, "in_container", lambda env=None: False)
    assert supervision_enabled({}) is True
    monkeypatch.setattr(sup_mod, "in_container", lambda env=None: True)
    assert supervision_enabled({}) is False


def test_in_container_detects_kubernetes(monkeypatch):
    assert in_container({"KUBERNETES_SERVICE_HOST": "10.0.0.1"}) is True
    monkeypatch.setattr(sup_mod.Path, "exists", lambda self: False)
    assert in_container({}) is False


def test_resolve_opensearch_home(tmp_path):
    env_home = tmp_path / "env-os"
    assert resolve_opensearch_home({"ZHIWEN_OPENSEARCH_HOME": str(env_home)}, tmp_path) == env_home
    (tmp_path / ".zhiwen-opensearch").write_text(
        "﻿  " + str(tmp_path / "ptr-os") + "  \n", encoding="utf-8"
    )
    assert resolve_opensearch_home({}, tmp_path) == tmp_path / "ptr-os"
    (tmp_path / ".zhiwen-opensearch").unlink()
    assert resolve_opensearch_home({}, tmp_path) == Path(sup_mod.DEFAULT_OPENSEARCH_HOME)


def test_resolve_java_home_env_and_machine_fallback(tmp_path):
    jdk = tmp_path / "jdk"
    (jdk / "bin").mkdir(parents=True)
    (jdk / "bin" / "java.exe").write_text("stub", encoding="utf-8")
    assert resolve_java_home({"JAVA_HOME": str(jdk)}, "win32") == str(jdk)
    machine = tmp_path / "jdk-machine"
    (machine / "bin").mkdir(parents=True)
    (machine / "bin" / "java.exe").write_text("stub", encoding="utf-8")

    def fake_run(cmd, **kwargs):
        return SimpleNamespace(stdout=str(machine) + "\n", stderr="")

    assert resolve_java_home({}, "win32", runner=fake_run) == str(machine)
    assert resolve_java_home({}, "win32", runner=lambda *a, **k: SimpleNamespace(stdout="", stderr="")) == ""


# ---------------------------------------------------------------- OpenSearch


def _opensearch_sup(tmp_path, monkeypatch, **attrs):
    settings = _settings(tmp_path, **attrs)
    env = {"ZHIWEN_OPENSEARCH_HOME": str(tmp_path / "os-home")}
    sup = ExtensionSupervisor(settings, env=env, platform="win32", reconcile_interval_s=60)
    spawns: list[Path] = []
    monkeypatch.setattr(sup, "_spawn_opensearch", lambda home: spawns.append(home))
    return sup, spawns


def test_opensearch_disabled_does_not_probe_or_spawn(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=False, ocr_enabled=True)
    sup, spawns = _opensearch_sup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sup,
        "_probe_opensearch",
        lambda timeout=1.5: (_ for _ in ()).throw(AssertionError("关闭时不应探活")),
    )
    out = sup.ensure_opensearch(False)
    assert out["action"] == "disabled"
    assert spawns == []
    assert sup.status_for("knowledge_base")["state"] == "disabled"


def test_opensearch_reuses_running_service(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup, spawns = _opensearch_sup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sup, "_probe_opensearch", lambda timeout=1.5: {"reachable": True, "ready": True, "status": "green"}
    )
    out = sup.ensure_opensearch(True)
    assert out == {"action": "reused", "cluster": "green"}
    assert spawns == []
    assert sup.status_for("knowledge_base")["state"] == "running"


def test_opensearch_launch_is_idempotent_until_ready(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup, spawns = _opensearch_sup(tmp_path, monkeypatch)
    down = {"reachable": False, "ready": False, "status": ""}
    monkeypatch.setattr(sup, "_probe_opensearch", lambda timeout=1.5: down)
    first = sup.ensure_opensearch(True)
    assert first["action"] == "starting"
    assert len(spawns) == 1
    assert spawns[0] == tmp_path / "os-home"
    assert sup.status_for("knowledge_base")["state"] == "starting"
    # 启动中重复调用不会二次拉起
    second = sup.ensure_opensearch(True)
    assert second["action"] == "starting"
    assert len(spawns) == 1
    # 就绪后切 running
    monkeypatch.setattr(
        sup, "_probe_opensearch", lambda timeout=1.5: {"reachable": True, "ready": True, "status": "yellow"}
    )
    assert sup.ensure_opensearch(True)["action"] == "reused"
    assert sup.status_for("knowledge_base")["state"] == "running"


def test_opensearch_spawn_failure_reports_and_cools_down(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup, _ = _opensearch_sup(tmp_path, monkeypatch)
    calls: list[Path] = []

    def fail_spawn(home):
        calls.append(home)
        raise FileNotFoundError("未找到 opensearch.bat")

    monkeypatch.setattr(sup, "_spawn_opensearch", fail_spawn)
    monkeypatch.setattr(
        sup, "_probe_opensearch", lambda timeout=1.5: {"reachable": False, "ready": False, "status": ""}
    )
    first = sup.ensure_opensearch(True)
    assert first["action"] == "unavailable"
    assert first["ok"] is False
    assert "未找到 opensearch.bat" in first["detail"]
    assert sup.status_for("knowledge_base")["state"] == "unavailable"
    # 冷却期内不重复拉起
    second = sup.ensure_opensearch(True)
    assert second["action"] == "cooldown"
    assert len(calls) == 1


def test_opensearch_start_timeout_marks_error(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup, spawns = _opensearch_sup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sup, "_probe_opensearch", lambda timeout=1.5: {"reachable": False, "ready": False, "status": ""}
    )
    sup._os_launching = True
    sup._os_launched_at = time.monotonic() - (sup_mod.OPENSEARCH_START_TIMEOUT_S + 1)
    out = sup.ensure_opensearch(True)
    assert out["action"] == "timeout"
    assert sup.status_for("knowledge_base")["state"] == "error"
    assert spawns == []


def test_opensearch_external_url_not_launched(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup, spawns = _opensearch_sup(
        tmp_path, monkeypatch, opensearch_url="http://search.example:9200"
    )
    monkeypatch.setattr(
        sup,
        "_probe_opensearch",
        lambda timeout=1.5: (_ for _ in ()).throw(AssertionError("外部地址不应本地探活")),
    )
    out = sup.ensure_opensearch(True)
    assert out["action"] == "external"
    assert spawns == []


def test_wait_for_opensearch(tmp_path, monkeypatch):
    sup, _ = _opensearch_sup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sup, "_probe_opensearch", lambda timeout=1.5: {"reachable": True, "ready": True, "status": "green"}
    )
    assert sup.wait_for_opensearch(0.2) is True
    monkeypatch.setattr(
        sup, "_probe_opensearch", lambda timeout=1.5: {"reachable": False, "ready": False, "status": ""}
    )
    assert sup.wait_for_opensearch(0.0) is False


# ---------------------------------------------------------------- OCR Worker


def _ocr_sup(tmp_path, monkeypatch, **attrs):
    from app.rag import paddle_ocr

    settings = _settings(tmp_path, **attrs)
    sup = ExtensionSupervisor(settings, env={}, platform="win32", reconcile_interval_s=60)
    monkeypatch.setattr(sup_mod, "probe_ocr_worker", lambda settings, timeout=1.5: {"ok": False, "status": "stopped"})
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: None)
    return sup


def test_ocr_disabled_and_lazy_does_not_spawn(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch)
    spawns: list[str] = []
    monkeypatch.setattr(sup, "_spawn_ocr_worker", lambda url: spawns.append(url))
    out = sup.ensure_ocr_worker(False)
    assert out["action"] == "disabled"
    out = sup.ensure_ocr_worker(True)
    assert out["action"] == "lazy"
    assert sup.status_for("ocr")["state"] == "lazy"
    assert spawns == []


def test_ocr_health_ready_is_reused(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch)
    monkeypatch.setattr(sup_mod, "probe_ocr_worker", lambda settings, timeout=1.5: {"ok": True})
    out = sup.ensure_ocr_worker(True)
    assert out["action"] == "reused"
    assert sup.status_for("ocr")["state"] == "running"


def test_ocr_prewarm_spawns_and_marks_starting(tmp_path, monkeypatch):
    from app.rag import paddle_ocr

    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch, paddle_ocr_prewarm_on_start=True)
    spawns: list[str] = []

    def fake_spawn(url):
        spawns.append(url)
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(sup, "_spawn_ocr_worker", fake_spawn)
    out = sup.ensure_ocr_worker(True)
    assert out == {"action": "started", "pid": 4321}
    assert spawns == ["http://127.0.0.1:18090"]
    assert sup.status_for("ocr")["state"] == "starting"
    # 本进程拉起的 Worker 仍在加载：不重复拉起
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: SimpleNamespace(pid=4321))
    again = sup.ensure_ocr_worker(True)
    assert again["action"] == "starting"
    assert len(spawns) == 1
    # 就绪后切 running
    monkeypatch.setattr(sup_mod, "probe_ocr_worker", lambda settings, timeout=1.5: {"ok": True})
    assert sup.ensure_ocr_worker(True)["action"] == "reused"
    assert sup.status_for("ocr")["state"] == "running"


def test_ocr_spawn_failure_reports_error_and_cooldown(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch, paddle_ocr_prewarm_on_start=True)
    calls: list[str] = []

    def fail_spawn(url):
        calls.append(url)
        raise FileNotFoundError("缺少 OCR 解释器")

    monkeypatch.setattr(sup, "_spawn_ocr_worker", fail_spawn)
    first = sup.ensure_ocr_worker(True)
    assert first["action"] == "error" and first["ok"] is False
    assert "缺少 OCR 解释器" in first["detail"]
    assert sup.status_for("ocr")["state"] == "error"
    second = sup.ensure_ocr_worker(True)
    assert second["action"] == "cooldown"
    assert len(calls) == 1


def test_ocr_external_url_not_launched(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(
        tmp_path,
        monkeypatch,
        paddle_ocr_url="http://ocr:8090",
        paddle_ocr_prewarm_on_start=True,
    )
    out = sup.ensure_ocr_worker(True)
    assert out["action"] == "external"
    assert sup.status_for("ocr")["state"] == "external"


def test_ocr_disabled_stops_owned_worker(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch)
    from app.rag import paddle_ocr

    fake_proc = SimpleNamespace(pid=555, poll=lambda: None)
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: fake_proc)
    stopped: list[str] = []
    monkeypatch.setattr(
        sup,
        "stop_ocr_worker",
        lambda reason="disabled": stopped.append(reason) or {"action": "stopped", "ok": True},
    )
    out = sup.ensure_ocr_worker(False)
    assert out["action"] == "stopped"
    assert stopped == ["ocr_disabled"]


def test_stop_ocr_worker_only_stops_owned_process(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch)
    from app.rag import paddle_ocr

    # 无自有进程：不碰外部 Worker
    out = sup.stop_ocr_worker("ocr_disabled")
    assert out["action"] == "not_running"

    # 自有进程：请求 /shutdown 后清理登记
    class _ExitedProc:
        pid = 777

        def poll(self):
            return 0

    proc = _ExitedProc()
    cleared: list[object] = []
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: proc)
    monkeypatch.setattr(paddle_ocr, "clear_owned_ocr_worker", lambda p=None: cleared.append(p))
    monkeypatch.setattr(paddle_ocr, "shared_ocr_token", lambda: "tok")
    monkeypatch.setattr(sup, "_ocr_url", lambda: "http://127.0.0.1:1")
    out = sup.stop_ocr_worker("ocr_disabled")
    assert out == {"action": "stopped", "ok": True, "pid": 777}
    assert cleared == [proc]
    assert sup.status_for("ocr")["state"] == "disabled"


# ---------------------------------------------------------------- 开关变更


def test_handle_capability_change_policy(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch)
    sup._started = True
    calls: list[tuple] = []
    monkeypatch.setattr(
        sup,
        "ensure_opensearch",
        lambda enabled=None: calls.append(("os", enabled)) or {"action": "starting"},
    )
    monkeypatch.setattr(
        sup,
        "ensure_ocr_worker",
        lambda enabled=None: calls.append(("ocr", enabled)) or {"action": "lazy"},
    )
    monkeypatch.setattr(
        sup,
        "stop_ocr_worker",
        lambda reason="disabled": calls.append(("stop", reason)) or {"action": "stopped"},
    )
    # 关闭知识库：不触发停止，OpenSearch 保留运行
    out = sup.handle_capability_change("knowledge_base", False)
    assert out["action"] == "left_running"
    assert calls == []
    assert sup.handle_capability_change("knowledge_base", True)["action"] == "starting"
    assert sup.handle_capability_change("ocr", True)["action"] == "lazy"
    assert sup.handle_capability_change("ocr", False)["action"] == "stopped"
    assert calls == [("os", True), ("ocr", True), ("stop", "ocr_disabled")]
    # 未启动 / 未启用编排：跳过
    sup._started = False
    assert sup.handle_capability_change("ocr", True)["skipped"] is True


def test_notify_capability_changed_skips_when_not_supervised(monkeypatch):
    monkeypatch.setattr(sup_mod, "_supervisor", None)
    out = notify_capability_changed("ocr", True)
    assert out["skipped"] is True
    assert sup_mod.supervisor_view("ocr") == {}


def test_start_supervisor_disabled_by_env(monkeypatch):
    monkeypatch.setenv("ZHIWEN_SUPERVISE_EXTENSIONS", "0")
    monkeypatch.setattr(sup_mod, "_supervisor", None)
    assert sup_mod.start_supervisor() is None
    assert sup_mod._supervisor is None


def test_lifespan_starts_and_stops_supervisor(tmp_path, monkeypatch):
    import asyncio
    import threading

    import app.main as main_module
    from app.api import deps as deps_module

    fake_supervisor = SimpleNamespace(wait_for_opensearch=lambda timeout_s=120.0: True)
    started: list = []
    stopped: list = []
    monkeypatch.setattr(
        "app.extension_supervisor.start_supervisor",
        lambda settings=None: started.append(settings) or fake_supervisor,
    )
    monkeypatch.setattr(
        "app.extension_supervisor.stop_supervisor", lambda: stopped.append(True)
    )
    fake_settings = SimpleNamespace(
        app_name="测试",
        version="0",
        meta_dir=tmp_path,
        ensure_dirs=lambda: None,
        api_token="",
    )
    monkeypatch.setattr(main_module, "settings", fake_settings)
    monkeypatch.setattr(main_module, "init_db", lambda: False)
    warmup_called = threading.Event()

    def _fake_get_service():
        warmup_called.set()
        raise RuntimeError("测试环境跳过模型预热")

    monkeypatch.setattr(deps_module, "get_service", _fake_get_service)

    async def _scenario():
        async with main_module.lifespan(None):
            pass

    asyncio.run(_scenario())
    assert started and started[0] is fake_settings
    assert stopped == [True]
    assert warmup_called.wait(2.0)


# ---------------------------------------------------------------- Worker 启动复用


def test_spawn_ocr_worker_builds_env_and_registers_process(tmp_path, monkeypatch):
    from app.capabilities import ocr_worker_python
    from app.rag import paddle_ocr

    settings = SimpleNamespace(
        meta_dir=tmp_path / "meta",
        paddle_ocr_url="http://127.0.0.1:18091",
        paddle_ocr_device="gpu",
        paddle_ocr_idle_timeout_s=120,
        paddle_ocr_pages_per_process=50,
    )
    monkeypatch.setenv("PADDLE_OCR_DEVICE", "cpu")  # 被设置值覆盖
    monkeypatch.delenv("PADDLE_OCR_TOKEN", raising=False)
    monkeypatch.setattr(paddle_ocr, "_AUTO_TOKEN_IN_USE", False)
    monkeypatch.setattr(paddle_ocr, "_WORKER_PROC", None)
    monkeypatch.setattr(runtime_config, "_overrides", {})
    monkeypatch.setattr(paddle_ocr, "ocr_worker_log_dir", lambda s=None: tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    captured: dict = {}

    class _FakePopen:
        pid = 2468

        def __init__(self, args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs

        def poll(self):
            return None

    monkeypatch.setattr(paddle_ocr.subprocess, "Popen", _FakePopen)
    proc = paddle_ocr.spawn_ocr_worker(settings)
    assert proc.pid == 2468
    assert captured["args"][0] == ocr_worker_python()
    assert captured["args"][1] == "-u"
    env = captured["kwargs"]["env"]
    assert env["PADDLE_OCR_DEVICE"] == "gpu"
    assert env["PADDLE_OCR_PORT"] == "18091"
    assert env["PADDLE_OCR_IDLE_TIMEOUT_S"] == "120"
    assert env["PADDLE_OCR_PAGES_PER_PROCESS"] == "50"
    assert env["PADDLE_OCR_TOKEN"]
    # 共享令牌：客户端与 Supervisor 拉起后使用同一自动令牌
    assert paddle_ocr.shared_ocr_token() == env["PADDLE_OCR_TOKEN"]
    assert paddle_ocr.owned_ocr_worker() is proc
    # 进程退出后 owned_ocr_worker 返回 None 并清理登记
    monkeypatch.setattr(proc, "poll", lambda: 1)
    assert paddle_ocr.owned_ocr_worker() is None
    paddle_ocr.clear_owned_ocr_worker()


def test_spawn_ocr_worker_rejects_non_local_url(tmp_path, monkeypatch):
    from app.rag import paddle_ocr

    settings = SimpleNamespace(meta_dir=tmp_path / "meta")
    monkeypatch.setattr(runtime_config, "_overrides", {})
    with pytest.raises(ValueError):
        paddle_ocr.spawn_ocr_worker(settings, "http://ocr:8090")


def test_spawn_ocr_worker_always_on_forces_idle_zero(tmp_path, monkeypatch):
    from app.rag import paddle_ocr

    settings = SimpleNamespace(
        meta_dir=tmp_path / "meta",
        paddle_ocr_url="http://127.0.0.1:18092",
        paddle_ocr_device="cpu",
        paddle_ocr_start_mode="always_on",
        paddle_ocr_idle_timeout_s=600,
        paddle_ocr_pages_per_process=50,
    )
    monkeypatch.setattr(runtime_config, "_overrides", {})
    monkeypatch.setattr(paddle_ocr, "_WORKER_PROC", None)
    monkeypatch.setattr(paddle_ocr, "ocr_worker_log_dir", lambda s=None: tmp_path / "logs")
    (tmp_path / "logs").mkdir()
    captured: dict = {}

    class _FakePopen:
        pid = 1357

        def __init__(self, args, **kwargs):
            captured["env"] = kwargs["env"]

        def poll(self):
            return None

    monkeypatch.setattr(paddle_ocr.subprocess, "Popen", _FakePopen)
    paddle_ocr.spawn_ocr_worker(settings)
    assert captured["env"]["PADDLE_OCR_IDLE_TIMEOUT_S"] == "0"
    paddle_ocr.clear_owned_ocr_worker()


def test_ocr_manual_mode_never_auto_spawns(tmp_path, monkeypatch):
    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(tmp_path, monkeypatch, paddle_ocr_lazy_start=False)
    spawns: list[str] = []
    monkeypatch.setattr(sup, "_spawn_ocr_worker", lambda url: spawns.append(url))
    out = sup.ensure_ocr_worker(True)
    assert out["action"] == "stopped"
    assert sup.status_for("ocr")["state"] == "stopped"
    assert spawns == []


def test_ocr_background_mode_waits_for_delay_and_opensearch_then_prewarms_once(
    tmp_path, monkeypatch
):
    from app.rag import paddle_ocr

    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(
        tmp_path,
        monkeypatch,
        paddle_ocr_start_mode="background",
        paddle_ocr_prewarm_on_start=False,
        paddle_ocr_lazy_start=True,
    )
    spawns: list[str] = []

    def fake_spawn(url):
        spawns.append(url)
        return SimpleNamespace(pid=9001)

    monkeypatch.setattr(sup, "_spawn_ocr_worker", fake_spawn)
    os_ready = {"ok": False}
    monkeypatch.setattr(
        sup,
        "_probe_opensearch",
        lambda timeout=1.0: {"reachable": os_ready["ok"], "ready": os_ready["ok"], "status": ""},
    )
    # 模拟 Supervisor 刚启动：延迟未到 → 排队不拉起
    sup._started = True
    sup._started_at = time.monotonic()
    sup._ocr_background_delay_s = 15.0
    first = sup.ensure_ocr_worker(True)
    assert first["action"] == "deferred"
    assert spawns == []
    assert sup._ocr_bg_deferred is True
    # 延迟已到但 OpenSearch 仍在启动 → 继续等待（优先级：界面 → 知识库 → OCR）
    sup._started_at = time.monotonic() - 20.0
    still = sup.ensure_ocr_worker(True)
    assert still["action"] == "deferred"
    assert spawns == []
    # OpenSearch 就绪 → 后台预热一次
    os_ready["ok"] = True
    started = sup.ensure_ocr_worker(True)
    assert started == {"action": "started", "pid": 9001}
    assert spawns == ["http://127.0.0.1:18090"]
    assert sup._ocr_bg_deferred is False
    assert sup.status_for("ocr")["state"] == "starting"
    # 预热过的 Worker 空闲退出后不再反复后台拉起（由客户端按需懒启动）
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: None)
    after_exit = sup.ensure_ocr_worker(True)
    assert after_exit["action"] == "lazy"
    assert len(spawns) == 1


def test_ocr_always_on_restarts_after_exit(tmp_path, monkeypatch):
    from app.rag import paddle_ocr

    _set_caps(monkeypatch, knowledge_base_enabled=True, ocr_enabled=True)
    sup = _ocr_sup(
        tmp_path, monkeypatch, paddle_ocr_start_mode="always_on"
    )
    spawns: list[str] = []

    def fake_spawn(url):
        spawns.append(url)
        return SimpleNamespace(pid=7000 + len(spawns))

    monkeypatch.setattr(sup, "_spawn_ocr_worker", fake_spawn)
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: None)
    assert sup.ensure_ocr_worker(True)["action"] == "started"
    # 运行中 owned_ocr_worker 有进程 → starting 不重复拉起
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: SimpleNamespace(pid=7001))
    assert sup.ensure_ocr_worker(True)["action"] == "starting"
    # 进程退出（owned 清理）→ reconcile 重新拉起常驻 Worker
    monkeypatch.setattr(paddle_ocr, "owned_ocr_worker", lambda: None)
    out = sup.ensure_ocr_worker(True)
    assert out["action"] == "started" and out["pid"] == 7002
    assert len(spawns) == 2


def test_lifespan_warmup_stages_opensearch_models_embedding_health_reranker(
    tmp_path, monkeypatch
):
    import asyncio
    import threading

    import app.main as main_module
    from app.api import deps as deps_module
    from app import capabilities as capabilities_module

    order: list[str] = []
    done = threading.Event()

    class _FakeEmbeddings:
        device = "cpu"

        def embed_query(self, text):
            order.append("embed")

    class _FakeReranker:
        device = "cpu"

        def rerank(self, query, docs, top_k=1):
            order.append("rerank")
            done.set()
            return docs

    class _FakeService:
        embeddings = _FakeEmbeddings()
        reranker = _FakeReranker()

        def reconcile_jobs(self):
            return []

        def migrate_legacy_alias(self):
            pass

        def index_health(self):
            order.append("health")
            return {
                "schema_version": 4,
                "index_dimension": 768,
                "parse_version": "test",
                "rebuild_reasons": [],
            }

        def acquire_gpu(self):
            order.append("acquire")

        def release_gpu(self):
            order.append("release")

    class _FakeSupervisor:
        def wait_for_opensearch(self, timeout_s=120.0):
            order.append("wait_os")
            return True

        def wait_for_local_model_runtime(self, timeout_s=90.0):
            order.append("wait_models")
            return True

    monkeypatch.setattr(
        "app.extension_supervisor.start_supervisor",
        lambda settings=None: _FakeSupervisor(),
    )
    monkeypatch.setattr("app.extension_supervisor.stop_supervisor", lambda: None)
    monkeypatch.setattr(
        capabilities_module, "capability_enabled", lambda cid, settings=None: True
    )
    monkeypatch.setattr(deps_module, "get_service", lambda: _FakeService())
    monkeypatch.setenv("ZHIWEN_RERANKER_WARMUP_DELAY_S", "0")
    fake_settings = SimpleNamespace(
        app_name="测试",
        version="0",
        meta_dir=tmp_path,
        ensure_dirs=lambda: None,
        api_token="",
    )
    monkeypatch.setattr(main_module, "settings", fake_settings)
    monkeypatch.setattr(main_module, "init_db", lambda: False)

    async def _scenario():
        async with main_module.lifespan(None):
            assert done.wait(3.0), "预热线程应按阶段完成 embedding 与 reranker"

    asyncio.run(_scenario())
    assert order.index("wait_os") < order.index("wait_models")
    assert order.index("wait_models") < order.index("embed")
    assert order.index("embed") < order.index("health") < order.index("rerank")

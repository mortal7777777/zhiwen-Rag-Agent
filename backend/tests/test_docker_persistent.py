"""Docker 沙箱增强（Phase 3）：持久容器复用、空闲回收、出网代理、权限引擎联动。

全部用假 docker CLI（替换 docker_sandbox.subprocess），不依赖本机 Docker。
"""

from __future__ import annotations

import json
import subprocess
import time
from types import SimpleNamespace

import pytest

from app import runtime_config as rc
from app.permission import engine as engine_mod
from app.permission import rules as rules_mod
from app.permission import trust as trust_mod
from app.permission.engine import PermissionEngine, PolicyContext, build_policy_snapshot
from app.permission.paths import canonical_path
from app.tools_extra import bash as bash_mod
from app.tools_extra import docker_sandbox as ds


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(rc, "_overrides", {})
    ds.reset_registry_for_tests()
    yield
    ds.reset_registry_for_tests()


def _settings(tmp_path, **overrides):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    base = dict(
        tool_workspace=str(ws),
        meta_dir=tmp_path / "meta",
        data_dir=tmp_path / "data",
        command_sandbox="docker",
        sandbox_image="python:3.11-slim",
        sandbox_workspace_readonly=False,
        sandbox_auto_allow=False,
        sandbox_container_mode="persistent",
        sandbox_network="none",
        sandbox_egress_proxy="",
        sandbox_container_idle_minutes=30,
        command_timeout=60,
        tool_permission_mode="auto",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _install_fake_docker(monkeypatch, state=None):
    """把 docker_sandbox.subprocess 换成假实现；返回 (calls, state)。"""
    st = {
        "exists": False,
        "running": False,
        "sig": "",
        "run_rc": 0,
        "exec_rc": 0,
        "exec_out": "ok\n",
        "exec_err": "",
        "exec_timeout": False,
        "missing_timeout": False,
        "ps_out": "",
        "inspect_raises": None,
    }
    if state:
        st.update(state)
    calls: list[list[str]] = []

    class FakeSubprocess:
        TimeoutExpired = subprocess.TimeoutExpired
        CompletedProcess = subprocess.CompletedProcess

        def run(self, cmd, **kwargs):
            argv = [str(c) for c in cmd]
            calls.append(argv)
            args = argv[1:]
            if args[0] == "inspect":
                if st["inspect_raises"] is not None:
                    raise st["inspect_raises"]
                if not st["exists"]:
                    return subprocess.CompletedProcess(argv, 1, "", "Error: No such object")
                labels = {"zhiwen.sandbox": "1", "zhiwen.sig": st["sig"]}
                out = f"{'true' if st['running'] else 'false'}\t{json.dumps(labels)}"
                return subprocess.CompletedProcess(argv, 0, out, "")
            if args[0] == "run":
                if st["run_rc"] != 0:
                    return subprocess.CompletedProcess(
                        argv, st["run_rc"], "", "docker daemon not running"
                    )
                st["exists"] = True
                st["running"] = True
                for i, item in enumerate(args):
                    if item == "--label" and args[i + 1].startswith("zhiwen.sig="):
                        st["sig"] = args[i + 1].split("=", 1)[1]
                return subprocess.CompletedProcess(argv, 0, "cid123\n", "")
            if args[0] == "rm":
                st["exists"] = False
                st["running"] = False
                return subprocess.CompletedProcess(argv, 0, "", "")
            if args[0] == "kill":
                st["running"] = False
                return subprocess.CompletedProcess(argv, 0, "", "")
            if args[0] == "ps":
                return subprocess.CompletedProcess(argv, 0, st["ps_out"], "")
            if args[0] == "exec":
                if st["exec_timeout"]:
                    raise subprocess.TimeoutExpired(argv, kwargs.get("timeout", 1))
                if st["missing_timeout"] and "timeout" in args:
                    return subprocess.CompletedProcess(
                        argv, 127, "", "sh: 1: timeout: not found"
                    )
                return subprocess.CompletedProcess(
                    argv, st["exec_rc"], st["exec_out"], st["exec_err"]
                )
            return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(ds, "subprocess", FakeSubprocess())
    monkeypatch.setattr(ds, "_docker_env", lambda: {})
    return calls, st


# ---------------- 参数构建 ----------------


def test_build_run_options_default_isolation(tmp_path):
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    options, wd = ds.build_run_options(settings, ws)
    joined = " ".join(options)
    assert "--network=none" in options
    assert "--read-only" in options
    assert "--cap-drop ALL" in joined
    assert "no-new-privileges" in joined
    assert "--pids-limit=256" in options and "--memory=512m" in options
    assert "/tmp:rw,size=256m" in joined
    assert f"{ws.resolve()}:/workspace" in joined
    assert "docker.sock" not in joined
    assert wd == "/workspace"
    assert "PROXY" not in joined


def test_build_run_options_readonly_mount(tmp_path):
    settings = _settings(tmp_path, sandbox_workspace_readonly=True)
    options, wd = ds.build_run_options(settings, tmp_path / "ws")
    joined = " ".join(options)
    assert ":/workspace:ro" in joined
    assert "/scratch:rw,size=256m" in joined
    assert wd == "/scratch"


def test_build_run_options_proxy_network(tmp_path):
    settings = _settings(
        tmp_path,
        sandbox_network="proxy",
        sandbox_egress_proxy="http://host.docker.internal:7890",
    )
    options, _wd = ds.build_run_options(settings, tmp_path / "ws")
    joined = " ".join(options)
    assert "--network=bridge" in options
    assert "--network=none" not in options
    assert "host.docker.internal:host-gateway" in joined
    assert "HTTP_PROXY=http://host.docker.internal:7890" in joined
    assert "HTTPS_PROXY=http://host.docker.internal:7890" in joined
    assert "ALL_PROXY=http://host.docker.internal:7890" in joined
    assert "NO_PROXY=localhost,127.0.0.1,::1" in joined


def test_build_run_options_proxy_requires_valid_url(tmp_path):
    settings = _settings(tmp_path, sandbox_network="proxy", sandbox_egress_proxy="")
    with pytest.raises(ds.SandboxConfigError):
        ds.build_run_options(settings, tmp_path / "ws")
    settings = _settings(tmp_path, sandbox_network="proxy", sandbox_egress_proxy="ftp://x")
    with pytest.raises(ds.SandboxConfigError):
        ds.build_run_options(settings, tmp_path / "ws")


def test_ephemeral_docker_run_cmd_uses_shared_options(tmp_path):
    settings = _settings(tmp_path, sandbox_container_mode="ephemeral")
    ws = tmp_path / "ws"
    cmd = bash_mod._docker_run_cmd(settings, "echo hi", ws)
    assert cmd[:3] == ["docker", "run", "--rm"]
    assert "--network=none" in cmd
    assert cmd[-4:] == ["python:3.11-slim", "sh", "-c", "echo hi"]


# ---------------- 持久容器生命周期 ----------------


def test_persistent_reuses_container_across_commands(tmp_path, monkeypatch):
    calls, _st = _install_fake_docker(monkeypatch)
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    r1 = ds.run_persistent(settings, "echo one", ws)
    r2 = ds.run_persistent(settings, "echo two", ws)
    assert r1["exit_code"] == 0 and r1["container_mode"] == "persistent"
    assert r2["output"].strip() == "ok"
    runs = [c for c in calls if c[1] == "run"]
    execs = [c for c in calls if c[1] == "exec"]
    inspects = [c for c in calls if c[1] == "inspect"]
    assert len(runs) == 1 and len(execs) == 2 and len(inspects) == 1
    assert runs[0][2] == "-d" and "sleep" in runs[0] and "infinity" in runs[0]
    assert runs[0][runs[0].index("--name") + 1].startswith("zhiwen-sandbox-")
    # exec 带容器内 timeout 兜底
    assert execs[0][2].startswith("zhiwen-sandbox-")
    assert "timeout" in execs[0] and "-s" in execs[0] and "KILL" in execs[0]
    assert "60s" in execs[0]
    assert execs[0][-3:] == ["sh", "-c", "echo one"]
    assert len(ds.container_status()) == 1


def test_persistent_recreates_when_config_changes(tmp_path, monkeypatch):
    calls, st = _install_fake_docker(monkeypatch)
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    ds.run_persistent(settings, "echo one", ws)
    assert sum(1 for c in calls if c[1] == "run") == 1
    # 换镜像：签名变化 → inspect 发现旧容器 → rm -f → 重新 run
    settings.sandbox_image = "alpine:latest"
    r = ds.run_persistent(settings, "echo two", ws)
    assert r["exit_code"] == 0
    assert any(c[1] == "rm" and "-f" in c for c in calls)
    runs = [c for c in calls if c[1] == "run"]
    assert len(runs) == 2 and "alpine:latest" in runs[1]
    assert st["running"] is True


def test_persistent_reuses_existing_container_after_restart(tmp_path, monkeypatch):
    """后端重启后内存注册表为空，但同名同签名容器仍在运行 → 直接复用不再 run。"""
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    meta = ds.sandbox_meta(settings, ws)
    name = ds._container_name(meta["host_dir"])
    calls, st = _install_fake_docker(
        monkeypatch, state={"exists": True, "running": True, "sig": meta["signature"]}
    )
    r = ds.run_persistent(settings, "echo hi", ws)
    assert r["exit_code"] == 0
    assert not any(c[1] == "run" for c in calls)
    assert any(c[1] == "inspect" and name in c for c in calls)
    assert len(ds.container_status()) == 1


def test_persistent_docker_unavailable_does_not_fall_back_to_host(tmp_path, monkeypatch):
    calls, _st = _install_fake_docker(monkeypatch)
    calls.clear()
    ds_subprocess = ds.subprocess

    def _raise_missing(cmd, **kwargs):
        calls.append([str(c) for c in cmd])
        raise FileNotFoundError("docker")

    monkeypatch.setattr(ds_subprocess, "run", _raise_missing)
    settings = _settings(tmp_path)
    r = ds.run_persistent(settings, "echo hi", tmp_path / "ws")
    assert "error" in r and "docker" in r["error"].lower()
    # 只有 docker 探测/创建调用，没有任何宿主 shell 执行
    assert all(c and c[0] == "docker" for c in calls)


def test_persistent_create_failure_reports_error(tmp_path, monkeypatch):
    calls, _st = _install_fake_docker(monkeypatch, state={"run_rc": 1})
    settings = _settings(tmp_path)
    r = ds.run_persistent(settings, "echo hi", tmp_path / "ws")
    assert "error" in r and "创建持久沙箱容器失败" in r["error"]
    assert not any(c[1] == "exec" for c in calls)


def test_persistent_timeout_exit_137_reports_timeout(tmp_path, monkeypatch):
    _calls, _st = _install_fake_docker(monkeypatch, state={"exec_rc": 137, "exec_out": ""})
    settings = _settings(tmp_path)
    r = ds.run_persistent(settings, "sleep 999", tmp_path / "ws")
    assert "error" in r and "超时" in r["error"]
    assert r["exit_code"] == 137


def test_persistent_outer_timeout_kills_container(tmp_path, monkeypatch):
    calls, _st = _install_fake_docker(monkeypatch, state={"exec_timeout": True})
    settings = _settings(tmp_path)
    r = ds.run_persistent(settings, "sleep 999", tmp_path / "ws")
    assert "error" in r and "超时" in r["error"]
    assert any(c[1] == "kill" for c in calls)
    assert ds.container_status() == []


def test_persistent_missing_timeout_binary_falls_back(tmp_path, monkeypatch):
    calls, st = _install_fake_docker(monkeypatch, state={"missing_timeout": True})
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    r = ds.run_persistent(settings, "echo hi", ws)
    assert r["exit_code"] == 0
    execs = [c for c in calls if c[1] == "exec"]
    # 第一次带 timeout（失败 127）→ 回退不带 timeout 的 exec
    assert len(execs) == 2 and "timeout" not in execs[1]
    # 记住该镜像没有 timeout：下一次直接不带 timeout
    calls.clear()
    ds.run_persistent(settings, "echo again", ws)
    execs = [c for c in calls if c[1] == "exec"]
    assert len(execs) == 1 and "timeout" not in execs[0]


def test_persistent_container_gone_is_recreated_and_retried(tmp_path, monkeypatch):
    calls, st = _install_fake_docker(monkeypatch)
    settings = _settings(tmp_path)
    ws = tmp_path / "ws"
    ds.run_persistent(settings, "echo first", ws)
    # 外部把容器删了：下一次 exec 报 No such container → 重建并重试成功
    st["exists"] = False
    st["running"] = False
    state_seq = {"first_exec": True}

    orig_run = ds.subprocess.run

    def run(cmd, **kwargs):
        argv = [str(c) for c in cmd]
        if argv[1] == "exec" and state_seq["first_exec"]:
            state_seq["first_exec"] = False
            calls.append(argv)
            return subprocess.CompletedProcess(
                argv, 1, "", "Error response from daemon: No such container: x"
            )
        return orig_run(cmd, **kwargs)

    monkeypatch.setattr(ds.subprocess, "run", run)
    r = ds.run_persistent(settings, "echo second", ws)
    assert r["exit_code"] == 0
    assert sum(1 for c in calls if c[1] == "run") == 2


def test_idle_cleanup_respects_minutes_and_active(tmp_path, monkeypatch):
    calls, _st = _install_fake_docker(monkeypatch)
    settings = _settings(tmp_path, sandbox_container_idle_minutes=1)
    ws = tmp_path / "ws"
    ds.run_persistent(settings, "echo hi", ws)
    name = ds.container_status()[0]["name"]
    # 活跃中不回收
    entry = ds._containers[name]
    entry.active = 1
    entry.last_used = time.time() - 3600
    assert ds.cleanup_idle(settings) == 0
    # 空闲超时回收
    entry.active = 0
    assert ds.cleanup_idle(settings) == 1
    assert ds.container_status() == []
    assert any(c[1] == "rm" and "-f" in c for c in calls)
    # 0 = 不自动回收
    settings.sandbox_container_idle_minutes = 0
    ds.run_persistent(settings, "echo hi2", ws)
    entry = ds.container_status()[0]
    ds._containers[entry["name"]].last_used = time.time() - 99999
    assert ds.cleanup_idle(settings) == 0


def test_stop_all_and_shutdown_all(tmp_path, monkeypatch):
    calls, _st = _install_fake_docker(monkeypatch, state={"ps_out": "c1\nc2\n"})
    settings = _settings(tmp_path)
    ds.run_persistent(settings, "echo hi", tmp_path / "ws")
    assert ds.stop_all() == 1
    assert ds.container_status() == []
    ds.run_persistent(settings, "echo hi", tmp_path / "ws")
    ds.shutdown_all()
    assert ds.container_status() == []
    assert any(c[1] == "ps" for c in calls)
    assert any(c[1] == "rm" and "c1" in c and "c2" in c for c in calls)


def test_run_command_dispatches_persistent_mode(tmp_path, monkeypatch):
    calls, _st = _install_fake_docker(monkeypatch)
    settings = _settings(tmp_path, sandbox_container_mode="persistent")
    result = bash_mod._run_command(settings, "echo hi", sandbox_override="docker")
    assert result.get("sandbox") == "docker"
    assert result.get("container_mode") == "persistent"
    assert any(c[1] == "exec" for c in calls)


# ---------------- 权限引擎联动（代理模式不放宽 auto） ----------------


def _trust(settings):
    trust_mod._cache = {
        canonical_path(settings.tool_workspace): {
            "path": str(settings.tool_workspace),
            "trusted_at": "test",
        }
    }


def _evaluate(settings, tool, args=None):
    from pathlib import Path

    ws = settings.tool_workspace
    _trust(settings)
    snap = build_policy_snapshot(
        settings, workspace=ws, workspace_trusted=True, conversation_id=7
    )
    engine = PermissionEngine(settings, snap)
    return engine.evaluate(
        PolicyContext(
            tool=tool,
            args=dict(args or {}),
            settings=settings,
            workspace=Path(ws),
            snapshot=snap,
            conversation_id=7,
        )
    )


def test_auto_docker_proxy_disables_docker_auto_relaxation(tmp_path):
    settings = _settings(
        tmp_path,
        tool_permission_mode="auto",
        sandbox_network="proxy",
        sandbox_egress_proxy="http://host.docker.internal:7890",
    )
    rules_mod._cache = []
    d = _evaluate(settings, "bash", {"command": "python -c 'print(1)'"})
    assert d.outcome == "ask"
    assert d.policy_source != "mode" or d.reason_code != "docker_auto"


def test_auto_docker_none_network_still_allows(tmp_path):
    settings = _settings(tmp_path, tool_permission_mode="auto", sandbox_network="none")
    rules_mod._cache = []
    d = _evaluate(settings, "bash", {"command": "python -c 'print(1)'"})
    assert d.outcome == "allow" and d.reason_code == "docker_auto"


def test_manual_docker_sandbox_auto_allow_gated_by_network(tmp_path):
    on = _settings(
        tmp_path,
        tool_permission_mode="manual",
        sandbox_network="none",
        sandbox_auto_allow=True,
    )
    rules_mod._cache = []
    d = _evaluate(on, "bash", {"command": "pytest -q"})
    assert d.outcome == "allow" and d.policy_source == "sandbox"
    proxy = _settings(
        tmp_path,
        tool_permission_mode="manual",
        sandbox_network="proxy",
        sandbox_egress_proxy="http://host.docker.internal:7890",
        sandbox_auto_allow=True,
    )
    d2 = _evaluate(proxy, "bash", {"command": "pytest -q"})
    assert d2.outcome == "ask"


def test_snapshot_contains_sandbox_network(tmp_path):
    settings = _settings(tmp_path, sandbox_network="proxy", sandbox_egress_proxy="http://127.0.0.1:7890")
    snap = build_policy_snapshot(settings)
    assert snap["sandbox_network"] == "proxy"
    settings2 = _settings(tmp_path, sandbox_network="bogus")
    assert build_policy_snapshot(settings2)["sandbox_network"] == "none"


# ---------------- 设置保存校验 ----------------


def test_save_overrides_validates_proxy_and_idle(monkeypatch, tmp_path):
    from app.db import repository as repo

    store = {}

    def _get_meta(db, key):
        return store.get(key)

    def _set_meta(db, key, value):
        store[key] = value

    monkeypatch.setattr(repo, "get_meta", _get_meta)
    monkeypatch.setattr(repo, "set_meta", _set_meta)
    # 基准值用默认 ephemeral，保存 persistent 才是「不同于默认」的有效覆盖
    settings = _settings(tmp_path, sandbox_container_mode="ephemeral")
    merged = rc.save_overrides(
        None,
        {
            "sandbox_egress_proxy": "ftp://bad",
            "sandbox_container_idle_minutes": 99999,
            "sandbox_network": "proxy",
            "sandbox_container_mode": "persistent",
        },
        settings=settings,
    )
    assert "sandbox_egress_proxy" not in merged  # 非法协议跳过
    assert merged["sandbox_container_idle_minutes"] == 1440  # 夹取到上限
    assert merged["sandbox_network"] == "proxy"
    assert merged["sandbox_container_mode"] == "persistent"
    merged = rc.save_overrides(
        None, {"sandbox_egress_proxy": "http://host.docker.internal:7890"}, settings=settings
    )
    assert merged["sandbox_egress_proxy"] == "http://host.docker.internal:7890"

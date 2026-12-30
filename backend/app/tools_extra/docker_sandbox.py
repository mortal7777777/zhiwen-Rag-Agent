"""Docker 沙箱：持久容器与出网代理（权限模型 v2 · Phase 3 可选增强）。

- 默认仍是每次 ``docker run --rm`` 的一次性容器（``sandbox_container_mode=ephemeral``）；
- ``persistent``：按工作目录复用同一个长期容器（``docker run -d ... sleep infinity`` +
  ``docker exec``），命令间保留容器内状态（已装依赖、/tmp、后台进程），空闲回收；
- 出网代理（``sandbox_network=proxy`` + ``sandbox_egress_proxy``）：容器改用 bridge 网络
  并注入 HTTP(S)_PROXY/ALL_PROXY/NO_PROXY 环境变量 + host.docker.internal 映射。这是
  **协作式代理**（进程可无视环境变量直连），不是硬网络边界；因此权限引擎在非
  ``--network=none`` 时不再给 auto+docker 的无条件放行（见 permission/engine.py）。
- 隔离参数与一次性容器一致：只读根文件系统、/tmp 内存盘、cap-drop ALL、
  no-new-privileges、内存/CPU/进程数限制；不挂控制面/密钥/宿主 docker.sock；
- Docker 不可用或启动失败直接返回错误，**绝不静默降级到 host 执行**。

本模块不引入新依赖：只用标准库 + ``docker`` CLI。
"""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_ALLOWED_PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")
_NO_PROXY = "localhost,127.0.0.1,::1"
_MAX_PROXY_LEN = 512
_CONTAINER_PREFIX = "zhiwen-sandbox-"
_LABEL_SANDBOX = "zhiwen.sandbox"
_LABEL_SIG = "zhiwen.sig"


class SandboxConfigError(ValueError):
    """沙箱配置无效（如选择了出网代理但地址不合法）。"""


@dataclass
class _Container:
    name: str
    workspace: str
    signature: str
    image: str
    created_at: float
    last_used: float
    active: int = 0
    no_timeout_bin: bool = False
    extra: dict = field(default_factory=dict)


_lock = threading.RLock()
_containers: dict[str, _Container] = {}


def _setting(settings, key: str, fallback):
    from ..runtime_config import effective_or

    try:
        value = effective_or(settings, key, fallback)
    except Exception:  # noqa: BLE001 - 测试桩缺属性时走兜底
        value = fallback
    return fallback if value is None else value


def sandbox_container_mode(settings) -> str:
    value = str(_setting(settings, "sandbox_container_mode", "ephemeral") or "").strip().lower()
    return value if value in ("ephemeral", "persistent") else "ephemeral"


def sandbox_network(settings) -> str:
    value = str(_setting(settings, "sandbox_network", "none") or "").strip().lower()
    return value if value in ("none", "proxy") else "none"


def sandbox_proxy_url(settings) -> str:
    return str(_setting(settings, "sandbox_egress_proxy", "") or "").strip()


def validate_proxy_url(url: str) -> bool:
    """校验出网代理地址（http/https/socks5/socks5h + host[:port]）。"""
    raw = str(url or "").strip()
    if not raw or len(raw) > _MAX_PROXY_LEN:
        return False
    if any(ch in raw for ch in (" ", "\t", "\r", "\n", "\x00")):
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES:
        return False
    return bool(parsed.hostname)


def _container_workspace(workdir: Path) -> str:
    try:
        return str(workdir.resolve())
    except OSError:
        return str(workdir)


def _container_name(host_dir: str) -> str:
    digest = hashlib.sha1(host_dir.encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"{_CONTAINER_PREFIX}{digest}"


def _signature(meta: dict) -> str:
    payload = json.dumps(
        [
            meta["image"],
            meta["readonly"],
            meta["network"],
            meta["proxy"],
            meta["host_dir"],
        ],
        ensure_ascii=False,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def sandbox_meta(settings, workdir: Path) -> dict:
    """解析并校验沙箱参数；配置无效抛 SandboxConfigError。"""
    image = str(_setting(settings, "sandbox_image", "python:3.11-slim") or "python:3.11-slim").strip()
    if not image:
        image = "python:3.11-slim"
    readonly = bool(_setting(settings, "sandbox_workspace_readonly", False))
    network = sandbox_network(settings)
    proxy = sandbox_proxy_url(settings) if network == "proxy" else ""
    if network == "proxy" and not validate_proxy_url(proxy):
        raise SandboxConfigError(
            "已选择 Docker 出网代理模式，但代理地址无效或为空（需 http:// 或 socks5:// 地址）"
        )
    host_dir = _container_workspace(workdir)
    meta = {
        "image": image,
        "readonly": readonly,
        "network": network,
        "proxy": proxy,
        "host_dir": host_dir,
        "container_wd": "/scratch" if readonly else "/workspace",
        "mount": f"{host_dir}:/workspace:ro" if readonly else f"{host_dir}:/workspace",
    }
    meta["signature"] = _signature(meta)
    return meta


def build_run_options(settings, workdir: Path) -> tuple[list[str], str]:
    """构建 docker run 公共隔离参数（不含 ``run`` 子命令与镜像/命令本身）。

    返回 ``(options, container_wd)``；配置无效抛 SandboxConfigError。
    """
    meta = sandbox_meta(settings, workdir)
    options = [
        "--memory=512m",
        "--cpus=1",
        "--pids-limit=256",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:rw,size=256m",
    ]
    if meta["readonly"]:
        options.extend(["--tmpfs", "/scratch:rw,size=256m"])
    if meta["network"] == "proxy":
        proxy = meta["proxy"]
        options.extend(
            [
                "--network=bridge",
                "--add-host",
                "host.docker.internal:host-gateway",
                "-e",
                f"HTTP_PROXY={proxy}",
                "-e",
                f"HTTPS_PROXY={proxy}",
                "-e",
                f"ALL_PROXY={proxy}",
                "-e",
                f"NO_PROXY={_NO_PROXY}",
                "-e",
                f"http_proxy={proxy}",
                "-e",
                f"https_proxy={proxy}",
                "-e",
                f"all_proxy={proxy}",
                "-e",
                f"no_proxy={_NO_PROXY}",
            ]
        )
    else:
        options.append("--network=none")
    options.extend(["-v", meta["mount"], "-w", meta["container_wd"]])
    return options, meta["container_wd"]


# ---------------- docker CLI 封装（便于单测替换） ----------------


def _docker_env() -> dict:
    from ..permission.env import build_subprocess_env

    return build_subprocess_env()


def _run_docker(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
        env=_docker_env(),
    )


def _combine(proc: subprocess.CompletedProcess) -> str:
    return (proc.stdout or "") + (("\n[stderr] " + proc.stderr) if proc.stderr else "")


def _error(message: str, summary: str = "") -> dict:
    return {
        "error": message,
        "summary": summary or f"沙箱执行失败：{message}",
        "sandbox": "docker",
    }


def _cleanup_idle_locked(settings) -> None:
    minutes = int(_setting(settings, "sandbox_container_idle_minutes", 30) or 0)
    if minutes <= 0:
        return
    cutoff = time.time() - minutes * 60
    for name, entry in list(_containers.items()):
        if entry.active > 0 or entry.last_used > cutoff:
            continue
        _containers.pop(name, None)
        try:
            _run_docker(["rm", "-f", name], timeout=30)
        except Exception as exc:  # noqa: BLE001 - 回收失败不影响主流程
            logger.warning("回收空闲沙箱容器 %s 失败：%s", name, exc)


def cleanup_idle(settings) -> int:
    """按 sandbox_container_idle_minutes 回收空闲持久容器，返回回收数量。"""
    with _lock:
        before = len(_containers)
        _cleanup_idle_locked(settings)
        return before - len(_containers)


def _forget(name: str) -> None:
    with _lock:
        _containers.pop(name, None)


def _kill_container(name: str) -> None:
    _forget(name)
    try:
        _run_docker(["kill", name], timeout=30)
    except Exception as exc:  # noqa: BLE001
        logger.warning("终止沙箱容器 %s 失败：%s", name, exc)
    try:
        _run_docker(["rm", "-f", name], timeout=30)
    except Exception:  # noqa: BLE001
        pass


def _inspect_running(name: str) -> tuple[bool, str, bool]:
    """返回 (inspect 成功, sig label, 是否运行中)。"""
    proc = _run_docker(
        ["inspect", "-f", '{{.State.Running}}\t{{json .Config.Labels}}', name],
        timeout=15,
    )
    if proc.returncode != 0:
        return False, "", False
    line = (proc.stdout or "").strip().splitlines()[0] if (proc.stdout or "").strip() else ""
    running_s, _, labels_raw = line.partition("\t")
    running = running_s.strip().lower() == "true"
    sig = ""
    if labels_raw.strip():
        try:
            labels = json.loads(labels_raw)
            if isinstance(labels, dict) and labels.get(_LABEL_SANDBOX) == "1":
                sig = str(labels.get(_LABEL_SIG) or "")
        except Exception:  # noqa: BLE001
            sig = ""
    return True, sig, running


def _ensure_container(settings, meta: dict) -> tuple[str | None, str | None]:
    """确保持久容器存在且配置签名一致；返回 (name, error)。"""
    name = _container_name(meta["host_dir"])
    signature = meta["signature"]
    with _lock:
        _cleanup_idle_locked(settings)
        entry = _containers.get(name)
        if entry is not None and entry.signature == signature:
            entry.last_used = time.time()
            return name, None
        # 进程重启/外部创建：先看同名容器是否就是当前配置的沙箱
        try:
            ok, sig, running = _inspect_running(name)
        except FileNotFoundError:
            return None, "未找到 docker 命令，请确认 Docker Desktop 已启动"
        except subprocess.TimeoutExpired:
            return None, "docker inspect 超时（Docker 引擎无响应）"
        except Exception as exc:  # noqa: BLE001
            return None, f"docker inspect 失败：{exc}"
        if ok and sig == signature and running:
            now = time.time()
            _containers[name] = _Container(
                name=name,
                workspace=meta["host_dir"],
                signature=signature,
                image=meta["image"],
                created_at=now,
                last_used=now,
            )
            return name, None
        if ok:
            # 同名但配置/状态不符：移除旧容器再按当前配置创建
            try:
                _run_docker(["rm", "-f", name], timeout=30)
            except Exception:  # noqa: BLE001
                pass
            _containers.pop(name, None)
        options, _wd = build_run_options(settings, Path(meta["host_dir"]))
        args = [
            "run",
            "-d",
            "--name",
            name,
            "--label",
            f"{_LABEL_SANDBOX}=1",
            "--label",
            f"{_LABEL_SIG}={signature}",
            *options,
            meta["image"],
            "sleep",
            "infinity",
        ]
        try:
            proc = _run_docker(args, timeout=120)
        except FileNotFoundError:
            return None, "未找到 docker 命令，请确认 Docker Desktop 已启动"
        except subprocess.TimeoutExpired:
            return None, "创建持久沙箱容器超时（镜像拉取或 Docker 引擎无响应）"
        except Exception as exc:  # noqa: BLE001
            return None, f"创建持久沙箱容器失败：{exc}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            return None, f"创建持久沙箱容器失败（exit={proc.returncode}）：{detail}"
        now = time.time()
        _containers[name] = _Container(
            name=name,
            workspace=meta["host_dir"],
            signature=signature,
            image=meta["image"],
            created_at=now,
            last_used=now,
        )
        logger.info("已创建持久沙箱容器 %s（镜像 %s）", name, meta["image"])
        return name, None


def _is_container_gone(proc: subprocess.CompletedProcess) -> bool:
    err = (proc.stderr or "") + (proc.stdout or "")
    return (
        "No such container" in err
        or "is not running" in err
        or "is restarting" in err
        or "Cannot connect to the Docker daemon" in err
    )


def _exec_once(
    settings, entry: _Container, command: str, timeout: int, *, use_timeout_bin: bool
) -> dict:
    if use_timeout_bin:
        cmd = [
            "docker",
            "exec",
            entry.name,
            "timeout",
            "-s",
            "KILL",
            f"{timeout}s",
            "sh",
            "-c",
            command,
        ]
    else:
        cmd = ["docker", "exec", entry.name, "sh", "-c", command]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout + 30,
            encoding="utf-8",
            errors="replace",
            env=_docker_env(),
        )
    except FileNotFoundError:
        return _error("未找到 docker 命令，请确认 Docker Desktop 已启动", "沙箱执行失败：docker 不可用")
    except subprocess.TimeoutExpired:
        # 外层兜底超时：容器内进程可能仍在运行，直接终止容器（下次自动重建）
        _kill_container(entry.name)
        return _error(f"沙箱命令超时（>{timeout}s）已终止", "沙箱命令超时已终止")
    except Exception as exc:  # noqa: BLE001
        return _error(str(exc), f"沙箱命令执行失败：{exc}")
    if proc.returncode != 0 and _is_container_gone(proc):
        return {"_container_gone": True}
    output = _combine(proc)
    if use_timeout_bin and proc.returncode == 127 and "timeout" in output and "not found" in output:
        return {"_missing_timeout_bin": True}
    if proc.returncode in (124, 137):
        return {
            "error": f"沙箱命令超时（>{timeout}s）已终止",
            "summary": "沙箱命令超时已终止",
            "exit_code": proc.returncode,
            "sandbox": "docker",
            "container_mode": "persistent",
            "output": _truncate(output),
        }
    return {
        "summary": f"沙箱命令执行完成（exit={proc.returncode}）",
        "exit_code": proc.returncode,
        "sandbox": "docker",
        "container_mode": "persistent",
        "output": _truncate(output),
    }


def _truncate(text: str, limit: int = 8000) -> str:
    from .common import _truncate as _common_truncate

    return _common_truncate(text, limit)


def _acquire(name: str, meta: dict) -> _Container:
    with _lock:
        entry = _containers.get(name)
        if entry is None:
            now = time.time()
            entry = _Container(
                name=name,
                workspace=meta["host_dir"],
                signature=meta["signature"],
                image=meta["image"],
                created_at=now,
                last_used=now,
            )
            _containers[name] = entry
        entry.active += 1
        entry.last_used = time.time()
        return entry


def _release(entry: _Container) -> None:
    with _lock:
        cur = _containers.get(entry.name)
        if cur is entry:
            cur.active = max(0, cur.active - 1)
            cur.last_used = time.time()


def run_persistent(settings, command: str, workdir: Path) -> dict:
    """在持久容器内执行一条命令（失败不降级到 host）。"""
    timeout = max(1, int(_setting(settings, "command_timeout", 60) or 60))
    try:
        meta = sandbox_meta(settings, workdir)
    except SandboxConfigError as exc:
        return _error(str(exc), "沙箱配置无效")
    name, err = _ensure_container(settings, meta)
    if err or not name:
        return _error(err or "沙箱容器不可用", "沙箱启动失败：docker 不可用或容器创建失败")
    entry: _Container | None = _acquire(name, meta)
    try:
        result = _exec_once(
            settings, entry, command, timeout, use_timeout_bin=not entry.no_timeout_bin
        )
        if result.get("_container_gone"):
            # 容器在两次命令之间被外部停止/删除：重建一次并重试
            _release(entry)
            entry = None
            _forget(name)
            name2, err2 = _ensure_container(settings, meta)
            if err2 or not name2:
                return _error(err2 or "沙箱容器不可用", "沙箱启动失败：docker 不可用或容器创建失败")
            entry = _acquire(name2, meta)
            result = _exec_once(
                settings,
                entry,
                command,
                timeout,
                use_timeout_bin=not entry.no_timeout_bin,
            )
            if result.get("_container_gone"):
                return _error(
                    "Docker 容器不可用（Docker 引擎未运行或容器已丢失）",
                    "沙箱执行失败：docker 不可用",
                )
        if result.get("_missing_timeout_bin"):
            # 镜像里没有 GNU timeout（非 Debian 系）：改用外层超时 + 超时杀容器
            with _lock:
                entry.no_timeout_bin = True
            result = _exec_once(settings, entry, command, timeout, use_timeout_bin=False)
        return result
    finally:
        if entry is not None:
            _release(entry)


def container_status() -> list[dict]:
    """当前进程管理的持久容器（设置页/健康检查展示用）。"""
    with _lock:
        return [
            {
                "name": e.name,
                "workspace": e.workspace,
                "image": e.image,
                "active": e.active,
                "created_at": e.created_at,
                "last_used": e.last_used,
            }
            for e in _containers.values()
        ]


def stop_all() -> int:
    """停止并删除本进程管理的全部持久容器（设置变更/后端退出时调用）。"""
    with _lock:
        names = list(_containers.keys())
        _containers.clear()
    removed = 0
    for name in names:
        try:
            proc = _run_docker(["rm", "-f", name], timeout=30)
            if proc.returncode == 0:
                removed += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("停止持久沙箱容器 %s 失败：%s", name, exc)
    return removed


def shutdown_all() -> None:
    """后端退出清理：删除本进程管理的容器 + 所有带沙箱标签的残留容器。"""
    stop_all()
    try:
        listed = _run_docker(
            ["ps", "-aq", "--filter", f"label={_LABEL_SANDBOX}=1"], timeout=15
        )
        ids = [x.strip() for x in (listed.stdout or "").splitlines() if x.strip()]
        if ids:
            _run_docker(["rm", "-f", *ids], timeout=60)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理残留沙箱容器失败：%s", exc)


def reset_registry_for_tests() -> None:
    with _lock:
        _containers.clear()

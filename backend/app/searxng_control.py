"""SearXNG 实例探测与本地容器启停（设置页「联网搜索」与 start_all -WithSearch 用）。

两件事：
1. 探测 ``{base_url}/healthz`` 判断实例是否可达（本地直连，绕过系统代理）；
2. 检查 Docker 状态并启动（必要时按固定模板创建）一个 SearXNG 容器。

安全边界：不执行任何用户输入的命令——容器名只取自 ``docker ps`` 输出中
名称/镜像匹配 ``searxng`` 的条目，创建容器用固定参数模板；Windows 上
Docker 引擎未运行时尝试 ``docker desktop start``，其余平台只报告状态。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

_SEARXNG_PATTERN = re.compile(r"searxng", re.IGNORECASE)
_DEFAULT_IMAGE = "searxng/searxng:latest"
_CONTAINER_NAME = "zhiwen-searxng"
_HOST_PORT = 8888
_IS_WINDOWS = sys.platform == "win32"
# 容器内访问上游引擎时的直连白名单：国内引擎不走代理（Clash 未开也能用），
# 其余（Google 等）走宿主机代理。
_DEFAULT_CONTAINER_NO_PROXY = (
    "localhost,127.0.0.1,host.docker.internal,"
    "baidu.com,sogou.com,bing.com,cn.bing.com,so.com,360.cn"
)

_NO_DOCKER_HINT = (
    "未检测到 Docker。SearXNG 官方只提供 Docker 与 Linux 原生部署，"
    "Windows 本机需 Docker Desktop（或 WSL2）；也可以改用 DuckDuckGo / Tavily。"
)
_ENGINE_DOWN_HINT = (
    "Docker 已安装但引擎未运行：先启动 Docker Desktop，再点「刷新」；"
    "本机一键启动加 -WithSearch 会自动拉起。"
)


def _docker_exe() -> str | None:
    """docker CLI 路径（测试替换锚点）。"""
    return shutil.which("docker")


def _run_docker(args: list[str], timeout: float) -> tuple[int, str, str]:
    """执行 docker 子进程（无 shell、无窗口），返回 (code, stdout, stderr)。"""
    exe = _docker_exe()
    if not exe:
        return 127, "", "未找到 docker 命令（未安装 Docker Desktop 或不在 PATH）"
    kwargs: dict = {}
    if _IS_WINDOWS:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [exe, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **kwargs,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"docker {args[0] if args else ''} 超时（{timeout}s）"
    except OSError as exc:
        return 1, "", str(exc)


def _normalize_base(base_url: str) -> str:
    return str(base_url or "").strip().rstrip("/")


def probe(base_url: str, timeout: float = 3.0) -> dict:
    """探测 SearXNG 的 /healthz；返回 {reachable, status_code, error}。"""
    base = _normalize_base(base_url)
    if not base:
        return {"reachable": False, "status_code": 0, "error": "未配置 SearXNG 地址"}
    try:
        from .network import make_local_client

        with make_local_client(timeout=timeout) as client:
            resp = client.get(f"{base}/healthz")
        if resp.status_code == 200:
            return {"reachable": True, "status_code": 200, "error": ""}
        return {
            "reachable": False,
            "status_code": resp.status_code,
            "error": f"/healthz 返回 HTTP {resp.status_code}",
        }
    except Exception as exc:  # noqa: BLE001 - 连接失败原因原样回给设置页
        return {"reachable": False, "status_code": 0, "error": str(exc)[:200]}


def docker_state() -> dict:
    """Docker CLI 与引擎状态：{installed, engine_running, error}。"""
    if not _docker_exe():
        return {"installed": False, "engine_running": False, "error": _NO_DOCKER_HINT}
    code, out, err = _run_docker(["info", "--format", "{{.ServerVersion}}"], timeout=8)
    if code == 0 and out.strip():
        return {"installed": True, "engine_running": True, "error": ""}
    return {
        "installed": True,
        "engine_running": False,
        "error": (err or out).strip()[:300] or "Docker 引擎未运行",
    }


def find_container() -> dict | None:
    """在 docker ps -a 里找名称或镜像含 searxng 的第一个容器（白名单）。"""
    code, out, _err = _run_docker(
        ["ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}"],
        timeout=10,
    )
    if code != 0:
        return None
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name, image, status = (part.strip() for part in parts[:3])
        if not name or not (_SEARXNG_PATTERN.search(name) or _SEARXNG_PATTERN.search(image)):
            continue
        return {
            "name": name,
            "image": image,
            "status": status,
            "running": status.lower().startswith("up"),
            "ports": parts[3].strip() if len(parts) > 3 else "",
        }
    return None


def _settings_mount() -> str:
    """仓库内 searxng/settings.yml 的绝对路径（存在才挂载）；否则空串。

    settings.yml 里预置了 JSON 格式与 limiter: false——官方镜像默认只开
    html 且开限流，API 调用会 403。
    """
    try:
        repo_root = Path(__file__).resolve().parents[2]
    except IndexError:  # pragma: no cover - 打包形态异常
        return ""
    candidate = repo_root / "searxng" / "settings.yml"
    return str(candidate) if candidate.is_file() else ""


def _translate_container_proxy(value: str) -> str:
    """把宿主机回环代理改写成容器可达地址（容器里的 127.0.0.1 是它自己）。"""
    value = (value or "").strip().rstrip("/")
    if value and "://" not in value:
        value = "http://" + value
    return re.sub(
        r"//(?:127\.0\.0\.1|localhost)(?=[:/]|$)", "//host.docker.internal", value
    )


def _container_proxy() -> str:
    """容器出网代理地址（空串=不走代理）。

    优先级：``SEARXNG_PROXY`` > 宿主机系统代理（Clash 等）；都没有则不注入。
    ``SEARXNG_PROXY=off`` 显式关闭；回环地址自动改写为 host.docker.internal。
    国内引擎在 ``_DEFAULT_CONTAINER_NO_PROXY`` 里直连，所以代理没开时
    Bing/Baidu/Sogou 仍然可用，只有 Google 分组会失败并由检索侧降级。
    """
    raw = (os.getenv("SEARXNG_PROXY") or "").strip()
    if raw.lower() in ("off", "none", "0", "false"):
        return ""
    if not raw:
        try:
            from .network import system_proxy

            raw = system_proxy() or ""
        except Exception:  # noqa: BLE001 - 代理探测失败按直连处理
            raw = ""
    return _translate_container_proxy(raw)


def _create_args() -> list[str]:
    """固定模板创建本机开发用容器（宿主 8888 → 容器 8888）。"""
    image = os.getenv("ZHIWEN_SEARXNG_IMAGE") or _DEFAULT_IMAGE
    args = [
        "run",
        "-d",
        "--name",
        _CONTAINER_NAME,
        "-p",
        f"{_HOST_PORT}:{_HOST_PORT}",
        "-e",
        f"SEARXNG_PORT={_HOST_PORT}",
        "-e",
        "SEARXNG_BIND_ADDRESS=0.0.0.0:8888",
        "-e",
        "SEARXNG_LIMITER=false",
    ]
    # 墙外引擎（Google 等）走宿主机代理；国内引擎在 NO_PROXY 里直连。
    # 代理未开时国内引擎仍可用，Google 分组失败后由检索侧质量降级。
    proxy = _container_proxy()
    if proxy:
        no_proxy = os.getenv("SEARXNG_NO_PROXY") or _DEFAULT_CONTAINER_NO_PROXY
        args += [
            "-e",
            f"HTTP_PROXY={proxy}",
            "-e",
            f"HTTPS_PROXY={proxy}",
            "-e",
            f"NO_PROXY={no_proxy}",
        ]
    settings_path = _settings_mount()
    if settings_path:
        args += ["-v", f"{settings_path}:/etc/searxng/settings.yml:ro"]
    args.append(image)
    return args


def _ensure_engine() -> dict:
    """引擎未运行时在 Windows 上尝试拉起 Docker Desktop（最多等 120s）。"""
    state = docker_state()
    if state["engine_running"] or not state["installed"]:
        return state
    if _IS_WINDOWS:
        _run_docker(["desktop", "start", "--timeout", "120"], timeout=150)
        state = docker_state()
        if state["engine_running"]:
            return state
        state["error"] = "Docker Desktop 启动失败或超时：" + (state.get("error") or "")
    return state


def _payload(base_url: str, **extra) -> dict:
    payload = {
        "base_url": _normalize_base(base_url),
        "reachable": False,
        "error": "",
        "docker": {"installed": False, "engine_running": False, "error": ""},
        "container": None,
        "can_start": False,
        "reason": "",
        "hint": "",
    }
    payload.update(extra)
    return payload


def status(base_url: str) -> dict:
    """SearXNG 可达性 + Docker/容器状态（可达时跳过 Docker 探测，保持秒回）。"""
    base = _normalize_base(base_url)
    if not base:
        return _payload(base, reason="no_url", hint="请先填写 SearXNG 地址（如 http://127.0.0.1:8888）")
    health = probe(base)
    if health["reachable"]:
        return _payload(base, reachable=True, reason="reachable", hint="实例可达")
    docker = docker_state()
    if not docker["installed"]:
        return _payload(
            base, error=health["error"], docker=docker, reason="no_docker", hint=_NO_DOCKER_HINT
        )
    if not docker["engine_running"]:
        return _payload(
            base,
            error=health["error"],
            docker=docker,
            can_start=_IS_WINDOWS,  # Windows 上「启动」会尝试拉起 Docker Desktop
            reason="engine_down",
            hint=_ENGINE_DOWN_HINT,
        )
    container = find_container()
    if container is None:
        return _payload(
            base,
            error=health["error"],
            docker=docker,
            container=None,
            can_start=True,
            reason="no_container",
            hint="未找到 searxng 容器：点「启动容器」按固定模板创建（首次需拉取镜像）。",
        )
    if not container["running"]:
        return _payload(
            base,
            error=health["error"],
            docker=docker,
            container=container,
            can_start=True,
            reason="container_stopped",
            hint="容器已存在但未运行，点「启动容器」即可。",
        )
    published = f"{_HOST_PORT}->" in (container.get("ports") or "")
    if published:
        hint = (
            f"容器在运行但 {base}/healthz 不可达：检查设置里的地址与容器日志"
            f"（docker logs {container['name']}）。"
        )
    else:
        hint = (
            f"容器 {container['name']} 在运行，但没有发布宿主端口 {_HOST_PORT}"
            "（compose 的 searxng 旧配置只供后端容器内网调用）。在项目根执行 "
            f"docker compose --profile search up -d searxng 重建后即可经 "
            f"http://localhost:{_HOST_PORT} 访问；或用 -p {_HOST_PORT}:{_HOST_PORT} 手动创建。"
        )
    return _payload(
        base,
        error=health["error"],
        docker=docker,
        container=container,
        reason="unreachable",
        hint=hint,
    )


def start(base_url: str, wait_seconds: int = 40) -> dict:
    """启动（必要时创建）SearXNG 容器，并等待 /healthz 可达。

    返回 status() 同款字段 + {ok, action, error}；action 取
    already_running / started / created / failed，便于前端给出准确文案。
    """
    base = _normalize_base(base_url)
    if not base:
        return _payload(base, ok=False, action="failed", reason="no_url", hint="请先填写 SearXNG 地址")
    if probe(base, timeout=2)["reachable"]:
        return _payload(base, ok=True, action="already_running", reachable=True, reason="reachable")
    docker = _ensure_engine()
    if not docker["installed"]:
        return _payload(base, ok=False, action="failed", docker=docker, reason="no_docker", hint=_NO_DOCKER_HINT)
    if not docker["engine_running"]:
        return _payload(
            base,
            ok=False,
            action="failed",
            docker=docker,
            reason="engine_down",
            hint=_ENGINE_DOWN_HINT,
            error=docker.get("error") or "",
        )
    action = ""
    container = find_container()
    if container is None:
        code, _out, err = _run_docker(_create_args(), timeout=300)
        if code != 0:
            return _payload(
                base,
                ok=False,
                action="failed",
                docker=docker,
                reason="create_failed",
                hint=(
                    "创建容器失败（首次启动需要拉取镜像，请检查网络/Docker 状态），"
                    "也可手动执行：docker run -d --name zhiwen-searxng -p 8888:8888 "
                    "-v <仓库>/searxng/settings.yml:/etc/searxng/settings.yml:ro "
                    "searxng/searxng:latest"
                ),
                error=(err or "").strip()[:300],
            )
        action = "created"
        container = find_container()
        if container is None:
            return _payload(
                base, ok=False, action="failed", docker=docker, reason="create_failed",
                error="容器创建后未在 docker ps -a 中出现",
            )
    if not container["running"]:
        code, _out, err = _run_docker(["start", container["name"]], timeout=60)
        if code != 0:
            return _payload(
                base,
                ok=False,
                action="failed",
                docker=docker,
                container=container,
                reason="start_failed",
                error=(err or "").strip()[:300],
                hint="docker start 失败，请查看容器日志（docker logs " + container["name"] + "）",
            )
        action = action or "started"
    deadline = time.monotonic() + max(0, wait_seconds)
    while True:
        health = probe(base, timeout=2)
        if health["reachable"]:
            return _payload(
                base,
                ok=True,
                action=action or "started",
                reachable=True,
                docker=docker,
                container=find_container() or container,
                reason="reachable",
                hint="SearXNG 已就绪",
            )
        if time.monotonic() >= deadline:
            return _payload(
                base,
                ok=False,
                action="failed",
                docker=docker,
                container=container,
                reason="unreachable",
                error=health["error"],
                hint=(
                    f"容器已启动但 {base}/healthz 在 {wait_seconds}s 内不可达："
                    f"确认端口映射（宿主机 {_HOST_PORT} → 容器 {_HOST_PORT}）、"
                    "settings.yml 已挂载，或查看 docker logs。"
                ),
            )
        time.sleep(1)

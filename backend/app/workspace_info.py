"""工作区（会话 project_dir）的 Git 信息探测：只读、限时、可失败。

给右侧会话面板与输入区分支切换显示「项目分支」用：当前分支 / detached、
最近提交、工作区脏状态计数、与上游的领先落后、本地分支列表与切换。
安全边界：
- 探测只执行只读 git 子命令（status / rev-parse / log / for-each-ref）；
- 切换分支只接受本地已有分支名，参数列表调用 git，不走 shell、不接受 - 开头；
- 子进程带超时与 GIT_OPTIONAL_LOCKS=0 / GIT_TERMINAL_PROMPT=0，不会弹凭据框；
- 失败只返回结构化结果或明确异常，不抛未处理错误。

结果做短 TTL 缓存，避免每次切换会话/刷新都 fork git；显式强制刷新时绕过缓存。
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

_GIT_TIMEOUT = 2.5
_GIT_WRITE_TIMEOUT = 20.0
_CACHE_TTL_S = 5.0
_DIRTY_AB_RE = re.compile(r"^# branch\.ab \+(\d+) -(\d+)$")
_cache: dict[str, tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    """清空探测缓存（测试用）。"""
    with _cache_lock:
        _cache.clear()


def _run_git(path: Path, args: list[str]) -> tuple[int, str, str] | None:
    """执行只读 git 子命令；失败/超时返回 None。"""
    from .permission.env import build_subprocess_env

    env = build_subprocess_env(
        {"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    )
    kwargs: dict = {}
    if os.name == "nt":
        # 后端是隐藏常驻进程：git 子进程不要弹控制台窗口
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT,
            env=env,
            **kwargs,
        )
        return (
            int(proc.returncode),
            (proc.stdout or "").strip(),
            (proc.stderr or "").strip(),
        )
    except Exception as exc:  # noqa: BLE001 - 探测失败只影响展示
        logger.debug("工作区 git 探测失败（%s）：%s", " ".join(args[:2]), exc)
        return None


def _run_git_write(path: Path, args: list[str]) -> tuple[int, str, str] | None:
    """执行会修改工作树状态的 git 子命令（目前仅分支切换）。"""
    from .permission.env import build_subprocess_env

    env = build_subprocess_env({"GIT_TERMINAL_PROMPT": "0"})
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_WRITE_TIMEOUT,
            env=env,
            **kwargs,
        )
        return (
            int(proc.returncode),
            (proc.stdout or "").strip(),
            (proc.stderr or "").strip(),
        )
    except Exception as exc:  # noqa: BLE001 - 调用方转成可读错误
        logger.debug("工作区 git 写入失败（%s）：%s", " ".join(args[:2]), exc)
        return None


def _empty_info(path: str, *, exists: bool) -> dict:
    return {
        "path": path,
        "exists": exists,
        "is_git": False,
        "root": "",
        "branch": "",
        "detached": False,
        "commit": "",
        "commit_subject": "",
        "commit_at": "",
        "upstream": "",
        "ahead": 0,
        "behind": 0,
        "dirty": {
            "staged": 0,
            "unstaged": 0,
            "untracked": 0,
            "unmerged": 0,
            "total": 0,
        },
        "clean": True,
        "error": "",
    }


def _parse_status(stdout: str) -> dict:
    """解析 `git status --porcelain=v2 --branch` 输出。"""
    oid = ""
    head = ""
    upstream = ""
    ahead = 0
    behind = 0
    staged = 0
    unstaged = 0
    untracked = 0
    unmerged = 0
    changed = 0
    for line in stdout.splitlines():
        if line.startswith("# branch.oid "):
            oid = line[len("# branch.oid ") :].strip()
            continue
        if line.startswith("# branch.head "):
            head = line[len("# branch.head ") :].strip()
            continue
        if line.startswith("# branch.upstream "):
            upstream = line[len("# branch.upstream ") :].strip()
            continue
        matched = _DIRTY_AB_RE.match(line)
        if matched:
            ahead = int(matched.group(1))
            behind = int(matched.group(2))
            continue
        if line.startswith("? "):
            untracked += 1
            changed += 1
            continue
        if line.startswith("u "):
            unmerged += 1
            changed += 1
            continue
        if line.startswith("1 ") or line.startswith("2 "):
            fields = line.split(" ")
            xy = fields[1] if len(fields) > 1 else ".."
            if len(xy) >= 2:
                if xy[0] != ".":
                    staged += 1
                if xy[1] != ".":
                    unstaged += 1
            changed += 1
    detached = head == "(detached)"
    return {
        "oid": oid,
        "head": head,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
        "unmerged": unmerged,
        "changed": changed,
        "detached": detached,
    }


def _git_info(resolved: Path) -> dict:
    info = _empty_info(str(resolved), exists=True)
    status = _run_git(
        resolved, ["status", "--porcelain=v2", "--branch", "--untracked-files=normal"]
    )
    if status is None:
        info["error"] = "无法执行 git（未安装或探测超时）"
        return info
    code, stdout, stderr = status
    if code != 0:
        lowered = (stderr or "").lower()
        if "not a git repository" in lowered:
            return info  # is_git=False，正常态（非 Git 项目）
        info["error"] = (stderr or "git status 失败").splitlines()[0][:200]
        return info

    parsed = _parse_status(stdout)
    oid = parsed["oid"]
    initial = not oid or oid == "(initial)"
    info.update(
        {
            "is_git": True,
            "branch": "" if parsed["detached"] else parsed["head"],
            "detached": parsed["detached"],
            "upstream": parsed["upstream"],
            "ahead": parsed["ahead"],
            "behind": parsed["behind"],
            "dirty": {
                "staged": parsed["staged"],
                "unstaged": parsed["unstaged"],
                "untracked": parsed["untracked"],
                "unmerged": parsed["unmerged"],
                "total": parsed["changed"],
            },
            "clean": parsed["changed"] == 0,
        }
    )

    root = _run_git(resolved, ["rev-parse", "--show-toplevel"])
    if root is not None and root[0] == 0 and root[1]:
        info["root"] = root[1].splitlines()[0].strip()

    if not initial:
        info["commit"] = oid[:7]
        log = _run_git(
            resolved, ["log", "-1", "--format=%h%x1f%s%x1f%cI"]
        )
        if log is not None and log[0] == 0 and log[1]:
            parts = log[1].splitlines()[0].split("\x1f")
            if len(parts) >= 1 and parts[0]:
                info["commit"] = parts[0][:16]
            if len(parts) >= 2:
                info["commit_subject"] = parts[1][:200]
            if len(parts) >= 3:
                info["commit_at"] = parts[2][:40]
    return info


def workspace_info(path: str, *, use_cache: bool = True) -> dict:
    """探测工作区 Git 信息；任何异常都降级为结构化结果。"""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return _empty_info("", exists=False)
    p = Path(raw).expanduser()
    try:
        p = p.resolve()
    except Exception:
        pass
    key = str(p)
    if use_cache:
        now = time.monotonic()
        with _cache_lock:
            cached = _cache.get(key)
            if cached and now - cached[0] < _CACHE_TTL_S:
                return dict(cached[1])
    try:
        exists = p.is_dir()
    except OSError:
        exists = False
    if not exists:
        return _empty_info(key, exists=False)
    try:
        info = _git_info(p)
    except Exception as exc:  # noqa: BLE001 - 展示型接口不抛错
        logger.debug("工作区信息探测异常：%s", exc)
        info = _empty_info(key, exists=True)
        info["error"] = "Git 信息探测失败"
    if use_cache:
        with _cache_lock:
            _cache[key] = (time.monotonic(), dict(info))
    return info


_BRANCH_FORMAT = (
    "%(refname:short)\t%(upstream:short)\t%(objectname:short)\t%(subject)"
)


def list_branches(path: str) -> dict:
    """列出工作区仓库的本地分支（当前分支 / detached 一并返回）。"""
    info = workspace_info(path, use_cache=False)
    base = {
        "path": info["path"],
        "root": info["root"],
        "is_git": False,
        "current": "",
        "detached": False,
        "branches": [],
        "error": "",
    }
    if not info["exists"] or not info["is_git"]:
        base["error"] = info["error"]
        return base
    repo = Path(info["root"] or info["path"])
    base.update(
        {
            "is_git": True,
            "current": info["branch"],
            "detached": info["detached"],
        }
    )
    result = _run_git(
        repo, ["for-each-ref", "--sort=refname", f"--format={_BRANCH_FORMAT}", "refs/heads"]
    )
    if result is None:
        base["error"] = "无法执行 git（未安装或探测超时）"
        return base
    code, stdout, stderr = result
    if code != 0:
        base["error"] = (stderr or "git for-each-ref 失败").splitlines()[0][:200]
        return base
    branches = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        name = parts[0].strip()
        if not name:
            continue
        branches.append(
            {
                "name": name,
                "current": name == info["branch"] and not info["detached"],
                "upstream": parts[1].strip() if len(parts) > 1 else "",
                "commit": parts[2].strip() if len(parts) > 2 else "",
                "subject": parts[3].strip()[:200] if len(parts) > 3 else "",
            }
        )
    base["branches"] = branches
    return base


def checkout_branch(path: str, branch: str) -> dict:
    """切换到工作区仓库的本地分支；失败抛 ValueError（输入）/ RuntimeError（git）。"""
    name = str(branch or "").strip()
    if not name or name.startswith("-") or "\n" in name or "\r" in name:
        raise ValueError("分支名无效")
    listing = list_branches(path)
    if not listing["is_git"]:
        raise ValueError(listing["error"] or "工作区不是 Git 仓库")
    names = {item["name"] for item in listing["branches"]}
    if name not in names:
        raise ValueError(f"本地不存在分支：{name}")
    repo = Path(listing["root"] or listing["path"])
    if listing["current"] == name and not listing["detached"]:
        clear_cache()
        return {
            "changed": False,
            "branch": name,
            "info": workspace_info(path, use_cache=False),
        }
    result = _run_git_write(repo, ["switch", "--no-guess", name])
    if result is None:
        raise RuntimeError("无法执行 git switch（未安装或执行超时）")
    code, stdout, stderr = result
    if code != 0:
        detail = (stderr or stdout or "git switch 失败").splitlines()[0][:300]
        raise RuntimeError(f"切换分支失败：{detail}")
    clear_cache()
    info = workspace_info(path, use_cache=False)
    return {
        "changed": info.get("branch") == name and not info.get("detached"),
        "branch": info.get("branch") or name,
        "info": info,
    }

"""文件工具：列目录/读/搜/写/编辑/删除（含 diff 回显）。"""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from langchain_core.tools import BaseTool, StructuredTool

from ..runtime_config import effective
from .common import (
    _atomic_write,
    _bash_argv,
    _kill_process_tree,
    _resolve_workspace,
    _safe_path,
    _truncate,
    command_allowed,
    resolve_agent_read_path,
    resolve_agent_write_path,
)

logger = logging.getLogger(__name__)


def _protection_error(settings, target: Path, *, write: bool) -> str | None:
    """受保护路径拦截（权限模型 v2 · Phase 0 §5.2）。

    - 读：密钥与控制面路径直接拒绝（data_dir/tool_results 只读 carve-out 放行）；
    - 写：密钥与控制面硬拒绝；项目记忆（AGENTS.md）/知问源码/Git 钩子配置
      返回 None 交给 tools 节点强制人工确认（不会自动放行）。
    """
    from ..permission.paths import classify_path

    prot = classify_path(settings, target)
    if not prot.protected:
        return None
    if write:
        if prot.write_hard_blocked:
            return (
                f"拒绝修改受保护路径（{prot.reason}）：该位置属于控制面/密钥，"
                "智能体不可修改，请在设置页或管理端操作。"
            )
        return None
    if prot.read_blocked:
        return (
            f"拒绝读取受保护路径（{prot.reason}）：该文件属于控制面/密钥，"
            "不可由工具读取。"
        )
    return None


def _read_blocked(settings, target: Path) -> bool:
    from ..permission.paths import classify_path

    return classify_path(settings, target).read_blocked


def _outside_workspace(workspace: Path, target: Path) -> bool:
    from ..permission.paths import canonical_path

    try:
        ws_key = canonical_path(workspace)
        target_key = canonical_path(target)
    except Exception:  # noqa: BLE001
        return True
    return not (
        target_key == ws_key
        or target_key.startswith(ws_key.rstrip("\\/") + os.sep)
    )


def make_list_dir_tool(settings, project_dir: str | None = None) -> BaseTool:
    workspace = _resolve_workspace(settings, project_dir)

    def _invoke(path: str = ".") -> dict:
        try:
            target = resolve_agent_read_path(workspace, settings, path)
            deny = _protection_error(settings, target, write=False)
            if deny:
                raise ValueError(deny)
            base = target if target.is_dir() else target.parent
            entries = [
                {
                    "name": p.name,
                    "is_dir": p.is_dir(),
                    "size": p.stat().st_size if p.is_file() else 0,
                }
                for p in sorted(base.iterdir())[:100]
            ]
            return {
                "summary": f"列出 {base.name or base} 的 {len(entries)} 项",
                "path": str(base),
                "entries": entries,
            }
        except Exception as exc:
            return {"error": str(exc), "summary": f"列出目录失败：{exc}"}

    return StructuredTool.from_function(
        func=_invoke,
        name="list_dir",
        description=(
            "列出工作目录（或子目录）中的文件和文件夹（只列一层、最多 100 项）。"
            "path 为相对工作目录的路径，如 '.'、'data'、'backend/app'。"
            "用于了解项目结构时优先调用；找不到目录会返回 error。"
        ),
        args_schema=None,
    )


def _resolve_read_path(workspace: Path, settings, path: str) -> Path:
    """read_file 路径解析：工作目录内照常；另外只读放行 data_dir/tool_results。

    大工具输出落盘（tool_output.persist_tool_output）可能位于工作目录之外
    （如桌面端 data_dir 在 userData），截断标记会让模型用 read_file 读取，
    因此必须对 tool_results 根做只读放行；其他外部路径仍按原规则拒绝。
    """
    try:
        return resolve_agent_read_path(workspace, settings, path)
    except ValueError as exc:
        from ..permission.paths import canonical_path, real_path

        raw = str(path or "").strip()
        data_dir = getattr(settings, "data_dir", None)
        if raw and data_dir:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = workspace / candidate
            target = real_path(candidate)
            root = real_path(Path(data_dir).expanduser() / "tool_results")
            target_key = canonical_path(target)
            root_key = canonical_path(root)
            if target_key == root_key or target_key.startswith(
                root_key.rstrip("\\/") + os.sep
            ):
                return target
        raise exc


def make_read_file_tool(settings, project_dir: str | None = None) -> BaseTool:
    workspace = _resolve_workspace(settings, project_dir)

    def _invoke(path: str, offset: int = 0, limit: int = 200) -> dict:
        try:
            target = _resolve_read_path(workspace, settings, path)
            deny = _protection_error(settings, target, write=False)
            if deny:
                raise ValueError(deny)
            if not target.is_file():
                raise FileNotFoundError(f"文件不存在：{path}")
            # GBK/GB18030 老文本按 utf-8 硬读会静默乱码；复用加载器的多编码探测
            from ..rag.loader import decode_text_bytes

            lines = decode_text_bytes(target.read_bytes()).splitlines()
            total = len(lines)
            start = max(0, int(offset))
            end = min(total, start + max(1, int(limit)))
            body = "\n".join(lines[start:end])
            truncated = end < total
            return {
                "summary": f"已读取 {path}（{total} 行，返回 {start+1}-{end} 行）",
                "path": str(target),
                "line_count": total,
                "start_line": start + 1,
                "content": _truncate(body, 8000),
                "truncated": truncated,
            }
        except Exception as exc:
            return {"error": str(exc), "summary": f"读取文件失败：{exc}"}

    return StructuredTool.from_function(
        func=_invoke,
        name="read_file",
        description=(
            "读取文本文件内容（自动识别 UTF-8/GB18030/UTF-16 等编码）。path 相对工作目录；"
            "大文件用 offset/limit 按行分页读取，返回 start_line/line_count/truncated。"
            "不存在或不可读返回 error；适合先读取文件了解现状再修改。"
        ),
        args_schema=None,
    )


def _search_rel(workspace: Path, root: Path, fp: Path) -> str:
    for base in (workspace, root):
        try:
            return str(fp.relative_to(base)).replace("\\", "/")
        except ValueError:
            continue
    return str(fp)


def make_grep_search_tool(settings, project_dir: str | None = None) -> BaseTool:
    workspace = _resolve_workspace(settings, project_dir)
    # .pytest_cache 在 Windows 上可能有 ACL 权限异常（WinError 5），必须跳过
    _SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".agent_trash", ".pytest_cache"}

    def _walk(path: Path, include: str | None, budget: list[int]):
        if budget[0] <= 0:
            return
        for p in path.iterdir():
            if budget[0] <= 0:
                return
            if _read_blocked(settings, p):
                # 密钥/控制面路径不参与搜索（.ssh/.env*/数据库/控制面目录等）
                continue
            if p.is_dir():
                if p.name in _SKIP_DIRS:
                    continue
                yield from _walk(p, include, budget)
            elif p.is_file():
                if include and not re.search(include, p.name):
                    continue
                budget[0] -= 1
                yield p

    def _invoke(pattern: str, path: str = ".", include: str = "") -> dict:
        try:
            root = resolve_agent_read_path(workspace, settings, path)
            deny = _protection_error(settings, root, write=False)
            if deny:
                return {"error": deny, "summary": f"搜索失败：{deny}"}
            # 路径写错时不要静默退到父目录搜索（会给出误导性的"在 X 中找到 N 处"）
            if not root.exists():
                return {
                    "error": f"路径不存在：{path}",
                    "summary": f"搜索失败：路径不存在 {path}",
                }
            if not root.is_dir():
                return {
                    "error": f"不是目录：{path}",
                    "summary": f"搜索失败：不是目录 {path}",
                }
            regex = re.compile(pattern)
            matches: list[dict] = []
            budget = [300]
            for fp in _walk(root, include.strip() or None, budget):
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                        for lineno, line in enumerate(f, 1):
                            if regex.search(line):
                                matches.append(
                                    {
                                        "file": _search_rel(workspace, root, fp),
                                        "line": lineno,
                                        "text": line.rstrip()[:200],
                                    }
                                )
                                if len(matches) >= 50:
                                    break
                except OSError:
                    continue
                if len(matches) >= 50:
                    break
            return {
                "summary": f"在 {root} 中找到 {len(matches)} 处匹配",
                "pattern": pattern,
                "matches": matches,
            }
        except re.error as exc:
            return {"error": f"正则表达式错误：{exc}", "summary": f"正则错误：{exc}"}
        except Exception as exc:
            return {"error": str(exc), "summary": f"搜索失败：{exc}"}

    return StructuredTool.from_function(
        func=_invoke,
        name="grep_search",
        description=(
            "在工作目录内用正则搜索文本内容（跳过 .git/node_modules/.agent_trash 等目录）。"
            "pattern 为正则表达式，path 为起始目录，include 可选文件名校验。"
            "扫描上限 300 个文件、最多返回 50 条匹配；路径不存在或不是目录会返回 error。"
            "适合定位符号、错误信息、关键词出现的位置。"
        ),
        args_schema=None,
    )


def make_write_file_tool(settings, project_dir: str | None = None) -> BaseTool:
    workspace = _resolve_workspace(settings, project_dir)

    def _invoke(path: str, content: str) -> dict:
        try:
            target = resolve_agent_write_path(workspace, settings, path)
            deny = _protection_error(settings, target, write=True)
            if deny:
                raise ValueError(deny)
            existed = target.is_file()
            backup = None
            if existed and target.is_file():
                # C5/§5.7：覆盖已有文件前把原内容快照到 meta_dir/workspace_backup
                from ..permission.snapshot import backup_before_write

                backup = backup_before_write(settings, workspace, target)
            _atomic_write(target, content)
            outside = _outside_workspace(workspace, target)
            try:
                rel_path = (
                    str(target)
                    if outside
                    else str(target.relative_to(workspace)).replace("\\", "/")
                )
            except ValueError:
                rel_path = str(target)
            result = {
                "summary": f"{'覆盖' if existed else '新建'} {path}（{len(content)} 字符）",
                "path": str(target),
                "relative_path": rel_path,
                # 产物证据：created 区分"本步新建"与"覆盖旧文件"，
                # 子代理回报与主 agent 核验都用它（2026-09-24 复用旧产物事故）
                "created": not existed,
                "bytes": len(content.encode("utf-8")),
                "lines": content.count("\n") + 1,
            }
            if backup:
                result["backup"] = backup
            # Phase 2：可回滚记录（随 tool_trace 落库，供「本次操作清单/一键回滚」）
            from ..permission.snapshot import build_write_rollback, sha256_file

            rollback = build_write_rollback(
                settings,
                workspace,
                target,
                existed=existed,
                post_sha256=sha256_file(target) or "",
                backup=backup,
            )
            if outside:
                rollback["undoable"] = False
                rollback["reason"] = "工作区外文件不支持一键回滚"
            result["_rollback"] = rollback
            return result
        except Exception as exc:
            return {"error": str(exc), "summary": f"写入文件失败：{exc}"}

    return StructuredTool.from_function(
        func=_invoke,
        name="write_file",
        description=(
            "创建新文件或覆盖已有文件（UTF-8），content 为完整文件内容；同名文件直接覆盖。"
            "返回 created/bytes/lines；写入后不会自动回读，需要核对内容请再 read_file。"
            "敏感操作：执行前会请求用户确认。修改已有文件时优先用 edit_file。"
        ),
        args_schema=None,
    )


def make_edit_file_tool(settings, project_dir: str | None = None) -> BaseTool:
    workspace = _resolve_workspace(settings, project_dir)

    def _invoke(
        path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> dict:
        try:
            target = resolve_agent_write_path(workspace, settings, path)
            deny = _protection_error(settings, target, write=True)
            if deny:
                raise ValueError(deny)
            if not target.is_file():
                raise FileNotFoundError(f"文件不存在：{path}")
            text = target.read_text(encoding="utf-8")
            count = text.count(old_string)
            if count == 0:
                return {
                    "error": "old_string 在文件中不存在，请提供文件中真实存在的完整片段（注意缩进与换行）",
                    "summary": "编辑失败：未找到要替换的文本",
                }
            if replace_all:
                new_text = text.replace(old_string, new_string)
            else:
                new_text = text.replace(old_string, new_string, 1)
            from ..permission.snapshot import backup_before_write

            backup = backup_before_write(settings, workspace, target)
            _atomic_write(target, new_text)
            preview_old = old_string.strip().splitlines()[0][:60]
            # diff 审批用：截取替换处前后各 1 行上下文，供前端做可视化对比
            before, after = _diff_context(text, old_string, new_string, replace_all)
            result = {
                "summary": f"已编辑 {path}：替换 {count if replace_all else 1} 处"
                f"（'{preview_old}…'）",
                "path": str(target),
                "replaced": count if replace_all else 1,
                "remaining_occurrences": max(0, count - (count if replace_all else 1)),
                "diff": {"before": before, "after": after},
                # 产物证据：edit 只描述"改了哪个文件"，created 恒为 False
                "created": False,
                "bytes": len(new_text.encode("utf-8")),
                "lines": new_text.count("\n") + 1,
            }
            if backup:
                result["backup"] = backup
            from ..permission.snapshot import build_write_rollback, sha256_file

            rollback = build_write_rollback(
                settings,
                workspace,
                target,
                existed=True,
                post_sha256=sha256_file(target) or "",
                backup=backup,
            )
            if _outside_workspace(workspace, target):
                rollback["undoable"] = False
                rollback["reason"] = "工作区外文件不支持一键回滚"
            result["_rollback"] = rollback
            return result
        except Exception as exc:
            return {"error": str(exc), "summary": f"编辑文件失败：{exc}"}

    return StructuredTool.from_function(
        func=_invoke,
        name="edit_file",
        description=(
            "精确编辑文件：把 old_string 替换为 new_string（需与文件内容完全一致，"
            "含缩进换行）。replace_all=true 时替换所有出现处，否则只替换第一处。"
            "old_string 不存在会返回 error；仅支持 UTF-8 文件（GBK 文件请先用 bash 转码）。"
            "返回 replaced/remaining_occurrences/diff；敏感操作：执行前会请求用户确认。"
        ),
        args_schema=None,
    )


def _diff_context(text: str, old_string: str, new_string: str, replace_all: bool) -> tuple[str, str]:
    """生成替换区域的 before/after 片段（含前后一行上下文），供 diff 审批展示。"""
    after_text = (
        text.replace(old_string, new_string)
        if replace_all
        else text.replace(old_string, new_string, 1)
    )
    return _diff_window(text, old_string), _diff_window(after_text, new_string)


def _diff_window(target: str, anchor: str) -> str:
    idx = target.find(anchor)
    if idx < 0:
        return anchor[:400]
    start = target.rfind("\n", 0, idx) + 1
    end = target.find("\n", idx + len(anchor))
    if end < 0:
        end = len(target)
    return target[start:end][:400]


def make_delete_file_tool(settings, project_dir: str | None = None) -> BaseTool:
    workspace = _resolve_workspace(settings, project_dir)

    def _invoke(path: str) -> dict:
        try:
            target = resolve_agent_write_path(workspace, settings, path)
            deny = _protection_error(settings, target, write=True)
            if deny:
                raise ValueError(deny)
            if not target.exists():
                raise FileNotFoundError(f"路径不存在：{path}")
            if target.is_dir():
                return {"error": "暂不支持删除目录，请逐文件删除", "summary": "删除失败：不支持目录"}
            trash = workspace / ".agent_trash" / time.strftime("%Y-%m-%d")
            trash.mkdir(parents=True, exist_ok=True)
            dest = trash / target.name
            n = 1
            while dest.exists():
                dest = trash / f"{target.stem}_{n}{target.suffix}"
                n += 1
            from ..permission.snapshot import build_delete_rollback, sha256_file

            deleted_sha = sha256_file(target) or ""
            try:
                target.rename(dest)
            except OSError:
                shutil.move(str(target), str(dest))
            rollback = build_delete_rollback(workspace, target, dest, deleted_sha)
            outside = _outside_workspace(workspace, target)
            if outside:
                rollback["undoable"] = False
                rollback["reason"] = "工作区外文件删除不支持一键撤销（可在 .agent_trash 手动恢复）"
            return {
                "summary": (
                    f"已删除工作区外文件 {path}（已移入 .agent_trash，可手动恢复）"
                    if outside
                    else f"已删除 {path}（可恢复：.agent_trash/）"
                ),
                "path": str(target),
                "trash_path": str(dest),
                "_rollback": rollback,
            }
        except Exception as exc:
            return {"error": str(exc), "summary": f"删除失败：{exc}"}

    return StructuredTool.from_function(
        func=_invoke,
        name="delete_file",
        description=(
            "删除文件（不物理销毁，移入工作目录 .agent_trash/日期/ 可恢复；"
            "该目录不进索引、grep 会跳过，恢复=把文件移回原路径）。"
            "不支持删除目录。敏感操作：执行前会请求用户确认。"
        ),
        args_schema=None,
    )


def make_file_tool(settings) -> BaseTool:
    """文件工具：白名单目录内的 list/read/write/append。"""
    workspace = _resolve_workspace(settings)

    def _invoke(operation: str, path: str, content: str = "") -> dict:
        try:
            op = operation.strip().lower()
            target = (
                resolve_agent_read_path(workspace, settings, path)
                if op in ("list", "ls", "read", "cat")
                else resolve_agent_write_path(workspace, settings, path)
            )
            if op in ("list", "ls"):
                deny = _protection_error(settings, target, write=False)
                if deny:
                    raise ValueError(deny)
                base = target if target.is_dir() else target.parent
                entries = [
                    {"name": p.name, "is_dir": p.is_dir(), "size": p.stat().st_size}
                    for p in sorted(base.iterdir())[:50]
                ]
                return {
                    "summary": f"列出 {len(entries)} 项",
                    "entries": entries,
                    "workspace": str(workspace),
                }
            if op in ("read", "cat"):
                deny = _protection_error(settings, target, write=False)
                if deny:
                    raise ValueError(deny)
                if not target.is_file():
                    raise FileNotFoundError(f"文件不存在：{path}")
                text = target.read_text(encoding="utf-8", errors="ignore")
                return {
                    "summary": f"已读取 {path}（{len(text)} 字符）",
                    "content": _truncate(text, 4000),
                }
            if op in ("write", "append"):
                deny = _protection_error(settings, target, write=True)
                if deny:
                    raise ValueError(deny)
                target.parent.mkdir(parents=True, exist_ok=True)
                existed = target.is_file()
                backup = None
                if target.is_file():
                    from ..permission.snapshot import backup_before_write

                    backup = backup_before_write(settings, workspace, target)
                mode = "a" if op == "append" else "w"
                with open(target, mode, encoding="utf-8") as f:
                    f.write(content)
                result = {"summary": f"已{'追加' if op == 'append' else '写入'} {path}"}
                if backup:
                    result["backup"] = backup
                from ..permission.snapshot import build_write_rollback, sha256_file

                result["_rollback"] = build_write_rollback(
                    settings,
                    workspace,
                    target,
                    existed=existed,
                    post_sha256=sha256_file(target) or "",
                    backup=backup,
                )
                return result
            return {"error": f"不支持的操作：{operation}（支持 list/read/write/append）"}
        except Exception as exc:
            return {"error": str(exc), "summary": f"文件操作失败：{exc}"}

    return StructuredTool.from_function(
        func=_invoke,
        name="file_tool",
        description=(
            "在受控工作目录内操作文件：list（列出目录）、read（读取文本）、"
            "write（写入覆盖）、append（追加）。仅限工作目录内，禁止访问其他路径。"
            "当任务需要读写用户项目/知识库文件、整理文档时使用。"
        ),
        args_schema=None,
    )

"""技能 · 自创技能管理（从 app/skills.py 拆出，2026-10-10）。

Agent 创建技能的定位/共享/取消共享/删除/内容读取。"""


from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

from . import scan as scan_mod  # 模块引用而非值导入：测试 monkeypatch S.scan.AGENT_SKILLS_DIR 才能穿透

_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")


def _resolve_agent_skill(dir_name: str, category: str | None = None) -> Path | None:
    """定位自创技能目录并防路径穿越；返回绝对路径或 None。"""
    dir_name = (dir_name or "").strip()
    if not _SAFE_NAME_RE.fullmatch(dir_name):
        return None
    cat = (category or "").strip()
    if cat and not _SAFE_NAME_RE.fullmatch(cat):
        cat = ""
    root = Path(scan_mod.AGENT_SKILLS_DIR)
    if not root.is_dir():
        return None
    candidates: list[Path] = (
        [root / cat / dir_name] if cat else sorted(root.glob(f"*/{dir_name}"))
    )
    for cand in candidates:
        try:
            resolved = cand.resolve()
            resolved.relative_to(root.resolve())
        except (ValueError, OSError):
            continue
        if (resolved / "SKILL.md").is_file():
            return resolved
    return None


def _read_skill_origin(skill_dir: Path) -> str:
    """读取技能 frontmatter 的 origin 字段（判断是否为本助手创建/共享）。"""
    try:
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8", errors="ignore")[:800]
    except OSError:
        return ""
    _, _, _, extra = scan_mod._parse_frontmatter(text)
    return str(extra.get("origin") or "")


def share_agent_skill(dir_name: str, category: str | None = None) -> dict:
    """把自创技能复制到 Hermes 个人技能层（共享给 Hermes 使用）。"""
    src = _resolve_agent_skill(dir_name, category)
    if src is None:
        raise FileNotFoundError(f"未找到自创技能 {dir_name}")
    rel = src.relative_to(Path(scan_mod.AGENT_SKILLS_DIR).resolve())
    dst = scan_mod.HERMES_SKILLS_DIR / rel
    updated = (dst / "SKILL.md").exists()
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, dirs_exist_ok=True)
    scan_mod.scan_skills(force=True)
    return {"ok": True, "updated": updated, "target": str(dst)}


def unshare_agent_skill(dir_name: str, category: str | None = None) -> dict:
    """取消共享：删除 Hermes 个人层里的副本（仅限 origin=agent 的目录）。"""
    src = _resolve_agent_skill(dir_name, category)
    if src is None:
        raise FileNotFoundError(f"未找到自创技能 {dir_name}")
    rel = src.relative_to(Path(scan_mod.AGENT_SKILLS_DIR).resolve())
    dst = scan_mod.HERMES_SKILLS_DIR / rel
    if not (dst / "SKILL.md").is_file():
        return {"ok": True, "updated": False}
    if _read_skill_origin(dst) != scan_mod.AGENT_SOURCE:
        raise PermissionError("该目录不是本助手共享的副本，拒绝删除")
    shutil.rmtree(dst)
    scan_mod.scan_skills(force=True)
    return {"ok": True, "updated": True, "target": str(dst)}


def delete_agent_skill(dir_name: str, category: str | None = None) -> dict:
    """删除自创技能；已共享的副本一并清理（仅限 origin=agent 的目录）。"""
    src = _resolve_agent_skill(dir_name, category)
    if src is None:
        raise FileNotFoundError(f"未找到自创技能 {dir_name}")
    rel = src.relative_to(Path(scan_mod.AGENT_SKILLS_DIR).resolve())
    dst = scan_mod.HERMES_SKILLS_DIR / rel
    removed_shared = False
    if (dst / "SKILL.md").is_file() and _read_skill_origin(dst) == scan_mod.AGENT_SOURCE:
        shutil.rmtree(dst)
        removed_shared = True
    shutil.rmtree(src)
    scan_mod.scan_skills(force=True)
    return {"ok": True, "removed_shared": removed_shared}


def agent_skill_content(
    dir_name: str, category: str | None = None, limit: int = 20000
) -> dict:
    """读取自创技能 SKILL.md 全文（预览用）。"""
    src = _resolve_agent_skill(dir_name, category)
    if src is None:
        raise FileNotFoundError(f"未找到自创技能 {dir_name}")
    text = (src / "SKILL.md").read_text(encoding="utf-8", errors="ignore")
    return {
        "ok": True,
        "name": dir_name,
        "content": text[:limit],
        "truncated": len(text) > limit,
    }


# ---------------- 共享写入服务（write_skill 工具 / 学习 worker / 消化共用） ----------------

SKILL_CONTENT_MAX_BYTES = 32768


class SkillCollisionError(ValueError):
    """同名技能属于外部/内置来源（禁止覆盖外部技能）。"""


def clean_skill_name(name: str) -> str:
    clean = re.sub(r"[^a-z0-9-]", "-", str(name or "").lower().strip())
    clean = re.sub(r"-+", "-", clean).strip("-")
    return clean


def clean_skill_category(category: str | None) -> str:
    return re.sub(r"[^a-z0-9-]", "-", str(category or "other").lower().strip()).strip("-") or "other"


def _existing_agent_dir(skills_root: Path, cat: str, name: str) -> Path | None:
    candidate = skills_root / cat / name
    try:
        resolved = candidate.resolve()
        resolved.relative_to(skills_root.resolve())
    except (OSError, ValueError):
        return None
    return resolved if (resolved / "SKILL.md").is_file() else None


def write_agent_skill(
    settings,
    *,
    name: str,
    description: str,
    content: str,
    category: str = "other",
    enable: bool = False,
    when_to_use: str = "",
    origin: str = "agent",
) -> dict:
    """写自创技能（仅 AGENT_SKILLS_DIR）：碰撞检查 + 预算预检 + 备份 + 原子写。

    - 同名外部/内置技能（primary_source != agent）→ 抛 SkillCollisionError；
    - 同名自创技能 → 备份旧 SKILL.md 后覆盖；
    - 自动启用由调用方按 `learning_auto_enable_skills` 决策（此函数只写文件）；
    - 返回落盘/备份信息，供 `learning_actions.before_snapshot` 撤销。
    """
    clean_name = clean_skill_name(name)
    if not clean_name or len(clean_name) < 2 or len(clean_name) > 80:
        raise ValueError("技能名称无效（2~80 个字母数字/连字符）")
    clean_cat = clean_skill_category(category)
    body = str(content or "").strip()
    if not body:
        raise ValueError("技能正文不能为空")
    desc_clean = " ".join(str(description or "").split())[:200]
    if not desc_clean:
        raise ValueError("技能描述不能为空")
    # 同名碰撞：修复 scan 后按 primary_source/全部 sources 判定
    try:
        scanned = scan_mod.scan_skills(force=True)
    except Exception:
        scanned = []
    norm_target = scan_mod._norm_name(clean_name) or clean_name
    for skill in scanned:
        if (scan_mod._norm_name(skill.get("name") or "") or str(skill.get("name") or "").lower()) != norm_target:
            continue
        sources = list(skill.get("sources") or [skill.get("primary_source") or skill.get("source") or ""])
        primary = str(skill.get("primary_source") or skill.get("source") or "")
        external_sources = [s for s in sources if s and s != scan_mod.AGENT_SOURCE]
        if primary != scan_mod.AGENT_SOURCE or external_sources:
            raise SkillCollisionError(
                f"同名技能 {clean_name} 来自外部/内置来源（{primary or sources}），禁止覆盖"
            )

    from datetime import date

    skills_root = Path(scan_mod.AGENT_SKILLS_DIR)
    skills_root.mkdir(parents=True, exist_ok=True)
    skill_dir = skills_root / clean_cat / clean_name
    try:
        resolved_dir = skill_dir.resolve()
        resolved_dir.relative_to(skills_root.resolve())
    except (OSError, ValueError) as exc:
        raise ValueError("技能目录越界") from exc
    skill_md = resolved_dir / "SKILL.md"
    existed = skill_md.is_file()
    old_text = None
    created_at = date.today().isoformat()
    if existed:
        try:
            old_text = skill_md.read_text(encoding="utf-8", errors="ignore")
            _, _, _, extra = scan_mod._parse_frontmatter(old_text[:2000])
            created_at = str(extra.get("created_at") or created_at)
        except OSError:
            old_text = None
    front_lines = [
        "---",
        f"name: {clean_name}",
        f'description: "{desc_clean.replace(chr(34), chr(39))}"',
        "origin: agent",
        f"created_at: {created_at}",
    ]
    if str(when_to_use or "").strip():
        front_lines.append(f"when_to_use: {str(when_to_use).strip().replace(chr(10), ' ')[:160]}")
    front_lines.append("---")
    full_content = "\n".join(front_lines) + "\n\n" + body + "\n"
    encoded = full_content.encode("utf-8")
    if len(encoded) > SKILL_CONTENT_MAX_BYTES:
        raise ValueError(f"技能正文过大（{len(encoded)} 字节 > {SKILL_CONTENT_MAX_BYTES}）")

    backup_path = None
    backup_sha256 = None
    if existed and old_text is not None:
        try:
            meta_root = Path(getattr(settings, "meta_dir", "") or (skills_root.parent / "_meta"))
            ts = __import__("datetime").datetime.now().strftime("%Y%m%d%H%M%S%f")
            backup_dir = meta_root / "learning_backups" / "skills" / clean_name / ts
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_file = backup_dir / "SKILL.md"
            backup_file.write_text(old_text, encoding="utf-8", newline="\n")
            backup_path = str(backup_file)
            import hashlib as _hashlib

            backup_sha256 = _hashlib.sha256(old_text.encode("utf-8")).hexdigest()
        except OSError as exc:
            logger.warning("备份自创技能 %s 失败：%s", clean_name, exc)
    resolved_dir.mkdir(parents=True, exist_ok=True)
    # 原子写（tmp + os.replace；Windows 占用重试）
    tmp = resolved_dir / f".SKILL.md.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(full_content)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except OSError:
            pass
    last_exc: Exception | None = None
    for attempt in range(5):
        try:
            os.replace(tmp, skill_md)
            last_exc = None
            break
        except PermissionError as exc:
            last_exc = exc
            time.sleep(0.05 * (attempt + 1))
    if last_exc is not None:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise OSError(f"写入 SKILL.md 失败：{last_exc}")
    try:
        scan_mod.scan_skills(force=True)
    except Exception:
        pass
    try:
        from . import usage as _usage

        _usage.record_patch(clean_name)
    except Exception:
        pass
    # 写后消化：唤醒学习 worker（周期 tick 会按内容哈希增量消化变化的技能；未启用消化时无副作用）
    try:
        from ..learning.worker import wake_learning_worker

        wake_learning_worker()
    except Exception:  # noqa: BLE001
        pass
    enabled_before = False
    try:
        from .prefs import _get_cached_prefs

        prefs = _get_cached_prefs()
        enabled_before = clean_name in (prefs.get("enabled") or set())
    except Exception:
        pass
    return {
        "ok": True,
        "name": clean_name,
        "category": clean_cat,
        "dir_path": str(resolved_dir),
        "path": str(skill_md),
        "overwritten": existed,
        "backup_path": backup_path,
        "backup_sha256": backup_sha256,
        "shared_copy": False,
        "enabled_before": bool(enabled_before),
        "enable_requested": bool(enable),
        "sha256": __import__("hashlib").sha256(full_content.encode("utf-8")).hexdigest(),
    }


def restore_agent_skill_backup(info: dict) -> bool:
    """按 write_agent_skill 返回的备份信息恢复旧 SKILL.md / 删除新建目录。"""
    dir_path = Path(str(info.get("dir_path") or ""))
    skills_root = Path(scan_mod.AGENT_SKILLS_DIR).resolve()
    try:
        dir_path.resolve().relative_to(skills_root)
    except (OSError, ValueError):
        raise ValueError("技能目录越界，拒绝撤销")
    backup_path = info.get("backup_path")
    if backup_path:
        backup = Path(str(backup_path))
        if not backup.is_file():
            raise FileNotFoundError(f"技能备份不存在：{backup}")
        target = dir_path / "SKILL.md"
        text = backup.read_text(encoding="utf-8", errors="ignore")
        import hashlib as _hashlib

        if info.get("backup_sha256") and _hashlib.sha256(text.encode("utf-8")).hexdigest() != info["backup_sha256"]:
            raise ValueError("技能备份内容 hash 不一致")
        tmp = target.with_name(f".SKILL.md.{os.getpid()}.restore.tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, target)
    else:
        if dir_path.exists():
            shutil.rmtree(dir_path, ignore_errors=False)
    try:
        scan_mod.scan_skills(force=True)
    except Exception:
        pass
    return True

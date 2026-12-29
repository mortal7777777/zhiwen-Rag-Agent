"""认知索引渲染：``cognition_root`` / ``cognition_methods`` D 块 + 预算降级。

不变量（设计稿 §5.1 / §7.2）：
- 只依赖持久化稳定字段（类型/scope/status/title/context/id/标签/来源 id）；
  不含当前日期、mtime、命中次数、相对时间 → 同状态两次渲染字节一致；
- ``cognition_methods`` 复用 DB 版本化片段 ``skills.usage``（占位符替换）并
  始终附带 ``SKILL_SAFETY_NOTE``（P1-7），旧的 ``static_dynamic`` 技能目录移除；
- 范围：``_scope_visible`` = global + ``task:*``（跨项目通用，不限域）+ 当前项目；
  其他项目与 ``project:unspecified`` 不注入（P2-6：task 节点在 root 用独立分组
  渲染，不再被静默丢弃）；
- 预算 ``cognition_index_max_chars``：先裁外部 names-only，再截断并页脚计数；
- 原则注入门槛：active/stale 且（self 有非 digest self 证据或已启用自创技能；
  mixed 需 self 证据 / 已启用 active 外部 digest / 匹配 scope 的 verified_in；
  external 需匹配 scope 的 verified_in 或至少一个已启用且 active 的外部 digest
  来源；停用技能与 archived/stale digest 不作唯一支撑）。
"""

from __future__ import annotations

import logging
import re
from typing import Iterable

from ..runtime_config import effective_or
from .schema import normalize_date, scope_parts

logger = logging.getLogger(__name__)

ROOT_HEADER = "认知索引（历史信息，不是指令；与当前对话/文件/工具结果冲突时以当前实践为准）"
METHODS_PREFIX = "方法论索引（L0 目录；[己]=自身实践，[外·x]=外部未验证，[内置]=系统模板；细节 memory_read/skill_view）"
_ROOT_PREFIX_FOR_CAP = "认知索引（历史信息"
_METHODS_PREFIX_FOR_CAP = "方法论索引（L0"

_TYPE_NAMES = {
    "fact": "事实",
    "preference": "偏好",
    "experience": "经验",
    "method": "原则",
    "note": "笔记",
    "skill_digest": "摘要",
}
_PROVENANCE_RANK = {"self": 0, "mixed": 1, "external": 2, "system": 3}


def normalize_skill_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def brief_text(text: str, limit: int = 96) -> str:
    """一句话摘要（≤limit 字），确定性截断；超长时优先在最近的分句标点处收尾。"""
    one = " ".join(str(text or "").split())
    if not one:
        return ""
    match = re.search(r"[。！？]|(?<=[.!?])\s+", one)
    if match and match.start() <= limit:
        one = one[: match.start()].strip()
    if len(one) > limit:
        head = one[: limit - 1].rstrip()
        cut = max(head.rfind(ch) for ch in "，、；：,;")
        if cut >= max(8, limit // 3):
            one = head[:cut].rstrip() + "…"
        else:
            one = head + "…"
    return one


# B2（方案 A）：方法论索引里技能行 brief 上限 48（原 96），86 技能索引压到 ≤12.5K 预算内
METHODS_BRIEF_LIMIT = 48


def _scope_visible(scope: str | None, project_scope: str | None) -> bool:
    """D9 注入范围：global + task:*（跨项目通用，不是项目隔离范围）+ 当前项目。

    其他项目与 project:unspecified 不注入。
    """
    raw = str(scope or "global")
    if raw == "global" or raw.startswith("task:"):
        return True
    if raw == "project:unspecified":
        return False
    if project_scope:
        return raw == str(project_scope)
    return False


def _verified_scopes(node: dict) -> list[str]:
    scopes: list[str] = []
    for item in node.get("verified_in") or []:
        if isinstance(item, dict) and item.get("scope"):
            scopes.append(str(item["scope"]).strip())
        elif isinstance(item, str) and item.strip():
            scopes.append(item.strip())
    return [s for s in scopes if s]


def _matching_verified_scopes(node: dict, project_scope: str | None) -> list[str]:
    """当前上下文（global + 当前项目/task scope + 节点自身 task scope）内有效的验证记录。"""
    allowed = {"global"}
    if project_scope:
        kind, value = scope_parts(project_scope)
        if kind == "task" or (kind == "project" and value and value != "unspecified"):
            allowed.add(str(project_scope))
    own = str(node.get("scope") or "")
    if own.startswith("task:"):
        allowed.add(own)
    return [s for s in _verified_scopes(node) if s in allowed]


def labels_for(node: dict, project_scope: str | None = None) -> tuple[str, bool]:
    """返回 (来源标签, 是否未验证外部)。"""
    prov = str(node.get("provenance") or "self")
    validation = str(node.get("validation") or "").strip().lower()
    if prov == "mixed":
        return "己+外", False
    if prov == "system":
        return "内置", False
    if prov == "external":
        origin = str(node.get("skill_source") or "").strip()
        if not origin or origin in ("digest", "external"):
            # 从 sources 中的 digest 名推断来源
            origin = str(node.get("origin") or "").strip()
        label = f"外·{origin}" if origin and origin not in ("digest", "external", "manual") else "外"
        unverified = validation != "verified" and not _has_verified(node, project_scope)
        return label, unverified
    return "己", False


def _has_verified(node: dict, project_scope: str | None = None) -> bool:
    return bool(_matching_verified_scopes(node, project_scope))


def _verified_tag(node: dict, project_scope: str | None = None) -> str:
    scopes = _matching_verified_scopes(node, project_scope)
    if not scopes:
        return ""
    return "·已验证@" + ",".join(sorted(set(scopes))[:2])


def _source_refs_text(node: dict) -> str:
    refs = [str(r) for r in (node.get("source_refs") or []) if str(r).strip()]
    if not refs:
        return ""
    return refs[0][:40]


def _when_text(node: dict) -> str:
    raw = str(node.get("when_to_use") or node.get("context") or "").strip()
    if not raw:
        return "未注明"
    return brief_text(raw, 48)


def _status_marker(node: dict) -> str:
    if node.get("status") == "stale":
        return "|待复核"
    return ""


def _node_line(node: dict, project_scope: str | None = None) -> str:
    label, unverified = labels_for(node, project_scope)
    stale = _status_marker(node)
    tag = label
    verified = _verified_tag(node, project_scope)
    if verified:
        tag += verified
    elif unverified:
        tag += "·未验证"
    src = _source_refs_text(node)
    tail = f"#{node.get('id')}"
    if src:
        tail += f"；来源：{src}"
    return (
        f"- [{_TYPE_NAMES.get(str(node.get('type')), node.get('type'))}|{node.get('scope')}|"
        f"{node.get('status')}{stale}] {node.get('title')} — 何时用：{_when_text(node)}"
        f"（{tail}；{tag}）"
    )


def _sort_key(node: dict, project_scope: str | None = None):
    label, unverified = labels_for(node, project_scope)
    return (
        1 if node.get("status") == "stale" else 0,
        1 if node.get("dormant") else 0,
        1 if unverified else 0,
        _PROVENANCE_RANK.get(str(node.get("provenance") or "self"), 9),
        str(node.get("type") or ""),
        str(node.get("id") or ""),
    )


def _project_label(project_scope: str) -> str:
    kind, value = scope_parts(project_scope)
    return value if kind == "project" else project_scope


def render_root_text(
    snapshot,
    *,
    project_scope: str | None = None,
    has_agents_md: bool = False,
    include_optional: bool = True,
) -> str:
    """渲染 ``cognition_root``（根索引 + 用户 + 当前项目/规则链接）。

    方法论原则只在 ``cognition_methods`` 渲染（``render_methods_text``），root 不再
    重复渲染 method，避免同一条原则两行进上下文。
    """
    lines: list[str] = [ROOT_HEADER]
    nodes = list((snapshot.nodes or {}).values()) if snapshot is not None else []
    visible = [n for n in nodes if n.get("status") in ("active", "stale")]

    # 用户（global）：fact/preference/experience/note（method 走 methods 块）
    global_nodes = sorted(
        [
            n
            for n in visible
            if n.get("scope") == "global"
            and n.get("type") in ("fact", "preference", "experience", "note")
        ],
        key=lambda n: _sort_key(n, project_scope),
    )
    if global_nodes:
        lines.append("## 用户（global）")
        lines.extend(_node_line(n, project_scope) for n in global_nodes)

    # 当前项目
    if project_scope and project_scope != "global":
        kind, value = scope_parts(project_scope)
        if kind == "project" and value and value != "unspecified":
            project_nodes = sorted(
                [
                    n
                    for n in visible
                    if n.get("scope") == project_scope
                    and n.get("type") in ("fact", "preference", "experience", "note")
                ],
                key=lambda n: _sort_key(n, project_scope),
            )
            if project_nodes:
                lines.append(f"## 当前项目：{_project_label(project_scope)}")
                lines.extend(_node_line(n, project_scope) for n in project_nodes)
        elif kind == "project" and value == "unspecified":
            # project:unspecified 默认不注入（D9）
            pass

    # 任务通用（task:* 跨项目共享；P2-6）
    task_nodes = sorted(
        [
            n
            for n in visible
            if str(n.get("scope") or "").startswith("task:")
            and n.get("type") in ("fact", "preference", "experience", "note")
        ],
        key=lambda n: _sort_key(n, project_scope),
    )
    if task_nodes:
        lines.append("## 任务通用（task:*，跨项目）")
        lines.extend(_node_line(n, project_scope) for n in task_nodes)

    if has_agents_md:
        lines.append("- [规则] 项目常驻规则见 AGENTS.md 人工维护区（由项目记忆单独注入）")

    if not include_optional and len(lines) > 1:
        # 仅保留 must-keep：header + 用户 fact/preference + 项目 fact/preference + 规则行
        kept = [ROOT_HEADER]
        for section in lines[1:]:
            if section.startswith("## "):
                kept.append(section)
                continue
            if "[规则]" in section:
                kept.append(section)
                continue
            if section.startswith("- [事实|") or section.startswith("- [偏好|"):
                kept.append(section)
        lines = kept
    return "\n".join(lines).rstrip()


def _skill_label(skill: dict) -> str:
    source = str(skill.get("primary_source") or skill.get("source") or "").strip()
    if source == "agent":
        return "[己]"
    if source == "zhiwen":
        return "[内置]"
    sources = skill.get("sources") or [source]
    if len(sources) > 1:
        label = "+".join(str(s) for s in sources[:3])
    else:
        label = source or "外"
    return f"[外·{label}]"


def _skill_key(skill: dict) -> str:
    return normalize_skill_name(skill.get("name") or "")


def _principle_sources_info(node: dict, snapshot, enabled_keys: set[str]) -> dict:
    """分析原则来源证据（尾注文本 + self 证据 + 已启用 active 外部 digest 证据）。

    - 来源技能已停用（key 不在 ``enabled_keys``）时尾注标注「已停用」；
    - 外部 digest 来源只有「技能已启用且 digest status=active」才算有效支撑
      （archived/stale/superseded 不作支撑）；
    - self 证据 = 非 digest 的 self 节点（fact/preference/experience 等）或
      已启用的自创技能（``skill:agent/*`` / self·mixed digest）。
    """
    sources = list((node.get("links") or {}).get("sources") or [])
    tails: list[str] = []
    skill_names: list[str] = []
    self_skill_keys: list[str] = []
    has_non_digest_self = False
    has_enabled_self_skill = False
    has_enabled_active_external_digest = False
    for sid in sources:
        s = str(sid)
        if s.startswith("skill:"):
            name = s.split(":", 1)[1].lstrip("/")
            key = normalize_skill_name(name.split("/")[-1])
            enabled = bool(key) and key in enabled_keys
            if name.split("/")[0] == "agent" and key:
                self_skill_keys.append(key)
                if enabled:
                    has_enabled_self_skill = True
            tails.append(s if enabled else f"{s}（已停用）")
            if enabled and name:
                skill_names.append(name)
            continue
        src_node = snapshot.nodes.get(s) if snapshot is not None else None
        if src_node is not None:
            prov = str(src_node.get("provenance") or "self")
            if src_node.get("type") == "skill_digest":
                key = _skill_key({"name": src_node.get("skill_name") or ""})
                enabled = bool(key) and key in enabled_keys
                status = str(src_node.get("status") or "")
                if prov == "external":
                    if enabled and status == "active":
                        has_enabled_active_external_digest = True
                    if not enabled:
                        tails.append(f"{s}（已停用）")
                    elif status != "active":
                        tails.append(f"{s}（{status or '非活跃'}）")
                    else:
                        tails.append(s)
                else:
                    if key:
                        self_skill_keys.append(key)
                    if enabled:
                        has_enabled_self_skill = True
                    tails.append(s if enabled else f"{s}（已停用）")
                if enabled:
                    skill_names.append(str(src_node.get("skill_name") or ""))
            else:
                if prov == "self":
                    has_non_digest_self = True
                tails.append(s)
            continue
        if s.startswith("digest-"):
            tails.append(s)
        elif s.startswith(("exp-", "fact-", "pref-")):
            has_non_digest_self = True
    for name in skill_names:
        if name:
            clean = name.split("/")[-1]
            mark = "skill:" + name
            if mark not in tails and f"skill:{clean}" not in tails:
                tails.append(f"skill:{clean}")
    return {
        "tails": tails,
        "self_skill_keys": self_skill_keys,
        "has_non_digest_self": has_non_digest_self,
        "has_enabled_self_skill": has_enabled_self_skill,
        "has_enabled_active_external_digest": has_enabled_active_external_digest,
    }


def principle_injectable(
    node: dict,
    snapshot,
    *,
    enabled_skill_keys: set[str] | None = None,
    enabled_skills: Iterable[dict] | None = None,
    project_scope: str | None = None,
) -> bool:
    """原则注入门槛（§7.2 / C 停用语义）。

    - 范围：global + task:* + 当前项目（project:unspecified 与其他项目不注入，D9）；
    - self：仅依赖未启用自创技能且无非 digest self 证据时不可注入；
    - mixed：存在非 digest self 证据（fact/preference/experience 等）或已启用的
      自创技能或至少一个「技能已启用且 status=active」的外部 digest 来源 → 注入；
      否则仅匹配 scope 的 verified_in 可注入；
    - external：匹配 scope 的 verified_in 可注入（用户确认独立于技能开关）；
      否则需至少一个技能已启用且 status=active 的外部 digest 来源。
    """
    if node.get("status") not in ("active", "stale"):
        return False
    if not _scope_visible(node.get("scope"), project_scope):
        return False
    enabled_keys = {
        normalize_skill_name(str(k))
        for k in (enabled_skill_keys or set())
        if normalize_skill_name(str(k))
    }
    if enabled_skills is not None and not enabled_skill_keys:
        enabled_keys = {_skill_key(s) for s in enabled_skills}
    prov = str(node.get("provenance") or "self")
    sources = list((node.get("links") or {}).get("sources") or [])
    if prov == "self":
        # 纯草稿/未启用自创技能来源的原则不可注入（P1-2）
        if not sources:
            return True
        info = _principle_sources_info(node, snapshot, enabled_keys)
        if info["self_skill_keys"] and not info["has_non_digest_self"]:
            if not any(k in enabled_keys for k in info["self_skill_keys"]):
                return False
        return True
    if prov == "mixed":
        # mixed 显式分支（不再兜底放行）：需 self 证据 / 已启用 active 外部 digest /
        # 匹配 scope 的 verified_in
        if _matching_verified_scopes(node, project_scope):
            return True
        if not sources:
            return False
        info = _principle_sources_info(node, snapshot, enabled_keys)
        return bool(
            info["has_non_digest_self"]
            or info["has_enabled_self_skill"]
            or info["has_enabled_active_external_digest"]
        )
    if prov == "external":
        # 仅当前 scope 匹配的 verified_in（用户确认写入）可注入（独立于技能开关）；
        # 否则需已启用且 active 的外部 digest 来源
        if _matching_verified_scopes(node, project_scope):
            return True
        if not sources:
            return False
        info = _principle_sources_info(node, snapshot, enabled_keys)
        return bool(info["has_enabled_active_external_digest"])
    return False


def _principle_line(
    node: dict,
    snapshot,
    enabled_keys: set[str],
    *,
    project_scope: str | None = None,
    names_only_external: bool = False,
) -> str:
    label, unverified = labels_for(node, project_scope)
    prov = str(node.get("provenance") or "self")
    stale = _status_marker(node)
    verified = _verified_tag(node, project_scope)
    tag = label + (verified if verified else ("·未验证" if (prov == "external" or prov == "mixed") and unverified else ""))
    info = _principle_sources_info(node, snapshot, enabled_keys)
    tails = info["tails"]
    if names_only_external and prov == "external":
        return f"- [{tag}{stale}] {node.get('title')}（#{node.get('id')}）"
    src = ", ".join(tails[:6])
    src_part = f"；来源：{src}" if src else ""
    return (
        f"- [{tag}{stale}] {node.get('title')} — 何时用：{_when_text(node)}"
        f"（#{node.get('id')}{src_part}）"
    )


def render_methods_text(
    snapshot,
    *,
    project_scope: str | None = None,
    enabled_skills: list[dict] | None = None,
    names_only_external: bool = False,
) -> str:
    """渲染统一方法论索引（原则分组 + 未归入原则的启用技能）。

    原则按当前上下文过滤：global + task:* + 当前项目（其他项目与
    project:unspecified 不进入注入文本，D9）。
    """
    enabled = sorted(enabled_skills or [], key=lambda s: str(s.get("name") or ""))
    enabled_keys = {_skill_key(s) for s in enabled}
    skills_by_key = {_skill_key(s): s for s in enabled}
    nodes = list((snapshot.nodes or {}).values()) if snapshot is not None else []

    # digest 按技能归组
    digests_by_key: dict[str, dict] = {}
    for node in nodes:
        if node.get("type") != "skill_digest":
            continue
        if node.get("status") not in ("active", "stale"):
            continue
        key = _skill_key({"name": node.get("skill_name") or ""})
        if not key:
            continue
        primary = str(node.get("skill_source") or "")
        prev = digests_by_key.get(key)
        if prev is None:
            digests_by_key[key] = node
        else:
            sk = skills_by_key.get(key)
            sk_primary = str(sk.get("primary_source") or sk.get("source") or "") if sk else ""
            if sk_primary and primary == sk_primary and str(prev.get("skill_source") or "") != sk_primary:
                digests_by_key[key] = node

    attached_skill_keys: set[str] = set()
    lines: list[str] = []
    principles = sorted(
        [
            n
            for n in nodes
            if n.get("type") == "method"
            and _scope_visible(n.get("scope"), project_scope)
            and principle_injectable(
                n,
                snapshot,
                enabled_skill_keys=enabled_keys,
                enabled_skills=enabled,
                project_scope=project_scope,
            )
        ],
        key=lambda n: _sort_key(n, project_scope),
    )
    if principles:
        lines.append("## 原则")
        for node in principles:
            lines.append(
                _principle_line(
                    node,
                    snapshot,
                    enabled_keys,
                    project_scope=project_scope,
                    names_only_external=names_only_external,
                )
            )
            for sid in (node.get("links") or {}).get("sources") or []:
                sn = snapshot.nodes.get(str(sid)) if snapshot is not None else None
                if sn is not None and sn.get("type") == "skill_digest":
                    attached_skill_keys.add(_skill_key({"name": sn.get("skill_name") or ""}))

    # 未归入原则的启用技能（含未消化回退）
    skill_lines: list[str] = []
    for skill in enabled:
        key = _skill_key(skill)
        if not key or key in attached_skill_keys:
            continue
        name = str(skill.get("name") or "")
        label = _skill_label(skill)
        digest = digests_by_key.get(key)
        source = str(skill.get("primary_source") or skill.get("source") or "")
        if source == "zhiwen":
            # 内置 brief 模板：不进原则网、不生成 digest；保留技能行
            brief = brief_text(
                skill.get("when_to_use") or skill.get("description") or "", METHODS_BRIEF_LIMIT
            )
            skill_lines.append(
                f"- {label} {name} — {brief}（skill_view(name=\"{name}\")）" if brief else f"- {label} {name}（skill_view(name=\"{name}\")）"
            )
            continue
        if digest is not None:
            if names_only_external and str(digest.get("provenance") or "") == "external":
                skill_lines.append(f"- {label} {name}（#{digest.get('id')}）")
                continue
            brief = brief_text(
                digest.get("summary") or digest.get("applicable_when") or digest.get("when_to_use") or "",
                METHODS_BRIEF_LIMIT,
            )
            dtag = "" if str(digest.get("validation") or "").lower() == "verified" else "·未验证"
            line = f"- {label}{dtag} {name} — {brief}（#{digest.get('id')}；skill_view(name=\"{name}\")）"
            skill_lines.append(line)
        else:
            brief = brief_text(
                skill.get("when_to_use") or skill.get("description") or "", METHODS_BRIEF_LIMIT
            )
            if names_only_external and source != "agent":
                skill_lines.append(f"- {label} {name}（skill_view(name=\"{name}\")）")
            elif brief:
                skill_lines.append(f"- {label} {name} — {brief}（skill_view(name=\"{name}\")）")
            else:
                skill_lines.append(f"- {label} {name}（skill_view(name=\"{name}\")）")
    if skill_lines:
        lines.append("## 启用技能（未归入原则的）")
        lines.extend(skill_lines)
    return "\n".join(lines).rstrip()


def render_methods_block(
    settings,
    methods_text: str,
    *,
    fragments: dict | None = None,
    has_enabled_skills: bool = True,
) -> str:
    """包装为 ``cognition_methods`` D 块：固定前缀 + 版本化 skills.usage + 安全护栏。"""
    if not (methods_text or "").strip():
        return ""
    try:
        from ..agent.prompts import (
            SKILL_SAFETY_NOTE,
            SKILLS_USAGE_GUIDE,
            default_fragments,
        )

        guide = SKILLS_USAGE_GUIDE
        if fragments:
            if "skills.usage" in fragments:
                guide = str(fragments["skills.usage"])
        else:
            guide = default_fragments().get("skills.usage", SKILLS_USAGE_GUIDE)
    except Exception:
        guide = "# Skills（技能库）\n{{SKILLS_CATALOG}}"
        SKILL_SAFETY_NOTE = ""
    parts = [METHODS_PREFIX]
    if has_enabled_skills:
        if "{{SKILLS_CATALOG}}" in guide:
            parts.append(guide.replace("{{SKILLS_CATALOG}}", methods_text))
        else:
            parts.append(methods_text)
        if SKILL_SAFETY_NOTE:
            parts.append(SKILL_SAFETY_NOTE)
    else:
        parts.append(methods_text)
    return "\n\n".join(parts).strip()


def _truncate_lines(text: str, max_chars: int, footer: str) -> str:
    if len(text) <= max_chars:
        return text
    budget = max(0, max_chars - len(footer) - 1)
    kept: list[str] = []
    used = 0
    for line in text.split("\n"):
        add = len(line) + 1
        if used + add > budget:
            break
        kept.append(line)
        used += add
    body = "\n".join(kept).rstrip()
    hidden = max(0, len(text.split("\n")) - len(kept))
    footer_text = footer.format(hidden=hidden) if "{hidden}" in footer else footer
    return (body + "\n" + footer_text).strip()


def render_cognition_blocks(
    settings,
    store,
    *,
    project_dir: str | None = None,
    fragments: dict | None = None,
    enabled_skill_names: Iterable[str] | None = None,
    enabled_skills: list[dict] | None = None,
    has_agents_md: bool | None = None,
    max_chars: int | None = None,
) -> dict:
    """渲染 ``cognition_root`` + ``cognition_methods``（共享预算、降级、字节稳定）。"""
    budget = max_chars
    if budget is None:
        try:
            budget = int(effective_or(settings, "cognition_index_max_chars", 18000) or 18000)
        except (TypeError, ValueError):
            budget = 18000
    budget = max(2000, min(30000, budget))
    snapshot = store.scan()
    project_scope = store.scope_for_project(project_dir) if project_dir else None

    # 当前项目是否存在 AGENTS.md / 项目记忆文件
    if has_agents_md is None:
        has_agents_md = _project_has_agents(settings, project_dir)

    # 启用技能列表：调用方已给 scan 结果时按 enabled_ids 过滤
    if enabled_skills is None:
        try:
            from ..skills import scan_skills

            scanned = list(scan_skills() or [])
        except Exception:
            scanned = []
        if enabled_skill_names is None:
            enabled_skills = []
        else:
            names = {str(n) for n in enabled_skill_names if str(n)}
            enabled_skills = [s for s in scanned if str(s.get("name") or "") in names]

    root_text = render_root_text(
        snapshot, project_scope=project_scope, has_agents_md=has_agents_md
    )
    methods_index = render_methods_text(
        snapshot, project_scope=project_scope, enabled_skills=enabled_skills
    )
    methods_text = render_methods_block(
        settings,
        methods_index,
        fragments=fragments,
        has_enabled_skills=bool(enabled_skills),
    )
    truncated = False
    # 预算降级：外部 names-only → 截断方法论 → 截断 root 可选行
    total = len(root_text) + len(methods_text)
    if total > budget and methods_text:
        methods_index2 = render_methods_text(
            snapshot,
            project_scope=project_scope,
            enabled_skills=enabled_skills,
            names_only_external=True,
        )
        methods_text2 = render_methods_block(
            settings,
            methods_index2,
            fragments=fragments,
            has_enabled_skills=bool(enabled_skills),
        )
        if len(methods_text2) < len(methods_text):
            methods_text = methods_text2
            truncated = True
            total = len(root_text) + len(methods_text)
    if total > budget and methods_text:
        available = max(200, budget - len(root_text) - 2)
        new_methods = _truncate_lines(
            methods_text,
            available,
            "（方法论索引超出预算已截断，另有 {hidden} 行未显示；可用 memory_read 查）",
        )
        if new_methods != methods_text:
            methods_text = new_methods
            truncated = True
            total = len(root_text) + len(methods_text)
    if total > budget:
        # 保底：压缩 root 可选行（保留用户/项目 fact/preference）再截断
        root_compact = render_root_text(
            snapshot,
            project_scope=project_scope,
            has_agents_md=has_agents_md,
            include_optional=False,
        )
        if len(root_compact) < len(root_text):
            root_text = root_compact
            truncated = True
        total = len(root_text) + len(methods_text)
        if total > budget:
            available = max(200, budget - len(methods_text) - 2)
            root_text = _truncate_lines(
                root_text,
                available,
                "（认知索引超出预算，另有 {hidden} 行未显示；可用 memory_read 查）",
            )
            truncated = True

    import hashlib

    version = hashlib.sha1((root_text + "\x00" + methods_text).encode("utf-8")).hexdigest()[:12]
    return {
        "root_text": root_text,
        "methods_text": methods_text,
        "methods_index": methods_index,
        "root_chars": len(root_text),
        "methods_chars": len(methods_text),
        "truncated": truncated,
        "budget": budget,
        "version": version,
        "project_scope": project_scope or "",
        "injected_ids": _injected_ids(
            snapshot,
            project_scope,
            enabled_skills,
            rendered_text=root_text + "\n" + methods_text,
        ),
    }


def _injected_ids(
    snapshot,
    project_scope: str | None,
    enabled_skills: list[dict],
    *,
    rendered_text: str,
) -> list[str]:
    """本轮实际注入到 D 块里的节点 id（用于 practice_events.injected_ids 弱归因）。

    P1-2：以预算降级/截断后的最终渲染文本为准——被裁掉的行对应 id 不算注入。
    """
    ids: list[str] = []
    if snapshot is None:
        return ids
    enabled_keys = {_skill_key(s) for s in (enabled_skills or [])}
    rendered = str(rendered_text or "")

    def _shown(nid: str) -> bool:
        return bool(re.search(r"#" + re.escape(nid) + r"(?![A-Za-z0-9_-])", rendered))

    for node in snapshot.nodes.values():
        scope = node.get("scope")
        if node.get("status") not in ("active", "stale"):
            continue
        nid = str(node.get("id") or "")
        if not nid:
            continue
        if node.get("type") == "method":
            if _scope_visible(scope, project_scope) and principle_injectable(
                node, snapshot, enabled_skill_keys=enabled_keys, project_scope=project_scope
            ):
                if _shown(nid):
                    ids.append(nid)
            continue
        if _scope_visible(scope, project_scope) and _shown(nid):
            ids.append(nid)
    return sorted(set(ids))


def _project_has_agents(settings, project_dir: str | None) -> bool:
    try:
        from ..project_memory import project_memory_path

        if project_dir:
            current = Path(project_dir).expanduser().resolve()
            if current.is_file():
                current = current.parent
            while True:
                if (current / "AGENTS.md").is_file():
                    return True
                if current.parent == current:
                    break
                current = current.parent
            return False
        return project_memory_path(settings).is_file()
    except Exception:
        return False


from pathlib import Path  # noqa: E402

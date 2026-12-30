"""计划确认权限包（权限模型 v2 · Phase 2 / 评审 Q6）。

- 用户在确认计划时可选地同时授予「本次计划执行段」权限包（不改变全局权限模式，
  计划确认本身不等于切 auto）；
- 包内容 = 一组 allow 规则（匹配规则同 ``rules.py``：command / path / tool / mcp），
  存 ``AgentState.plan_bundle``（随 checkpoint 持久化；**不进 prompt 静态前缀**，
  也不写入设置页键集合）；
- 作用域 = 本次计划执行段：计划确认后生效，过期（默认 4 小时）或工作区不一致时
  自动失效；每次引擎判定仍先过硬边界、deny/ask 规则、readonly/plan_only、高危
  命令、对外副作用与未信任工作区，命中权限包时 ``policy_source=plan_bundle``
  （tool_trace 与审计 JSONL 自动记录该来源）；
- 建议包（服务端按工作区重建，不信任前端传入的规则内容）：
  工作区内文件写/改/删 + 常见开发命令（pytest / python -m pytest / npm test /
  npm run build / npm run lint / ruff check / tsc --noEmit）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from . import rules as rules_mod

logger = logging.getLogger(__name__)

BUNDLE_TTL_SECONDS = 4 * 3600
MAX_BUNDLE_RULES = 20

# 建议包中的开发命令（与 rules.is_safe_dev_command / T1 口径一致；解释器内联永不入包）
SUGGESTED_COMMANDS = (
    "pytest",
    "python -m pytest",
    "npm test",
    "npm run build",
    "npm run lint",
    "ruff check",
    "tsc --noEmit",
)

BUNDLE_DESCRIPTION = (
    "本次计划执行段内自动放行：工作区内文件写入/编辑/删除 + 常见开发命令"
    "（pytest / npm test / npm run build / npm run lint 等）；不改变全局权限模式，"
    "控制面/密钥路径、高危命令与对外副作用仍需确认。"
)


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _canonical_workspace(workspace) -> str:
    if workspace is None or not str(workspace).strip():
        return ""
    from .paths import canonical_path

    try:
        return canonical_path(workspace)
    except Exception:  # noqa: BLE001
        return ""


def suggested_bundle_matchers(settings=None, workspace=None) -> list[dict]:
    """建议权限包的规则定义（matcher + tool；未规范化，供预览与构建）。"""
    matchers: list[dict] = [
        {
            "effect": "allow",
            "tool": "",
            "matcher": {"kind": "path", "path": ".", "recursive": True},
        }
    ]
    for command in SUGGESTED_COMMANDS:
        matchers.append(
            {
                "effect": "allow",
                "tool": "bash",
                "matcher": {"kind": "command", "command": command},
            }
        )
    return matchers


def suggested_bundle_rules(settings=None, workspace=None) -> list[dict]:
    """把建议包规范化为 rules 形状的 allow 规则（逐条校验，非法条目跳过）。"""
    out: list[dict] = []
    for spec in suggested_bundle_matchers(settings, workspace):
        try:
            normalized = rules_mod._normalize_matcher(
                effect="allow",
                tool=str(spec.get("tool") or ""),
                matcher=spec.get("matcher"),
                workspace=workspace,
                settings=settings,
            )
        except Exception as exc:  # noqa: BLE001 - 单条非法不影响其余
            logger.debug("计划权限包建议规则被跳过：%s", exc)
            continue
        out.append(
            {
                "id": f"plan-bundle-{len(out) + 1}",
                "effect": "allow",
                "tool": str(spec.get("tool") or normalized.get("tool") or ""),
                "matcher": normalized,
                "scope": "plan",
                "source": "plan_bundle",
            }
        )
    return out[:MAX_BUNDLE_RULES]


def suggested_bundle_preview(settings=None, workspace=None) -> list[str]:
    """给前端计划确认卡展示的权限包摘要（人话列表）。"""
    labels: list[str] = []
    rules = suggested_bundle_rules(settings, workspace)
    for rule in rules:
        m = rule.get("matcher") or {}
        kind = str(m.get("kind") or "")
        if kind == "path":
            labels.append("工作区内文件写入 / 编辑 / 删除")
        elif kind == "command":
            prog = str(m.get("program") or "")
            args = " ".join(str(a) for a in (m.get("args_prefix") or []))
            labels.append(f"命令：{(prog + ' ' + args).strip()}")
        elif kind == "tool":
            labels.append(f"工具：{m.get('tool')}")
        elif kind == "mcp":
            labels.append(f"MCP：{m.get('server_id')}/{m.get('tool')}")
    return labels


def _normalize_custom_rules(spec_rules, settings, workspace) -> list[dict]:
    out: list[dict] = []
    if not isinstance(spec_rules, list):
        return out
    for item in spec_rules[:MAX_BUNDLE_RULES]:
        if not isinstance(item, dict):
            continue
        effect = str(item.get("effect") or "allow").strip().lower()
        if effect != "allow":
            continue
        try:
            normalized = rules_mod._normalize_matcher(
                effect="allow",
                tool=str(item.get("tool") or ""),
                matcher=item.get("matcher") if isinstance(item.get("matcher"), dict) else item,
                workspace=workspace,
                settings=settings,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("自定义计划权限包规则被跳过：%s", exc)
            continue
        out.append(
            {
                "id": f"plan-bundle-{len(out) + 1}",
                "effect": "allow",
                "tool": str(item.get("tool") or normalized.get("tool") or ""),
                "matcher": normalized,
                "scope": "plan",
                "source": "plan_bundle",
            }
        )
    return out


def build_plan_bundle(settings, workspace, spec: Any) -> dict:
    """按确认载荷构建权限包状态（spec=True → 建议包；dict/list → 自定义 allow 规则）。"""
    if not spec:
        return {"rules": [], "created_at": _now().isoformat(timespec="seconds")}
    rules: list[dict] = []
    if spec is True or (isinstance(spec, (int, float)) and not isinstance(spec, bool) and spec):
        rules = suggested_bundle_rules(settings, workspace)
    elif isinstance(spec, dict) and isinstance(spec.get("rules"), list):
        rules = _normalize_custom_rules(spec.get("rules"), settings, workspace)
    elif isinstance(spec, list):
        rules = _normalize_custom_rules(spec, settings, workspace)
    now = _now()
    return {
        "rules": rules,
        "scope": "plan",
        "workspace": str(workspace or ""),
        "workspace_key": _canonical_workspace(workspace),
        "created_at": now.isoformat(timespec="seconds"),
        "expires_at": (now + timedelta(seconds=BUNDLE_TTL_SECONDS)).isoformat(
            timespec="seconds"
        ),
    }


def _validated_allow_rules(rules, workspace) -> list[dict]:
    """生效前逐条重校验：只保留能通过 ``_normalize_matcher`` 的 allow 规则。

    防止旧格式 / 手动改过 state / 版本升级后遗留的规则绕过创建期校验
    （如宽泛 tool 型 allow、工作区外 path）。
    """
    out: list[dict] = []
    for rule in rules if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        if str(rule.get("effect") or "allow").strip().lower() != "allow":
            continue
        matcher = rule.get("matcher")
        if not isinstance(matcher, dict):
            continue
        try:
            normalized = rules_mod._normalize_matcher(
                effect="allow",
                tool=str(rule.get("tool") or ""),
                matcher=matcher,
                workspace=workspace,
                settings=None,
            )
        except Exception:  # noqa: BLE001 - 单条非法只跳过该条
            continue
        item = dict(rule)
        item["effect"] = "allow"
        item["matcher"] = normalized
        out.append(item)
    return out


def active_bundle_rules(bundle: Any, workspace=None) -> list[dict]:
    """当前仍生效的权限包规则（过期/无工作区绑定/工作区不匹配返回 []，非法规则跳过）。"""
    if not bundle:
        return []
    if isinstance(bundle, list):
        # 旧格式（无 TTL/工作区元数据）：逐条重校验后仍可用
        return _validated_allow_rules(bundle, workspace)
    if not isinstance(bundle, dict):
        return []
    expires_at = str(bundle.get("expires_at") or "")
    if expires_at:
        try:
            expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.astimezone()
            if expires <= _now():
                return []
        except ValueError:
            return []
    ws_key = str(bundle.get("workspace_key") or "")
    current = _canonical_workspace(workspace)
    # 无工作区绑定（workspace_key 为空）或工作区不一致：一律失效（fail-closed）
    if not ws_key or not current or current != ws_key:
        return []
    return _validated_allow_rules(bundle.get("rules") or [], workspace)

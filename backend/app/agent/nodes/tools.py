"""tools 节点：工具执行（并行/HITL/失败重试）、计划进度同步、checkpoint 保存（自 langgraph_agent.py 拆分）。"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time

from sqlalchemy.orm import Session

from ...config import Settings
from ...runtime_config import effective, effective_or
from ...tool_output import prepare_tool_result_output

logger = logging.getLogger(__name__)

# ---- 工具执行台账（P1-12 崩溃续跑幂等）----
# 键 tool_exec:<conv_id>:<call_id> 存成功工具结果（app_meta）：进程在工具轮
# 执行中途崩溃后 /agent/continue 用 invoke(None) 重跑 tools 节点，已完成的
# 调用直接回放缓存结果、不再重复执行副作用（写文件/bash）；finalize 正常
# 收尾后按键前缀清理，平时表内条数≈0（仅崩溃遗留）。
_TOOL_LEDGER_PREFIX = "tool_exec:"


def _ledger_meta_key(conv_id, call_id: str) -> str:
    return f"{_TOOL_LEDGER_PREFIX}{conv_id}:{call_id}"


def _ledger_session(db):
    """台账读写的独立短会话：工具在线程池并行执行，不得共用请求级 Session
    （CLAUDE.md：并行工具访问 DB 必须用独立短会话，否则 MySQL packet sequence
    可能损坏）。拿不到 SessionLocal（纯单测替身）时退回传入的 db。"""
    try:
        from ...db.database import SessionLocal, db_ready

        if db_ready and SessionLocal is not None:
            return SessionLocal()
    except Exception:  # noqa: BLE001
        pass
    return db


def _load_tool_ledger(db, conv_id, call_id: str) -> dict | None:
    if db is None or conv_id is None or not call_id:
        return None
    session = None
    local = False
    try:
        from ...db import repository as _repo

        session = _ledger_session(db)
        local = session is not db
        raw = _repo.get_meta(session, _ledger_meta_key(conv_id, call_id))
        if not raw:
            return None
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception as exc:  # noqa: BLE001 - 读台账失败按首次执行
        logger.debug("读取工具执行台账失败：%s", exc)
        try:
            if session is not None:
                session.rollback()
        except Exception:
            pass
        return None
    finally:
        if local and session is not None:
            try:
                session.close()
            except Exception:
                pass


def _save_tool_ledger(db, conv_id, call_id: str, result: dict) -> None:
    if db is None or conv_id is None or not call_id or not isinstance(result, dict):
        return
    session = None
    local = False
    try:
        from ...db import repository as _repo

        session = _ledger_session(db)
        local = session is not db
        _repo.set_meta(
            session,
            _ledger_meta_key(conv_id, call_id),
            json.dumps(result, ensure_ascii=False, default=str),
        )
    except Exception as exc:  # noqa: BLE001 - 台账写失败不影响主流程
        logger.debug("写入工具执行台账失败：%s", exc)
        try:
            if session is not None:
                session.rollback()
        except Exception:
            pass
    finally:
        if local and session is not None:
            try:
                session.close()
            except Exception:
                pass


from ..state import AgentState, EventBus
from ..tools import (
    ASK_QUESTION_TOOL_NAME,
    PLAN_ENTER_TOOL_NAME,
    PLAN_EXIT_TOOL_NAME,
    PLAN_MODE_SYSTEM_HINT,
)
from .common import (_bump_patch, _failure_limit, _iteration_limit, _plan_hint)
from ..search_budget import (
    SEARCH_TOOL_NAMES,
    apply_search_budget,
    budget_exhausted_result,
    current_search_calls,
    refund_search_slot,
    reserve_search_slot,
)
from .prompts import (
    PLAN_SUBMIT_HINT_FORCED,
    budget_exhausted_notice,
    failure_limit_notice,
    hook_context_notice,
    plan_confirmed_notice,
    plan_progress_notice,
    tool_failure_notice,
    verify_env_notice,
    verify_fail_notice,
    verify_pass_notice,
)
from ..utils import (
    _CACHEABLE_TOOLS,
    _run_verify,
    _slim_tool_result,
    _tool_cache_key,
    _tool_detail,
    _tool_has_required_args,
    tool_content_limit,
)

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.types import interrupt  # 模块级引用：测试可 patch nodes.tools.interrupt
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ..langgraph_agent import LangGraphAgentService  # 仅类型注解
from ..tools import extract_sources
from ..user_images import KB_VISION_PATHS_KEY
from ..tool_preflight import validate_call
from ..tool_verification import augment_mutation

# ==== 函数体（原文）====
def _should_force_final(
    *,
    current: int,
    threshold: int,
    forced_final: bool,
    status: str | None,
) -> bool:
    """是否触发强制收尾：预算/失败数达阈值、未在收尾中、且未被手动停止。

    iterations（tool_calls_used vs 迭代上限）与 failures（failure_count vs
    失败上限）两个触发点共用同一形状的判定。阈值 <= 0 表示不限制（工具预算
    设为 0），永不触发。
    """
    if threshold <= 0:
        return False
    return current >= threshold and not forced_final and status != "stopped"


# ---- 挂起前决策快照（interrupt 恢复段复用，避免重跑外部副作用） ----
# 原生 interrupt 恢复时 LangGraph 会把 _tools_node 从头重跑一遍。PreToolUse
# hook（外部命令）与权限分类器（LLM 调用 + 会话阻断计数）若在恢复段重跑，
# 会重复执行/双计计数，甚至因 LLM 输出漂移导致审批集合与挂起前不一致。
# 挂起前把决策结果与 interrupt 载荷冻结下来，恢复段直接复用；进程重启后
# 从 app_meta 读回（按会话单槽，batch_key 不同视为过期快照）。
_INTERRUPT_SNAPSHOTS: dict[tuple, dict] = {}
_INTERRUPT_SNAPSHOT_LOCK = threading.Lock()
_INTERRUPT_SNAPSHOT_LIMIT = 64
_INTERRUPT_SNAPSHOT_META_PREFIX = "tool_interrupt_snapshot:"


def _interrupt_snapshot_key(conv_id, service, batch_key: str) -> tuple:
    # 有会话 id 时按会话跨 service 实例复用（每次 resume 请求都会新建 service）；
    # 无会话 id 仅见于单测，按 service 实例隔离不同用例。
    if conv_id is not None:
        return ("conv", conv_id, batch_key)
    return ("svc", id(service), batch_key)


def _interrupt_batch_key(
    tool_calls: list[dict], state: AgentState, snapshot: dict, conv_id
) -> str:
    """挂起批次指纹：工具调用/问题/策略快照不变才允许复用冻结的决策。"""
    body = {
        "conv_id": conv_id,
        "calls": [
            [tc.get("id"), tc.get("name"), tc.get("args") or {}]
            for tc in (tool_calls or [])
        ],
        "plan_only": bool(state.get("plan_only")),
        "question": str(state.get("question") or ""),
        # created_at 每次构建都不同，不参与指纹
        "policy": {k: v for k, v in snapshot.items() if k != "created_at"},
    }
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _save_interrupt_snapshot(db, conv_id, service, batch_key, data: dict) -> None:
    key = _interrupt_snapshot_key(conv_id, service, batch_key)
    with _INTERRUPT_SNAPSHOT_LOCK:
        if len(_INTERRUPT_SNAPSHOTS) >= _INTERRUPT_SNAPSHOT_LIMIT:
            oldest = next(iter(_INTERRUPT_SNAPSHOTS))
            _INTERRUPT_SNAPSHOTS.pop(oldest, None)
        _INTERRUPT_SNAPSHOTS[key] = data
    if db is not None and conv_id is not None:
        try:
            from ...db import repository as _repo

            _repo.set_meta(
                db,
                f"{_INTERRUPT_SNAPSHOT_META_PREFIX}{conv_id}",
                json.dumps(
                    {"batch_key": batch_key, "data": data},
                    ensure_ascii=False,
                    default=str,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 落库失败仍可走进程内快照
            logger.debug("写入挂起决策快照失败：%s", exc)


def _load_interrupt_snapshot(db, conv_id, service, batch_key) -> dict | None:
    key = _interrupt_snapshot_key(conv_id, service, batch_key)
    with _INTERRUPT_SNAPSHOT_LOCK:
        hit = _INTERRUPT_SNAPSHOTS.get(key)
    if isinstance(hit, dict):
        return hit
    if db is not None and conv_id is not None:
        try:
            from ...db import repository as _repo

            raw = _repo.get_meta(
                db, f"{_INTERRUPT_SNAPSHOT_META_PREFIX}{conv_id}"
            )
            if raw:
                stored = json.loads(raw)
                if (
                    isinstance(stored, dict)
                    and stored.get("batch_key") == batch_key
                    and isinstance(stored.get("data"), dict)
                ):
                    data = stored["data"]
                    with _INTERRUPT_SNAPSHOT_LOCK:
                        _INTERRUPT_SNAPSHOTS[key] = data
                    return data
        except Exception as exc:  # noqa: BLE001 - 读不到按首次执行处理
            logger.debug("读取挂起决策快照失败：%s", exc)
    return None


def _clear_interrupt_snapshot(db, conv_id, service, batch_key) -> None:
    key = _interrupt_snapshot_key(conv_id, service, batch_key)
    with _INTERRUPT_SNAPSHOT_LOCK:
        _INTERRUPT_SNAPSHOTS.pop(key, None)
    if db is not None and conv_id is not None:
        try:
            from ...db import repository as _repo

            _repo.set_meta(
                db, f"{_INTERRUPT_SNAPSHOT_META_PREFIX}{conv_id}", ""
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("清理挂起决策快照失败：%s", exc)


def _decision_to_dict(d) -> dict:
    return {
        "outcome": d.outcome,
        "capability": d.capability,
        "reason_code": d.reason_code,
        "policy_source": d.policy_source,
        "reason": d.reason,
        "risk": d.risk,
        "rememberable": d.rememberable,
        "classifier_needed": d.classifier_needed,
    }


def _tools_node(state: AgentState, runtime) -> dict:
    """第二参数是 LangGraph 按名注入的 Runtime；请求级依赖取 `runtime.context`。"""
    deps = runtime.context
    service: LangGraphAgentService = deps.service
    bus: EventBus = deps.bus
    settings: Settings = service.settings
    rt: dict = state["runtime"]
    messages = state["messages"]
    db: Session | None = deps.db
    stop_event = deps.stop_event
    from ...permissions import (
        COMMAND_TOOLS,
        FILE_EDIT_TOOLS,
        SENSITIVE_TOOLS,
        describe_tool_call,
        display_args,
        get_permission_manager,
        is_readonly_safe_tool,
        is_sensitive_tool,
    )
    from ...tools_extra import command_allowed
    from ...hooks import run_hooks
    from ...hooks import load_hooks, run_hooks_from
    from ...permission.audit import record_decision as _audit_record
    from ...mcp_manager import mcp_tool_info
    from ...permission.mcp_trust import (
        decline_mcp_trust,
        get_mcp_trust_entry,
        is_mcp_tool_trusted,
        mcp_tool_readonly_eligible,
        trust_mcp_server_tools,
    )

    permission_manager = get_permission_manager()
    # PreToolUse hook 快照：入口读一次（只读），在决策/提问前执行以 veto（C6/§3.6）
    hooks_snapshot = load_hooks(db) if db is not None else []

    def _mcp_state(name: str) -> dict | None:
        """MCP 工具的服务器/原始工具名/只读候选/是否已信任（非 MCP 返回 None）。"""
        if not str(name or "").startswith("mcp_"):
            return None
        info = mcp_tool_info(name) or {}
        sid = str(info.get("server_id") or "")
        sname = str(info.get("server_name") or "")
        tool = str(info.get("tool") or name)
        eligible = bool(sid) and mcp_tool_readonly_eligible(sid, sname, tool)
        trusted = eligible and is_mcp_tool_trusted(sid, tool, sname)
        return {
            "server_id": sid,
            "server_name": sname,
            "tool": tool,
            "eligible": eligible,
            "trusted": trusted,
        }

    def _server_readonly_tools(sid: str, sname: str) -> list[str]:
        """该 MCP 服务器当前已注册工具里的只读候选（供首次信任配置卡列出）。"""
        found: list[str] = []
        for t in deps.tools:
            nm = str(getattr(t, "name", "") or "")
            if not nm.startswith("mcp_"):
                continue
            inf = mcp_tool_info(nm) or {}
            if str(inf.get("server_id") or "") != sid:
                continue
            tool = str(inf.get("tool") or "")
            if tool and mcp_tool_readonly_eligible(sid, sname, tool) and tool not in found:
                found.append(tool)
        return sorted(found)

    tools_by_name = {t.name: t for t in deps.tools}
    tool_calls = state.get("pending_tool_calls") or []
    if not tool_calls:
        return {}
    messages_start = len(messages)
    verify_env_warned = bool(state.get("verify_env_warned"))

    # ---- 权限引擎（权限模型 v2 · Phase 1）：策略快照 + 统一决策 ----
    # 流水线：能力分类 → 硬边界 → PreToolUse hook 前置 veto → 规则 → 模式 → 分类器（默认空）。
    # 挂起恢复会整段重跑本节点：直到 interrupt() 之前不得有任何副作用。
    from ...permission import rules as permission_rules
    from ...permission.capabilities import normalize_permission_mode
    from ...permission.engine import (
        Decision,
        PermissionEngine,
        PolicyContext,
        build_policy_snapshot,
        build_remember_matcher,
        tighten_rules,
    )
    from ...permission.paths import canonical_path as _canonical_path
    from ...permission.trust import is_workspace_trusted
    from ...tools_extra import _resolve_workspace

    workspace = _resolve_workspace(settings, state.get("project_dir"))
    live_trusted = is_workspace_trusted(settings, workspace)
    raw_snapshot = state.get("permission_policy_snapshot")
    if isinstance(raw_snapshot, dict) and raw_snapshot.get("version") == 2:
        # 挂起恢复 / handoff 继承：沿用同一策略快照，只用实时规则收紧（deny 优先）
        snapshot = dict(raw_snapshot)
        snapshot["rules"] = tighten_rules(
            list(snapshot.get("rules") or []), settings, workspace, rt.get("conv_id")
        )
        snapshot["workspace"] = str(workspace)
        try:
            snapshot["workspace_key"] = _canonical_path(workspace)
        except Exception:  # noqa: BLE001
            pass
        snapshot["workspace_trusted"] = bool(
            snapshot.get("workspace_trusted")
        ) and bool(live_trusted)
    else:
        snapshot = build_policy_snapshot(
            settings,
            workspace=workspace,
            workspace_trusted=live_trusted,
            conversation_id=rt.get("conv_id"),
            execution_env_override=rt.get("command_sandbox"),
            plan_only=bool(state.get("plan_only")),
        )
    # 计划确认权限包（Phase 2）：随 state/checkpoint 持久化；不进 prompt 静态前缀
    if state.get("plan_bundle"):
        snapshot["plan_bundle"] = state.get("plan_bundle")
    permission_mode = normalize_permission_mode(
        snapshot.get("mode") or effective_or(settings, "tool_permission_mode", "manual")
    )
    conv_id = rt.get("conv_id")
    batch_key = _interrupt_batch_key(tool_calls, state, snapshot, conv_id)
    cached = _load_interrupt_snapshot(db, conv_id, service, batch_key)
    tool_calls_by_id = {tc.get("id"): tc for tc in tool_calls}
    mcp_states = {
        tc.get("id"): _mcp_state(tc.get("name", "")) for tc in tool_calls
    }
    decisions: dict[str, Decision] = {}
    hook_blocked: dict[str, str] = {}
    pre_hook_events: list[dict] = []
    pre_hook_contexts: list[str] = []
    if cached is not None:
        # 挂起恢复重跑：复用挂起前冻结的决策，不重跑 PreToolUse hook 与分类器
        restored_snapshot = cached.get("snapshot")
        if isinstance(restored_snapshot, dict):
            snapshot = restored_snapshot
        permission_mode = str(cached.get("permission_mode") or permission_mode)
        for cid, raw_decision in (cached.get("decisions") or {}).items():
            if isinstance(raw_decision, dict):
                try:
                    decisions[cid] = Decision(**raw_decision)
                except TypeError:
                    pass
        pre_hook_events = list(cached.get("pre_hook_events") or [])
        pre_hook_contexts = list(cached.get("pre_hook_contexts") or [])
        if len(decisions) != len(tool_calls):
            # 快照残缺：按首次执行重新判定
            cached = None
            decisions = {}
            pre_hook_events = []
            pre_hook_contexts = []
    if cached is None:
        engine = PermissionEngine(settings, snapshot)
        # 分类器语境（最近用户消息 + AGENTS.md 节选，均为不可信数据；不含工具输出/网页正文）。
        # 只在分类器可用时真正被读取；构建失败静默降级为空语境。
        try:
            from ...permission.classifier import build_classifier_context

            classifier_context = build_classifier_context(messages, workspace)
        except Exception:  # noqa: BLE001
            classifier_context = ""

        def _make_ctx(tc: dict, *, hook_denied: str = "", mcp: dict | None = None):
            return PolicyContext(
                tool=str(tc.get("name") or ""),
                args=dict(tc.get("args") or {}),
                settings=settings,
                workspace=workspace,
                snapshot=snapshot,
                plan_only=bool(state.get("plan_only")),
                hook_denied=hook_denied,
                mcp=mcp,
                conversation_id=rt.get("conv_id"),
                question=str(state.get("question") or ""),
                context=classifier_context,
            )

        # 硬边界预检：硬拒绝的工具不运行 PreToolUse hook（既有语义），其它都先跑 hook
        precheck_decisions: dict[str, Decision] = {}
        for tc in tool_calls:
            cid = tc.get("id")
            pre = engine.precheck(_make_ctx(tc, mcp=mcp_states.get(cid)))
            if pre is not None:
                precheck_decisions[cid] = pre

        # ---- PreToolUse hooks（前置 veto：在规则/模式/审批前运行，缓存命中也不跳过）----
        # 仅 deny / additional_context 生效；不做 hook allow，不能绕过硬边界/规则/模式。
        if hooks_snapshot:
            for tc in tool_calls:
                cid = tc.get("id")
                pre = precheck_decisions.get(cid)
                if pre is not None and pre.outcome == "deny":
                    continue
                hname = tc.get("name", "")
                hargs = tc.get("args") or {}
                pre_hooks = run_hooks_from(hooks_snapshot, "pre_tool_use", hname, hargs)
                for r in pre_hooks:
                    pre_hook_events.append(
                        {
                            "event": "pre_tool_use",
                            "name": r["name"],
                            "tool": hname,
                            "decision": r["decision"],
                            "reason": r["reason"],
                        }
                    )
                    if r.get("additional_context"):
                        pre_hook_contexts.append(
                            f"[{r['name']}] {r['additional_context']}"
                        )
                denied = [r for r in pre_hooks if r.get("decision") == "deny"]
                if denied:
                    hook_blocked[cid] = "；".join(
                        r.get("reason") or "被 hook 拒绝" for r in denied
                    )

        # ---- 统一决策（纯计算，无副作用）----
        for tc in tool_calls:
            cid = tc.get("id")
            if str(tc.get("name") or "") not in tools_by_name:
                # 不存在的工具（模型写错名字）不进审批：交给执行段直接返回「未知工具」，
                # 与历史行为一致；已注册但未登记能力分类的工具仍由引擎按 unknown → ask 处理
                decisions[cid] = Decision(
                    "allow", "unknown", "tool_not_registered", "tool_surface"
                )
                continue
            decisions[cid] = engine.evaluate(
                _make_ctx(
                    tc,
                    hook_denied=hook_blocked.get(cid, ""),
                    mcp=mcp_states.get(cid),
                )
            )

    blocked: dict[str, str] = {}
    hard_blocked: dict[str, str] = {}
    denied_decisions: dict[str, Decision] = {}
    decision_info: dict[str, dict] = {}
    ops: list[dict] = []
    mcp_trust_requests: dict[str, dict] = {}
    ops_by_key: dict[tuple, dict] = {}
    for tc in tool_calls:
        cid = tc.get("id")
        name = tc.get("name", "")
        args = tc.get("args") or {}
        d = decisions[cid]
        decision_info[cid] = {
            "decision": d.outcome,
            "policy_source": d.policy_source,
            "risk": d.risk,
            "reason": d.reason,
            "capability": d.capability,
            "reason_code": d.reason_code,
        }
        if d.outcome == "deny":
            if d.policy_source == "plan_only":
                blocked[cid] = d.reason
            elif d.policy_source == "hard_boundary":
                hard_blocked[cid] = d.reason
            elif d.policy_source == "hook":
                hook_blocked[cid] = d.reason
            else:
                denied_decisions[cid] = d
            continue
        if d.outcome != "ask":
            continue
        mcp = mcp_states.get(cid)
        if mcp is not None:
            sid = mcp["server_id"]
            if (
                sid
                and get_mcp_trust_entry(sid) is None
                and sid not in mcp_trust_requests
            ):
                tools_list = _server_readonly_tools(sid, mcp["server_name"])
                if tools_list:
                    mcp_trust_requests[sid] = {
                        "server_id": sid,
                        "server_name": mcp["server_name"] or sid,
                        "tools": tools_list,
                    }
            ops.append(
                {
                    "call_id": cid,
                    "also_covers": [],
                    "name": name,
                    "arguments": display_args(name, args),
                    "summary": (
                        f"MCP 工具（{mcp['server_name'] or sid or '未知服务器'}）"
                        f"：{mcp['tool']}"
                    ),
                    "risk": "high" if d.risk == "high" else "",
                    "risk_reason": d.reason if d.risk == "high" else "",
                    "reason": d.reason,
                    "policy_source": d.policy_source,
                    "rememberable": False,
                    "capability": d.capability,
                    "reason_code": d.reason_code,
                    "classifier_checked": bool(d.classifier_needed),
                }
            )
            continue
        command = str(args.get("command") or "")
        dedupe_key = (name, command) if d.capability == "exec" and command else None
        if dedupe_key is not None and dedupe_key in ops_by_key:
            prev = ops_by_key[dedupe_key]
            prev["also_covers"].append(cid)
            continue
        op = {
            "call_id": cid,
            "also_covers": [],
            "name": name,
            "arguments": display_args(name, args),
            "summary": describe_tool_call(name, args),
            "risk": "high" if d.risk == "high" else "",
            "risk_reason": d.reason if d.risk == "high" else "",
            "reason": d.reason,
            "policy_source": d.policy_source,
            "rememberable": bool(
                d.rememberable
                and d.risk != "high"
                and permission_mode != "readonly"
            ),
            "capability": d.capability,
            "reason_code": d.reason_code,
            "classifier_checked": bool(d.classifier_needed),
        }
        ops.append(op)
        if dedupe_key is not None:
            ops_by_key[dedupe_key] = op

    # ---- 计划提交（exit_plan_mode）：并入同一次挂起（纯计算）----
    # 仅 plan_only 时认 exit_plan_mode；该工具本身不执行，结果在恢复段合成。
    plan_request: dict | None = None
    if state.get("plan_only"):
        for tc in tool_calls:
            if tc.get("name") != PLAN_EXIT_TOOL_NAME or tc.get("id") in blocked:
                continue
            args = tc.get("args") or {}
            steps = [
                str(s).strip() for s in (args.get("steps") or []) if str(s).strip()
            ][:8]
            if steps:
                plan_request = {
                    "call_id": tc.get("id"),
                    "steps": steps,
                    "summary": str(args.get("summary") or "")[:200],
                }
                # 计划确认可选权限包（Phase 2）：只给预览（人话列表），
                # 规则内容由服务端按工作区重建，不信任前端回传的规则文本
                try:
                    from ...permission.plan_bundle import (
                        BUNDLE_DESCRIPTION,
                        suggested_bundle_preview,
                    )

                    preview = suggested_bundle_preview(settings, workspace)
                    if preview:
                        plan_request["bundle_preview"] = preview
                        plan_request["bundle_description"] = BUNDLE_DESCRIPTION
                except Exception as exc:  # noqa: BLE001 - 预览失败不影响计划提交
                    logger.debug("生成计划权限包预览失败：%s", exc)
                break

    # ---- 向用户提问（ask_user_question）：并入同一次挂起（纯计算）----
    # 与 exit_plan_mode 同模式：工具本身不执行，问题进 interrupt 载荷，
    # 恢复段按用户答案合成 ToolMessage；格式不合法则当场返回错误让模型修正。
    question_requests: list[dict] = []
    ask_result: dict[str, dict] = {}  # ask_user_question 的合成结果（_execute 直接取用）
    for tc in tool_calls:
        if tc.get("name") != ASK_QUESTION_TOOL_NAME:
            continue
        args = tc.get("args") or {}
        raw_questions = args.get("questions")
        cleaned: list[dict] = []
        for q in raw_questions if isinstance(raw_questions, list) else []:
            if not isinstance(q, dict):
                continue
            text = str(q.get("question") or "").strip()
            options: list[dict] = []
            for opt in q.get("options") or []:
                if not isinstance(opt, dict):
                    continue
                label = str(opt.get("label") or "").strip()[:24]
                if not label:
                    continue
                options.append(
                    {
                        "label": label,
                        "description": str(opt.get("description") or "").strip()[:120],
                    }
                )
                if len(options) >= 4:
                    break
            if not text or len(options) < 2:
                continue
            cleaned.append(
                {
                    "question": text[:300],
                    "header": str(q.get("header") or "").strip()[:12],
                    "options": options,
                    "multi_select": bool(q.get("multi_select")),
                }
            )
            if len(cleaned) >= 4:
                break
        if not cleaned:
            ask_result[tc.get("id")] = {
                "summary": "提问格式不合法，未发起提问",
                "error": (
                    "问题不能为空，且每题需要 2~4 个非空 label 的选项。"
                    "请修正后重新调用 ask_user_question。"
                ),
                "_duration_ms": None,
            }
            continue
        used = sum(len(r["questions"]) for r in question_requests)
        room = max(0, 4 - used)
        if not room:
            ask_result[tc.get("id")] = {
                "summary": "单轮最多向用户提 4 个问题",
                "error": "单轮最多 4 个问题，其余请合并或下一轮再问。",
                "_duration_ms": None,
            }
            continue
        question_requests.append(
            {"call_id": tc.get("id"), "questions": cleaned[:room]}
        )

    # ---- 决定收集：原生 interrupt 一次收齐（敏感操作 + 计划提交 + 提问）----
    approval: dict[str, dict] = {}
    plan_result: dict[str, dict] = {}  # exit_plan_mode 的合成结果（_execute 直接取用）
    plan_confirm_text: str | None = None
    new_plan_bundle: dict | None = None
    snapshot_consumed = False
    if ops or plan_request or question_requests:
        payload: dict = {
            "kind": "approval",
            "conversation_id": rt.get("conv_id"),
            # 挂起批次标识：超时 watchdog 用它防止误伤后续轮次的审批
            "created_at": time.time(),
            "ops": ops,
        }
        if plan_request:
            payload["plan"] = plan_request
        if question_requests:
            payload["questions"] = question_requests
        if mcp_trust_requests:
            # C6：首次调用某 MCP 服务器时的「信任只读工具」配置卡数据
            payload["mcp_trust"] = list(mcp_trust_requests.values())
        if cached is None:
            # 冻结挂起前决策：恢复段重跑时直接复用，不重跑 hook/分类器
            _save_interrupt_snapshot(
                db,
                conv_id,
                service,
                batch_key,
                {
                    "snapshot": snapshot,
                    "permission_mode": permission_mode,
                    "decisions": {
                        cid: _decision_to_dict(d) for cid, d in decisions.items()
                    },
                    "pre_hook_events": pre_hook_events,
                    "pre_hook_contexts": pre_hook_contexts,
                },
            )
        resume_value = interrupt(payload)
        _clear_interrupt_snapshot(db, conv_id, service, batch_key)
        snapshot_consumed = True
        # 恢复段（本节点从头重跑后才会执行到这里）：副作用沿链路只发生一次
        resume_trust = (resume_value or {}).get("mcp_trust")
        if isinstance(resume_trust, dict):
            for req in mcp_trust_requests.values():
                sid = str(req.get("server_id") or "")
                if not sid:
                    continue
                decision = resume_trust.get(sid)
                if decision is True:
                    try:
                        trust_mcp_server_tools(
                            db,
                            sid,
                            req.get("tools") or [],
                            server_name=str(req.get("server_name") or sid),
                            granted_by="user",
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("写入 MCP 信任失败：%s", exc)
                elif decision is False:
                    try:
                        decline_mcp_trust(
                            db, sid, str(req.get("server_name") or sid)
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("记录 MCP 信任拒绝失败：%s", exc)
        decisions = (resume_value or {}).get("decisions") or {}
        for op in ops:
            d = decisions.get(op.get("call_id")) or {}
            approved = bool(d.get("approve"))
            reason = str(d.get("reason") or "").strip()
            command = str((op.get("arguments") or {}).get("command") or "")
            high_risk = op.get("risk") == "high"
            if approved:
                if op.get("classifier_checked"):
                    # 用户批准了分类器拦下的动作 → 清零阻断计数并恢复 auto（对齐 Claude Code）
                    try:
                        from ...permission.classifier import resume_auto_after_approval

                        resume_auto_after_approval(rt.get("conv_id"))
                    except Exception:  # noqa: BLE001
                        pass
                # 作用域化「记住」（权限模型 v2 §3.8）：仅此一次 / 本会话 / 本工作区；
                # 去掉全局永久允许；高危/readonly/不可记住的操作服务端忽略记忆字段。
                remember_scope = ""
                wants_remember = bool(
                    d.get("remember_session") or d.get("remember_workspace")
                )
                if (
                    wants_remember
                    and not high_risk
                    and permission_mode != "readonly"
                    and op.get("rememberable")
                ):
                    remember_scope = (
                        "workspace" if d.get("remember_workspace") else "session"
                    )
                    main_tc = tool_calls_by_id.get(op.get("call_id")) or {}
                    target = build_remember_matcher(
                        str(main_tc.get("name") or op.get("name") or ""),
                        main_tc.get("args") or {},
                        workspace,
                        settings,
                    )
                    if target is not None:
                        try:
                            permission_rules.add_rule(
                                db,
                                effect="allow",
                                matcher=target["matcher"],
                                tool=target["tool"],
                                scope=remember_scope,
                                settings=settings,
                                workspace=workspace,
                                conversation_id=rt.get("conv_id"),
                                created_by="user_remember",
                            )
                            if remember_scope == "session" and command:
                                permission_manager.mark_session_allowed(
                                    rt.get("conv_id"), command
                                )
                            # 挂起恢复沿用同一快照：记住的规则立即并入本次快照
                            snapshot["rules"] = permission_rules.snapshot_rules(
                                settings, workspace, rt.get("conv_id")
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("写入权限规则失败：%s", exc)
                            remember_scope = ""
                    else:
                        remember_scope = ""
                elif (
                    d.get("remember_session")
                    or d.get("remember_workspace")
                    or d.get("remember_forever")
                ) and (high_risk or permission_mode == "readonly"):
                    logger.info(
                        "忽略 %s 的记忆请求：%s",
                        rt.get("conv_id"),
                        command[:120],
                    )
                entry = {
                    "ok": True,
                    "reason": "",
                    "remember": bool(remember_scope),
                    "remember_scope": remember_scope,
                }
                bus.emit(
                    "permission_resolved",
                    {
                        "id": op.get("call_id"),
                        "approved": True,
                        "reason": "",
                        "risk": op.get("risk") or "",
                    },
                )
            else:
                entry = {
                    "ok": False,
                    "reason": reason or "用户拒绝了该操作（未收到有效决定）",
                }
                bus.emit(
                    "permission_resolved",
                    {
                        "id": op.get("call_id"),
                        "approved": False,
                        "reason": entry["reason"],
                        "risk": op.get("risk") or "",
                    },
                )
            for cid in [op.get("call_id"), *(op.get("also_covers") or [])]:
                if cid:
                    approval[cid] = entry
        # ---- 计划决定（恢复段应用，副作用只发生一次）----
        if plan_request:
            pd = (resume_value or {}).get("plan") or {}
            approved = bool(pd.get("approved"))
            steps = [
                str(s).strip()
                for s in (pd.get("steps") or plan_request["steps"])
                if str(s).strip()
            ][:8]
            if approved and steps:
                state["plan_steps"] = steps
                state["plan_map"] = [_plan_hint(s) for s in steps]
                state["plan_push_count"] = 0
                if db is not None and rt.get("conv_id") is not None:
                    try:
                        from ...todos import refresh_todos_for_plan

                        todos = refresh_todos_for_plan(db, rt["conv_id"], steps)
                        state["todos"] = todos or []
                        if state["todos"]:
                            bus.emit("todos", {"todos": state["todos"]})
                    except Exception as exc:
                        logger.warning("计划确认后播种任务清单失败：%s", exc)
                # 退出计划模式：写/命令恢复可执行（否则随后的敏感操作会被 plan_only 拦截）
                state["plan_only"] = False
                # 计划确认权限包（Phase 2）：用户勾选时授予「本次计划执行段」权限包；
                # 不改变全局权限模式（不自动切 auto），过期/换工作区自动失效
                bundle_spec = pd.get("bundle")
                if bundle_spec:
                    try:
                        from ...permission.plan_bundle import build_plan_bundle

                        bundle_state = build_plan_bundle(settings, workspace, bundle_spec)
                        if bundle_state.get("rules"):
                            new_plan_bundle = bundle_state
                            snapshot["plan_bundle"] = bundle_state
                    except Exception as exc:  # noqa: BLE001 - 权限包失败不影响计划执行
                        logger.warning("构建计划权限包失败：%s", exc)
                bus.emit("plan", {"steps": steps})
                plan_result[plan_request["call_id"]] = {
                    "summary": f"计划已确认（{len(steps)} 步），开始执行",
                    "_duration_ms": None,
                }
                plan_confirm_text = plan_confirmed_notice(steps)
            else:
                reason = str(pd.get("reason") or "").strip()
                plan_result[plan_request["call_id"]] = {
                    "summary": "用户未确认该计划",
                    "error": (
                        "用户未确认该计划"
                        + (f"：{reason}" if reason else "")
                        + "。请调整计划（可用 exit_plan_mode 重新提交）或先向用户说明。"
                    ),
                    "_duration_ms": None,
                }
        # ---- 用户回答（恢复段应用；缺失/跳过统一合成“用户跳过”）----
        # answers 经 /agent/resume 透传，按 call_id + index 对应；旧客户端
        # 不带 answers 时不会卡死——每题都按跳过回填，模型可继续或再问。
        answers_map = (resume_value or {}).get("answers") or {}
        for req in question_requests:
            given = (answers_map.get(req.get("call_id")) or {}).get("items") or []
            by_index: dict[int, dict] = {}
            for item in given:
                if not isinstance(item, dict):
                    continue
                try:
                    by_index[int(item.get("index"))] = item
                except (TypeError, ValueError):
                    continue
            rows: list[dict] = []
            answered = 0
            for idx, q in enumerate(req["questions"]):
                item = by_index.get(idx) or {}
                selected = [
                    str(s).strip()
                    for s in (item.get("selected") or [])
                    if str(s).strip()
                ]
                other = str(item.get("other") or "").strip()
                if item.get("skipped") or (not selected and not other):
                    answer = "（用户跳过了该问题）"
                else:
                    answered += 1
                    answer = "、".join(selected)
                    if other:
                        answer = f"{answer}；补充：{other}" if answer else other
                rows.append({"question": q["question"], "answer": answer})
            ask_result[req["call_id"]] = {
                "summary": f"用户已回答 {answered}/{len(rows)} 个问题",
                "answers": rows,
                "_duration_ms": None,
            }

    if cached is not None and not snapshot_consumed:
        # 恢复段未进入 interrupt 分支（快照与当前批次脱节）：清理残留快照
        _clear_interrupt_snapshot(db, conv_id, service, batch_key)

    # PreToolUse hook 事件在决策完成/恢复后统一推送（挂起前不产生副作用事件）
    for _hook_ev in pre_hook_events:
        bus.emit("hook", _hook_ev)

    # 并行执行多个工具调用（检索类内部已有 GPU 锁；API 类并发安全），保持返回顺序
    tool_cache: dict = rt.setdefault("tool_cache", {})

    def _mark_decision(
        tc: dict,
        decision: str,
        policy_source: str,
        risk: str = "normal",
        reason: str = "",
        capability: str = "",
        reason_code: str = "",
    ) -> dict:
        dinfo = decision_info.get(tc.get("id")) or {}
        capability = capability or str(dinfo.get("capability") or "")
        reason_code = reason_code or str(dinfo.get("reason_code") or "")
        info = {
            "decision": decision,
            "policy_source": policy_source,
            "risk": risk or "normal",
            "reason": reason or "",
            "capability": capability,
            "reason_code": reason_code,
        }
        try:
            _audit_record(
                settings,
                tool=str(tc.get("name") or ""),
                call_id=str(tc.get("id") or ""),
                conversation_id=rt.get("conv_id"),
                decision=decision,
                policy_source=policy_source,
                risk=info["risk"],
                reason=reason,
                args=tc.get("args") or {},
                extra={
                    "capability": capability,
                    "reason_code": reason_code,
                },
            )
        except Exception:  # noqa: BLE001 - 审计失败不影响执行
            pass
        return info

    def _execute(tc: dict) -> tuple[dict, dict]:
        name = tc.get("name", "")
        tool = tools_by_name.get(name)
        args = tc.get("args") or {}
        # tool_start 在真正执行前发出（线程池内 emit 线程安全）：状态条与轨迹卡
        # 显示"正在做什么"要覆盖工具运行期间，而不是等结果回来才闪一下。
        try:
            hint = describe_tool_call(name, args)[:160]
        except Exception:
            hint = ""
        # 决策摘要附在 tool_start 载荷（不新增 SSE 事件，§3.8）
        _ts_info = decision_info.get(tc.get("id")) or {}
        _ts_gate = approval.get(tc.get("id"))
        if _ts_gate is not None:
            _ts_decision = "allow" if _ts_gate.get("ok") else "deny"
            _ts_source = (
                "user_approved"
                if _ts_gate.get("ok")
                else str(_ts_info.get("policy_source") or "mode")
            )
        else:
            _ts_decision = str(_ts_info.get("decision") or "")
            _ts_source = str(_ts_info.get("policy_source") or "")
        bus.emit(
            "tool_start",
            {
                "id": tc.get("id"),
                "name": name,
                "arguments": args,
                "hint": hint,
                "decision": _ts_decision,
                "policy_source": _ts_source,
                "risk": str(_ts_info.get("risk") or "normal"),
                "capability": str(_ts_info.get("capability") or ""),
                "reason_code": str(_ts_info.get("reason_code") or ""),
            },
        )
        if tool is None:
            return tc, {"error": f"未知工具：{name}", "_duration_ms": None}
        cid = tc.get("id")
        blocked_reason = blocked.get(cid)
        if blocked_reason:
            return tc, {
                "summary": "计划模式：已拦截该敏感操作",
                "error": blocked_reason,
                "permission": "plan_only",
                "_decision": _mark_decision(tc, "deny", "plan_only", reason=blocked_reason),
                "_duration_ms": None,
            }
        hard_reason = hard_blocked.get(cid)
        if hard_reason:
            # 硬边界：密钥/控制面路径直接拒绝，不弹审批、不可批准
            return tc, {
                "summary": f"已拒绝：{hard_reason}",
                "error": hard_reason,
                "permission": "hard_denied",
                "_decision": _mark_decision(
                    tc, "deny", "hard_boundary", "high", hard_reason
                ),
                "_duration_ms": None,
            }
        hook_reason = hook_blocked.get(cid)
        if hook_reason:
            # PreToolUse hook 否决：在决策/提问之前拦截，不进入审批卡
            return tc, {
                "summary": f"工具被 PreToolUse hook 拦截：{hook_reason}",
                "permission": "hook_denied",
                "error": f"操作被 hook 拒绝：{hook_reason}。请说明影响并询问替代方案。",
                "_decision": _mark_decision(tc, "deny", "hook", reason=hook_reason),
                "_duration_ms": None,
            }
        denied_d = denied_decisions.get(cid)
        if denied_d is not None:
            # 引擎直接拒绝（readonly 硬拒绝 / deny 规则 / manual 拦截交接 / 分类器）
            perm = (
                "readonly_denied"
                if denied_d.policy_source == "readonly_mode"
                else "denied"
            )
            return tc, {
                "summary": f"已拒绝：{denied_d.reason}",
                "error": denied_d.reason,
                "permission": perm,
                "_decision": _mark_decision(
                    tc,
                    "deny",
                    denied_d.policy_source,
                    denied_d.risk,
                    denied_d.reason,
                    denied_d.capability,
                    denied_d.reason_code,
                ),
                "_duration_ms": None,
            }
        preset = plan_result.get(cid) or ask_result.get(cid)
        if preset is not None:
            # 计划提交/向用户提问不真正执行工具：结果由恢复段合成
            return tc, dict(preset)
        info = decision_info.get(cid) or {}
        gate = approval.get(cid)
        if gate is not None and not gate["ok"]:
            return tc, {
                "summary": f"用户拒绝了该操作：{gate['reason']}",
                "error": f"操作未执行（用户拒绝）：{gate['reason']}。请说明影响并询问替代方案。",
                "permission": "denied",
                "_decision": _mark_decision(
                    tc,
                    "deny",
                    str(info.get("policy_source") or "mode"),
                    str(info.get("risk") or "normal"),
                    str(gate["reason"] or ""),
                ),
                "_duration_ms": None,
            }
        # 进入执行/缓存路径即记为 allow（用户批准走 user_approved；自动放行沿用决策来源）
        dec_source = (
            "user_approved"
            if gate is not None
            else str(info.get("policy_source") or "mode")
        )
        dec_info = _mark_decision(
            tc,
            "allow",
            dec_source,
            str(info.get("risk") or "normal"),
            "",
        )
        # ---- 崩溃续跑回放（P1-12）：该 call_id 已完成过 → 直接复用结果 ----
        call_id_str = str(tc.get("id") or "")
        ledger_hit = _load_tool_ledger(db, rt.get("conv_id"), call_id_str)
        if ledger_hit is not None:
            hit = dict(ledger_hit)
            hit["_decision"] = dec_info
            hit["_ledger_replayed"] = True
            return tc, hit
        # ---- per-run 工具结果缓存：纯查询工具同参重复调用直接命中 ----
        # 键 = 工具名 + 规范化参数。只缓存查询类（见 _CACHEABLE_TOOLS），
        # 副作用类不缓存；error 结果不缓存（失败要重试）；命中时 summary
        # 标注"（缓存命中）"，前端/模型可见，且引用编号（index）保持不变，
        # 回答里的 [n] 依然指向同一来源。
        cache_key = None
        if name in _CACHEABLE_TOOLS:
            cache_key = _tool_cache_key(name, args)
            if cache_key is not None and cache_key in tool_cache:
                hit = dict(tool_cache[cache_key])
                if hit.get("error") is None:
                    if hit.get("summary"):
                        hit["summary"] = f"（缓存命中）{hit['summary']}"
                    hit["_decision"] = dec_info
                    return tc, hit
        if not args and _tool_has_required_args(tool):
            # 空参数兜底：schema 有必填字段且调用为空时不浪费一次工具调用，
            # 直接提示模型补充参数；全可选工具（如 MCP 工具）放行到 invoke，
            # 由 _mcp_default_args 补默认值
            return tc, {
                "summary": f"{name} 参数缺失，请补充参数后重试",
                "error": f"参数缺失：调用 {name} 需要必要参数，请补充后重试",
                "retry": True,
                "_duration_ms": None,
            }
        # 变更前预校验：目标缺失、枚举非法、新旧目标相同、转人工无用户授权。
        # 纯计算，无副作用；失败复用上面的 retry 协议。
        if effective_or(settings, "agent_tool_preflight", True):
            contract = (getattr(deps, "tool_contracts", None) or {}).get(name)
            reason = validate_call(
                contract,
                name,
                args,
                last_user_text=state.get("question") or "",
                check_consent=bool(
                    effective_or(settings, "agent_transfer_consent", True)
                ),
            )
            if reason:
                return tc, {
                    "summary": reason,
                    "error": reason,
                    "retry": True,
                    "_duration_ms": None,
                }
        # 检索次数预算（knowledge_base_search + web_search）：计数在 Deps，
        # 与并行子代理共享；超限返回**正常** ToolMessage（无 error，不记失败），
        # 引导模型基于已有结果作答。缓存命中的重复 query 在上面已经返回，
        # 不占预算（没有产生新的检索工作）。
        search_slot = False
        if name in SEARCH_TOOL_NAMES:
            if not reserve_search_slot(deps):
                return tc, {
                    **budget_exhausted_result(str(args.get("query") or "")),
                    "_duration_ms": None,
                }
            search_slot = True
        try:
            t0 = time.perf_counter()
            if name.startswith("mcp_"):
                # LLM 显式传 JSON null 时，pydantic 模型（非 Optional 注解）
                # 会直接拒绝（"Input should be a valid ..."），发送前剔除；
                # 服务端对缺省与 null 语义无差别，且 zod .optional() 拒 null
                args = {k: v for k, v in (args or {}).items() if v is not None}
            from ...permission.engine import (
                reset_current_authorized_call,
                reset_current_snapshot,
                set_current_authorized_call,
                set_current_snapshot,
            )

            snapshot["plan_only"] = bool(state.get("plan_only"))
            _snap_token = set_current_snapshot(snapshot)
            _call_token = set_current_authorized_call(
                {"tool": name, "args": args, "call_id": tc.get("id") or ""}
            )
            try:
                result = tool.invoke(args)
            finally:
                reset_current_authorized_call(_call_token)
                reset_current_snapshot(_snap_token)
            duration = round((time.perf_counter() - t0) * 1000)
            if not isinstance(result, dict):
                result = {"result": result}
            trunc_meta = prepare_tool_result_output(
                result,
                name=name,
                tool_call_id=tc.get("id") or "",
                conv_id=rt.get("conv_id"),
                settings=settings,
                project_dir=state.get("project_dir"),
            )
            if trunc_meta:
                result["_truncation"] = dict(trunc_meta)
            result["_duration_ms"] = duration
            # 检索失败（error 结果）退回预算名额：失败不占检索次数，
            # 与"失败的工具调用不消耗迭代预算"同一口径
            if search_slot and result.get("error"):
                refund_search_slot(deps)
            # 成功结果写入 per-run 缓存（查询类工具）；
            # add_document 写库成功后清空检索类缓存——知识库内容已变，
            # 旧检索结果失效，不能继续命中
            if cache_key is not None and not result.get("error"):
                tool_cache[cache_key] = dict(result)
            # 写/改/删/命令成功后，同轮再读必须看到新状态：任何敏感操作都可能
            # 改动磁盘或知识库，清空 per-run 查询缓存（add_document 建索引同理）。
            if not result.get("error") and (
                name == "add_document" or is_sensitive_tool(name, args)
            ):
                tool_cache.clear()
            if gate is not None and gate.get("remember"):
                scope = str(gate.get("remember_scope") or "")
                note = (
                    "（已在本工作区记住，下次不再询问）"
                    if scope == "workspace"
                    else "（已在本会话记住，下次不再询问）"
                )
                result["summary"] = str(result.get("summary") or "") + note
            if not result.get("error"):
                _save_tool_ledger(db, rt.get("conv_id"), call_id_str, result)
            result["_decision"] = dec_info
            return tc, result
        except Exception as exc:
            if search_slot:
                refund_search_slot(deps)
            logger.warning("工具 %s 执行失败：%s", name, exc)
            return tc, {"error": str(exc), "_duration_ms": -1}

    outcomes: list[tuple[dict, dict]] = []
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(3, max(1, len(tool_calls)))) as pool:
        outcomes = list(pool.map(_execute, tool_calls))

    failed_ids: set[str] = set()
    hook_contexts: list[str] = list(pre_hook_contexts)
    plan_entered = False
    for tc, result in outcomes:
        if stop_event is not None and stop_event.is_set():
            rt["status"] = "stopped"
            break
        name = tc.get("name", "")
        trunc_meta: dict = {}
        decision_meta: dict = {}
        rollback_meta: dict | None = None
        if isinstance(result, dict):
            result.pop("_ledger_replayed", None)
            raw_meta = result.pop("_truncation", None)
            if isinstance(raw_meta, dict):
                trunc_meta = dict(raw_meta)
            raw_decision = result.pop("_decision", None)
            if isinstance(raw_decision, dict):
                decision_meta = dict(raw_decision)
            raw_rollback = result.pop("_rollback", None)
            if isinstance(raw_rollback, dict):
                rollback_meta = dict(raw_rollback)
        persist_hint = str(trunc_meta.pop("persist_hint", "") or "")
        # ---- 计划模式控制工具：在这里改状态/发事件（工具本身无副作用）----
        # 注意：提示语必须在**所有 ToolMessage 追加完之后**再插进链里——
        # Anthropic 要求 tool_use 紧邻其 tool_result，中间夹 SystemMessage
        # 会直接 400（实测 messages.2 tool_use ids without tool_result）。
        if name == PLAN_ENTER_TOOL_NAME and "error" not in result:
            if not state.get("plan_only"):
                state["plan_only"] = True
                plan_entered = True
                bus.emit(
                    "status",
                    {"phase": "plan", "text": "已进入计划模式（只读探索）"},
                )
        entry = {
            "name": name,
            "arguments": tc.get("args") or {},
            "summary": "",
            "step": len(state["tool_trace"]) + 1,
            "duration_ms": result.pop("_duration_ms", None),
        }
        if tc.get("id"):
            entry["call_id"] = tc.get("id")
        for field in ("truncated_chars", "original_chars", "full_output_path"):
            if trunc_meta.get(field):
                entry[field] = trunc_meta[field]
        if decision_meta:
            entry["decision"] = decision_meta.get("decision") or ""
            entry["policy_source"] = decision_meta.get("policy_source") or ""
            entry["risk"] = decision_meta.get("risk") or "normal"
            if decision_meta.get("reason"):
                entry["decision_reason"] = decision_meta["reason"]
            if decision_meta.get("capability"):
                entry["capability"] = decision_meta["capability"]
            if decision_meta.get("reason_code"):
                entry["reason_code"] = decision_meta["reason_code"]
        if rollback_meta is not None:
            entry["rollback"] = rollback_meta
        state["tool_trace"].append(entry)
        # N12 读归因：memory_read 返回的节点 id 记入 runtime，finalize 写 practice_events.read_ids
        if name == "memory_read" and isinstance(parsed, dict):
            read_ids = parsed.get("ids")
            if isinstance(read_ids, list) and read_ids:
                bucket = rt.setdefault("cognition_read_ids", [])
                bucket.extend(str(x) for x in read_ids if x)
        # 写后回读：在所有并行写完成后顺序执行（pool.map 之后），反映最终状态。
        # 回读不产生模型可见的 tool_call，也不写 tool_trace；只把压缩后的
        # 真实状态塞进本次结果，并记入 per-run ledger 供 finalize 核对。
        contract = (getattr(deps, "tool_contracts", None) or {}).get(name)
        if contract is not None and contract.mutating and isinstance(result, dict):
            try:
                ledger_entry = augment_mutation(
                    name=name,
                    args=tc.get("args") or {},
                    result=result,
                    tools_by_name=tools_by_name,
                    contract=contract,
                    is_sensitive=is_sensitive_tool,
                    enabled=bool(
                        effective_or(settings, "agent_tool_readback", True)
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - 回读失败不能影响工具结果
                logger.warning("写后回读失败（%s）：%s", name, exc)
                ledger_entry = None
            if ledger_entry:
                ledger_entry["call_id"] = tc.get("id") or ""
                if ledger_entry.get("verified") is not None:
                    result["_verified"] = ledger_entry["verified"]
                rt.setdefault("mutation_ledger", []).append(ledger_entry)
        # 工具结果「入链即定型」：ToolMessage 首次进入历史时就已瘦身，
        # 紧接着的 agent 节点看到的也是瘦身版（这是前缀缓存纯追加的前提）。
        # 阈值按工具类型分级：技能全文不截断；read_file / knowledge_base_search
        # 保留 6000；其余 2500。MCP 工具已由 prepare_tool_result_output 按
        # 分级上限截断并补显式标记，传给 slim 时不再二次截断。
        slim_result = _slim_tool_result(
            result,
            content_limit=None if name.startswith("mcp_") else tool_content_limit(name),
            persist_hint=persist_hint,
        )
        if name == "knowledge_base_search" and isinstance(slim_result, dict):
            # 模型视角只去冗余字段（内容/来源/图片一字不改；UI 来源卡片走原始 result）
            from ..tools.kb import compact_kb_model_result

            slim_result = compact_kb_model_result(slim_result)
        messages.append(
            ToolMessage(
                # 紧凑分隔符：语义与原 JSON 完全一致（json.loads 不变），只省掉
                # `", "` / `": "` 的纯空白（kb 8 条结果一次省 ~150 字符）。
                content=json.dumps(
                    slim_result, ensure_ascii=False, separators=(",", ":")
                ),
                name=name,
                tool_call_id=tc.get("id") or "",
            )
        )
        parsed = result if isinstance(result, dict) else {"summary": str(result)}
        entry["summary"] = parsed.get("summary", "")
        # 完整输出（截断版）随轨迹持久化：CLI /output 与 Web 展开复看
        entry["detail"] = _tool_detail(parsed)
        full_path = str(trunc_meta.get("full_output_path") or "")
        if full_path and full_path not in entry["detail"]:
            entry["detail"] = f"{entry['detail']}\n…（完整输出已保存到 {full_path}）…"
        # 清洗工具结果摘要中的 XML 工具调用标记（deepseek 等模型的兜底输出）
        if entry["summary"]:
            import re as _re_summary
            entry["summary"] = _re_summary.sub(
                r"</?tool_calls[^>]*>|</?invoke[^>]*>|</?parameter[^>]*>|</?tool_use[^>]*>|</?function[^>]*>|</?arguments[^>]*>",
                "", entry["summary"],
            )
            entry["summary"] = _re_summary.sub(r"<[|]", "<", entry["summary"])
            entry["summary"] = entry["summary"].strip()[:400]
        if parsed.get("permission"):
            entry["permission"] = parsed.pop("permission")
        # 失败判定：显式 error 或命令非零退出码（exit_code 非 None 且非 0）
        if parsed.get("error") or parsed.get("exit_code") not in (None, 0):
            failed_ids.add(tc.get("id"))
        tool_sources = (
            extract_sources(parsed)
            if name in ("knowledge_base_search", "web_search")
            else []
        )
        state["sources"].extend(tool_sources)
        bus.emit(
            "tool_result",
            {
                "id": tc.get("id"),
                "name": name,
                "summary": parsed.get("summary", ""),
                "duration_ms": entry.get("duration_ms"),
                "sources": tool_sources,
                "detail": entry.get("detail", ""),
            },
        )
        if db is not None:
            for r in run_hooks(
                db,
                "post_tool_use",
                name,
                {"tool_input": tc.get("args") or {}, "tool_result": parsed},
            ):
                bus.emit(
                    "hook",
                    {
                        "event": "post_tool_use",
                        "name": r["name"],
                        "tool": name,
                        "decision": r["decision"],
                        "reason": r["reason"],
                    },
                )
                if r.get("additional_context"):
                    hook_contexts.append(f"[{r['name']}] {r['additional_context']}")

    if plan_entered:
        # 所有 ToolMessage 都已入链，此时插计划模式规则才不破坏 tool_use/tool_result 配对
        messages.append(SystemMessage(content=PLAN_MODE_SYSTEM_HINT))

    if plan_confirm_text:
        # 同上：必须在所有 ToolMessage 之后再插（Anthropic 的 tool_use/tool_result 相邻要求）
        messages.append(SystemMessage(content=plan_confirm_text))

    if hook_contexts:
        messages.append(SystemMessage(content=hook_context_notice(hook_contexts)))

    # 失败的工具调用不消耗迭代预算（成功数才累计）：
    # 路径/权限/参数类错误多为可重试问题，烧掉预算会导致任务半途而废（如 run#55）
    ok_count = len(tool_calls) - len(failed_ids)
    state["tool_calls_used"] += ok_count
    # 检索预算快照写回返回值（checkpointer 持久化，挂起恢复/续跑不丢）：
    # Deps 是权威计数，含并行子代理分支的消耗（本节点执行在子代理之后时）。
    search_calls_used = current_search_calls(
        deps, state.get("search_calls_used", 0)
    )
    if failed_ids:
        state["failure_count"] = state.get("failure_count", 0) + len(failed_ids)
        for tc in tool_calls:
            if tc.get("id") not in failed_ids:
                continue
            name = tc.get("name", "")
            result = dict(next(r for t, r in outcomes if t.get("id") == tc.get("id")))
            error = str(result.get("error") or "")[:240]
            if result.get("output"):
                error = (error + "\n" + str(result.get("output"))[:240])[:420]
            messages.append(
                SystemMessage(content=tool_failure_notice(name, error))
            )

    # ---- 写后自动验证（verify）：按类型自动选命令或显式配置，失败可修复重试 ----
    written_paths = [
        str((tc.get("args") or {}).get("path") or "").strip()
        for tc in tool_calls
        if tc.get("name") in ("write_file", "edit_file")
        and tc.get("id") not in failed_ids
        and str((tc.get("args") or {}).get("path") or "").strip()
    ]
    if written_paths:
        verify_results = _run_verify(
            settings, written_paths, state.get("project_dir")
        )
        if verify_results:
            env_failures = [
                r for r in verify_results if r.get("environment_error")
            ]
            real_results = [
                r for r in verify_results if not r.get("environment_error")
            ]
            if env_failures and not verify_env_warned:
                # 解释器/路径不可用是环境问题：只提示一次，不按文件错误计数，
                # 也不诱导模型反复重写同一个文件。
                verify_env_warned = True
                _bump_patch(rt, "verify_env_missing")
                reason = (
                    env_failures[0].get("error")
                    or env_failures[0].get("output")
                    or ""
                )
                messages.append(
                    SystemMessage(content=verify_env_notice(str(reason)))
                )
                bus.emit(
                    "status",
                    {
                        "phase": "verify_env",
                        "text": "自动验证不可用，已跳过（不影响文件写入）",
                    },
                )
            failed = [
                r
                for r in real_results
                if r.get("exit_code") not in (None, 0) or r.get("error")
            ]
            lines = []
            for r in real_results:
                head = str(r.get("output") or "").strip() or r.get("error") or "（无输出）"
                lines.append(f"### {r['path']}  ({r['command']})\n{head[:300]}")
            if real_results and not failed:
                messages.append(SystemMessage(content=verify_pass_notice(lines)))
            elif failed:
                verify_fail_count = int(state.get("verify_fail_count") or 0) + 1
                state["verify_fail_count"] = verify_fail_count
                _bump_patch(rt, "verify_fail")
                max_retries = max(
                    0, int(effective(settings, "verify_max_retries") or 1)
                )
                retries_left = max(
                    0,
                    max_retries + 1 - verify_fail_count,
                )
                messages.append(
                    SystemMessage(
                        content=verify_fail_notice(
                            lines, len(failed), verify_fail_count, retries_left
                        )
                    )
                )
                bus.emit(
                    "status",
                    {
                        "phase": "verify",
                        "text": f"验证失败（{len(failed)} 个文件，第 {verify_fail_count} 次）",
                    },
                )

    # ---- 计划进度同步（进度由模型显式勾选，不再按调用数推断）----
    plan_steps = state.get("plan_steps") or []
    plan_map = state.get("plan_map") or [_plan_hint(s) for s in plan_steps]
    todos = state.get("todos") or []
    conv_id = rt.get("conv_id")
    # 工具执行后重新读取 DB，保证 todo_update 的修改立即反映到进度与前端。
    # 进度只来自清单本身：旧实现"1 次成功工具调用 = 推进 1 个计划步骤"会把
    # 一轮里为同一步做的多次检索算成多步（清单勾过头 → 硬约束提前放行），
    # 现在由模型用 todo_update complete 显式标记（系统提示词要求"每完成一步
    # 立即标记"），merge 与 finalize 另有两条按文本补勾的可靠路径。
    if db is not None and conv_id is not None:
        try:
            from ...todos import load_todos

            todos = load_todos(db, conv_id) or todos
        except Exception as exc:
            logger.warning("任务清单重新读取失败：%s", exc)
    done = 0
    total = 0
    remaining: list[dict] = []
    if todos:
        try:
            from ...todos import plan_progress

            done, total, remaining = plan_progress(todos)
        except Exception as exc:
            logger.warning("任务清单进度计算失败：%s", exc)
            done = total = 0
            remaining = []
    if not todos and plan_map:
        # 任务清单不可用（如 DB 降级/计划模式尚未确认）时退回计划步骤顺序。
        # 注意 plan_map 的字段是 "step" 而非 "text"，渲染时两者都要认，
        # 否则进度行会出现空步骤（"剩余步骤：；；；"）。
        done = min(int(state.get("plan_done_count") or 0), len(plan_map))
        total = len(plan_map)
        remaining = [
            {**m, "text": str(m.get("step") or m.get("text") or "")}
            for m in plan_map[done:]
        ]
    state["plan_done_count"] = done
    state["todos"] = todos
    if todos:
        bus.emit("todos", {"todos": todos})

    if total:
        progress_text = plan_progress_notice(done, total, remaining)
        # 进度行只在内容变化时追加：tools 节点每轮 ReAct 循环都会走到这里，
        # 无变化时重复追加会在链上堆叠同值行（实测单 run 达 13 行），每行都是
        # 缓存 miss 且此后常驻历史。前端 progress 事件仍照发，不影响 UI。
        if state.get("plan_progress_sig") != progress_text:
            state["plan_progress_sig"] = progress_text
            messages.append(SystemMessage(content=progress_text))
        # 计划进度事件：前端按完成/当前/未开始渲染步骤状态
        bus.emit(
            "plan_progress",
            {
                "done": done,
                "total": total,
                "current": remaining[0].get("text") if remaining else None,
                "text": progress_text,
            },
        )

    # ---- 任务态升格：本轮已产生副作用即按项目级任务给预算 ----
    # 关键词表永远补不全：实测"设计一个HTML页面，内容是svg绘制一个鹈鹕骑自行车
    # 的2D动画"（44 字 < 80、计划 3 步 < 4、零关键词命中）被判为非任务态，预算
    # 只有 12 次，两轮都撞上限被迫收尾。一旦真的动手写文件/跑命令，就该按
    # 项目级任务（30 次）给预算，而不是靠猜问题措辞。
    if not state.get("task_mode") and any(
        isinstance(tc, dict) and tc.get("name") in SENSITIVE_TOOLS
        for tc in tool_calls
    ):
        state["task_mode"] = True
        # 检索次数预算同步升到任务档（与工具预算同一时机，见 _iteration_limit）
        apply_search_budget(deps, True, settings)

    # 达到工具调用上限：强制收尾（下一轮 agent 不绑定工具）
    if _should_force_final(
        current=state["tool_calls_used"],
        threshold=_iteration_limit(state, settings),
        forced_final=bool(state["forced_final"]),
        status=rt.get("status"),
    ):
        state["forced_final"] = True
        if state.get("plan_only"):
            # 计划模式且尚未提交：不劝"汇报进度"（2026-10-10 实测该提示与提交
            # 要求打架，模型转而继续探索/正文汇报），只留"立即提交"一条路
            _bump_patch(rt, "plan_submit_forced")
            messages.append(SystemMessage(content=PLAN_SUBMIT_HINT_FORCED))
        else:
            _bump_patch(rt, "force_final_iterations")
            messages.append(
                SystemMessage(
                    content=budget_exhausted_notice(bool(state.get("task_mode")))
                )
            )

    # 失败次数过多仍受阻：强制收尾并让模型向用户说明（避免无意义空转）
    max_failures = _failure_limit(state, settings)
    if _should_force_final(
        current=state.get("failure_count", 0),
        threshold=max_failures,
        forced_final=bool(state["forced_final"]),
        status=rt.get("status"),
    ):
        state["forced_final"] = True
        _bump_patch(rt, "force_final_failures")
        messages.append(
            SystemMessage(
                content=failure_limit_notice(bool(state.get("task_mode")))
            )
        )

    # ---- 知识库视觉占位消息：主模型支持视觉且问题为图形/表格类时，把本轮
    # 检索命中的图片以占位 HumanMessage 追加进链（只存路径，不存 base64）；
    # agent 节点调用模型前在同一位置展开为图片内容。固定位置追加保证轮内
    # 多次工具往返与跨轮重建都是纯追加链（前缀缓存不变量）。
    try:
        from ...runtime_config import chat_model_supports_vision
        from .agent import (
            KB_VISION_TEXT,
            _VISUAL_QUESTION_RE,
            _kb_image_paths_from_state,
            _kb_vision_placeholder,
        )

        if chat_model_supports_vision(settings) and _VISUAL_QUESTION_RE.search(
            str(state.get("question") or "")
        ):
            limit = int(effective(settings, "kb_vision_max_images") or 3)
            existing: set[str] = set()
            for m in messages:
                if isinstance(m, HumanMessage):
                    p = (
                        getattr(m, "additional_kwargs", None) or {}
                    ).get(KB_VISION_PATHS_KEY)
                    if isinstance(p, list):
                        existing.update(str(x) for x in p)
            remaining = max(0, limit - len(existing))
            new_paths = [
                p
                for p in _kb_image_paths_from_state(
                    list(messages[messages_start:]), limit
                )
                if p not in existing
            ][:remaining]
            if new_paths:
                messages.append(_kb_vision_placeholder(new_paths, KB_VISION_TEXT))
    except Exception as exc:  # noqa: BLE001 - 视觉增强失败不影响工具结果
        logger.debug("知识库视觉占位消息追加失败：%s", exc)

    return {
        "messages": messages,
        "pending_tool_calls": [],
        "tool_trace": state["tool_trace"],
        "sources": state["sources"],
        "tool_calls_used": state["tool_calls_used"],
        "search_calls_used": search_calls_used,
        "search_budget_extra": int(
            getattr(deps, "search_budget_extra", state.get("search_budget_extra", 0))
            or 0
        ),
        "failure_count": state.get("failure_count", 0),
        "forced_final": bool(state["forced_final"]),
        "last_call_warned": state["last_call_warned"],
        "verify_fail_count": int(state.get("verify_fail_count") or 0),
        "verify_env_warned": verify_env_warned,
        "plan_done_count": state.get("plan_done_count", 0),
        "plan_progress_sig": state.get("plan_progress_sig", ""),
        "task_mode": bool(state.get("task_mode")),
        "force_continue": False,
        "plan_push_count": state.get("plan_push_count", 0),
        # 计划模式：进入后 plan_only 生效，敏感工具被拦截（见本函数开头）
        "plan_only": bool(state.get("plan_only")),
        "plan_steps": state.get("plan_steps") or [],
        "plan_map": state.get("plan_map") or [],
        "todos": state.get("todos") or [],
        # 计划确认权限包（本次计划执行段；随 checkpoint 持久化）
        "plan_bundle": (
            new_plan_bundle if new_plan_bundle is not None else state.get("plan_bundle")
        ),
        # 策略快照随 state/checkpoint 持久化（挂起恢复/续跑不漂移；含本次记住的规则与权限包）
        "permission_policy_snapshot": snapshot,
    }


# ============================================================
# 节点：finalize（收尾）
# ============================================================

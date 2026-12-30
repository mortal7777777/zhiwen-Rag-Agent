"""工具面装配：按开关组装本轮工具集（顺序=缓存前缀键的一部分，勿随意调整）。

从 LangGraphAgentService 拆出（2026-10-09）：只做移动，未改逻辑。"""

from __future__ import annotations

import logging
import os

from sqlalchemy.orm import Session
from ...runtime_config import effective, effective_or


logger = logging.getLogger(__name__)


class ToolSurfaceMixin:
    def build_tool_list(
        self,
        db: Session | None,
        *,
        use_web_search: bool,
        use_knowledge_base: bool,
        conv_id: int | None,
        project_dir: str | None,
        command_sandbox: str | None,
        kb_scope_paths: list[str] | None = None,
        counter: list[int] | None = None,
        source_seen: dict[str, int] | None = None,
    ) -> list:
        """按开关组装本轮工具集。

        挂起恢复不重跑 prepare，必须用同一套构建逻辑重建 Deps.tools，
        否则 tools 节点里所有工具都会查不到（"未知工具"）。
        顺序即 bind_tools 的 tools 数组顺序，参与前缀缓存键，勿随意调整。
        """
        settings = self.settings
        from ..tools import (
            build_tools,
            make_ask_user_question_tool,
            make_enter_plan_mode_tool,
            make_exit_plan_mode_tool,
            make_handoff_tool,
            web_search_options_from_settings,
        )

        skills_on = effective_or(settings, "skills_enabled", True)
        skill_enabled_ids = None
        if db is not None:
            try:
                from ...skills import load_prefs

                skill_enabled_ids = set((load_prefs(db) or {}).get("enabled") or [])
            except Exception as exc:
                logger.warning("技能偏好加载失败：%s", exc)
                skill_enabled_ids = None
        web_opts = web_search_options_from_settings(settings)
        tools = build_tools(
            self.rag,
            use_web_search,
            use_knowledge_base,
            effective(settings, "web_search_provider"),
            effective(settings, "tavily_api_key") or "",
            effective(settings, "web_search_max_results"),
            crag_enabled=bool(effective(settings, "crag_fallback_enabled")),
            crag_min_score=float(effective(settings, "crag_min_score") or 0.45),
            vision=self.vision,
            skills_enabled=skills_on,
            skill_enabled_ids=skill_enabled_ids,
            searxng_base_url=effective(settings, "searxng_base_url") or "",
            searxng_engines=effective(settings, "searxng_engines") or "",
            exa_api_key=effective(settings, "exa_api_key") or "",
            provider_chain=web_opts["provider_chain"],
            web_language=web_opts["language"],
            web_snippet_budget=web_opts["snippet_budget"],
            web_max_per_domain=web_opts["max_per_domain"],
            web_domain_rules=web_opts["domain_rules"],
            conv_id=conv_id,
            kb_scope_paths=kb_scope_paths,
            counter=counter,
            source_seen=source_seen,
        )
        # 扩展工具：MCP + 受控执行（文件/命令，敏感操作走人工确认）
        tools.extend(self.mcp_tools(db))
        tools.extend(
            self.extra_tools(
                project_dir=project_dir, sandbox=command_sandbox, conv_id=conv_id
            )
        )
        # 用户自写工具（动态目录）：每次重建自动加载（新工具下一个请求即生效）
        try:
            from ...user_tool_loader import load_user_tools

            tools.extend(load_user_tools())
        except Exception as exc:
            logger.warning("用户自写工具加载失败：%s", exc)
        if db is not None and conv_id is not None:
            try:
                from ...todos import make_todo_tool

                tools.append(make_todo_tool(db, conv_id))
            except Exception as exc:
                logger.warning("任务清单工具加载失败：%s", exc)
        # 声明式派发工具：让主代理（而非 planner + 规则层）决定派什么子任务。
        # 必须**无条件**注册——bind_tools 的 tools 数组是 DeepSeek 前缀缓存键的
        # 一部分，会话内变化会整链断缓存（CLAUDE.md 不变量）。
        if effective(settings, "agent_subagents_enabled") is not False:
            try:
                from ..nodes.subagent import make_dispatch_tool

                tools.append(make_dispatch_tool(settings))
            except Exception as exc:
                logger.warning("派发工具加载失败：%s", exc)
        # 计划模式控制工具：设置页开关（runtime_config）关闭时不注册——模型物理上
        # 无法进入，是硬否决而不是靠提示词自觉。
        if effective_or(settings, "plan_mode_allowed", True) is not False:
            try:
                tools.append(make_enter_plan_mode_tool())
                tools.append(make_exit_plan_mode_tool())
            except Exception as exc:
                logger.warning("计划模式工具加载失败：%s", exc)
        # 向用户提问（结构化选项）：必须无条件注册——工具数组参与前缀缓存键，
        # 会话内变化会整链断缓存。是否提问由模型与工具描述决定，无副作用。
        try:
            tools.append(make_ask_user_question_tool())
        except Exception as exc:
            logger.warning("提问工具加载失败：%s", exc)
        # 认知库按需读取：必须**无条件**注册——tools 数组参与前缀缓存键，
        # 按开关/条数增减会整链断缓存；认知库关闭时工具返回可读说明。
        try:
            from ..tools import make_memory_read_tool

            tools.append(
                make_memory_read_tool(
                    settings, self.rag, project_dir=project_dir, conv_id=conv_id
                )
            )
        except Exception as exc:
            logger.warning("认知库读取工具加载失败：%s", exc)
        # 学习提议（save_memory）：无条件注册、FLOW_TOOLS（只写 learning_records
        # pending，无外部副作用、不挂起）；关闭时返回可读说明。
        try:
            from ..tools import make_save_memory_tool

            tools.append(make_save_memory_tool(settings, conv_id))
        except Exception as exc:
            logger.warning("学习提议工具加载失败：%s", exc)
        # 会话交接：只在有会话上下文时注册（子代理工具集不含它）。
        # 会话内 conv_id 固定，工具数组稳定，不破坏前缀缓存。
        if db is not None and conv_id is not None:
            try:
                tools.append(make_handoff_tool(self, conv_id))
            except Exception as exc:
                logger.warning("会话交接工具加载失败：%s", exc)
        # 基准实例：只暴露指定工具（避免 todo/文件/派发等工具干扰 τ²/CRAG 评测）。
        # 未设置环境变量时行为与原来完全一致。
        allow = os.environ.get("ZHIWEN_BENCH_TOOL_ALLOWLIST", "").strip()
        if allow:
            names = {n.strip() for n in allow.split(",") if n.strip()}
            tools = [t for t in tools if getattr(t, "name", "") in names]
        return tools

    def extra_tools(
        self,
        project_dir: str | None = None,
        sandbox: str | None = None,
        conv_id: int | None = None,
    ) -> list:
        """受控执行工具：类 Claude Code 文件/命令工具集（需在设置中开启总开关）。

        sandbox：请求级沙箱覆盖（subprocess|docker），空则跟随设置页。
        conv_id：已有会话时追加后台任务工具。
        """
        if not effective_or(self.settings, "advanced_tools_enabled", True):
            return []
        try:
            from ...tools_extra import make_agent_tools

            return make_agent_tools(self.settings, project_dir, sandbox, conv_id)
        except Exception as exc:
            logger.warning("受控执行工具加载失败：%s", exc)
            return []

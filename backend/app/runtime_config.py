"""运行时配置：允许在设置页免重启切换模型/供应商/技能偏好。

设计：
- 覆盖值持久化在 app_meta.runtime_overrides（JSON）；
- 进程内缓存一份，API 保存后立即生效；
- 模型构造点统一用 effective() / provider 解析函数读取。

供应商模型配置（参考 cc-switch 的多供应商管理方式）：
- providers：{id, name, type(chat|vision), base_url, api_key, model, models, enabled}
- active_chat_provider / active_vision_provider：当前使用的供应商 id
- 旧的 deepseek_*/sensenova_* 键值仍保留兼容：保存时会自动同步到供应商列表。

优先级：DB 覆盖 > 环境变量/默认值。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# ============================================================
# 可调项声明表（单一来源，2026-10-08）
# ------------------------------------------------------------
# 这里是"设置页能改什么"的唯一事实来源：
#   * EDITABLE_KEYS / 数值区间 / 布尔键 / 枚举取值 全部由 _SPECS 派生；
#   * GET /api/settings/schema 直接把 _SPECS 的元数据吐给前端（可据此渲染表单）；
#   * 新增一个可调项 = 在 _SPECS（或 _PLAIN_KEYS）里加一行 + 在读点用
#     effective()/effective_or() 读——不再需要"三处同步"。
# 改动守则：本表的键集合有测试快照（tests/test_runtime_config_specs.py），
# 少一个键 = 该设置项静默不可改，测试会拦住。
# ============================================================


@dataclass(frozen=True)
class FieldSpec:
    """一个可调项的声明：类型 + 兜底值 + 合法区间/枚举 + 展示元数据。

    kind: int | float | bool | enum —— 决定保存时怎么清洗（越界夹取、
    非数值跳过、枚举非法跳过；坏值不拖垮整批保存）。
    default 仅用于展示与 schema（运行期读取一律走 effective/effective_or，
    避免出现"默认值"与"读点"两个真相）。
    recommended 为推荐值（空 = 与 default 相同），同样只用于展示。
    """

    kind: str
    default: object = None
    lo: float | None = None
    hi: float | None = None
    choices: tuple[str, ...] = ()
    label: str = ""
    group: str = "other"
    recommended: object = None


_SPECS: dict[str, FieldSpec] = {
    # ---- Agent 预算与循环 ----
    # 工具调用上限：0=不限制（与检索次数上限同一约定；2026-12-31 起默认不限制）
    "agent_max_iterations": FieldSpec(
        "int", 0, 0, 200, label="工具调用上限（普通轮次）", group="agent"
    ),
    "agent_max_failures": FieldSpec(
        "int", 3, 1, 50, label="连续失败上限（普通轮次）", group="agent"
    ),
    "agent_task_max_iterations": FieldSpec(
        "int", 0, 0, 500, label="工具调用上限（项目任务）", group="agent"
    ),
    "agent_task_max_failures": FieldSpec(
        "int", 6, 1, 100, label="连续失败上限（项目任务）", group="agent"
    ),
    "agent_max_dispatch_rounds": FieldSpec(
        "int", 3, 1, 10, label="单轮最多派发轮数", group="agent"
    ),
    "agent_subagent_max_rounds": FieldSpec(
        "int", 2, 1, 20, label="research 子代理最多 LLM 轮数", group="agent"
    ),
    "agent_subagent_max_llm_calls": FieldSpec(
        "int", 24, 1, 200, label="单次运行子代理 LLM 调用总上限", group="agent"
    ),
    # 检索次数预算（2026-12-04）：只统计 knowledge_base_search + web_search，
    # 不含其它工具（工具调用总闸仍是 agent_max_iterations）。0=不限制。
    "agent_search_max_calls": FieldSpec(
        "int", 16, 0, 100, label="检索次数上限（普通轮次）", group="agent"
    ),
    "agent_task_search_max_calls": FieldSpec(
        "int", 24, 0, 200, label="检索次数上限（项目任务）", group="agent"
    ),
    "agent_llm_stall_timeout_s": FieldSpec(
        "float", 150.0, 10.0, 1800.0, label="流式卡死看门狗（秒）", group="agent"
    ),
    "task_mode_detect": FieldSpec(
        "bool", True, label="任务态自动识别", group="agent"
    ),
    "agent_subagents_enabled": FieldSpec(
        "bool", True, label="子代理并行", group="agent"
    ),
    "handoff_enabled": FieldSpec(
        "bool", True, label="会话交接（handoff_task）", group="agent"
    ),
    "handoff_max_children": FieldSpec(
        "int", 3, 1, 10, label="每父会话并发交接上限", group="agent"
    ),
    "handoff_max_active_root": FieldSpec(
        "int", 8, 1, 50, label="每根会话活跃交接总数上限", group="agent"
    ),
    "plan_mode_allowed": FieldSpec(
        "bool", True, label="计划模式", group="agent"
    ),
    "reasoning_summary_enabled": FieldSpec(
        "bool", False, label="展示思考过程", group="agent"
    ),
    "chat_temperature": FieldSpec(
        "float", 0.6, 0.0, 2.0, label="回答温度", group="model"
    ),
    "kb_auto_meta_enabled": FieldSpec(
        "bool", True, label="文档 AI 元数据自动生成", group="model"
    ),
    # 模型调用点（任务模型，2026-12-21）：空 = 跟随当前对话供应商的默认模型；
    # 配置了当前供应商模型列表之外的模型时 resolver 自动回退主模型（避免 400）。
    "agent_title_model": FieldSpec(
        "str", "", label="会话标题生成模型", group="model", recommended=""
    ),
    "agent_summary_model": FieldSpec(
        "str", "", label="上下文摘要 / 压缩模型", group="model", recommended=""
    ),
    "agent_suggestion_model": FieldSpec(
        "str", "", label="欢迎页 / 下一步建议模型", group="model", recommended=""
    ),
    "rag_rewrite_model": FieldSpec(
        "str", "", label="知识库查询扩展 / 改写模型", group="model", recommended=""
    ),
    "kb_auto_meta_model": FieldSpec(
        "str", "", label="文档 AI 元数据生成模型", group="model", recommended=""
    ),
    # ---- 检索与上下文 ----
    "kb_chat_min_score": FieldSpec(
        "float", 0.2, 0.0, 1.0, label="知识库相关度门槛", group="retrieval"
    ),
    # Agent 知识库检索出口的相关度下限（2026-12-04）：按**原始 rerank_score**
    # 过滤低分片段（不用检索层的 _adjusted 分数——书名加分会把噪声抬过线）。
    # 与 kb_chat_min_score 不同：后者是直答路径的 top1 门槛，这里是逐条过滤。
    "agent_kb_min_score": FieldSpec(
        "float", 0.15, 0.0, 1.0, label="Agent 知识库相关度下限", group="retrieval"
    ),
    "crag_fallback_enabled": FieldSpec(
        "bool", True, label="知识库不足时补联网", group="retrieval"
    ),
    "crag_min_score": FieldSpec(
        "float", 0.45, 0.0, 1.0, label="CRAG 触发阈值", group="retrieval"
    ),
    "history_max_messages": FieldSpec(
        "int", 400, 8, 500, label="历史窗口条数", group="context"
    ),
    "history_max_tokens": FieldSpec(
        "int", 400000, 1000, 600000, label="历史 token 预算", group="context"
    ),
    "auto_compact_at_pct": FieldSpec(
        "int", 90, 50, 100, label="自动压缩阈值（% 历史预算）", group="context"
    ),
    # 上下文窗口快捷设置（上下文面板下拉）：0=自动（模板类别预算），
    # >0 直接作为历史 token 预算（仍受模型窗口 − 预留钳制）。
    "context_budget_override": FieldSpec(
        "int", 0, 0, 1000000, label="上下文窗口快捷预算（tokens，0=自动）", group="context"
    ),
    # 上下文预算/摘要（2026-12 上页：窗口预留 + 按模板类别预算 + 摘要上限）
    "context_window_reserve": FieldSpec(
        "int", 64000, 4000, 500000, label="模型窗口预留（tokens）", group="context"
    ),
    "history_budget_general": FieldSpec(
        "int", 400000, 1000, 1000000, label="通用类历史预算", group="context"
    ),
    "history_budget_knowledge": FieldSpec(
        "int", 400000, 1000, 1000000, label="知识类历史预算", group="context"
    ),
    "history_budget_coding": FieldSpec(
        "int", 400000, 1000, 1000000, label="编码类历史预算", group="context"
    ),
    "history_budget_writing": FieldSpec(
        "int", 400000, 1000, 1000000, label="写作类历史预算", group="context"
    ),
    "history_budget_translate": FieldSpec(
        "int", 64000, 1000, 1000000, label="翻译类历史预算", group="context"
    ),
    "history_budget_learning": FieldSpec(
        "int", 400000, 1000, 1000000, label="学习类历史预算", group="context"
    ),
    "summary_max_chars": FieldSpec(
        "int", 800, 200, 8000, label="摘要上限·未分类（字符）", group="context"
    ),
    "summary_max_chars_general": FieldSpec(
        "int", 800, 200, 8000, label="通用类摘要上限", group="context"
    ),
    "summary_max_chars_knowledge": FieldSpec(
        "int", 1000, 200, 8000, label="知识类摘要上限", group="context"
    ),
    "summary_max_chars_coding": FieldSpec(
        "int", 1500, 200, 8000, label="编码类摘要上限", group="context"
    ),
    "summary_max_chars_writing": FieldSpec(
        "int", 1500, 200, 8000, label="写作类摘要上限", group="context"
    ),
    "summary_max_chars_translate": FieldSpec(
        "int", 800, 200, 8000, label="翻译类摘要上限", group="context"
    ),
    "summary_max_chars_learning": FieldSpec(
        "int", 1000, 200, 8000, label="学习类摘要上限", group="context"
    ),
    "vision_max_images": FieldSpec(
        "int", 6, 1, 10, label="单次最多识图数", group="context"
    ),
    "kb_vision_image_answer": FieldSpec(
        "bool", True, label="知识库图片问答（视觉模型辅助）", group="parsing"
    ),
    "kb_vision_max_images": FieldSpec(
        "int", 3, 1, 6, label="知识库单次最多送图数", group="parsing"
    ),
    "checkpoint_keep_per_thread": FieldSpec(
        "int", 20, 5, 200, label="每线程保留快照数", group="context"
    ),
    # ---- 文档解析（2026-11-17 PP-StructureV3 混合解析）----
    "pdf_parse_backend": FieldSpec(
        "enum", "auto",
        choices=("auto", "pymupdf", "paddle", "vlm"),
        label="PDF 解析模式",
        group="parsing",
    ),
    "paddle_ocr_device": FieldSpec(
        "enum", "cpu", choices=("cpu", "gpu"),
        label="OCR Worker 设备", group="parsing"
    ),
    "paddle_ocr_start_mode": FieldSpec(
        "enum", "on_demand",
        choices=("on_demand", "background", "always_on", "manual"),
        label="OCR Worker 启动方式", group="parsing"
    ),
    "paddle_ocr_lazy_start": FieldSpec(
        "bool", True, label="OCR Worker 懒启动", group="parsing"
    ),
    "paddle_ocr_prewarm_on_start": FieldSpec(
        "bool", False, label="启动时预热 OCR Worker", group="parsing"
    ),
    "paddle_ocr_idle_timeout_s": FieldSpec(
        "int", 600, 0, 7200, label="OCR Worker 空闲退出（秒，0=不退出）", group="parsing"
    ),
    "paddle_ocr_pages_per_process": FieldSpec(
        "int", 300, 0, 5000, label="Worker 单进程 OCR 页数上限（0=不限）", group="parsing"
    ),
    "paddle_ocr_dpi": FieldSpec(
        "int", 200, 150, 300, label="PP-Structure 渲染 DPI", group="parsing"
    ),
    "paddle_ocr_timeout": FieldSpec(
        "int", 120, 30, 600, label="单页 Worker 超时（秒）", group="parsing"
    ),
    "paddle_ocr_max_image_ocr": FieldSpec(
        "int", 6, 0, 20, label="单页图片块识别上限", group="parsing"
    ),
    "paddle_ocr_confidence_min": FieldSpec(
        "float", 0.8, 0.0, 1.0, label="OCR 平均置信度下限", group="parsing"
    ),
    "paddle_ocr_vlm_fallback": FieldSpec(
        "bool", False, label="图片/空页 VLM 兜底", group="parsing"
    ),
    "gpu_model_idle_unload_minutes": FieldSpec(
        "int", 30, 0, 1440, label="GPU 模型空闲释放（分钟，0=常驻）", group="model"
    ),
    # ---- 记忆 ----
    "project_memory_max_chars": FieldSpec(
        "int", 2600, 500, 20000, label="项目记忆注入上限（字符）", group="memory"
    ),
    "trajectory_compress_enabled": FieldSpec(
        "bool", False, label="长任务轨迹摘要", group="memory"
    ),
    # ---- 技能与工具 ----
    "skills_enabled": FieldSpec(
        "bool", True, label="技能总开关", group="skills"
    ),
    "skills_full_view_max_chars": FieldSpec(
        "int", 24000, 4000, 200000, label="技能全文返回上限", group="skills"
    ),
    "skills_view_dedup": FieldSpec(
        "bool", True, label="技能重复查看去重", group="skills"
    ),
    "skills_usage_tracking": FieldSpec(
        "bool", True, label="记录技能用量", group="skills"
    ),
    "skills_curator_stale_days": FieldSpec(
        "int", 90, 7, 3650, label="自创技能归档阈值（天）", group="skills"
    ),
    "advanced_tools_enabled": FieldSpec(
        "bool", True, label="受控执行工具（文件/命令）", group="tools"
    ),
    # ---- 可选扩展能力（P1）：关闭后核心不依赖这些重组件 ----
    "knowledge_base_enabled": FieldSpec(
        "bool", False, label="知识库扩展（OpenSearch + 嵌入/重排）", group="tools"
    ),
    "ocr_enabled": FieldSpec(
        "bool", False, label="OCR 扫描件解析扩展", group="tools"
    ),
    "mcp_enabled": FieldSpec("bool", True, label="MCP 工具接入", group="tools"),
    "mcp_output_max_chars": FieldSpec(
        "int",
        2500,
        500,
        20000,
        label="MCP 单次输出上限（字符）",
        group="tools",
    ),
    "skill_sandbox_enabled": FieldSpec(
        "bool", False, label="技能沙箱执行", group="tools"
    ),
    "sandbox_workspace_readonly": FieldSpec(
        "bool", False, label="沙箱内工作目录只读", group="tools"
    ),
    "command_timeout": FieldSpec(
        "int", 60, 5, 300, label="命令执行超时（秒）", group="tools"
    ),
    "verify_max_retries": FieldSpec(
        "int", 1, 0, 5, label="写后验证重试次数", group="tools"
    ),
    "verify_auto_detect": FieldSpec(
        "bool", True, label="按文件类型自动选验证命令", group="tools"
    ),
    # ---- 审批 ----
    "tool_permission_mode": FieldSpec(
        "enum",
        "auto",
        choices=("manual", "auto", "readonly", "bypass"),
        label="权限模式",
        group="permission",
    ),
    "permission_timeout": FieldSpec(
        "int", 0, 0, 3600, label="确认超时（秒，0=无限等待）", group="permission"
    ),
    "permission_strict_mode": FieldSpec(
        "bool",
        False,
        label="严格档（工作区信任 + 文件隔离）",
        group="permission",
    ),
    "command_sandbox": FieldSpec(
        "enum", "subprocess", choices=("subprocess", "docker"), label="命令执行环境", group="permission"
    ),
    "sandbox_auto_allow": FieldSpec(
        "bool", False, label="沙箱内命令免确认", group="permission"
    ),
    # Docker 沙箱增强（Phase 3 可选）：持久容器复用 + 协作式出网代理
    "sandbox_container_mode": FieldSpec(
        "enum",
        "ephemeral",
        choices=("ephemeral", "persistent"),
        label="Docker 容器模式",
        group="permission",
    ),
    "sandbox_network": FieldSpec(
        "enum",
        "none",
        choices=("none", "proxy"),
        label="Docker 沙箱网络",
        group="permission",
    ),
    "sandbox_egress_proxy": FieldSpec(
        "str", "", label="Docker 沙箱出网代理", group="permission"
    ),
    "sandbox_container_idle_minutes": FieldSpec(
        "int", 30, 0, 1440, label="持久容器空闲回收（分钟）", group="permission"
    ),
    # 密钥存储位置（Phase 3 可选）：db=数据库明文（默认）/ os=OS 凭据库（DPAPI/keyring）
    "credential_store_mode": FieldSpec(
        "enum",
        "db",
        choices=("db", "os"),
        label="密钥存储位置",
        group="permission",
    ),
    # C1：网页剪藏内网开关（回环/link-local/metadata 永远拒绝；RFC1918 私网默认拒绝）
    "webclip_allow_private": FieldSpec(
        "bool", False, label="允许网页剪藏访问内网", group="permission"
    ),
    # 权限分类器（Phase 3 §3.5；2026-12-28 起默认开启）：auto 模式下由分类器接管
    # 原本要 ask 的日常拦截（日常档：受保护路径/对外副作用/系统目录与持久化/未信任只读 MCP/
    # 其余 host 命令 T2；严格档仅 T2 命令）；没有可用模型配置时视同未启用。
    # 模型槽空=跟随当前对话供应商默认模型
    "permission_classifier_enabled": FieldSpec(
        "bool", True, label="权限分类器（auto 辅助，默认开启）", group="permission"
    ),
    "permission_classifier_model": FieldSpec(
        "str", "", label="权限分类器模型", group="model", recommended=""
    ),
    # ---- 联网搜索 ----
    "web_search_provider": FieldSpec(
        "enum",
        "duckduckgo",
        choices=("duckduckgo", "searxng", "tavily", "exa", "off"),
        label="搜索供应商",
        group="web",
    ),
    "web_search_max_results": FieldSpec(
        "int", 6, 1, 20, label="单次搜索结果条数", group="web"
    ),
    "web_search_provider_chain": FieldSpec(
        "str",
        "exa,searxng,duckduckgo",
        label="搜索降级链（逗号/箭头分隔）",
        group="web",
    ),
    "web_search_language": FieldSpec(
        "enum",
        "auto",
        choices=("auto", "zh-CN", "en-US"),
        label="检索语言（auto=按查询检测）",
        group="web",
    ),
    "web_search_snippet_budget": FieldSpec(
        "int", 2200, 500, 8000, label="单次摘要总预算（字符）", group="web"
    ),
    "web_search_max_per_domain": FieldSpec(
        "int", 2, 1, 5, label="单域最多保留条数", group="web"
    ),
    "web_search_domain_rules": FieldSpec(
        "str", "", label="自定义来源域名可信度（JSON）", group="web"
    ),
    # ---- 存储保留（天，0=不自动清理；每日后台执行一次）----
    "retention_traces_days": FieldSpec(
        "int", 30, 0, 3650, label="运行轨迹保留（天，0=不清理）", group="maintenance"
    ),
    "retention_ocr_cache_days": FieldSpec(
        "int", 30, 0, 3650, label="OCR 页缓存保留（天，0=不清理）", group="maintenance"
    ),
    "retention_agent_runs_days": FieldSpec(
        "int", 90, 0, 3650, label="运行记录保留（天，0=不清理）", group="maintenance"
    ),
    "retention_conversations_days": FieldSpec(
        "int", 0, 0, 3650, label="会话保留（天，0=不清理）", group="maintenance"
    ),
    # ---- 成本护栏（与用量面板同一套估算口径）----
    "cost_budget_monthly_cny": FieldSpec(
        "float", 0.0, 0.0, 1000000.0, label="月度成本预算（元，0=关闭）", group="cost"
    ),
    "cost_warn_ratio": FieldSpec(
        "float", 0.8, 0.1, 1.0, label="成本预警比例（0.8=80%）", group="cost"
    ),
    "cost_guard_action": FieldSpec(
        "enum", "warn", choices=("warn", "block"), label="超预算动作", group="cost"
    ),
    # ---- 视觉 ----
    "main_model_vision": FieldSpec(
        "bool", False, label="主模型原生支持视觉", group="vision"
    ),
    # ---- 扩展官方源 / 镜像 / 目录签名（2026-12-17）----
    "extension_catalog_url": FieldSpec(
        "str", "", label="远程扩展目录 URL", group="extensions"
    ),
    "extension_catalog_public_key": FieldSpec(
        "str",
        "",
        label="扩展目录验签公钥（Ed25519，base64 或 PEM）",
        group="extensions",
    ),
    "provisioning_opensearch_url": FieldSpec(
        "str",
        "https://artifacts.opensearch.org/releases/bundle/opensearch/3.5.0/opensearch-3.5.0-windows-x64.zip",
        label="OpenSearch 官方发行包 URL",
        group="extensions",
    ),
    "provisioning_python_url": FieldSpec(
        "str",
        "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16%2B20261215-x86_64-pc-windows-msvc-install_only_stripped.tar.gz",
        label="独立 Python 运行时下载 URL",
        group="extensions",
    ),
    "provisioning_pip_index_url": FieldSpec(
        "str",
        "https://pypi.org/simple",
        label="PyPI 镜像（pip --index-url）",
        group="extensions",
    ),
    "provisioning_paddle_index_url": FieldSpec(
        "str",
        "https://www.paddlepaddle.org.cn/packages/stable/cpu/",
        label="PaddlePaddle CPU 源",
        group="extensions",
    ),
    "provisioning_torch_index_url": FieldSpec(
        "str",
        "https://download.pytorch.org/whl/cpu",
        label="PyTorch CPU 源",
        group="extensions",
    ),
    "provisioning_model_sources": FieldSpec(
        "str",
        "modelscope,huggingface",
        label="BGE 模型下载源顺序（逗号分隔）",
        group="extensions",
    ),
    "provisioning_hf_endpoint": FieldSpec(
        "str",
        "https://huggingface.co",
        label="HuggingFace 端点",
        group="extensions",
    ),
    "provisioning_modelscope_endpoint": FieldSpec(
        "str",
        "https://modelscope.cn",
        label="ModelScope 端点",
        group="extensions",
    ),
    "provisioning_paddle_model_source": FieldSpec(
        "enum",
        "bos",
        choices=("bos", "modelscope", "huggingface"),
        label="Paddle 模型下载源",
        group="extensions",
    ),
    # ---- 认知库与学习闭环 V2（2026-12-25，18 键：15 learning_* + 3 cognition_*）----
    "cognition_enabled": FieldSpec(
        "bool", True, label="个人认知库（读/注入总开关）", group="memory"
    ),
    "cognition_index_max_chars": FieldSpec(
        "int", 18000, 2000, 30000, label="认知索引注入预算（字符）", group="memory"
    ),
    "cognition_semantic_fallback": FieldSpec(
        "bool", False, label="memory_read 语义兜底（默认关）", group="memory"
    ),
    "learning_enabled": FieldSpec(
        "bool", True, label="学习写入总开关", group="memory"
    ),
    "learning_review_enabled": FieldSpec(
        "bool", True, label="系统兜底复盘开关", group="memory"
    ),
    "learning_review_on_task_end": FieldSpec(
        "bool", True, label="任务周期结束触发复盘", group="memory"
    ),
    "learning_review_on_session_idle": FieldSpec(
        "bool", True, label="会话空闲触发复盘", group="memory"
    ),
    "learning_review_idle_minutes": FieldSpec(
        "int", 30, 5, 1440, label="会话空闲多久算可复盘（分钟）", group="memory"
    ),
    "learning_review_min_new_messages": FieldSpec(
        "int", 2, 1, 50, label="空闲复盘最少新增消息数", group="memory"
    ),
    "learning_review_max_per_day": FieldSpec(
        "int", 10, 0, 500, label="每日复盘上限（0=不限）", group="memory"
    ),
    "learning_manual_cooldown_minutes": FieldSpec(
        "int", 5, 0, 1440, label="手动复盘冷却（分钟，0=不限）", group="memory"
    ),
    "learning_auto_save_memory": FieldSpec(
        "bool", True, label="学习自动落盘/生效（可撤销）", group="memory"
    ),
    "learning_auto_enable_skills": FieldSpec(
        "bool", False, label="正向反馈新技能自动启用（默认关）", group="memory"
    ),
    "learning_auto_save_knowledge": FieldSpec(
        "bool", False, label="笔记类学习自动落盘", group="memory"
    ),
    "learning_review_days": FieldSpec(
        "int", 180, 0, 3650, label="记忆/经验/方法复核周期（天）", group="memory"
    ),
    "learning_preference_review_days": FieldSpec(
        "int", 365, 0, 3650, label="偏好复核周期（天）", group="memory"
    ),
    "learning_retention_days": FieldSpec(
        "int", 180, 0, 3650, label="学习记录保留天数（0=不清理）", group="memory"
    ),
    "learning_skill_digest_enabled": FieldSpec(
        "bool", False, label="新/变更启用技能自动消化（默认关）", group="memory"
    ),
}

# 可调项的历史全集（键集合有测试快照锁住；类型化键已迁到上面的 _SPECS，
# 由下面的 _PLAIN_KEYS 扣除，保证 EDITABLE_KEYS 与历史完全一致）
_EDITABLE_LEGACY = {
    # 旧式对话模型键值（兼容保留，新前端走 providers）
    "deepseek_api_key",
    "deepseek_base_url",
    "deepseek_model",
    "agent_title_model",
    "kb_auto_meta_model",
    "chat_temperature",
    "main_model_vision",
    # 知识库数据目录（可在知识库管理页修改，改动即时生效并持久化）
    "data_dir",
    # PP-StructureV3 Worker 地址（本机常驻服务，一般无需修改）
    "paddle_ocr_url",
    # 旧式视觉模型键值（兼容保留）
    "sensenova_api_key",
    "sensenova_base_url",
    "sensenova_model",
    # 供应商列表与当前激活项（cc-switch 式多供应商管理）
    "providers",
    "active_chat_provider",
    "active_vision_provider",
    # 联网搜索
    "web_search_provider",
    "web_search_max_results",
    "tavily_api_key",
    "exa_api_key",
    "searxng_base_url",
    "searxng_engines",
    # 技能总开关
    "skills_enabled",
    # 高级工具（P0：受控执行 / MCP / 技能沙箱 / 思考过程展示）
    "advanced_tools_enabled",
    "agent_task_max_iterations",
    "agent_task_max_failures",
    "agent_max_iterations",
    "agent_max_failures",
    "agent_max_dispatch_rounds",
    "agent_llm_stall_timeout_s",
    "task_mode_detect",
    "agent_subagents_enabled",
    "agent_subagent_max_rounds",
    "plan_mode_allowed",
    # 检索与上下文/记忆调参（2026-09-29 上设置页）
    "kb_chat_min_score",
    "crag_fallback_enabled",
    "crag_min_score",
    "vision_max_images",
    "history_max_messages",
    "history_max_tokens",
    "project_memory_max_chars",
    "checkpoint_keep_per_thread",
    "verify_command",
    "verify_auto_detect",
    "verify_max_retries",
    "tool_workspace",
    "command_allowlist",
    "command_timeout",
    "command_sandbox",
    "sandbox_image",
    "sandbox_workspace_readonly",
    "sandbox_auto_allow",
    "tool_permission_mode",
    "permission_timeout",
    "skill_sandbox_enabled",
    "reasoning_summary_enabled",
    "project_memory_file",
    "mcp_enabled",
    "trajectory_compress_enabled",
    # 嵌入/重排序模型提供方式（local=本地 BGE / api=OpenAI 兼容接口）
    "embedding_provider",
    "embedding_api_base_url",
    "embedding_api_key",
    "embedding_api_model",
    "reranker_provider",
    "reranker_api_base_url",
    "reranker_api_key",
    "reranker_api_model",
    # 多模型多索引（2026-12）：模型条目列表 + 当前选中项（列表为空时回退旧键）
    "embedding_models",
    "active_embedding_model",
    "reranker_models",
    "active_reranker_model",
}

# 无需类型校验的普通键（字符串 / 密钥 / 路径 / 供应商列表）= 历史全集 − 类型化键
_PLAIN_KEYS = _EDITABLE_LEGACY - set(_SPECS)

# 可调项总集（键集合与历史一致；类型校验规则由 _SPECS 派生）
EDITABLE_KEYS = _PLAIN_KEYS | set(_SPECS)

# 只读展示键
READONLY_KEYS = {
    "embedding_model_dir",
    "reranker_cache_dir",
    "embedding_fp16",
    "embed_batch_size",
    "opensearch_url",
    "opensearch_index",
}

# 数值区间 / 布尔键 / 枚举取值：全部由 _SPECS 派生（新增可调项只改声明表）
_INT_RANGES = {
    key: (int(spec.lo), int(spec.hi))
    for key, spec in _SPECS.items()
    if spec.kind == "int"
}
_FLOAT_RANGES = {
    key: (float(spec.lo), float(spec.hi))
    for key, spec in _SPECS.items()
    if spec.kind == "float"
}
_BOOL_KEYS = {key for key, spec in _SPECS.items() if spec.kind == "bool"}
_ENUM_KEYS = {
    key: spec.choices for key, spec in _SPECS.items() if spec.kind == "enum"
}
_STR_KEYS = {key for key, spec in _SPECS.items() if spec.kind == "str"}
_MAX_STR_SPEC_LEN = 2048


def _hash_secret_key(key: str) -> bool:
    """密钥类键：schema 不暴露默认值/推荐值（避免把历史默认密钥打给前端）。"""
    lowered = key.lower()
    return lowered.endswith("api_key") or any(
        word in lowered for word in ("secret", "password", "token")
    )


def _plain_defaults(key: str):
    """普通键的默认/推荐值（来自 Settings 默认构造；密钥/敏感值返回 None）。"""
    if _hash_secret_key(key):
        return None
    try:
        from .config import Settings

        value = getattr(Settings(), key, None)
        if isinstance(value, Path):
            return str(value)
        return value
    except Exception:  # noqa: BLE001 - schema 只是展示辅助，读取失败返回 None
        return None


def editable_schema() -> list[dict]:
    """可调项元数据（供设置页渲染表单；新增一项只需改 _SPECS）。

    只暴露"填写辅助"信息，不含任何敏感值——密钥类键的 default/recommended
    恒为 None，避免 schema 端点泄露。
    """
    rows: list[dict] = []
    for key, spec in _SPECS.items():
        rows.append(
            {
                "key": key,
                "kind": spec.kind,
                "default": spec.default,
                "recommended": (
                    spec.recommended if spec.recommended is not None else spec.default
                ),
                "lo": spec.lo,
                "hi": spec.hi,
                "choices": list(spec.choices),
                "label": spec.label,
                "group": spec.group,
            }
        )
    for key in sorted(_PLAIN_KEYS):
        fallback = _plain_defaults(key)
        rows.append(
            {
                "key": key,
                "kind": "str",
                "default": fallback,
                "recommended": fallback,
                "lo": None,
                "hi": None,
                "choices": [],
                "label": "",
                "group": "other",
            }
        )
    return rows

# 旧键值 -> 供应商字段的映射（保存旧键时同步到 providers，保持两套机制一致）
_LEGACY_TO_PROVIDER = {
    "deepseek_api_key": ("chat", "api_key"),
    "deepseek_base_url": ("chat", "base_url"),
    "deepseek_model": ("chat", "model"),
    "sensenova_api_key": ("vision", "api_key"),
    "sensenova_base_url": ("vision", "base_url"),
    "sensenova_model": ("vision", "model"),
}

_lock = threading.Lock()
_overrides: dict = {}


def _apply_data_dir_override(settings, value) -> None:
    """把 data_dir 覆盖同步到全局 settings 单例。

    RAGService 直接读 settings.data_dir 属性（不走 effective()），
    所以改目录必须直接改单例属性才能即时生效。Settings 是 frozen
    dataclass，用 object.__setattr__ 原地修改（有意为之的运行时变更，
    所有持有该实例引用的 service 都会读到新值）。
    """
    if settings is None:
        return
    try:
        from pathlib import Path

        p = Path(str(value)).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)  # 不存在则创建，保证可用
        object.__setattr__(settings, "data_dir", p)
    except Exception as exc:
        logger.warning("应用 data_dir 覆盖失败（%s）：%s", value, exc)


# 学习闭环 V2 退役的可编辑旧键（§9.1 / P1-4）：load_overrides 幂等清理并迁移
RETIRED_OVERRIDE_KEYS = (
    "skills_index_max_chars",
    "memory_auto_extract_min_chars",
    "memory_consolidate_interval_hours",
    "memory_consolidate_threshold",
    "memory_index_enabled",
    "memory_index_max_lines",
    "memory_index_summary_chars",
    "memory_read_max_ids",
    "memory_recall_enabled",
    "agent_memory_model",
)


def _cleanup_retired_overrides(data: dict) -> tuple[dict, list[str]]:
    """幂等清理退役键：skills_index_max_chars → cognition_index_max_chars=max(旧值,2000)。"""
    removed: list[str] = []
    if "skills_index_max_chars" in data:
        raw_budget = data.pop("skills_index_max_chars")
        removed.append("skills_index_max_chars")
        try:
            old_value = int(float(raw_budget))
        except (TypeError, ValueError):
            old_value = None
        if old_value is not None and "cognition_index_max_chars" not in data:
            data["cognition_index_max_chars"] = max(2000, min(30000, old_value))
            logger.info(
                "运行时设置迁移：skills_index_max_chars=%s → cognition_index_max_chars=%s",
                raw_budget,
                data["cognition_index_max_chars"],
            )
    for key in RETIRED_OVERRIDE_KEYS:
        if key in data:
            data.pop(key, None)
            if key not in removed:
                removed.append(key)
    return data, removed


# 2026-12-31：工具预算默认值 20/50 → 0（不限制）。旧版设置页保存会把整份表单
# 写进 runtime_overrides，把当时的默认值也固化成覆盖；升级时清掉等于旧默认值的
# 预算覆盖（用户自定义的其它数值保留），让新默认真正生效。
LEGACY_BUDGET_DEFAULTS = (
    ("agent_max_iterations", 20),
    ("agent_task_max_iterations", 50),
)

# 清除覆盖会触发专门迁移/流程的键：保存时不走"等于默认值就省略"的裁剪
_DEFAULT_PRUNE_SKIP_KEYS = frozenset(
    {"credential_store_mode", "tool_permission_mode", "data_dir"}
)


def _migrate_legacy_budget_defaults(data: dict) -> list[str]:
    removed: list[str] = []
    for key, old_default in LEGACY_BUDGET_DEFAULTS:
        if key not in data:
            continue
        value = data.get(key)
        if isinstance(value, bool):
            continue
        try:
            if int(value) == old_default:
                data.pop(key, None)
                removed.append(key)
        except (TypeError, ValueError):
            continue
    return removed


def _same_as_setting(settings, key: str, value) -> bool:
    """覆盖值与「没有覆盖时的 settings 值」是否等价（只比较标量，跳过结构键）。"""
    if settings is None or key in _DEFAULT_PRUNE_SKIP_KEYS:
        return False
    current = getattr(settings, key, None)
    if current is None or isinstance(current, Path):
        return False
    if isinstance(value, (list, dict, tuple)) or isinstance(
        current, (list, dict, tuple)
    ):
        return False
    if isinstance(value, bool) or isinstance(current, bool):
        return (
            isinstance(value, bool)
            and isinstance(current, bool)
            and value == current
        )
    if isinstance(value, (int, float)) and isinstance(current, (int, float)):
        return float(value) == float(current)
    if isinstance(value, str) and isinstance(current, str):
        return value == current
    return False


def _prune_default_overrides(data: dict, settings=None) -> list[str]:
    """删除与当前默认（含 env）相同的标量覆盖，避免旧默认值固化阻挡后续升级。"""
    if settings is None:
        try:
            from .config import get_settings

            settings = get_settings()
        except Exception:  # noqa: BLE001 - 读取默认配置失败则跳过清理
            return []
    removed: list[str] = []
    for key in list(data):
        if data.get(key) is None:
            continue
        if _same_as_setting(settings, key, data.get(key)):
            data.pop(key, None)
            removed.append(key)
    return removed


def load_overrides(db) -> dict:
    """从数据库加载覆盖值（启动时 / 保存后调用）。"""
    global _overrides
    from .db import repository as repo

    raw = repo.get_meta(db, "runtime_overrides")
    data = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except Exception as exc:
            logger.warning("runtime_overrides 解析失败：%s", exc)
    data, _removed_retired = _cleanup_retired_overrides(data)
    if _removed_retired:
        logger.info("运行时设置清理退役键：%s", ", ".join(_removed_retired))
    _migrated_budget = _migrate_legacy_budget_defaults(data)
    if _migrated_budget:
        logger.info(
            "运行时设置迁移工具预算旧默认值：%s（回落为新默认不限制）",
            ", ".join(_migrated_budget),
        )
    # 权限模型 v2（Phase 1）：旧模式值读取层兼容映射（ask→manual / acceptedits→auto /
    # allow→bypass）；落库值保持原样，下次保存写回新值。
    if "tool_permission_mode" in data:
        try:
            from .permission.capabilities import normalize_permission_mode

            data["tool_permission_mode"] = normalize_permission_mode(
                data.get("tool_permission_mode")
            )
        except Exception:  # noqa: BLE001
            data.pop("tool_permission_mode", None)
    # 密钥引用解码：DB 里 credential_store_mode=os 时存的是 __os_secret__:<name> 引用，
    # 进程内始终持有明文（与改造前调用方读取语义一致）。
    try:
        from . import secret_store

        data = secret_store.decode_overrides(db, data)
    except Exception as exc:  # noqa: BLE001 - 解密失败保持原值，不阻断启动
        logger.warning("运行时设置密钥解码失败：%s", exc)
    _pruned_defaults = _prune_default_overrides(data)
    if _pruned_defaults:
        logger.info(
            "运行时设置清理与默认值相同的覆盖项：%d 项", len(_pruned_defaults)
        )
    with _lock:
        _overrides = data
    if _removed_retired or _migrated_budget or _pruned_defaults:
        try:
            _persist_overrides(db, data)
        except Exception as exc:  # noqa: BLE001 - 清理写回失败不阻断启动
            logger.warning("设置清理结果写回失败：%s", exc)
    # 重启后恢复 data_dir：直接改 settings 单例（RAGService 读属性不走 effective）
    if data.get("data_dir"):
        from .config import get_settings  # 本模块此前漏了这个 import（仅 data_dir 路径触发）

        _apply_data_dir_override(get_settings(), data["data_dir"])
    return data


def _persist_overrides(db, data: dict) -> None:
    """写 runtime_overrides：credential_store_mode=os 时密钥加密进 OS 凭据库、库里只留引用。"""
    from .db import repository as repo

    mode = str(data.get("credential_store_mode") or "db").strip().lower()
    try:
        from . import secret_store

        if mode == "os" and secret_store.backend_available():
            payload = secret_store.encode_overrides(db, data)
        else:
            payload = secret_store.decode_overrides(db, data)
    except Exception as exc:  # noqa: BLE001 - 凭据库异常时退回明文，不阻断设置保存
        logger.warning("密钥存储处理失败（按明文保存）：%s", exc)
        payload = data
    repo.set_meta(db, "runtime_overrides", json.dumps(payload, ensure_ascii=False))


def get_overrides() -> dict:
    with _lock:
        return dict(_overrides)


def save_overrides(db, updates: dict, settings=None) -> dict:
    """校验并保存覆盖值，更新进程内缓存。"""
    from .db import repository as repo

    clean = {}
    for key, value in updates.items():
        if key not in EDITABLE_KEYS:
            continue
        if value is None:
            continue
        if key == "providers":
            # 非列表（坏载荷）跳过；显式空列表 = 删除全部供应商，必须允许写入
            # （此前 `if cleaned:` 会把空列表当作"未提供"，删完后刷新又回来）
            if isinstance(value, list):
                clean[key] = _validate_providers(value, settings=settings)
            continue
        if key in ("embedding_models", "reranker_models"):
            if isinstance(value, list):
                clean[key] = _validate_model_entries(
                    value, "embedding" if key == "embedding_models" else "reranker"
                )
            continue
        if key in ("active_embedding_model", "active_reranker_model"):
            clean[key] = str(value).strip()
            continue
        if key == "data_dir":
            # 路径校验 + 即时同步到 settings 单例（RAGService 读属性不走 effective）
            _apply_data_dir_override(settings, value)
            clean[key] = str(
                getattr(settings, "data_dir", None)
                if settings is not None
                else Path(str(value)).expanduser().resolve()
            )
            continue
        if key == "tool_workspace":
            # 工作区根校验（C5）：拒绝盘根/用户主目录/系统目录；坏值跳过（不拖垮整批）
            value = str(value).strip()
            if value:
                from .permission.paths import forbidden_workspace_root_reason

                reason = forbidden_workspace_root_reason(value)
                if reason:
                    logger.warning("拒绝保存工作区 %s（%s）", value, reason)
                    continue
            clean[key] = value
            continue
        if key in ("active_chat_provider", "active_vision_provider"):
            clean[key] = str(value).strip()
            continue
        if key.endswith("api_key"):
            value = str(value).strip()
            if not value:
                continue  # 空串表示不修改
        elif key == "sandbox_egress_proxy":
            if not isinstance(value, str):
                continue
            value = value.strip()
            if value:
                from .tools_extra.docker_sandbox import validate_proxy_url

                if not validate_proxy_url(value):
                    logger.warning("拒绝保存无效的沙箱出网代理地址：%s", value[:80])
                    continue
        elif key == "credential_store_mode":
            value = str(value).strip().lower()
            if value not in ("db", "os"):
                continue
            if value == "os":
                from . import secret_store

                if not secret_store.backend_available():
                    logger.warning("当前平台没有可用的 OS 凭据库，忽略 credential_store_mode=os")
                    continue
        elif key in _STR_KEYS:
            if not isinstance(value, str):
                continue  # 非字符串：跳过该键（不拖垮整批保存）
            value = value.strip()
            if len(value) > _MAX_STR_SPEC_LEN:
                continue
        elif key in _ENUM_KEYS:
            value = str(value).strip()
            if key == "tool_permission_mode":
                # 旧值兼容映射（ask→manual、acceptedits→auto、allow→bypass），
                # 保存层规范化后写回新值；无法识别的值跳过该键（不拖垮整批）。
                from .permission.capabilities import MODE_ALIASES

                alias = MODE_ALIASES.get(value.lower())
                if alias is None:
                    continue
                value = alias
            if value not in _ENUM_KEYS[key]:
                continue  # 非法枚举：跳过该键（不拖垮整批保存）
        elif key in _INT_RANGES:
            lo, hi = _INT_RANGES[key]
            try:
                value = max(lo, min(hi, int(value)))
            except (TypeError, ValueError):
                continue  # 非数值：跳过该键（不拖垮整批保存）
        elif key in _FLOAT_RANGES:
            lo, hi = _FLOAT_RANGES[key]
            try:
                value = max(lo, min(hi, float(value)))
            except (TypeError, ValueError):
                continue
        elif key in _BOOL_KEYS:
            value = bool(value)
        clean[key] = value

    # OCR 启动方式与旧开关保持一致（旧读点仍可能读这两个键）
    if "paddle_ocr_start_mode" in clean:
        mode = clean["paddle_ocr_start_mode"]
        clean["paddle_ocr_lazy_start"] = mode != "manual"
        clean["paddle_ocr_prewarm_on_start"] = mode in ("background", "always_on")

    # 用户切回 auto：重置分类器阻断回退（该会话暂停 auto → 恢复可用）
    if clean.get("tool_permission_mode") == "auto":
        try:
            from .permission.classifier import reset_classifier_blocks

            reset_classifier_blocks()
        except Exception:  # noqa: BLE001
            pass

    # 与当前默认值（含 env）相同的标量不写入覆盖：设置页保存整份表单时不会再把
    # 默认值固化进 DB，以后版本调整默认值时未自定义过的项会跟随新默认。
    dropped_defaults: set[str] = set()
    if settings is not None:
        for key in list(clean):
            if _same_as_setting(settings, key, clean[key]):
                clean.pop(key)
                dropped_defaults.add(key)

    with _lock:
        for key in dropped_defaults:
            _overrides.pop(key, None)
        _overrides.update(clean)
        _sync_legacy_to_providers(set(clean))
        _fix_active_provider_ids()
        _fix_active_model_ids()
        merged = dict(_overrides)
    if clean.get("credential_store_mode") == "db":
        # 从 OS 凭据库切回数据库：先把库里仍为引用的密钥（含 MCP）解回明文并清理密文
        try:
            from . import secret_store

            secret_store.migrate_to_db(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("密钥迁回数据库失败：%s", exc)
    _persist_overrides(db, merged)
    if str(merged.get("credential_store_mode") or "db") == "os":
        # 删除供应商/模型/密钥后清理不再被引用的密文条目
        try:
            from . import secret_store

            secret_store.gc_orphans(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理 OS 凭据库孤立密文失败：%s", exc)
    if clean.get("credential_store_mode") == "os":
        # 切到 OS 凭据库时把 MCP 服务器配置里的明文密钥一并迁移
        try:
            from . import secret_store

            secret_store.migrate_mcp_to_os(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("MCP 密钥迁移到 OS 凭据库失败：%s", exc)
    return merged


def clear_overrides(db, keys: list[str] | None = None, settings=None) -> dict:
    """清除运行时覆盖（恢复默认设置）：keys=None 清空全部；否则只清指定键。

    只清 DB 覆盖值，环境变量/.env 默认配置不受影响；data_dir 被清除时同步
    恢复 settings 单例默认值。
    """
    from .db import repository as repo

    with _lock:
        current = dict(_overrides)
    if keys is None:
        remaining: dict = {}
    else:
        drop = {str(k) for k in keys}
        remaining = {k: v for k, v in current.items() if k not in drop}
    cleared = sorted(set(current) - set(remaining))
    with _lock:
        _overrides.clear()
        _overrides.update(remaining)
    if "credential_store_mode" in cleared:
        try:
            from . import secret_store

            secret_store.migrate_to_db(db)
        except Exception as exc:  # noqa: BLE001
            logger.warning("清除密钥存储模式时迁回数据库失败：%s", exc)
    _persist_overrides(db, remaining)
    if "data_dir" in cleared and settings is not None:
        try:
            from .config import Settings as _DefaultSettings

            _apply_data_dir_override(settings, _DefaultSettings().data_dir)
        except Exception as exc:  # noqa: BLE001 - 恢复默认路径失败不影响清除
            logger.warning("恢复默认 data_dir 失败：%s", exc)
    return {"cleared": cleared, "overrides": remaining}


# 自定义请求头的约束：名字按 RFC 7230 token 字符集；这些头由传输层管理，
# 用户自定义会破坏请求完整性（Host/长度/连接管理/鉴权走 api_key 字段）
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+\-.^_`|~]+")
_HEADER_NAME_BLACKLIST = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "authorization",
}
_MAX_HEADERS = 20
_MAX_HEADER_NAME = 64
_MAX_HEADER_VALUE = 2048

# 名字含这些词的头值按密钥处理：GET /settings 与导出走 mask_key 脱敏，
# 保存时按 "****" 前缀还原（与 api_key 同一套约定）
_SENSITIVE_HEADER_RE = re.compile(r"key|token|secret|auth|cookie", re.IGNORECASE)


def is_sensitive_header(name: str) -> bool:
    """判断请求头名是否按敏感值处理（脱敏/还原）。"""
    return bool(_SENSITIVE_HEADER_RE.search(str(name or "")))


def _clean_headers(value) -> dict[str, str]:
    """清洗自定义请求头：黑名单 + 非法名/值丢弃（坏条目跳过，不拖垮整批）。"""
    if not isinstance(value, dict):
        return {}
    out: dict[str, str] = {}
    for name, val in value.items():
        name = str(name).strip()
        val = str(val).strip()
        if not name or len(name) > _MAX_HEADER_NAME:
            continue
        if name.lower() in _HEADER_NAME_BLACKLIST:
            continue
        if not _HEADER_NAME_RE.fullmatch(name):
            continue
        if len(val) > _MAX_HEADER_VALUE or "\r" in val or "\n" in val:
            continue
        out[name] = val
        if len(out) >= _MAX_HEADERS:
            break
    return out


def _validate_providers(value, settings=None) -> list[dict]:
    """清洗前端提交的供应商列表；**** 开头的 Key 表示未修改，取旧值。"""
    if not isinstance(value, list):
        return []
    prev = get_overrides().get("providers")
    prev_by_id = {p.get("id"): p for p in prev} if isinstance(prev, list) else {}
    cleaned: list[dict] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        pid = str(raw.get("id") or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        ptype = raw.get("type") if raw.get("type") in ("chat", "vision") else "chat"
        api_key = str(raw.get("api_key") or "").strip()
        if api_key.startswith("****"):
            # 只允许按 id 命中的旧值。绝不回退 env/config 里的 deepseek_api_key——
            # 那会把环境里的真实 Key 塞给"任意 id + 任意 base_url"的新供应商（外泄）。
            api_key = str(prev_by_id.get(pid, {}).get("api_key") or "").strip()
        raw_models = raw.get("models") or []
        models = [str(m).strip() for m in raw_models if str(m).strip()]
        model = str(raw.get("model") or "").strip() or (models[0] if models else "")
        if model and model not in models:
            models.insert(0, model)  # 不变量：默认模型必须出现在候选列表里
        # 思考模式/强度（DeepSeek V4 等支持；disabled 时不发 reasoning_effort）
        effort = str(raw.get("thinking_effort") or "high").strip().lower()
        if effort not in ("low", "medium", "high", "max"):
            effort = "high"
        entry = {
            "id": pid,
            "name": str(raw.get("name") or "").strip()[:60] or pid,
            "type": ptype,
            "base_url": str(raw.get("base_url") or "").strip()[:300],
            "api_key": api_key,
            "model": model,
            "models": models or ([model] if model else []),
            "enabled": bool(raw.get("enabled", True)),
            "note": str(raw.get("note") or "").strip()[:200],
            "thinking_enabled": bool(raw.get("thinking_enabled", True)),
            "thinking_effort": effort,
        }
        # 显式声明的 API 格式（provider_api_format 会优先读它）；空值不落库，
        # 保持"按 base_url 推断"的默认行为
        fmt = str(raw.get("api_format") or "").strip().lower()
        if fmt in ("anthropic", "openai"):
            entry["api_format"] = fmt
        # 每供应商参数覆盖（空 = 用全局）；temperature 用 0.0 判断必须走 None 检查
        temp = raw.get("temperature")
        if temp is not None and str(temp).strip() != "":
            try:
                entry["temperature"] = max(0.0, min(2.0, float(temp)))
            except (TypeError, ValueError):
                pass
        mt = raw.get("max_tokens")
        if mt is not None and str(mt).strip() != "":
            try:
                n = int(mt)
                if n > 0:
                    entry["max_tokens"] = max(256, min(200000, n))
            except (TypeError, ValueError):
                pass
        # 视觉能力声明（supports_vision / vision_models）。
        # 2026-12 修：此前清洗白名单遗漏这两个字段，保存一次设置就静默丢失，
        # provider_vision_capability 永远读不到声明（视觉判定只剩全局兜底）。
        if raw.get("supports_vision") is not None:
            entry["supports_vision"] = bool(raw.get("supports_vision"))
        vision_models = [
            str(m).strip()
            for m in (raw.get("vision_models") or [])
            if str(m).strip()
        ]
        if vision_models:
            entry["vision_models"] = vision_models[:50]
        # 上下文窗口声明：context_window = 接口级默认（tokens），
        # model_context_windows = {模型通配符: 窗口}，按当前模型名 fnmatch 优先匹配。
        cw = raw.get("context_window")
        if cw is not None and str(cw).strip() != "":
            try:
                n = int(cw)
                if n > 0:
                    entry["context_window"] = max(2048, min(10_000_000, n))
            except (TypeError, ValueError):
                pass
        mcw = raw.get("model_context_windows")
        if isinstance(mcw, dict):
            windows: dict[str, int] = {}
            for pattern, val in mcw.items():
                pat = str(pattern).strip()
                if not pat or len(pat) > 120:
                    continue
                try:
                    n = int(val)
                except (TypeError, ValueError):
                    continue
                if n > 0:
                    windows[pat] = max(2048, min(10_000_000, n))
                if len(windows) >= 20:
                    break
            if windows:
                entry["model_context_windows"] = windows
        headers = _clean_headers(raw.get("headers"))
        if headers:
            # 敏感头值的 "****" 掩码还原：与 api_key 同约定，只认同 id 的旧值；
            # 还原不到就丢弃该头（绝不能把 **** 字面量发给上游）
            old_headers = prev_by_id.get(pid, {}).get("headers")
            if isinstance(old_headers, dict):
                for name, val in list(headers.items()):
                    if not str(val).startswith("****"):
                        continue
                    if name in old_headers:
                        headers[name] = old_headers[name]
                    else:
                        headers.pop(name)
            entry["headers"] = headers
        cleaned.append(entry)
    return cleaned


def _sync_legacy_to_providers(updated_keys=None) -> None:
    """旧式 deepseek_*/sensenova_* 键值保存后，同步到对应 id 的供应商。

    仅当本次保存显式包含 legacy 键才执行（否则每次保存都拿 DB 里可能残留的
    旧值覆盖供应商），并按既定 id（deepseek/sensenova）匹配，而不是"第一个同类"。
    """
    providers = _overrides.get("providers")
    if not isinstance(providers, list):
        return
    changed = False
    for key, (ptype, field) in _LEGACY_TO_PROVIDER.items():
        if key not in _overrides:
            continue
        if updated_keys is not None and key not in updated_keys:
            continue
        target_id = "sensenova" if ptype == "vision" else "deepseek"
        for p in providers:
            if p.get("id") == target_id:
                p[field] = _overrides[key]
                changed = True
                break
    if changed:
        _overrides["providers"] = providers


def _fix_active_provider_ids() -> None:
    """保证激活项指向已启用且存在的供应商；否则自动选第一个。"""
    providers = _overrides.get("providers")
    if not isinstance(providers, list) or not providers:
        return
    for ptype, active_key in (
        ("chat", "active_chat_provider"),
        ("vision", "active_vision_provider"),
    ):
        ids = [p["id"] for p in providers if p.get("type") == ptype and p.get("enabled", True)]
        current = _overrides.get(active_key)
        if not ids:
            continue
        if current not in ids:
            _overrides[active_key] = ids[0]


def thinking_extra_body(cfg: dict) -> dict | None:
    """根据供应商配置生成思考模式/强度的 extra_body 参数。

    DeepSeek V4 系：`thinking: {type: enabled|disabled}` + `reasoning_effort`
    （low/medium/high/max，默认 high）；disabled 时不发送 reasoning_effort
    （官方文档：两者互斥）。非思考模型可忽略该参数。
    """
    if cfg is None:
        return None
    if cfg.get("thinking_enabled") is False:
        return {"thinking": {"type": "disabled"}}
    effort = str(cfg.get("thinking_effort") or "high").strip().lower()
    if effort not in ("low", "medium", "high", "max"):
        effort = "high"
    return {"thinking": {"type": "enabled"}, "reasoning_effort": effort}


def effective(settings, key: str, default=None):
    """读取生效值：DB 覆盖 > settings（环境变量/config 默认值）> None。

    **不要再传 default**：`effective(settings, key, x)` 会让环境变量与
    config.py 默认值全部失效（只有设置页的 DB 覆盖能生效），历史上已经
    造成 9 个键"部署配置通道断开"（含 /api/advanced 的受控执行开关读不到
    默认值 True）。需要兜底常量时用 effective_or()。
    守门：scripts/check_effective_default.py（CI + pre-commit）。
    """
    overrides = get_overrides()
    if key in overrides:
        return overrides[key]
    return getattr(settings, key, None)


def effective_or(settings, key: str, fallback):
    """读取生效值，读不到才用兜底常量（语义写在名字里，防误用）。

    顺序：DB 覆盖 > settings 属性（env/config）> fallback。
    适用于"settings 里可能没有该字段"（如 skills_enabled）或"必须给安全
    默认值"（如审批模式默认 ask，绝不能因读不到而放开确认）的读点。
    """
    overrides = get_overrides()
    if key in overrides:
        return overrides[key]
    value = getattr(settings, key, None)
    return fallback if value is None else value


# 辅助模型调用点 -> runtime_config 键（空值 = 跟随当前对话供应商默认模型）。
TASK_MODEL_KEYS: dict[str, str] = {
    "title": "agent_title_model",
    "summary": "agent_summary_model",
    "suggestion": "agent_suggestion_model",
    "rewrite": "rag_rewrite_model",
    "ai_meta": "kb_auto_meta_model",
    "classifier": "permission_classifier_model",
}


def resolve_task_model_name(settings, key: str, cfg: dict | None = None) -> str:
    """解析任务模型名：空 = 供应商默认模型；不在当前供应商模型列表时回退默认模型。

    防止切换供应商后遗留的旧模型名（例如 OpenCode Go 上不存在的
    deepseek-v4-flash）让标题/摘要/记忆等全部辅助调用 400。
    返回空串时由 build_chat_model 的默认兜底处理（正常总有 cfg.model）。
    """
    provider = cfg if cfg is not None else (chat_provider_config(settings) or {})
    default_model = str(provider.get("model") or "").strip()
    wanted = str(effective(settings, key) or "").strip()
    if not wanted:
        return default_model
    models = [
        str(model).strip()
        for model in (provider.get("models") or [])
        if str(model).strip()
    ]
    if models and wanted not in models:
        logger.warning(
            "任务模型 %s=%s 不在当前对话供应商模型列表 %s 中，已回退默认模型 %s",
            key,
            wanted,
            models[:20],
            default_model or "(空)",
        )
        return default_model
    return wanted


OCR_START_MODES = ("on_demand", "background", "always_on", "manual")


def resolve_ocr_start_mode(settings) -> str:
    """OCR Worker 启动方式（2026-12-17）。

    - on_demand（默认）：首次需要 OCR 时启动 Worker 并预热模型，空闲自动退出；
    - background：应用启动、界面与知识库就绪后后台预热一次；空闲退出后按需拉起；
    - always_on：随应用启动并常驻（空闲不退出，异常退出由 Supervisor 拉起）；
    - manual：不自动拉起，由用户/外部管理 Worker。

    新键 ``paddle_ocr_start_mode`` 为非默认值时直接生效；为默认值或缺省时
    兼容旧版两个开关（旧 DB 覆盖 prewarm=True → background，lazy=False → manual）。
    """
    raw = str(
        effective_or(settings, "paddle_ocr_start_mode", "") or ""
    ).strip().lower()
    if raw in OCR_START_MODES and raw != "on_demand":
        return raw
    prewarm = bool(effective_or(settings, "paddle_ocr_prewarm_on_start", False))
    lazy = bool(effective_or(settings, "paddle_ocr_lazy_start", True))
    if prewarm:
        return "background"
    if not lazy:
        return "manual"
    return "on_demand"


# ---------------- 供应商 API 格式（OpenAI 兼容 / Anthropic 兼容） ----------------

def provider_api_format(cfg: dict | None) -> str:
    """判定供应商使用的 API 格式：'anthropic' | 'openai'。

    显式 `api_format` 字段优先；否则按 base_url 推断——路径含 /anthropic
    即为 Anthropic 兼容端点（如 DeepSeek 的 https://api.deepseek.com/anthropic，
    见 https://api-docs.deepseek.com/guides/anthropic_api）。
    """
    if not cfg:
        return "openai"
    fmt = str(cfg.get("api_format") or "").strip().lower()
    if fmt in ("anthropic", "openai"):
        return fmt
    return "anthropic" if "/anthropic" in str(cfg.get("base_url") or "") else "openai"


# 设置页常见粘贴错误：把文档里的完整端点当 base_url 填（如 OpenCode Zen 文档
# 的 https://opencode.ai/zen/go/v1/messages）。按格式剥掉端点后缀还原出 SDK
# 需要的 base：openai 保留 /v1（SDK 会拼 /chat/completions），anthropic 回到
# 根（SDK 会拼 /v1/messages）。
_OPENAI_ENDPOINT_SUFFIXES = ("/chat/completions", "/messages", "/responses")
_ANTHROPIC_ENDPOINT_SUFFIXES = ("/v1/messages", "/messages")

_DEFAULT_CHAT_BASE_URL = "https://api.deepseek.com"


def normalize_base_url(base_url: str | None, fmt: str) -> str:
    """把"完整端点地址"还原为 SDK 需要的 base_url（防御用户粘贴错误）。"""
    base = (base_url or _DEFAULT_CHAT_BASE_URL).rstrip("/")
    suffixes = (
        _ANTHROPIC_ENDPOINT_SUFFIXES if fmt == "anthropic" else _OPENAI_ENDPOINT_SUFFIXES
    )
    for suffix in suffixes:
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    return base or _DEFAULT_CHAT_BASE_URL


def provider_extra_headers(cfg: dict | None, base_url: str) -> dict:
    """按供应商生成额外的请求头。

    OpenCode Zen/Go 网关要求客户端自报身份（https://opencode.ai/docs/go）：
    自定义 User-Agent + 会话级稳定 `x-opencode-session`，缺失后者直接 400
    （MissingSessionID）。会话 ID 按 (api_key, base_url) 稳定派生——进程重启
    不变，网关侧可跨轮复用路由与提示词缓存；其他供应商返回空 dict 不受影响。
    """
    if not cfg or "opencode.ai/zen" not in base_url:
        return {}
    seed = f"{cfg.get('api_key') or ''}|{base_url}"
    session_id = "zhiwen-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
    return {"x-opencode-session": session_id, "User-Agent": "zhiwen-rag/1.0"}


def thinking_param(cfg: dict | None) -> dict:
    """Anthropic 格式的 thinking 参数（ChatAnthropic 顶层参数）。

    DeepSeek 兼容端点忽略 budget_tokens（官方兼容表），给名义值即可；
    disabled 在两种格式下都表示关闭思考（辅助调用用）。
    """
    if cfg and cfg.get("thinking_enabled") is False:
        return {"type": "disabled"}
    return {"type": "enabled", "budget_tokens": 4096}


class _AnthropicSystemNormalizer:
    """Anthropic 兼容端点适配层：链中非连续 SystemMessage 降级为 HumanMessage。

    背景（2026-09-18 实测 bug）：langchain_anthropic 的 _format_messages 只允许
    一个 system 消息（出现第二个即抛 "Received multiple non-consecutive system
    messages"）。而本项目的纯追加消息链会把 merge 摘要、计划进度等 system 行
    追加在链中（问题/工具消息之后），导致 Anthropic 格式下带子代理的任务全崩。

    处理：请求构造时保留"首个 system 段"，其后出现的 SystemMessage 按
    **位置确定性**转为 HumanMessage（内容不变）——
    - 转换规则只取决于"是否在首个 system 段之后"，同一条消息每轮转换结果一致，
      发往 provider 的请求仍是逐轮稳定的纯追加链，前缀缓存不受影响；
    - 本地落库的消息链不做任何改动（finalize 仍按原样重建）；
    - OpenAI 格式不经过本适配层。
    """

    def __init__(self, inner):
        self._inner = inner

    @staticmethod
    def _normalize(messages):
        if not isinstance(messages, list):
            return messages
        from langchain_core.messages import HumanMessage, SystemMessage

        out = []
        seen_non_system = False
        converted = False
        for m in messages:
            if isinstance(m, SystemMessage):
                if seen_non_system:
                    out.append(HumanMessage(content=m.content))
                    converted = True
                    continue
            else:
                seen_non_system = True
            out.append(m)
        if converted:
            messages = out
        return _AnthropicSystemNormalizer._inject_thinking(messages)

    @staticmethod
    def _inject_thinking(messages):
        """把工具轮暂存的 Anthropic 思考块还原进 content。

        langchain-anthropic 不认 OpenAI 风格的 `reasoning_content`，只认 content 里的
        `{"type": "thinking"}` 块；启用思考时带 tool_use 的 assistant 消息必须把思考
        原样回传（含 signature），否则 DeepSeek /anthropic 端点报
        "The `content[].thinking` in the thinking mode must be passed back"（2026-09-26 实测）。

        纯函数 → 同一输入每轮转换结果一致，不破坏前缀缓存的"纯追加"不变量；
        只作用于发往 provider 的请求，不改动本地落库链路。
        """
        from langchain_core.messages import AIMessage

        out = []
        changed = False
        for m in messages:
            blocks = None
            if isinstance(m, AIMessage) and getattr(m, "tool_calls", None):
                blocks = (getattr(m, "additional_kwargs", {}) or {}).get(
                    "anthropic_thinking"
                )
            if not blocks:
                out.append(m)
                continue
            content = m.content
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "thinking"
                for b in content
            ):
                out.append(m)  # 已有思考块：不重复注入
                continue
            if isinstance(content, str):
                tail = (
                    [{"type": "text", "text": content}] if content.strip() else []
                )
            elif isinstance(content, list):
                tail = list(content)
            else:
                tail = []
            out.append(
                m.model_copy(update={"content": [dict(b) for b in blocks] + tail})
            )
            changed = True
        return out if changed else messages

    def invoke(self, input, config=None, **kwargs):
        return self._inner.invoke(self._normalize(input), config=config, **kwargs)

    def stream(self, input, config=None, **kwargs):
        return self._inner.stream(self._normalize(input), config=config, **kwargs)

    async def ainvoke(self, input, config=None, **kwargs):
        return await self._inner.ainvoke(self._normalize(input), config=config, **kwargs)

    def astream(self, input, config=None, **kwargs):
        return self._inner.astream(self._normalize(input), config=config, **kwargs)

    def bind_tools(self, tools, **kwargs):
        return _AnthropicSystemNormalizer(self._inner.bind_tools(tools, **kwargs))

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _fallback_sync_client(*, base_url: str | None = None, timeout=None, anthropic_proxy: str | None = None):
    """带系统代理回退的 httpx2 客户端。

    注意用 httpx2：本环境 anthropic SDK 校验 http_client 必须是 httpx2.Client
    （httpx 的 Client 会被拒收："this SDK uses httpx2"）。
    anthropic 显式配了代理时尊重显式配置（不走回退）。
    """
    from .network import make_httpx2_client

    if anthropic_proxy:
        import httpx2

        kwargs = {"proxy": anthropic_proxy}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return httpx2.Client(**kwargs)
    kwargs = {}
    if base_url:
        kwargs["base_url"] = base_url
    if timeout is not None:
        kwargs["timeout"] = timeout
    return make_httpx2_client(**kwargs)


def _fallback_async_client(*, base_url: str | None = None, timeout=None, anthropic_proxy: str | None = None):
    """带系统代理回退的异步 httpx2 客户端。"""
    from .network import make_async_httpx2_client

    if anthropic_proxy:
        import httpx2

        kwargs = {"proxy": anthropic_proxy}
        if timeout is not None:
            kwargs["timeout"] = timeout
        return httpx2.AsyncClient(**kwargs)
    kwargs = {}
    if base_url:
        kwargs["base_url"] = base_url
    if timeout is not None:
        kwargs["timeout"] = timeout
    return make_async_httpx2_client(**kwargs)


_fallback_chat_anthropic_cls = None


def _fallback_chat_anthropic_class():
    """ChatAnthropic 子类：同步/异步客户端都走带代理回退的工厂（惰性构建一次）。

    2026-09-18 实测教训：langchain_anthropic 自建 httpx 客户端，构造时捕获
    系统代理（Clash 关闭后所有模型调用报 "Connection error." 且重试无效）；
    其余 5 处出站调用早已走 network.make_httpx_client，chat 模型是遗漏路径。
    """
    global _fallback_chat_anthropic_cls
    if _fallback_chat_anthropic_cls is None:
        from functools import cached_property

        from langchain_anthropic import ChatAnthropic

        class _FallbackChatAnthropic(ChatAnthropic):
            @cached_property
            def _client(self):  # type: ignore[override]
                import anthropic

                params = self._client_params
                http_params = {"base_url": params["base_url"]}
                if "timeout" in params:
                    http_params["timeout"] = params["timeout"]
                if self.anthropic_proxy:
                    http_params["anthropic_proxy"] = self.anthropic_proxy
                return anthropic.Client(
                    **{**params, "http_client": _fallback_sync_client(**http_params)}
                )

            @cached_property
            def _async_client(self):  # type: ignore[override]
                import anthropic

                params = self._client_params
                http_params = {"base_url": params["base_url"]}
                if "timeout" in params:
                    http_params["timeout"] = params["timeout"]
                if self.anthropic_proxy:
                    http_params["anthropic_proxy"] = self.anthropic_proxy
                return anthropic.AsyncClient(
                    **{**params, "http_client": _fallback_async_client(**http_params)}
                )

        _fallback_chat_anthropic_cls = _FallbackChatAnthropic
    return _fallback_chat_anthropic_cls


_CHAT_OPENAI_CLS = None


def _chat_openai_cls():
    """ChatOpenAI 子类：把流式 delta.reasoning_content 保留进 additional_kwargs。

    langchain_openai 1.4.1 的 `_convert_delta_to_message_chunk` 不认
    `reasoning_content`（DeepSeek/OpenCode Go 的思考增量），导致 agent 节点
    的思考链提取永远拿不到内容。这里在标准转换后补一次映射，未识别的
    字段仍按原逻辑忽略，不影响正文与工具调用。
    """
    global _CHAT_OPENAI_CLS
    if _CHAT_OPENAI_CLS is not None:
        return _CHAT_OPENAI_CLS
    from langchain_openai import ChatOpenAI

    class _ReasoningChatOpenAI(ChatOpenAI):
        def _convert_chunk_to_generation_chunk(
            self, chunk, default_chunk_class, base_generation_info=None
        ):
            generation_chunk = super()._convert_chunk_to_generation_chunk(
                chunk, default_chunk_class, base_generation_info
            )
            if generation_chunk is None:
                return None
            try:
                choices = chunk.get("choices") or (chunk.get("chunk") or {}).get(
                    "choices"
                ) or []
                delta = (choices[0].get("delta") or {}) if choices else {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                if reasoning:
                    message = generation_chunk.message
                    message.additional_kwargs = {
                        **(message.additional_kwargs or {}),
                        "reasoning_content": str(reasoning),
                    }
            except Exception:
                pass
            return generation_chunk

    _CHAT_OPENAI_CLS = _ReasoningChatOpenAI
    return _CHAT_OPENAI_CLS


def build_chat_model(
    cfg: dict,
    *,
    model: str | None = None,
    temperature: float | None = None,
    timeout: float = 180,
    max_retries: int = 2,
    max_tokens: int | None = None,
    thinking: dict | None = None,
    extra_body: dict | None = None,
):
    """按供应商 API 格式构建对话模型。

    - openai 格式：ChatOpenAI（思考配置走 extra_body）；
    - anthropic 格式：ChatAnthropic（思考配置走顶层 thinking 参数；
      max_tokens 必填且**思考 token 计入**，默认 32000）。
      不能设小：思考模式下 output 会被 reasoning 吃光，正文一个字都出不来
      ——实测 8192 时整轮 answer_len=0（HTTP 200、无异常，纯被截断）。
      Claude Code 用同一模型单次输出实测峰值 16,517 tokens 未撞限，
      32000 留足余量。

    注意：Anthropic 兼容端点上 DeepSeek 仍是**自动前缀缓存**，cache_control
    断点被忽略（官方兼容表）；命中量体现在 usage 的 cache_read_input_tokens，
    与 OpenAI 格式的 prompt_cache_hit_tokens 等价。
    """
    fmt = provider_api_format(cfg)
    base_url = normalize_base_url(cfg.get("base_url"), fmt)
    # 供应商自定义请求头覆盖内置自动头（如 OpenCode 会话头），坏条目在构建点再兜一次底
    extra_headers = {
        **provider_extra_headers(cfg, base_url),
        **_clean_headers(cfg.get("headers")),
    }
    model_name = model or cfg.get("model") or "deepseek-v4-flash"
    temp = temperature if temperature is not None else 0.6
    if fmt == "anthropic":
        temp = min(temp, 1.0)  # Anthropic 协议温度上界是 1，超界直接 400
        kwargs: dict = dict(
            model=model_name,
            api_key=cfg.get("api_key") or "",
            base_url=base_url,
            temperature=temp,
            timeout=timeout,
            max_retries=max_retries,
            max_tokens=max_tokens or 32000,
        )
        if thinking is not None:
            kwargs["thinking"] = thinking
        if extra_headers:
            kwargs["default_headers"] = extra_headers
        # 用带回退客户端的子类（Clash 关闭后不再 "Connection error."）
        return _AnthropicSystemNormalizer(_fallback_chat_anthropic_class()(**kwargs))
    ChatOpenAI = _chat_openai_cls()

    from .network import make_async_httpx_client, make_httpx_client

    kwargs = dict(
        api_key=cfg.get("api_key"),
        base_url=base_url,
        model=model_name,
        temperature=temp,
        request_timeout=timeout,
        max_retries=max_retries,
        extra_body=extra_body,
        http_client=make_httpx_client(),
        http_async_client=make_async_httpx_client(),
    )
    if extra_headers:
        kwargs["default_headers"] = extra_headers
    if max_tokens:
        kwargs["max_tokens"] = max_tokens
    return ChatOpenAI(**kwargs)


def mask_key(value: str | None) -> str | None:
    """脱敏展示 API Key：只留后 4 位。"""
    if not value:
        return None
    value = str(value)
    if len(value) <= 8:
        return "****"
    return "****" + value[-4:]


# ============================================================
# 供应商解析（cc-switch 式多供应商）
# ============================================================


def _seed_providers(settings) -> list[dict]:
    """首次使用（或未保存过 providers）时，从旧键值/环境变量播种供应商。"""
    providers: list[dict] = []
    chat_key = effective(settings, "deepseek_api_key")
    chat_model = effective(settings, "deepseek_model")
    if chat_key or chat_model:
        models = [m.strip() for m in chat_model.split(",") if m.strip()]
        providers.append(
            {
                "id": "deepseek",
                "name": "DeepSeek",
                "type": "chat",
                "base_url": effective(settings, "deepseek_base_url"),
                "api_key": chat_key,
                "model": models[0] if models else "",
                "models": models or ([chat_model] if chat_model else []),
                "enabled": True,
                "note": "对话模型（OpenAI 兼容）",
            }
        )
    vision_key = effective(settings, "sensenova_api_key")
    vision_model = effective(settings, "sensenova_model")
    if vision_key:
        providers.append(
            {
                "id": "sensenova",
                "name": "日日新 SenseNova（Token Plan）",
                "type": "vision",
                "base_url": effective(settings, "sensenova_base_url"),
                "api_key": vision_key,
                "model": vision_model,
                "models": [vision_model] if vision_model else [],
                "enabled": True,
                "note": "视觉/多模态模型",
            }
        )
    return providers


def get_providers(settings) -> list[dict]:
    """返回当前供应商列表（内部含明文 API Key，仅服务端使用）。"""
    overrides = get_overrides()
    providers = overrides.get("providers")
    if isinstance(providers, list) and providers:
        return providers
    return _seed_providers(settings)


def get_active_provider(settings, ptype: str) -> dict | None:
    """返回当前激活的供应商（chat|vision），找不到时回退旧键值。"""
    overrides = get_overrides()
    active_key = (
        "active_chat_provider" if ptype == "chat" else "active_vision_provider"
    )
    active_id = overrides.get(active_key)
    providers = get_providers(settings)
    if active_id:
        for p in providers:
            if p.get("type") == ptype and p.get("id") == active_id and p.get("enabled", True):
                return p
    for p in providers:
        if p.get("type") == ptype and p.get("enabled", True):
            return p
    # 旧键值回退（供应商列表为空时）
    if ptype == "chat" and effective(settings, "deepseek_api_key"):
        model = effective(settings, "deepseek_model")
        return {
            "id": "deepseek",
            "name": "DeepSeek",
            "type": "chat",
            "base_url": effective(settings, "deepseek_base_url"),
            "api_key": effective(settings, "deepseek_api_key"),
            "model": model,
            "models": [model] if model else [],
            "enabled": True,
        }
    if ptype == "vision" and effective(settings, "sensenova_api_key"):
        model = effective(settings, "sensenova_model")
        return {
            "id": "sensenova",
            "name": "日日新 SenseNova",
            "type": "vision",
            "base_url": effective(settings, "sensenova_base_url"),
            "api_key": effective(settings, "sensenova_api_key"),
            "model": model,
            "models": [model] if model else [],
            "enabled": True,
        }
    return None


def chat_provider_config(settings) -> dict | None:
    """对话模型供应商配置：{api_key, base_url, model}。"""
    return get_active_provider(settings, "chat")


def provider_vision_capability(cfg: dict | None) -> bool | None:
    """供应商 + 模型的视觉能力判定。

    优先级：
    1. supports_vision=False → 明确不支持；
    2. vision_models 非空 → 按当前模型做通配符匹配；
    3. supports_vision=True → 供应商声明支持；
    4. 未声明 → None（调用方可回退旧全局 main_model_vision）。
    """
    if not cfg:
        return None
    flag = cfg.get("supports_vision")
    if flag is False:
        return False
    model = str(cfg.get("model") or "").strip()
    patterns = [
        str(pattern).strip()
        for pattern in (cfg.get("vision_models") or [])
        if str(pattern).strip()
    ]
    if patterns:
        from fnmatch import fnmatchcase

        return any(fnmatchcase(model, pattern) for pattern in patterns)
    if flag is True:
        return True
    return None


def provider_context_window(cfg: dict | None) -> int | None:
    """供应商声明的上下文窗口（tokens）；未声明返回 None。

    优先级：model_context_windows 按当前模型名通配符匹配 > context_window
    接口级默认。声明值让上下文预算摆脱"按模型名猜（[1m] 后缀/128K）"。
    """
    if not cfg:
        return None
    model = str(cfg.get("model") or "").strip()
    windows = cfg.get("model_context_windows")
    if model and isinstance(windows, dict):
        from fnmatch import fnmatchcase

        for pattern, value in windows.items():
            try:
                n = int(value)
            except (TypeError, ValueError):
                continue
            if n > 0 and fnmatchcase(model, str(pattern)):
                return n
    try:
        default = int(cfg.get("context_window") or 0)
    except (TypeError, ValueError):
        default = 0
    return default if default > 0 else None


# ============================================================
# Embedding / Reranker 多模型（2026-12，多模型多索引切换）
# ------------------------------------------------------------
# embedding_models / reranker_models：模型条目列表（仿 providers + active id）；
# active_embedding_model / active_reranker_model：当前选择的条目 id。
# 列表为空时按旧的 embedding_* / reranker_* 键合成一个隐式 "legacy" 条目，
# 行为与改造前完全一致（索引命名、别名迁移都从这里取模型身份）。
# ============================================================

_MODEL_SLUG_RE = re.compile(r"[^0-9a-zA-Z]+")
_MAX_MODEL_ENTRIES = 50


def _model_slug(text: str) -> str:
    return _MODEL_SLUG_RE.sub("_", str(text or "")).strip("_").lower() or "model"


def default_embedding_model_dir(settings) -> Path:
    """默认本地 embedding 目录：显式 EMBEDDING_MODEL_DIR env > 知识库扩展声明 > settings 默认。"""
    env_value = str(os.environ.get("EMBEDDING_MODEL_DIR", "") or "").strip()
    if env_value:
        return Path(env_value).expanduser()
    try:
        from .extensions import extension_model_dir

        ext_dir = extension_model_dir("knowledge_base", "embedding_model_dir", settings=settings)
        if ext_dir is not None and ext_dir.is_dir():
            return ext_dir
    except Exception:  # noqa: BLE001 - 扩展解析失败回退设置
        pass
    return Path(getattr(settings, "embedding_model_dir", "") or "")


def default_reranker_cache_dir(settings) -> Path:
    """默认 reranker 缓存目录：显式 RERANKER_CACHE_DIR env > 知识库扩展声明 > settings 默认。"""
    env_value = str(os.environ.get("RERANKER_CACHE_DIR", "") or "").strip()
    if env_value:
        return Path(env_value).expanduser()
    try:
        from .extensions import extension_model_dir

        ext_dir = extension_model_dir("knowledge_base", "reranker_cache_dir", settings=settings)
        if ext_dir is not None and ext_dir.is_dir():
            return ext_dir
    except Exception:  # noqa: BLE001 - 扩展解析失败回退设置
        pass
    return Path(getattr(settings, "reranker_cache_dir", "") or "")


def _legacy_embedding_entry(settings) -> dict:
    provider = str(effective(settings, "embedding_provider") or "local")
    return {
        "id": "legacy",
        "name": "当前配置",
        "provider": provider if provider in ("local", "api") else "local",
        "model_dir": str(default_embedding_model_dir(settings) or ""),
        "base_url": str(effective(settings, "embedding_api_base_url") or ""),
        "api_key": str(effective(settings, "embedding_api_key") or ""),
        "model": str(effective(settings, "embedding_api_model") or ""),
        "_legacy": True,
    }


def _legacy_reranker_entry(settings) -> dict:
    provider = str(effective(settings, "reranker_provider") or "local")
    return {
        "id": "legacy",
        "name": "当前配置",
        "provider": provider if provider in ("local", "api") else "local",
        "model_dir": str(default_reranker_cache_dir(settings) or ""),
        "base_url": str(effective(settings, "reranker_api_base_url") or ""),
        "api_key": str(effective(settings, "reranker_api_key") or ""),
        "model": str(effective(settings, "reranker_api_model") or ""),
        "_legacy": True,
    }


def _model_entries(settings, key: str, legacy_factory) -> list[dict]:
    raw = _overrides.get(key)
    entries = (
        [dict(e) for e in raw if isinstance(e, dict)]
        if isinstance(raw, list)
        else []
    )
    return entries or [legacy_factory(settings)]


def embedding_model_entries(settings) -> list[dict]:
    return _model_entries(settings, "embedding_models", _legacy_embedding_entry)


def reranker_model_entries(settings) -> list[dict]:
    return _model_entries(settings, "reranker_models", _legacy_reranker_entry)


def _active_entry(settings, entries: list[dict], active_key: str) -> dict:
    active_id = str(_overrides.get(active_key) or "").strip()
    for entry in entries:
        if str(entry.get("id")) == active_id:
            return entry
    return entries[0]


def active_embedding_entry(settings) -> dict:
    return _active_entry(
        settings, embedding_model_entries(settings), "active_embedding_model"
    )


def active_reranker_entry(settings) -> dict:
    return _active_entry(
        settings, reranker_model_entries(settings), "active_reranker_model"
    )


def embedding_entry_slug(entry: dict) -> str:
    """模型身份 slug：进入物理索引名与每个模型的索引别名，必须与旧命名兼容。

    旧规则 = local 取 embedding_model_dir.name / api 取 embedding_api_model；
    隐式 legacy 条目的 model_dir / model 就是旧键值，因此 slug 与升级前一致。
    """
    provider = str(entry.get("provider") or "local")
    if provider == "api":
        return _model_slug(str(entry.get("model") or entry.get("name") or "api_embed"))
    model_dir = str(entry.get("model_dir") or "").strip()
    if model_dir:
        return _model_slug(Path(model_dir).name)
    return _model_slug(str(entry.get("name") or "local_embed"))


def embedding_entry_alias(settings, entry: dict) -> str:
    """该模型对应的逻辑索引别名：{opensearch_index}__{slug}。"""
    return f"{settings.opensearch_index}__{embedding_entry_slug(entry)}"


def embedding_model_identity(settings) -> str:
    """模型身份指纹（评测检索缓存键用）：provider:slug。"""
    entry = active_embedding_entry(settings)
    return f"{entry.get('provider') or 'local'}:{embedding_entry_slug(entry)}"


_WINDOWS_ABS_MODEL_DIR = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]{2})")


def _is_absolute_model_dir(raw_text: str, raw: Path) -> bool:
    """跨平台判断绝对路径：Linux 上也把 `D:/models/x` 当绝对路径（不拼 local_models 根）。"""
    return raw.is_absolute() or bool(_WINDOWS_ABS_MODEL_DIR.match(raw_text))


def resolve_embedding_model_dir(settings, entry: dict) -> Path:
    """条目里的本地模型目录：相对路径按 local_models 根解析。"""
    fallback = default_embedding_model_dir(settings)
    raw_text = str(entry.get("model_dir") or "").strip()
    raw = Path(raw_text or str(fallback)).expanduser()
    if not _is_absolute_model_dir(raw_text, raw):
        raw = fallback.expanduser().parent / raw
    return raw


def resolve_reranker_model_dir(settings, entry: dict) -> Path:
    fallback = default_reranker_cache_dir(settings)
    raw_text = str(entry.get("model_dir") or "").strip()
    raw = Path(raw_text or str(fallback)).expanduser()
    if not _is_absolute_model_dir(raw_text, raw):
        raw = fallback.expanduser().parent / raw
    return raw


def _validate_model_entries(value, kind: str) -> list[dict]:
    """清洗模型条目列表（**** 开头的 api_key = 未修改，取同 id 旧值）。"""
    if not isinstance(value, list):
        return []
    key = f"{kind}_models"
    prev = _overrides.get(key)
    prev_by_id = (
        {str(e.get("id")): e for e in prev if isinstance(e, dict)}
        if isinstance(prev, list)
        else {}
    )
    cleaned: list[dict] = []
    seen: set[str] = set()
    seen_slugs: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            continue
        mid = str(raw.get("id") or "").strip()[:60]
        if not mid or mid in seen:
            continue
        seen.add(mid)
        provider = str(raw.get("provider") or "local").strip().lower()
        if provider not in ("local", "api"):
            provider = "local"
        api_key = str(raw.get("api_key") or "").strip()
        if api_key.startswith("****"):
            api_key = str(prev_by_id.get(mid, {}).get("api_key") or "").strip()
        entry = {
            "id": mid,
            "name": str(raw.get("name") or "").strip()[:60] or mid,
            "provider": provider,
            "model_dir": str(raw.get("model_dir") or "").strip()[:500],
            "base_url": str(raw.get("base_url") or "").strip()[:300],
            "api_key": api_key,
            "model": str(raw.get("model") or "").strip()[:200],
        }
        if kind == "embedding":
            # 两个条目映射到同一索引别名会互相覆盖：按 slug 去重，只留第一个
            slug = embedding_entry_slug(entry)
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
        try:
            dim = int(raw.get("dimension") or 0)
        except (TypeError, ValueError):
            dim = 0
        if dim > 0:
            entry["dimension"] = min(10000, dim)
        cleaned.append(entry)
        if len(cleaned) >= _MAX_MODEL_ENTRIES:
            break
    return cleaned


def _fix_active_model_ids() -> None:
    """激活模型必须指向列表中的条目；列表为空/失效时回退第一个。"""
    for kind in ("embedding", "reranker"):
        entries = _overrides.get(f"{kind}_models")
        if not isinstance(entries, list):
            continue
        ids = [str(e.get("id")) for e in entries if isinstance(e, dict)]
        active_key = f"active_{kind}_model"
        if not ids:
            _overrides[active_key] = ""
            continue
        if _overrides.get(active_key) not in ids:
            _overrides[active_key] = ids[0]


def mask_model_entries(entries) -> list[dict]:
    """模型条目列表脱敏（GET /settings / 导出用）。"""
    out: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        item["api_key"] = mask_key(entry.get("api_key"))
        out.append(item)
    return out


def chat_model_supports_vision(settings) -> bool:
    """当前对话供应商/模型是否支持原生图像输入（未声明时回退旧全局开关）。"""
    capability = provider_vision_capability(chat_provider_config(settings))
    if capability is not None:
        return capability
    return bool(effective_or(settings, "main_model_vision", False))


def vision_provider_config(settings) -> dict | None:
    """视觉模型供应商配置：{api_key, base_url, model}。"""
    return get_active_provider(settings, "vision")

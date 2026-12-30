"""集中管理所有配置项：路径、OpenSearch、本地模型、DeepSeek、CORS。

设计说明：
- 所有可变配置都通过环境变量覆盖，便于部署和测试；
- 默认复用 day5_2 的本地模型目录（langchain01/local_models），完全离线；
- Settings 是 frozen dataclass，创建后不可修改，避免运行时被意外改动。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# rag_knowledge_base/（config.py 位于 backend/app/ 下，向上 2 级）
PROJECT_ROOT = Path(__file__).resolve().parents[2]
# langchain01/local_models：与 day5_2 共用本地模型
LOCAL_MODELS_ROOT = PROJECT_ROOT.parent / "local_models"


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser().resolve() if value else default.resolve()


@dataclass(frozen=True)
class Settings:
    """应用全局配置。"""

    app_name: str = "知问 ZhiWen"
    version: str = "1.0.0"

    # ---- 路径 ----
    data_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data")
    meta_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "opensearch_meta")
    embedding_model_dir: Path = field(
        default_factory=lambda: LOCAL_MODELS_ROOT / "bge-base-zh-v1.5"
    )
    reranker_cache_dir: Path = field(
        default_factory=lambda: LOCAL_MODELS_ROOT / "models--BAAI--bge-reranker-v2-m3"
    )

    # ---- OpenSearch ----
    opensearch_url: str = "http://localhost:9200"
    # 逻辑索引名（别名）：物理索引 = {该名}_{模型}_{维度}_v{schema}_{时间戳}，
    # 全量重建走蓝绿切换，见 docs/INDEX_REDESIGN_PLAN.md
    opensearch_index: str = "zhiwen_kb_current"

    # ---- 生成模型（DeepSeek，OpenAI 兼容接口）----
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-v4-flash"
    main_model_vision: bool = False  # 旧全局兜底；优先按供应商 supports_vision + vision_models 判定

    # ---- 视觉模型：日日新 SenseNova（多模态，用于识图 / OCR / 图片理解）----
    sensenova_api_key: str = ""
    sensenova_base_url: str = "https://token.sensenova.cn/v1"  # Token Plan（OpenAI 兼容端点）
    sensenova_model: str = "sensenova-6.8-flash-lite"
    vision_timeout: int = 120
    vision_auto_describe: bool = True   # 用户上传图片时自动用视觉模型生成描述并注入上下文
    vision_max_images: int = 6          # 单次最多识别图片数
    # 知识库检索命中图片块时，是否用视觉模型识图并注入回答上下文
    kb_vision_image_answer: bool = True
    kb_vision_max_images: int = 3       # 单次检索最多送几张知识库图片给视觉模型

    # ---- 数据库（对话记忆 / 会话 / 提示词模板）----
    # 默认本地 SQLite（data_dir/zhiwen.db，桌面基础版自包含）；仅当显式配置
    # MYSQL_URL 时走 MySQL（服务端/Docker）。DB_BACKEND=sqlite 可强制 SQLite，
    # DB_BACKEND=mysql 要求同时配置 MYSQL_URL。
    mysql_url: str = ""
    db_backend: str = ""

    # ---- 联网搜索 ----
    web_search_provider: str = "duckduckgo"  # duckduckgo | tavily | searxng | exa | off
    # 自动降级链（主供应商优先，失败/超时/0 结果依次尝试后面的供应商）
    web_search_provider_chain: str = "exa,searxng,duckduckgo"
    web_search_language: str = "auto"  # auto | zh-CN | en-US（SearXNG 查询语言）
    # 单次搜索结果的摘要总预算（字符）：前 2 条最多 600，其余 250
    web_search_snippet_budget: int = 2200
    # 同一可注册域最多保留的结果条数（防单域刷屏）
    web_search_max_per_domain: int = 2
    # 自定义来源域名可信度规则（JSON，可增删 high/medium/low/remove）
    web_search_domain_rules: str = ""
    tavily_api_key: str = ""
    exa_api_key: str = ""  # 可选：不填走 Exa 公共 MCP 端点（免 Key 免费限额）
    web_search_max_results: int = 6
    searxng_base_url: str = "http://127.0.0.1:8888"  # 自托管 SearXNG 实例地址（用 IP，localhost 走 IPv6 会等 20s+）
    # 逗号=同组并发，分号=按质量降级（2026-12 默认改为单引擎分组，避免 Bing 噪声混入；移除解析失败的 baidu/sogou）
    searxng_engines: str = "google cse;bing"

    # ---- Agent 参数 ----
    agent_max_iterations: int = 20      # 普通轮次的工具调用上限（2026-08: 6→12；2026-09-28: 12→20。
    # 关键词预判漏掉的"读多写少/分析"类任务在 12 次内做不完就被强制收尾；真实副作用
    # 仍会升格到 task 预算（50），这里只是兜底宽度）
    agent_max_failures: int = 3         # 工具连续失败重试上限（失败不占迭代预算，超过则强制收尾）
    agent_task_max_iterations: int = 50  # 项目级任务（task_mode）的工具调用上限
    # 2026-09-24: 30→50。Claude Code 单轮工具调用实测 p50=6 / p90=40 / max=150
    # 且没有硬上限（靠上下文满+用户中断）。30 低于其 p90，"设计HTML页面并测试"
    # 这类任务会在做到一半时被强制收尾。
    agent_task_max_failures: int = 6     # 项目级任务的连续失败上限
    task_mode_detect: bool = True        # 自动识别项目级任务并使用独立预算
    # LangGraph 图执行最大步数（superstep）。必须与工具调用上限配套：
    # 一次 agent→tools 迭代 = 2 步，最坏情况（每轮只调 1 个工具）达成
    # agent_task_max_iterations 需要 2×N 步。2026-09-24: 40→110
    # （= 50×2 + prepare/dispatch/subagent/merge/finalize 余量），
    # 否则 recursion_limit 会先于工具上限触发，改工具上限就白改了。
    agent_recursion_limit: int = 110
    chat_temperature: float = 0.6       # 主对话回答温度（兼顾闲聊自然度与工具调用稳定性）
    history_max_messages: int = 400     # 历史窗口行数上限：超 1.5× 才压缩到该条数（粘滞窗口，见 compact_conversation）
    # 任务模型（辅助调用点）：空 = 跟随当前对话供应商默认模型；
    # 2026-12-21 起 agent_title_model 不再硬编码 deepseek-v4-flash——
    # 切换供应商后旧默认模型不存在会让标题/摘要/记忆/建议全部 400。
    agent_title_model: str = ""
    agent_summary_model: str = ""
    agent_suggestion_model: str = ""
    rag_rewrite_model: str = ""
    # 文档 AI 元数据（简介/标签/分类）：空模型 = 主对话模型
    kb_auto_meta_enabled: bool = True
    kb_auto_meta_model: str = ""
    # 写后回读 / 答复核对 / 变更前预校验 / 转人工授权检查。
    # env-only 开关（不进设置页）：默认开启，A/B 或排障时用 0 关闭。
    agent_tool_readback: bool = True
    agent_answer_lint: bool = True
    agent_tool_preflight: bool = True
    agent_transfer_consent: bool = True

    # ---- 记忆与上下文工程 ----
    summary_enabled: bool = True        # 会话滚动摘要（压缩早期对话）
    summary_max_chars: int = 800        # 摘要最大字符数（兜底；按模板类别见 summary_max_chars_*）
    # 摘要长度按模板类别：编码/写作会话早期决定与路径价值高，摘要给足；
    # 翻译/通用保持精简。未分类或未知类别回退 summary_max_chars。
    summary_max_chars_general: int = 800
    summary_max_chars_knowledge: int = 1000
    summary_max_chars_coding: int = 1500
    summary_max_chars_writing: int = 1500
    summary_max_chars_translate: int = 800
    summary_max_chars_learning: int = 1000
    history_max_tokens: int = 400000    # 历史 token 预算兜底（未绑定模板/未知类别时；按模板类别见 history_budget_*）
    auto_compact_at_pct: int = 90       # 自动压缩阈值（历史 token 预算的百分比）；达到后下一轮压缩并保留阈值 80%
    # 上下文面板「上下文窗口」快捷设置：0=自动（按模板类别预算）；>0 时直接作为
    # 历史 token 预算（仍受模型窗口 − 预留钳制）。由设置页保存到 runtime_overrides。
    context_budget_override: int = 0
    # 历史窗口 token 预算（按提示词模板类别取用；1M 窗口模型下统一给 400K，
    # 非长窗口模型会被 _clamp_to_context_window 自动夹回 窗口−预留）
    history_budget_general: int = 400000
    history_budget_knowledge: int = 400000
    # 编码/写作给足长上下文（配合 [1m] 长窗口模型；非长窗口模型会被
    # _clamp_to_context_window 自动夹回 窗口−预留，不会超窗报错）
    history_budget_coding: int = 400000
    history_budget_writing: int = 400000
    history_budget_translate: int = 64000
    history_budget_learning: int = 400000
    # 模型上下文窗口建模：历史预算会被夹到"窗口 − 固定开销"，防止换小窗口
    # 模型时预算超窗报错。0 = 按模型名自动推断（[1m] 后缀 → 1M，其余 128K）
    model_context_window: int = 0
    # 窗口内为其他内容预留的 token：静态区 + 工具定义 + D 块 + 输出
    # 32K 只够输出；加上静态/工具/D 块约 10~16K，默认留 64K 更稳
    context_window_reserve: int = 64000

    # ---- CRAG（知识库不足时自动补联网）----
    crag_fallback_enabled: bool = True
    crag_min_score: float = 0.45        # 最佳相关度低于此值触发联网兜底

    # ---- /api/chat 相关度门槛（S5，2026-09-11）----
    # top1 精排分低于此值时视为"库内无相关内容"：不喂生成模型、直接明确回复；
    # 0=关闭。校准依据：库外问题 top1≤0.01，库内题 top1≥0.54（21 题实测）。
    kb_chat_min_score: float = 0.2

    # ---- Agent 知识库出口相关度下限（2026-12-04）----
    # 与 kb_chat_min_score 不同：这个逐条过滤 Agent 工具返回的片段（按原始
    # rerank_score），0=关闭。默认 0.15 依据：1177 条来源中 18.8% <0.05、
    # 24.6% <0.2；先取保守值，eval 后再调。
    agent_kb_min_score: float = 0.15

    # ---- 文档解析增强 ----
    pdf_layout_enabled: bool = True     # 布局感知 PDF 解析（PyMuPDF4LLM，保留标题/段落/表格）
    pdf_vision_ocr_enabled: bool = False  # 扫描件/图片页是否用视觉模型做 OCR（需配置视觉供应商）
    pdf_vision_ocr_full: bool = False     # 无 Paddle 时对扫描件整本走 VLM（否则只补稀疏页）
    pdf_vision_ocr_max_pages: int = 20    # 单文件最多 OCR 页数（0=不限；防止烧额度）
    pdf_parse_workers: int = 0            # 大 PDF 布局解析并行进程数（实测本机并行无增益，默认串行）
    # 2026-11-17 混合解析：auto=按画像路由；pymupdf=只用原生；paddle=复杂文档全走 Worker
    pdf_parse_backend: str = "auto"
    paddle_ocr_url: str = "http://127.0.0.1:8090"
    paddle_ocr_device: str = "cpu"        # cpu|gpu（GPU Worker 会与后端争显存）
    paddle_ocr_start_mode: str = "on_demand"  # on_demand|background|always_on|manual
    paddle_ocr_lazy_start: bool = True    # Worker 未启动时按需拉起（兼容旧开关）
    paddle_ocr_prewarm_on_start: bool = False  # 启用 OCR 时由 Supervisor 自动预热 Worker（兼容旧开关）
    paddle_ocr_idle_timeout_s: int = 600  # Worker 空闲多久自动退出（0=不退出）
    paddle_ocr_pages_per_process: int = 300  # 单进程最多 OCR 页数，到点退出由客户端重启（0=不限）
    paddle_ocr_dpi: int = 200
    paddle_ocr_timeout: int = 120
    paddle_ocr_max_image_ocr: int = 6      # 单页最多对几张图片块做文字识别（0=关闭）
    paddle_ocr_confidence_min: float = 0.8  # 低于该平均置信度标记待复核（VLM 兜底预留）
    paddle_ocr_vlm_fallback: bool = False   # 图片块/近空页是否调用 VLM 兜底（默认关，本地为主）

    # ---- GPU 模型生命周期（2026-11-18）----
    # 空闲 N 分钟后释放本地 BGE/reranker（0=常驻）；释放后下次使用自动重载
    gpu_model_idle_unload_minutes: int = 30

    # ---- 嵌入性能 ----
    embedding_fp16: bool = True           # CUDA 下用 fp16 嵌入（实测约 3 倍提速）
    embed_batch_size: int = 128           # 文档嵌入批大小（同时是 OpenSearch 批量写入大小）

    # ---- 嵌入/重排序模型提供方式：local=本地 BGE（默认）；api=OpenAI 兼容接口 ----
    embedding_provider: str = "local"     # local | api
    embedding_api_base_url: str = ""      # 如 https://api.siliconflow.cn/v1
    embedding_api_key: str = ""
    embedding_api_model: str = ""         # 如 BAAI/bge-m3（留空则取供应商默认）
    reranker_provider: str = "local"      # local | api
    reranker_api_base_url: str = ""       # 如 https://api.siliconflow.cn/v1
    reranker_api_key: str = ""
    reranker_api_model: str = ""          # 如 BAAI/bge-reranker-v2-m3

    # ---- 检索参数 ----
    recall_k: int = 60       # 每路检索器各取前 N 条（2026-08:40→60 提升召回候选）
    candidate_pool: int = 32 # 每路 RRF 融合后送重排序的候选数（2026-08:24→32）
    rerank_top_k: int = 6    # 精排后最终保留条数（2026-08:4→6,多跳题第二篇文档更稳进上下文）
    # 原问题在跨查询 RRF 中的权重（S3 实验旋钮；1.0=与其他扩展查询等权，2026-09-11）
    query_original_weight: float = 1.0

    # ---- 切分参数（Parent-Child）----
    # 实验结论：递归切分 8% 的块能落在句子边界；按段落分组约 47%。
    # parent 按段落分组（约 600 字，最多 900），child 为句内窗口（约 220 字）。
    parent_chunk_size: int = 600
    parent_max_chunk_size: int = 900
    child_chunk_size: int = 320   # 2026-08:220→320,避免概念被切散(低 recall 根因之一)
    child_overlap: int = 64       # 2026-08:40→64(约 20% 重叠,覆盖切分边界信息)
    max_parents: int = 10      # 检索后最多返回几个 parent 作为上下文（2026-08:6→10,增大 rerank 选择面）

    # ---- 检索增强开关 ----
    query_expansion_enabled: bool = True  # 总开关：是否启用查询扩展
    expansion_multi_query: bool = True    # Multi-Query：改写成多个角度的查询
    expansion_hyde: bool = True           # HyDE：生成假设性文档作为检索查询
    expansion_multi_turn: bool = True     # 多轮补全：结合历史把指代消歧为独立问题
    rewrite_variants: int = 3             # Multi-Query 改写数量
    parent_child_enabled: bool = True    # 小到大检索（child 检索、parent 出上下文）

    # ---- 并发与监控 ----
    max_concurrency: int = 4              # 同时处理的问答请求数（GPU/检索保护）
    llm_max_concurrency: int = 8          # LLM API 调用并发上限（生成阶段不占 GPU 锁）
    tracing_enabled: bool = True          # 结构化 trace（JSONL，本地可观测性）
    prompt_versioning_enabled: bool = True  # 系统提示词按会话锁版本（紧急回滚开关）
    usd_cny_rate: float = 7.2             # 用量面板 USD→CNY 汇率（成本估算用）

    # ---- 高级工具（P0：受控执行 / MCP / checkpoint / 记忆文件）----
    # 默认开启：读取自动执行，写入/编辑/删除/命令默认走人工确认（ask），
    # 确认后才会真正执行，因此默认开启是安全的；不想要该能力可关掉总开关。
    advanced_tools_enabled: bool = True
    # ---- 可选扩展能力（默认关闭：核心对话/工具不依赖 OpenSearch 与 Paddle）----
    knowledge_base_enabled: bool = False
    ocr_enabled: bool = False
    agent_subagents_enabled: bool = True   # Send 子代理并行总开关（关闭=不注册派发工具）
    agent_subagent_max_rounds: int = 2     # research 子代理最多 LLM 轮数
    # execute 子代理：写文件→验证→修复至少三轮，2 轮做不完，故单独给预算
    agent_subagent_exec_max_rounds: int = 6
    # 单次运行内所有子代理的 LLM 调用总上限（并行分支共享计数）：
    # 3 轮派发 × 4 子任务 × (6 轮 + 总结) 最坏可达 80+ 次，必须有运行级闸门
    agent_subagent_max_llm_calls: int = 24
    agent_max_dispatch_rounds: int = 3     # 单轮对话内最多派发几轮（防失控扇出）
    # 检索次数预算（2026-12-04）：只统计 knowledge_base_search + web_search，
    # 按 run 计（主节点与并行子代理共享）。超限返回正常 ToolMessage、不记失败；
    # 0=不限制。任务态取两档较大值（与 agent_max_iterations 同一口径）。
    agent_search_max_calls: int = 16
    agent_task_search_max_calls: int = 24
    # 计划模式总开关（设置页可改）：关闭时不注册 enter/exit_plan_mode 工具，
    # 模型物理上无法进入计划模式——硬否决，不靠提示词自觉
    plan_mode_allowed: bool = True
    # 流式看门狗：超过该秒数没收到任何 chunk 判定为卡死并中断报错。
    # httpx read timeout 只限制单次 socket 读、SDK 还会静默重发，卡死时
    # 用户会长时间看不到任何输出（2026-09-24 实测 606s 只出 1 token）。
    agent_llm_stall_timeout_s: float = 150.0
    verify_command: str = ""               # 写/改文件后自动运行的验证命令（空=按类型自动检测）
    verify_auto_detect: bool = True        # 未配置 verify_command 时按文件类型自动选验证命令（py_compile/node --check/JSON 语法）
    verify_max_retries: int = 1            # 验证失败后允许模型继续修复并复验的次数，超过则要求如实说明
    tool_workspace: str = ""              # 文件工具白名单根目录（空=项目根）
    command_allowlist: str = ""           # 命令白名单（逗号分隔的命令前缀，空=禁止执行）
    command_timeout: int = 60             # 命令执行超时（秒）
    command_sandbox: str = "subprocess"   # subprocess | docker（docker=容器沙箱）
    command_shell: str = "auto"           # auto|gitbash|wsl|default；auto=优先 Git Bash，绝不静默选 WSL
    sandbox_image: str = "python:3.11-slim"  # docker 沙箱镜像
    sandbox_workspace_readonly: bool = False  # 沙箱内工作目录只读（写入走内存 /scratch）
    tool_permission_mode: str = "auto"    # manual/auto/readonly/bypass（旧 ask/acceptedits/allow 兼容映射）
    permission_timeout: int = 0           # 等待人工确认的超时（秒），0=无限等待（类 Claude Code 行为）
    permission_strict_mode: bool = False  # 严格档：工作区信任 + 文件工具锁定工作区；默认日常档（类 Claude Code）
    permission_classifier_enabled: bool = True  # 权限分类器（auto 辅助，默认开启）
    permission_classifier_model: str = ""  # 分类器模型槽（空=跟随当前对话供应商默认模型）
    skill_sandbox_enabled: bool = False   # 技能沙箱执行开关（默认关）
    reasoning_summary_enabled: bool = False  # 深度思考时流式展示原始思考链（仅展示，不额外调用模型）；默认关闭
    project_memory_file: str = ""         # 文件型项目记忆（AGENTS.md）路径；空=项目根/AGENTS.md
    # 单个项目记忆文件的注入上限（按行边界截断）：文件是"完整文档"，
    # 注入的是"节选"——记忆库再涨也不会让每次请求的上下文无限膨胀
    project_memory_max_chars: int = 2600
    mcp_enabled: bool = True              # MCP 工具接入总开关
    # MCP 单次输出字符上限（搜索/抓取类自动放宽到 4500、browser_snapshot 3500；
    # 单个服务器可用 max_output_chars 覆盖；超限时补显式标记，>4000 字符落盘）
    mcp_output_max_chars: int = 2500
    trajectory_compress_enabled: bool = False  # 长任务轨迹摘要压缩（每次多一轮 LLM，默认关闭）
    # 输入框「下一步建议」：每轮回答后生成 3 条追问（小模型一次调用；可环境变量关闭）
    next_suggestions_enabled: bool = True
    next_suggestions_cache_minutes: int = 30
    checkpoint_keep_per_thread: int = 20  # finalize 收尾时每线程保留的原生快照数

    # ---- 对话附件（输入框粘贴/拖拽/上传的文件）----
    attachment_max_files: int = 5         # 单轮最多附件数
    attachment_max_mb: int = 20           # 单文件大小上限（MB）
    attachment_max_chars: int = 30000     # 单文件注入上下文的字符上限
    attachment_total_chars: int = 60000   # 单轮全部附件注入的总字符上限
    attachment_retention_hours: int = 24  # 临时附件保留时长（小时）

    # ---- 存储保留策略（天，0=不自动清理；每日后台执行一次）----
    retention_traces_days: int = 30
    retention_ocr_cache_days: int = 30
    retention_agent_runs_days: int = 90
    retention_conversations_days: int = 0

    # ---- 成本护栏（月度预算，0=关闭；warn=仅提示，block=超预算拒绝新请求）----
    cost_budget_monthly_cny: float = 0.0
    cost_warn_ratio: float = 0.8
    cost_guard_action: str = "warn"

    # ---- CORS（前端开发服务器地址）----
    cors_origins: tuple[str, ...] = (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    )

    # ---- 接口文档暴露（公开演示保持开启；对外部署置 EXPOSE_DOCS=0）----
    expose_docs: bool = True

    # ---- 全局 API Token（可选鉴权）----
    # 设置后所有 /api/* 请求需携带 Authorization: Bearer <token>（存活/就绪
    # 探针除外）。本机单用户可不设；对外/局域网部署务必配置（见 README 安全段）。
    api_token: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        """从环境变量构建配置，未设置时使用默认值。"""
        origins = tuple(
            item.strip()
            for item in _env(
                "CORS_ORIGINS",
                "http://localhost:5173,http://127.0.0.1:5173",
            ).split(",")
            if item.strip()
        )
        return cls(
            data_dir=_env_path("DATA_DIR", PROJECT_ROOT / "data"),
            meta_dir=_env_path("META_DIR", PROJECT_ROOT / "opensearch_meta"),
            embedding_model_dir=_env_path(
                "EMBEDDING_MODEL_DIR",
                LOCAL_MODELS_ROOT / "bge-base-zh-v1.5",
            ),
            reranker_cache_dir=_env_path(
                "RERANKER_CACHE_DIR",
                LOCAL_MODELS_ROOT / "models--BAAI--bge-reranker-v2-m3",
            ),
            embedding_provider=_env("EMBEDDING_PROVIDER", "local"),
            embedding_api_base_url=_env("EMBEDDING_API_BASE_URL", ""),
            embedding_api_key=_env("EMBEDDING_API_KEY", ""),
            embedding_api_model=_env("EMBEDDING_API_MODEL", ""),
            reranker_provider=_env("RERANKER_PROVIDER", "local"),
            reranker_api_base_url=_env("RERANKER_API_BASE_URL", ""),
            reranker_api_key=_env("RERANKER_API_KEY", ""),
            reranker_api_model=_env("RERANKER_API_MODEL", ""),
            opensearch_url=_env("OPENSEARCH_URL", "http://localhost:9200"),
            opensearch_index=_env("OPENSEARCH_INDEX", "zhiwen_kb_current"),
            deepseek_api_key=_env("DEEPSEEK_API_KEY", ""),
            deepseek_base_url=_env("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
            deepseek_model=_env("DEEPSEEK_MODEL", "deepseek-v4-flash"),
            main_model_vision=_env("MAIN_MODEL_VISION", "0") == "1",
            sensenova_api_key=_env("SENSENOVA_API_KEY", ""),
            sensenova_base_url=_env(
                "SENSENOVA_BASE_URL", "https://token.sensenova.cn/v1"
            ),
            sensenova_model=_env("SENSENOVA_MODEL", "sensenova-6.8-flash-lite"),
            vision_timeout=int(_env("VISION_TIMEOUT", "120")),
            vision_auto_describe=_env("VISION_AUTO_DESCRIBE", "1") == "1",
            vision_max_images=int(_env("VISION_MAX_IMAGES", "6")),
            kb_vision_image_answer=_env("KB_VISION_IMAGE_ANSWER", "1") == "1",
            kb_vision_max_images=int(_env("KB_VISION_MAX_IMAGES", "3")),
            mysql_url=_env("MYSQL_URL", "").strip(),
            db_backend=_env("DB_BACKEND", "").strip().lower(),
            web_search_provider=_env("WEB_SEARCH_PROVIDER", "duckduckgo"),
            web_search_provider_chain=_env(
                "WEB_SEARCH_PROVIDER_CHAIN", "exa,searxng,duckduckgo"
            ),
            web_search_language=_env("WEB_SEARCH_LANGUAGE", "auto"),
            web_search_snippet_budget=int(_env("WEB_SEARCH_SNIPPET_BUDGET", "2200")),
            web_search_max_per_domain=int(_env("WEB_SEARCH_MAX_PER_DOMAIN", "2")),
            web_search_domain_rules=_env("WEB_SEARCH_DOMAIN_RULES", ""),
            tavily_api_key=_env("TAVILY_API_KEY", ""),
            exa_api_key=_env("EXA_API_KEY", ""),
            web_search_max_results=int(_env("WEB_SEARCH_MAX_RESULTS", "6")),
            searxng_base_url=_env("SEARXNG_BASE_URL", "http://127.0.0.1:8888"),
            searxng_engines=_env("SEARXNG_ENGINES", "google cse;bing"),
            agent_max_iterations=int(_env("AGENT_MAX_ITERATIONS", "20")),
            agent_max_failures=int(_env("AGENT_MAX_FAILURES", "3")),
            agent_task_max_iterations=int(_env("AGENT_TASK_MAX_ITERATIONS", "50")),
            agent_task_max_failures=int(_env("AGENT_TASK_MAX_FAILURES", "6")),
            task_mode_detect=_env("TASK_MODE_DETECT", "1") == "1",
            agent_recursion_limit=int(_env("AGENT_RECURSION_LIMIT", "110")),
            chat_temperature=float(_env("CHAT_TEMPERATURE", "0.6")),
            history_max_messages=int(_env("HISTORY_MAX_MESSAGES", "400")),
            agent_title_model=_env("AGENT_TITLE_MODEL", ""),
            agent_summary_model=_env("AGENT_SUMMARY_MODEL", ""),
            agent_suggestion_model=_env("AGENT_SUGGESTION_MODEL", ""),
            rag_rewrite_model=_env("RAG_REWRITE_MODEL", ""),
            kb_auto_meta_enabled=_env("KB_AUTO_META_ENABLED", "1") == "1",
            kb_auto_meta_model=_env("KB_AUTO_META_MODEL", ""),
            agent_tool_readback=_env("AGENT_TOOL_READBACK", "1") == "1",
            agent_answer_lint=_env("AGENT_ANSWER_LINT", "1") == "1",
            agent_tool_preflight=_env("AGENT_TOOL_PREFLIGHT", "1") == "1",
            agent_transfer_consent=_env("AGENT_TRANSFER_CONSENT", "1") == "1",
            summary_enabled=_env("SUMMARY_ENABLED", "1") == "1",
            summary_max_chars=int(_env("SUMMARY_MAX_CHARS", "800")),
            summary_max_chars_general=int(_env("SUMMARY_MAX_CHARS_GENERAL", "800")),
            summary_max_chars_knowledge=int(_env("SUMMARY_MAX_CHARS_KNOWLEDGE", "1000")),
            summary_max_chars_coding=int(_env("SUMMARY_MAX_CHARS_CODING", "1500")),
            summary_max_chars_writing=int(_env("SUMMARY_MAX_CHARS_WRITING", "1500")),
            summary_max_chars_translate=int(_env("SUMMARY_MAX_CHARS_TRANSLATE", "800")),
            summary_max_chars_learning=int(_env("SUMMARY_MAX_CHARS_LEARNING", "1000")),
            history_max_tokens=int(_env("HISTORY_MAX_TOKENS", "400000")),
            auto_compact_at_pct=int(_env("AUTO_COMPACT_AT_PCT", "90")),
            context_budget_override=int(_env("CONTEXT_BUDGET_OVERRIDE", "0")),
            history_budget_general=int(_env("HISTORY_BUDGET_GENERAL", "400000")),
            history_budget_knowledge=int(_env("HISTORY_BUDGET_KNOWLEDGE", "400000")),
            history_budget_coding=int(_env("HISTORY_BUDGET_CODING", "400000")),
            history_budget_writing=int(_env("HISTORY_BUDGET_WRITING", "400000")),
            history_budget_translate=int(_env("HISTORY_BUDGET_TRANSLATE", "64000")),
            history_budget_learning=int(_env("HISTORY_BUDGET_LEARNING", "400000")),
            model_context_window=int(_env("MODEL_CONTEXT_WINDOW", "0")),
            context_window_reserve=int(_env("CONTEXT_WINDOW_RESERVE", "64000")),
            crag_fallback_enabled=_env("CRAG_FALLBACK_ENABLED", "1") == "1",
            crag_min_score=float(_env("CRAG_MIN_SCORE", "0.45")),
            pdf_layout_enabled=_env("PDF_LAYOUT_ENABLED", "1") == "1",
            pdf_vision_ocr_enabled=_env("PDF_VISION_OCR_ENABLED", "0") == "1",
            pdf_vision_ocr_full=_env("PDF_VISION_OCR_FULL", "0") == "1",
            pdf_vision_ocr_max_pages=int(_env("PDF_VISION_OCR_MAX_PAGES", "20")),
            pdf_parse_workers=int(_env("PDF_PARSE_WORKERS", "0")),
            pdf_parse_backend=_env("PDF_PARSE_BACKEND", "auto"),
            paddle_ocr_url=_env("PADDLE_OCR_URL", "http://127.0.0.1:8090"),
            paddle_ocr_device=_env("PADDLE_OCR_DEVICE", "cpu"),
            paddle_ocr_start_mode=_env("PADDLE_OCR_START_MODE", "on_demand"),
            paddle_ocr_lazy_start=_env("PADDLE_OCR_LAZY_START", "1") == "1",
            paddle_ocr_prewarm_on_start=_env("PADDLE_OCR_PREWARM_ON_START", "0")
            == "1",
            paddle_ocr_idle_timeout_s=int(
                _env("PADDLE_OCR_IDLE_TIMEOUT_S", "600")
            ),
            paddle_ocr_pages_per_process=int(
                _env("PADDLE_OCR_PAGES_PER_PROCESS", "300")
            ),
            paddle_ocr_dpi=int(_env("PADDLE_OCR_DPI", "200")),
            paddle_ocr_timeout=int(_env("PADDLE_OCR_TIMEOUT", "120")),
            paddle_ocr_max_image_ocr=int(_env("PADDLE_OCR_MAX_IMAGE_OCR", "6")),
            paddle_ocr_confidence_min=float(
                _env("PADDLE_OCR_CONFIDENCE_MIN", "0.8")
            ),
            paddle_ocr_vlm_fallback=_env("PADDLE_OCR_VLM_FALLBACK", "0") == "1",
            gpu_model_idle_unload_minutes=int(
                _env("GPU_MODEL_IDLE_UNLOAD_MINUTES", "30")
            ),
            embedding_fp16=_env("EMBEDDING_FP16", "1") == "1",
            embed_batch_size=int(_env("EMBED_BATCH_SIZE", "128")),
            parent_chunk_size=int(_env("PARENT_CHUNK_SIZE", "600")),
            parent_max_chunk_size=int(_env("PARENT_MAX_CHUNK_SIZE", "900")),
            child_chunk_size=int(_env("CHILD_CHUNK_SIZE", "320")),
            child_overlap=int(_env("CHILD_OVERLAP", "64")),
            # 检索参数 env 覆盖（2026-09-11 加，供 A/B 实验免改代码；改后重启后端生效）
            recall_k=int(_env("RECALL_K", "60")),
            candidate_pool=int(_env("CANDIDATE_POOL", "32")),
            rerank_top_k=int(_env("RERANK_TOP_K", "6")),
            query_original_weight=float(_env("QUERY_ORIGINAL_WEIGHT", "1.0")),
            kb_chat_min_score=float(_env("KB_CHAT_MIN_SCORE", "0.2")),
            agent_kb_min_score=float(_env("AGENT_KB_MIN_SCORE", "0.15")),
            max_parents=int(_env("MAX_PARENTS", "10")),
            query_expansion_enabled=_env("QUERY_EXPANSION_ENABLED", "1") == "1",
            expansion_multi_query=_env("EXPANSION_MULTI_QUERY", "1") == "1",
            expansion_hyde=_env("EXPANSION_HYDE", "1") == "1",
            expansion_multi_turn=_env("EXPANSION_MULTI_TURN", "1") == "1",
            rewrite_variants=int(_env("REWRITE_VARIANTS", "3")),
            parent_child_enabled=_env("PARENT_CHILD_ENABLED", "1") == "1",
            max_concurrency=int(_env("MAX_CONCURRENCY", "4")),
            llm_max_concurrency=int(_env("LLM_MAX_CONCURRENCY", "8")),
            tracing_enabled=_env("TRACING_ENABLED", "1") == "1",
            prompt_versioning_enabled=_env("PROMPT_VERSIONING_ENABLED", "1") == "1",
            usd_cny_rate=float(_env("USD_CNY_RATE", "7.2")),
            advanced_tools_enabled=_env("ADVANCED_TOOLS_ENABLED", "1") == "1",
            knowledge_base_enabled=_env("KNOWLEDGE_BASE_ENABLED", "0") == "1",
            ocr_enabled=_env("OCR_ENABLED", "0") == "1",
            agent_subagents_enabled=_env("AGENT_SUBAGENTS_ENABLED", "1") == "1",
            agent_subagent_max_rounds=int(_env("AGENT_SUBAGENT_MAX_ROUNDS", "2")),
            agent_subagent_exec_max_rounds=int(
                _env("AGENT_SUBAGENT_EXEC_MAX_ROUNDS", "6")
            ),
            agent_subagent_max_llm_calls=int(
                _env("AGENT_SUBAGENT_MAX_LLM_CALLS", "24")
            ),
            agent_max_dispatch_rounds=int(
                _env("AGENT_MAX_DISPATCH_ROUNDS", "3")
            ),
            agent_search_max_calls=int(
                _env("AGENT_SEARCH_MAX_CALLS", "16")
            ),
            agent_task_search_max_calls=int(
                _env("AGENT_TASK_SEARCH_MAX_CALLS", "24")
            ),
            plan_mode_allowed=_env("PLAN_MODE_ALLOWED", "1") == "1",
            agent_llm_stall_timeout_s=float(
                _env("AGENT_LLM_STALL_TIMEOUT_S", "150")
            ),
            verify_command=_env("VERIFY_COMMAND", ""),
            verify_auto_detect=_env("VERIFY_AUTO_DETECT", "1") == "1",
            verify_max_retries=int(_env("VERIFY_MAX_RETRIES", "1")),
            tool_workspace=_env("TOOL_WORKSPACE", ""),
            command_allowlist=_env("COMMAND_ALLOWLIST", ""),
            command_timeout=int(_env("COMMAND_TIMEOUT", "60")),
            command_sandbox=_env("COMMAND_SANDBOX", "subprocess"),
            command_shell=_env("COMMAND_SHELL", "auto"),
            sandbox_image=_env("SANDBOX_IMAGE", "python:3.11-slim"),
            sandbox_workspace_readonly=_env("SANDBOX_WORKSPACE_READONLY", "0") == "1",
            tool_permission_mode=_env("TOOL_PERMISSION_MODE", "auto"),
            permission_timeout=int(_env("PERMISSION_TIMEOUT", "0")),
            permission_strict_mode=_env("PERMISSION_STRICT_MODE", "0") == "1",
            permission_classifier_enabled=_env("PERMISSION_CLASSIFIER_ENABLED", "1") == "1",
            permission_classifier_model=_env("PERMISSION_CLASSIFIER_MODEL", ""),
            skill_sandbox_enabled=_env("SKILL_SANDBOX_ENABLED", "0") == "1",
            reasoning_summary_enabled=_env("REASONING_SUMMARY_ENABLED", "0") == "1",
            project_memory_file=_env("PROJECT_MEMORY_FILE", ""),
            mcp_enabled=_env("MCP_ENABLED", "1") == "1",
            mcp_output_max_chars=int(_env("MCP_OUTPUT_MAX_CHARS", "2500")),
            trajectory_compress_enabled=_env("TRAJECTORY_COMPRESS_ENABLED", "0") == "1",
            next_suggestions_enabled=_env("NEXT_SUGGESTIONS_ENABLED", "1") == "1",
            next_suggestions_cache_minutes=int(
                _env("NEXT_SUGGESTIONS_CACHE_MINUTES", "30")
            ),
            checkpoint_keep_per_thread=int(_env("CHECKPOINT_KEEP_PER_THREAD", "20")),
            attachment_max_files=int(_env("ATTACHMENT_MAX_FILES", "5")),
            attachment_max_mb=int(_env("ATTACHMENT_MAX_MB", "20")),
            attachment_max_chars=int(_env("ATTACHMENT_MAX_CHARS", "30000")),
            attachment_total_chars=int(_env("ATTACHMENT_TOTAL_CHARS", "60000")),
            attachment_retention_hours=int(_env("ATTACHMENT_RETENTION_HOURS", "24")),
            retention_traces_days=int(_env("RETENTION_TRACES_DAYS", "30")),
            retention_ocr_cache_days=int(_env("RETENTION_OCR_CACHE_DAYS", "30")),
            retention_agent_runs_days=int(_env("RETENTION_AGENT_RUNS_DAYS", "90")),
            retention_conversations_days=int(_env("RETENTION_CONVERSATIONS_DAYS", "0")),
            cost_budget_monthly_cny=float(_env("COST_BUDGET_MONTHLY_CNY", "0")),
            cost_warn_ratio=float(_env("COST_WARN_RATIO", "0.8")),
            cost_guard_action=_env("COST_GUARD_ACTION", "warn").strip().lower(),
            cors_origins=origins,
            expose_docs=_env("EXPOSE_DOCS", "1") == "1",
            api_token=_env("ZHIWEN_API_TOKEN", "").strip(),
        )

    def ensure_dirs(self) -> None:
        """确保数据目录与本地账本目录存在。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.meta_dir.mkdir(parents=True, exist_ok=True)


_settings: Settings | None = None


def get_settings() -> Settings:
    """全局单例：整个应用共享同一份配置。"""
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings

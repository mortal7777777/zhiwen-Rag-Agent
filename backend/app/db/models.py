"""SQLAlchemy ORM 模型：会话、消息、提示词模板。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import relationship

from .database import Base


class Conversation(Base):
    """一次对话会话，对应前端左侧的会话列表项。"""

    __tablename__ = "conversations"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    title = Column(String(200), nullable=False, default="新对话")
    # 会话绑定的提示词模板（跟随会话持久化，切换会话自动恢复）
    template_id = Column(BigInteger, nullable=True)
    # 会话工作目录（CLI 启动目录）：文件/命令工具的工作根，跟随会话保存
    project_dir = Column(String(500), nullable=True)
    # 会话级自定义提示词（可选，优先级高于模板）
    system_prompt = Column(Text, nullable=True)
    # 早期对话滚动摘要（会话压缩后老消息的浓缩，仍保留原文供前端展示）
    summary = Column(Text, nullable=True)
    # 已纳入摘要的最大消息 id，避免重复总结
    summary_up_to_id = Column(BigInteger, default=0, nullable=False)
    # 会话首次运行时锁定的提示词 bundle（模板版本 + 各片段版本，JSON）
    prompt_bundle = Column(Text, nullable=True)
    prompt_bundle_hash = Column(String(64), nullable=True)
    prompt_locked_at = Column(DateTime, nullable=True)
    # 会话级 fork 来源（6.9）：从哪个会话的哪条消息分支出来；普通会话为 NULL。
    # 不建外键：源会话删除后仍保留溯源 id（前端按 id 查不到时显示"来源已删除"）。
    forked_from_conversation_id = Column(BigInteger, nullable=True)
    forked_from_message_id = Column(BigInteger, nullable=True)
    # 会话交接（2026-11-26）：父会话 + 任务链 + 回传。与 fork 共用 parent 字段，
    # 用 handoff_kind 区分；同样不建外键（父删子留，UI 显示来源已删除）。
    parent_conversation_id = Column(BigInteger, nullable=True)
    handoff_kind = Column(String(16), nullable=True)  # task | fork
    handoff_status = Column(String(16), nullable=True)  # queued/running/waiting_approval/...
    handoff_brief = Column(Text, nullable=True)
    handoff_recap = Column(Text, nullable=True)
    # 仅用于展示/遥测，不参与层级限制（用户确认不设深度上限）
    handoff_depth = Column(Integer, nullable=False, default=0, server_default="0")
    handoff_call_id = Column(String(64), nullable=True)
    handoff_run_id = Column(BigInteger, nullable=True)
    handoff_completed_at = Column(DateTime, nullable=True)
    handoff_collected_at = Column(DateTime, nullable=True)
    # 会话置顶（P3·2026-11-19）：置顶组排列表最前，组内仍按更新时间；
    # server_default 兼容迁移给存量行补 False
    pinned = Column(Boolean, nullable=False, default=False, server_default=false())
    # 会话归档（2026-12-18）：软隐藏、不删除，可恢复；归档列表单独查询
    archived = Column(Boolean, nullable=False, default=False, server_default=false())
    archived_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.now,
        onupdate=datetime.now,
        nullable=False,
    )

    messages = relationship(
        "Message",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.id",
    )


class Message(Base):
    """一条对话消息。tool_trace / sources 以 JSON 字符串存储。"""

    __tablename__ = "messages"

    # 与 Conversation.id 同样的 sqlite 变体：BIGINT 主键在 SQLite 下不会自增
    # （测试用内存库 create_all 建表，MySQL 侧仍是 BIGINT 不变）
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    conversation_id = Column(
        BigInteger,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(String(20), nullable=False)  # user | assistant
    content = Column(Text, nullable=False)
    tool_trace = Column(Text, nullable=True)  # JSON 数组：工具调用过程
    sources = Column(Text, nullable=True)     # JSON 数组：知识库引用
    created_at = Column(DateTime, default=datetime.now, nullable=False, index=True)

    conversation = relationship("Conversation", back_populates="messages")


class DocumentMeta(Base):
    """知识库文档的自定义元数据：分类 / 标签 / 备注（按相对路径唯一）。

    分类由用户在知识库管理页维护，用于前端筛选与后续定向检索；
    文档本体仍在 data/ 目录，删除文档时对应元数据残留无害（按需清理）。
    """

    __tablename__ = "document_meta"

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    relative_path = Column(String(500), nullable=False, unique=True, index=True)
    category = Column(String(100), default="", nullable=False)
    tags = Column(String(500), default="", nullable=False)
    notes = Column(Text, nullable=True)
    # AI 元数据（2026-12-09）：与人工 category/tags/notes 分字段，
    # 重生成只覆盖 AI 字段，绝不覆盖人工校正。
    description = Column(Text, nullable=True)  # 一句话简介（约 60 字）
    auto_tags = Column(String(500), nullable=True)  # AI 标签，逗号串
    ai_category = Column(String(100), nullable=True)  # 模型选择/建议的分类
    ai_status = Column(String(16), nullable=True)  # ""=从未生成 / ok / error
    ai_error = Column(String(500), nullable=True)
    ai_model = Column(String(120), nullable=True)
    ai_updated_at = Column(DateTime, nullable=True)
    updated_at = Column(
        DateTime, default=datetime.now, onupdate=datetime.now, nullable=False
    )


class DocumentVersion(Base):
    """文档历史版本（只存归档行；当前版本 = data/ 里的文件本身）。

    归档文件落盘位置：{data_dir.parent}/data_versions/{doc_relative_path}/{file_name}。
    版本号是标识、当前/归档是状态（当前版本不一定是最大号）。
    """

    __tablename__ = "document_versions"

    # 与 Conversation.id 同样的 sqlite 变体：BIGINT 主键在 SQLite 下不会自增
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    doc_relative_path = Column(String(500), nullable=False, index=True)
    version_no = Column(String(50), nullable=False)
    file_name = Column(String(255), nullable=False)
    original_name = Column(String(255), nullable=False)
    note = Column(Text, nullable=True)
    size = Column(BigInteger, default=0, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    __table_args__ = (
        UniqueConstraint("doc_relative_path", "version_no", name="uq_doc_version"),
    )


class AgentRun(Base):
    """Agent 决策运行记录：问题、计划、工具轨迹（含耗时）、状态、延迟。"""

    __tablename__ = "agent_runs"

    # SQLite 下 BIGINT 主键不会自增（NOT NULL constraint failed: agent_runs.id）
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    conversation_id = Column(BigInteger, nullable=True, index=True)
    question = Column(Text, nullable=False)
    plan = Column(Text, nullable=True)          # JSON 数组
    tool_trace = Column(Text, nullable=True)    # JSON 数组（含 duration_ms）
    answer_len = Column(Integer, default=0, nullable=False)
    latency_ms = Column(Integer, default=0, nullable=False)
    status = Column(String(20), default="ok", nullable=False)  # ok | error | stopped
    error = Column(Text, nullable=True)
    token_usage = Column(Text, nullable=True)   # JSON
    # 对应的助手消息（2026-12-18）：每轮用量折叠行 / 质量反馈回放用
    message_id = Column(BigInteger, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False, index=True)


class MessageFeedback(Base):
    """回答质量反馈（2026-12-18）：每条助手消息一条，rating=1 👍 / -1 👎。"""

    __tablename__ = "message_feedback"

    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    conversation_id = Column(BigInteger, nullable=False, index=True)
    message_id = Column(BigInteger, nullable=False, unique=True, index=True)
    run_id = Column(BigInteger, nullable=True)
    rating = Column(Integer, nullable=False, default=1)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.now,
        onupdate=datetime.now,
        nullable=False,
    )


class SessionProcess(Base):
    """会话级进程登记（桌面本地终端 + 后端 bash_background 后台任务）。

    唯一事实来源；输出正文不落库（log_path 指向 meta_dir 下的日志文件，
    读取时只取尾部拼进 D 块通知）。notify_status 控制是否回传模型：
    none（不通知）/ pending（待注入）/ delivered（已注入或已被模型读到）/ dismissed。
    """

    __tablename__ = "session_processes"

    id = Column(String(64), primary_key=True)
    conv_id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind = Column(String(16), nullable=False, default="terminal")  # terminal | bash_bg
    origin = Column(String(16), nullable=False, default="manual")  # manual | assistant
    command = Column(Text, nullable=False)
    cwd = Column(String(1000), nullable=True)
    pid = Column(Integer, nullable=True)
    # running | exited | failed | killed | timeout | interrupted
    status = Column(String(16), nullable=False, default="running", index=True)
    exit_code = Column(Integer, nullable=True)
    reason = Column(String(32), nullable=True)
    error = Column(Text, nullable=True)
    log_path = Column(String(1000), nullable=True)
    output_bytes = Column(Integer, nullable=False, default=0, server_default="0")
    owner_instance = Column(String(64), nullable=True)
    tab_id = Column(String(64), nullable=True)
    started_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.now, onupdate=datetime.now, nullable=False
    )
    finished_at = Column(DateTime, nullable=True)
    notify_status = Column(
        String(16), nullable=False, default="none", server_default="none"
    )
    notified_at = Column(DateTime, nullable=True)
    meta = Column(Text, nullable=True)  # JSON：max_seconds/signal/duration_ms/truncated 等

    __table_args__ = (
        Index("ix_session_processes_conv_status", "conv_id", "status"),
        Index("ix_session_processes_notify", "notify_status", "conv_id"),
        Index("ix_session_processes_kind_owner", "kind", "owner_instance", "status"),
    )


class PromptTemplate(Base):
    """预设/自定义提示词模板。is_system=True 为内置模板，只读。"""

    __tablename__ = "prompt_templates"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    description = Column(String(255), default="")
    category = Column(String(50), default="general")
    content = Column(Text, nullable=False)
    is_system = Column(Boolean, default=False, nullable=False)
    # 系统模板稳定标识（如 general/coding/default）；用户模板为 NULL
    system_key = Column(String(100), nullable=True)
    archived = Column(Boolean, default=False, nullable=False)
    draft_content = Column(Text, nullable=True)
    draft_note = Column(Text, default="")
    draft_updated_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.now,
        onupdate=datetime.now,
        nullable=False,
    )
    __table_args__ = (
        UniqueConstraint("system_key", name="uq_prompt_templates_system_key"),
    )


class PromptTemplateVersion(Base):
    """提示词模板的不可变历史版本（最新版本 = prompt_templates.content）。"""

    __tablename__ = "prompt_template_versions"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    template_id = Column(
        BigInteger,
        ForeignKey("prompt_templates.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_no = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    content_hash = Column(String(64), nullable=False)
    note = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    __table_args__ = (
        UniqueConstraint(
            "template_id", "version_no", name="uq_prompt_template_version"
        ),
    )


class PromptFragment(Base):
    """系统提示词中的固定片段（工具规则/计划模式/todos/技能/KB 清单）。"""

    __tablename__ = "prompt_fragments"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    key = Column(String(100), nullable=False, unique=True, index=True)
    title = Column(String(200), default="")
    description = Column(String(255), default="")
    scope = Column(String(20), default="static")  # static | dynamic
    editable = Column(Boolean, default=True, nullable=False)
    is_customized = Column(Boolean, default=False, nullable=False)
    # 用户上次编辑时对应的代码默认哈希；用于发现“默认已升级”
    base_default_hash = Column(String(64), nullable=True)
    draft_content = Column(Text, nullable=True)
    draft_note = Column(Text, default="")
    draft_updated_at = Column(DateTime, nullable=True)
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.now,
        onupdate=datetime.now,
        nullable=False,
    )


class PromptFragmentVersion(Base):
    """提示词片段的不可变历史版本（最新版本 = prompt_fragments.content）。"""

    __tablename__ = "prompt_fragment_versions"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    fragment_id = Column(
        BigInteger,
        ForeignKey("prompt_fragments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_no = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    content_hash = Column(String(64), nullable=False)
    note = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    __table_args__ = (
        UniqueConstraint(
            "fragment_id", "version_no", name="uq_prompt_fragment_version"
        ),
    )


class PromptTrial(Base):
    """提示词 A/B 试跑或轻量评测记录。"""

    __tablename__ = "prompt_trials"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    kind = Column(String(20), default="ab", nullable=False)  # ab | eval
    template_id = Column(
        BigInteger,
        ForeignKey("prompt_templates.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    version_a_id = Column(BigInteger, nullable=True)
    version_b_id = Column(BigInteger, nullable=True)
    question = Column(Text, default="")
    status = Column(String(20), default="done", nullable=False)
    result = Column(Text, nullable=True)  # JSON
    error = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False, index=True)


class Memory(Base):
    """长期事实记忆：从对话中提取的用户偏好、背景、项目、决定等。

    category: profile(用户画像) / preference(喜好偏好) / project(工作项目)
              / decision(重要决定) / lesson(教训与应对) / other(其他)
    status:   active(生效) / archived(已归档，被新事实覆盖或过时)

    时间字段语义（2026-09-30 修正，此前三者混淆导致冲突判定失效）：
    - created_at：事实**首次入库**时间（语句发生的近似时间，用于判定新旧与
      "最近的事实"排序）；
    - updated_at：**内容/分类被编辑或合并**的时间——命中计数累加、归档/恢复等
      管理动作都不刷新（不要用 onupdate，否则召回也会刷新它）；
    - last_hit_at：最后一次被注入上下文的时间（仅观测/面板展示——**不作归档依据**，
      归档只允许"被合并的重复项"与"被新事实明确覆盖的旧项"，见 consolidate_memories）。
    """

    __tablename__ = "memories"

    # with_variant：SQLite 只有 INTEGER PRIMARY KEY 才自增（测试/空库初始化用），
    # MySQL 仍编译为 BIGINT，无迁移影响
    id = Column(
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    content = Column(Text, nullable=False)
    category = Column(String(50), default="other", nullable=False)
    status = Column(String(20), default="active", nullable=False)
    source_conversation_id = Column(BigInteger, nullable=True)
    # 被注入上下文的累计次数与最后一次时间：仅供观测与面板展示。
    # 注意：命中次数**不作为整合归档依据**（2026-09-30 收紧：旧记忆可能只是还没被召回）
    hit_count = Column(Integer, default=0, nullable=False)
    last_hit_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    # 注意：不带 onupdate。内容变更由 repository.update_memory 显式写入，
    # 命中计数（bump_memory_hits）不得改写它。
    updated_at = Column(
        DateTime,
        default=datetime.now,
        nullable=False,
    )


class AppMeta(Base):
    """应用级键值元数据（如记忆上次整合时间、用户画像摘要）。"""

    __tablename__ = "app_meta"

    key = Column(String(100), primary_key=True)
    value = Column(Text, nullable=True)
    updated_at = Column(
        DateTime,
        default=datetime.now,
        onupdate=datetime.now,
        nullable=False,
    )


class AgentType(Base):
    """子代理类型注册表（2026-11-21，Phase A 6.1）。

    mode 仍只允许 research/explore/review/execute（决定只读语义与工具大类）；
    system_prompt 是追加在 SUBAGENT_BASE_PROMPT 之后的模式段；tools 为空表示
    用该 mode 的默认工具集，非空时只能是 mode 工具集的子集（收窄不扩权）。
    model_* / thinking / llm_budget 为空表示继承主模型与全局预算。
    """

    __tablename__ = "agent_types"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    key = Column(String(64), nullable=False, unique=True, index=True)
    name = Column(String(100), nullable=False)
    description = Column(String(255), default="")
    mode = Column(String(20), default="research", nullable=False)
    system_prompt = Column(Text, default="")
    tools = Column(Text, default="[]")  # JSON 数组
    max_rounds = Column(Integer, nullable=True)
    model_provider_id = Column(String(100), default="")
    model = Column(String(200), default="")
    thinking = Column(String(20), default="inherit")  # inherit | on | off
    llm_budget = Column(Integer, nullable=True)
    read_only = Column(Boolean, default=True, nullable=False)
    enabled = Column(Boolean, default=True, nullable=False)
    version = Column(Integer, default=1, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(
        DateTime,
        default=datetime.now,
        onupdate=datetime.now,
        nullable=False,
    )


# ============================================================
# 认知库与学习闭环 V2（2026-12-25）：DB 只放学习台账/审计与实践账本
# 正文唯一正本在文件（rag_knowledge_base/data/cognition/），这里不存第二份正文。
# ============================================================


class LearningRecord(Base):
    """一次学习任务/提议（反馈、追问回答、兜底复盘、工具提议）。"""

    __tablename__ = "learning_records"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    conversation_id = Column(BigInteger, nullable=False, index=True)
    message_id = Column(BigInteger, nullable=True, index=True)
    feedback_id = Column(BigInteger, nullable=True)
    # tool / feedback / feedback_answer / review / manual
    trigger = Column(String(24), nullable=False, default="feedback")
    # pending / running / asked / applied / noop / failed / cancelled / expired
    status = Column(String(16), nullable=False, default="pending", index=True)
    # 反馈幂等键：sha1(f"{message_id}|{rating}|{normalized_reason}")；其他为 NULL
    idem_key = Column(String(64), nullable=True, unique=True)
    input_payload = Column(Text, nullable=True)  # JSON：工具提议候选字段
    question = Column(String(1000), nullable=True)
    answer = Column(Text, nullable=True)
    summary = Column(Text, nullable=True)
    skip_reason = Column(Text, nullable=True)
    # 不可变反馈字段（N3/P0-3）：feedback 行被改/删也能还原评分与原因
    rating = Column(Integer, nullable=True)
    reason = Column(String(500), nullable=True)
    epoch = Column(Integer, nullable=False, default=1, server_default="1")
    attempt_count = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(String(500), nullable=True)
    cooldown_until = Column(DateTime, nullable=True)
    practice_event_ids = Column(Text, nullable=True)  # JSON int list
    # P2-13：学习调用观测指标（LLM 调用耗时毫秒 / tokens，可空）
    llm_ms = Column(Integer, nullable=True)
    llm_tokens = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False, index=True)
    updated_at = Column(
        DateTime, default=datetime.now, onupdate=datetime.now, nullable=False
    )
    finished_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_learning_records_conv_status", "conversation_id", "status"),
        Index("ix_learning_records_conv_message", "conversation_id", "message_id"),
    )


class LearningAction(Base):
    """单个落地动作的审计与 before_snapshot（撤销依据）。"""

    __tablename__ = "learning_actions"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    record_id = Column(BigInteger, nullable=True, index=True)
    # learning（用户学习）/ digest（技能消化审计，N5/D14）/ migration / manual
    trigger = Column(String(16), nullable=False, default="learning", server_default="learning")
    conversation_id = Column(BigInteger, nullable=True, index=True)
    action_type = Column(String(32), nullable=False)
    # proposed / applying / applied / reverted / cancelled / failed / partial
    status = Column(String(16), nullable=False, default="proposed", index=True)
    target_id = Column(String(100), nullable=True, index=True)
    payload_after = Column(Text, nullable=True)  # JSON
    before_snapshot = Column(Text, nullable=True)  # JSON：文件 before/after 全文与 hash 等
    error = Column(String(500), nullable=True)
    reason = Column(String(500), nullable=True)
    orphaned_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False, index=True)
    applied_at = Column(DateTime, nullable=True)
    reverted_at = Column(DateTime, nullable=True)

    __table_args__ = (Index("ix_learning_actions_record", "record_id"),)


class ConversationLearningState(Base):
    """会话学习台账（确定性，无 LLM；未完成 record 以 learning_records 为单一来源）。"""

    __tablename__ = "conversation_learning_state"

    conversation_id = Column(BigInteger, primary_key=True, autoincrement=False)
    last_message_id = Column(BigInteger, nullable=True)
    last_activity_at = Column(DateTime, nullable=True)
    last_reviewed_message_id = Column(BigInteger, nullable=False, default=0, server_default="0")
    last_reviewed_at = Column(DateTime, nullable=True)
    last_learned_at = Column(DateTime, nullable=True)
    last_failure_at = Column(DateTime, nullable=True)
    failure_count = Column(Integer, nullable=False, default=0, server_default="0")
    updated_at = Column(
        DateTime, default=datetime.now, onupdate=datetime.now, nullable=False
    )


class PracticeEvent(Base):
    """实践结果账本（N9）：finalize 幂等落账（按 run_id），不调用模型。

    signals 只存结构化计数（todos 完成比/工具错误/验证结果/反馈等），不存
    模型原始长文/工具全文/密钥；保留期随 learning_retention_days（N14）。
    """

    __tablename__ = "practice_events"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    conversation_id = Column(BigInteger, nullable=True, index=True)
    run_id = Column(BigInteger, nullable=True, unique=True)
    ts = Column(DateTime, default=datetime.now, nullable=False, index=True)
    task_class = Column(String(64), nullable=False, default="")
    scope = Column(String(120), nullable=False, default="global")
    # ok / partial / failed / cancelled
    outcome = Column(String(16), nullable=False, default="ok")
    # none / environment / condition / principle（仅 principle 计入 challenge）
    failure_kind = Column(String(16), nullable=False, default="none", server_default="none")
    signals = Column(Text, nullable=True)  # JSON
    injected_ids = Column(Text, nullable=True)  # JSON list[str]
    read_ids = Column(Text, nullable=True)
    applied_ids = Column(Text, nullable=True)
    ref_ids = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

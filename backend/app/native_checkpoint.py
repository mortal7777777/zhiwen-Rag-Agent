"""LangGraph 原生 checkpointer（SqliteSaver + 安全序列化）。

用途：
- 每个 superstep 自动保存快照（时间旅行/审计）；
- 与自写 checkpoint.py 互补：自写快照负责跨轮中断恢复，原生 saver 负责
  “查看任意历史快照”的审计能力；
- 序列化时把 Session/EventBus/线程/工具等不可序列化对象替换为占位符，
  LangChain 消息与业务字段（todos/plan/sources/tool_trace）正常保留。
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver

logger = logging.getLogger(__name__)

_SENTINEL = "__unserializable__"


def _sanitize(obj):
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, BaseMessage):
        return obj  # jsonplus 原生支持 LangChain 消息
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, tuple):
        return [_sanitize(x) for x in obj]
    if isinstance(obj, list):
        return [_sanitize(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _sanitize(v) for k, v in obj.items()}
    return {_SENTINEL: type(obj).__name__}


class SafeJsonPlusSerializer(JsonPlusSerializer):
    """jsonplus 序列化前先替换不可序列化对象，避免整个 checkpoint 保存失败。

    注意顺序：**先走原生 jsonplus**（它认识 LangChain 消息、langgraph 的
    Interrupt/Send 等类型），只有原生失败才做占位替换。早期实现无条件先
    _sanitize，把 Interrupt 也换成了 {"__unserializable__": "Interrupt"}——
    挂起后恢复时框架读 pending 写的 Interrupt.id 直接 AttributeError
    （2026-09-29 实测）。
    """

    def dumps_typed(self, obj):
        try:
            return super().dumps_typed(obj)
        except Exception:
            return super().dumps_typed(_sanitize(obj))

    def loads_typed(self, data):
        return super().loads_typed(data)


@contextmanager
def _saver_lock(saver):
    """借用 SqliteSaver 的内部锁串行化裸 conn 操作（Celery 风格单连接）。"""
    lock = getattr(saver, "lock", None)
    if lock is None:
        yield
        return
    with lock:
        yield


def build_saver(meta_dir: Path):
    """创建 SqliteSaver（同步）；返回 (saver, connection)。"""
    meta_dir = Path(meta_dir)
    meta_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(meta_dir / "checkpoints.sqlite"), check_same_thread=False)
    # 并行 Send 分支与多会话共用这一条连接：WAL 降低读写互相阻塞，
    # busy_timeout 避免瞬时写冲突直接抛 database is locked。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=5000")
    saver = SqliteSaver(conn, serde=SafeJsonPlusSerializer())
    saver.setup()
    return saver, conn


def _prune_thread_locked(conn, thread_id: str, keep: int) -> int:
    """调用方必须持有 saver.lock。"""
    rows = conn.execute(
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id = ? "
        "ORDER BY checkpoint_id DESC LIMIT -1 OFFSET ?",
        (thread_id, keep),
    ).fetchall()
    stale = [r[0] for r in rows]
    if not stale:
        return 0
    conn.executemany(
        "DELETE FROM writes WHERE thread_id = ? AND checkpoint_id = ?",
        [(thread_id, cid) for cid in stale],
    )
    conn.executemany(
        "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_id = ?",
        [(thread_id, cid) for cid in stale],
    )
    conn.commit()
    return len(stale)


def prune_thread(saver, thread_id: str, keep: int = 20) -> int:
    """裁剪某线程的旧检查点：只保留最近 keep 个快照（连同其写入）。

    原生 saver 每个 superstep 存一条含完整 messages 的快照，长会话会让
    checkpoints.sqlite 单调增长（实测 700MB+）。收尾（finalize）后调用；
    此时线程已无未完成任务，裁剪不会碰到挂起/中断中的状态。
    删除的行不回收磁盘空间（需要 VACUUM，见 prune_all）。
    """
    conn = getattr(saver, "conn", None)
    if conn is None or keep <= 0:
        return 0
    try:
        with _saver_lock(saver):
            return _prune_thread_locked(conn, thread_id, keep)
    except Exception as exc:
        logger.warning("裁剪检查点失败（thread=%s）：%s", thread_id, exc)
        return 0


def prune_all(saver, keep: int = 20) -> dict:
    """全库裁剪：每个线程保留最近 keep 条（维护脚本用）。"""
    conn = getattr(saver, "conn", None)
    if conn is None:
        return {"threads": 0, "deleted": 0}
    # 整段持锁：批量维护时不能与在线 put/get 交错（锁不可重入，
    # 因此这里直接调用不加锁的 _prune_thread_locked）。
    with _saver_lock(saver):
        threads = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT thread_id FROM checkpoints"
            ).fetchall()
        ]
        deleted = 0
        for tid in threads:
            deleted += _prune_thread_locked(conn, tid, keep)
    return {"threads": len(threads), "deleted": deleted}


def vacuum(saver) -> None:
    """回收 sqlite 空间：删除大量行后文件不会自动缩小。"""
    conn = getattr(saver, "conn", None)
    if conn is None:
        return
    try:
        with _saver_lock(saver):
            conn.execute("VACUUM")
    except Exception as exc:
        logger.warning("VACUUM 失败：%s", exc)


def _content_text_and_images(content) -> tuple[str, list[str]]:
    """从消息 content 提取纯文本与 image_url 列表（多模态块列表兼容）。"""
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        return str(content), []
    texts: list[str] = []
    images: list[str] = []
    for block in content:
        if isinstance(block, dict):
            kind = str(block.get("type") or "")
            if kind == "text":
                texts.append(str(block.get("text") or ""))
            elif kind == "image_url":
                img = block.get("image_url")
                url = img.get("url") if isinstance(img, dict) else img
                if isinstance(url, str) and url:
                    images.append(url)
        elif isinstance(block, str):
            texts.append(block)
    return "\n".join(t for t in texts if t), images


def messages_to_history_rows(messages: list, *, image_persister=None) -> list[dict]:
    """把快照消息转成可写回数据库的历史行（含工具轮/D 块/思考块，缓存前缀保真）。

    - SystemMessage -> role='system'（D 块/轮内提示；丢失会破坏前缀与指令语义）；
    - HumanMessage -> role='user'：多模态 content 取 text 块为正文，图片 URL 经
      `image_persister` 落盘引用记入 tool_trace（不把 base64 写进库）；知识库
      视觉占位消息写成 system 行标记（由 agent 节点按路径展开）；
    - 工具轮 AIMessage（带 tool_calls）-> role='assistant'，
      content 为 {"__tool_calls__": [...]} 标记 JSON（含 __reasoning__ /
      __thinking__）；
    - ToolMessage -> role='tool'，tool_trace 存配对元数据；
    - 与 agent.utils._rows_to_history 的格式互逆。
    """
    import json as _json

    from .agent.user_images import (
        KB_VISION_PATHS_KEY,
        USER_IMAGE_META_KEY,
        kb_vision_marker_json,
    )

    rows: list[dict] = []
    for m in messages or []:
        if isinstance(m, HumanMessage):
            paths = (getattr(m, "additional_kwargs", None) or {}).get(
                KB_VISION_PATHS_KEY
            )
            if isinstance(paths, list) and paths:
                text, _ = _content_text_and_images(m.content)
                rows.append(
                    {
                        "role": "system",
                        "content": kb_vision_marker_json(
                            text, [str(p) for p in paths]
                        ),
                    }
                )
                continue
            content, images = _content_text_and_images(m.content)
            if not content.strip():
                continue
            row: dict = {"role": "user", "content": content}
            if images and image_persister is not None:
                try:
                    refs = image_persister(images)
                except Exception:  # noqa: BLE001 - 图片落盘失败只丢图片引用
                    refs = None
                if refs:
                    row["tool_trace"] = [{USER_IMAGE_META_KEY: list(refs)}]
            rows.append(row)
        elif isinstance(m, SystemMessage):
            content = m.content
            if not isinstance(content, str):
                content = _content_text_and_images(content)[0]
            if content.strip():
                rows.append({"role": "system", "content": content})
        elif isinstance(m, AIMessage):
            calls = list(getattr(m, "tool_calls", None) or [])
            if calls:
                marker = {"__tool_calls__": calls}
                # 无条件写入（含空串）：工具轮消息必须回传 reasoning_content
                reasoning = (getattr(m, "additional_kwargs", {}) or {}).get(
                    "reasoning_content"
                )
                marker["__reasoning__"] = (
                    reasoning if reasoning is not None else ""
                )
                # Anthropic 格式思考块（含 signature）必须一并保留，否则下一轮 400
                thinking = (getattr(m, "additional_kwargs", {}) or {}).get(
                    "anthropic_thinking"
                )
                if thinking:
                    marker["__thinking__"] = list(thinking)
                rows.append(
                    {
                        "role": "assistant",
                        "content": _json.dumps(marker, ensure_ascii=False),
                    }
                )
                continue
            content, _ = _content_text_and_images(m.content)
            if content.strip():
                rows.append({"role": "assistant", "content": content})
        elif isinstance(m, ToolMessage):
            content = m.content
            if not isinstance(content, str):
                content = str(content)
            rows.append(
                {
                    "role": "tool",
                    "content": content,
                    "tool_trace": [
                        {
                            "tool_call_id": m.tool_call_id or "",
                            "name": m.name or "",
                        }
                    ],
                }
            )
    return rows

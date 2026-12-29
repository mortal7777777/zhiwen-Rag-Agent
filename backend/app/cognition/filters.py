"""认知库技能启用过滤辅助（停用语义 C）。

``enabled_skill_keys()`` 返回按 ``norm_name`` 归一后的启用技能 key 集合：

- ``None``：偏好**未知**（DB 未就绪 / 读取失败 / JSON 损坏 / 结构非法）→
  调用方**不过滤**（失败开放），同时记告警日志；
- 空集合：明确没有任何启用技能；
- 非空集合：``custom=true`` 用自定义 enabled（+ ALWAYS_ENABLED 未被 hidden 的
  内置模板）；``custom=false`` / 无记录 → ``DEFAULT_ENABLED ∪ ALWAYS_ENABLED``。

禁止直接用 ``load_prefs()`` 做过滤判定：它吞异常并回退 ``DEFAULT_ENABLED``
（且冷缓存 `load_prefs(None)` 也返回默认集），会把「DB 读取失败」误当成
「只启用默认技能」，反而隐藏大量已启用 digest。
"""

from __future__ import annotations

import json
import logging

from ..db import database as dbm
from ..skills.prefs import ALWAYS_ENABLED, DEFAULT_ENABLED
from .schema import norm_name

logger = logging.getLogger(__name__)


def _normalize_keys(names) -> set[str]:
    out: set[str] = set()
    for name in names or ():
        key = norm_name(str(name or ""))
        if key:
            out.add(key)
    return out


def _default_enabled_keys() -> set[str]:
    return _normalize_keys(DEFAULT_ENABLED | ALWAYS_ENABLED)


def enabled_skill_keys(db=None) -> set[str] | None:
    """读取当前启用技能 key 集合；未知时返回 ``None``（调用方不过滤）。

    ``db`` 可由调用方传入（测试/已有请求会话）；不传时用短会话直接读
    ``app_meta['skill_prefs']``，不经过 ``load_prefs`` 的进程缓存/回退逻辑。
    """
    session = db
    opened = False
    if session is None:
        if not bool(getattr(dbm, "db_ready", False)) or dbm.SessionLocal is None:
            logger.warning("技能偏好未知（数据库未就绪），跳过启用技能过滤")
            return None
        try:
            session = dbm.SessionLocal()
            opened = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("技能偏好未知（打开数据库会话失败：%s），跳过启用技能过滤", exc)
            return None
    try:
        from ..db import repository as repo

        raw = repo.get_meta(session, "skill_prefs")
    except Exception as exc:  # noqa: BLE001
        logger.warning("技能偏好读取失败（%s），跳过启用技能过滤", exc)
        return None
    finally:
        if opened and session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
    if not raw:
        return _default_enabled_keys()
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.warning("技能偏好 JSON 解析失败（%s），跳过启用技能过滤", exc)
        return None
    if not isinstance(parsed, dict):
        logger.warning("技能偏好结构非法（非对象），跳过启用技能过滤")
        return None
    if not parsed.get("custom"):
        return _default_enabled_keys()
    enabled = parsed.get("enabled", [])
    hidden = parsed.get("hidden", [])
    if not isinstance(enabled, list) or not isinstance(hidden, list):
        logger.warning("技能偏好结构非法（enabled/hidden 非列表），跳过启用技能过滤")
        return None
    hidden_keys = _normalize_keys(hidden)
    keys = _normalize_keys(enabled)
    keys |= _normalize_keys(ALWAYS_ENABLED) - hidden_keys
    return keys

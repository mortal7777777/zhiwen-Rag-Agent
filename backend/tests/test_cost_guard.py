"""成本护栏：当月估算聚合与预算状态（SQLite，不依赖 MySQL/网络）。"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import cost
from app.api.runs import _estimate_cost
from app.db.models import AgentRun, Base


def _session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def _run(db, run_id: int, created_at: datetime, **usage) -> None:
    payload = {"model": "deepseek-v4-flash", **usage}
    db.add(
        AgentRun(
            id=run_id,
            question="q",
            created_at=created_at,
            token_usage=json.dumps(payload),
        )
    )
    db.commit()


def _budget(monkeypatch, **values) -> None:
    monkeypatch.setattr(
        cost, "effective_or", lambda settings, key, fallback: values.get(key, fallback)
    )


def test_month_spend_only_counts_current_month(monkeypatch):
    db = _session()
    now = datetime(2026, 11, 25, 12, 0, 0)
    _run(db, 1, now.replace(day=2), prompt_cache_miss_tokens=1_000_000, completion_tokens=500_000)
    _run(db, 2, now.replace(month=10, day=20), prompt_cache_miss_tokens=9_000_000)
    settings = SimpleNamespace(usd_cny_rate=7.2)

    spent = cost.month_spend_cny(db, settings, now=now)
    expected = _estimate_cost(
        1_000_000, 0, 500_000, "deepseek-v4-flash", now.replace(day=2), 7.2
    )
    assert abs(spent - expected) < 1e-9
    db.close()


def test_budget_status_levels_and_block(monkeypatch):
    db = _session()
    now = datetime(2026, 11, 25, 12, 0, 0)
    _run(db, 1, now.replace(day=2), prompt_cache_miss_tokens=1_000_000, completion_tokens=1_000_000)
    settings = SimpleNamespace(usd_cny_rate=7.2)
    spent = cost.month_spend_cny(db, settings, now=now)

    _budget(
        monkeypatch,
        cost_budget_monthly_cny=0,
    )
    off = cost.budget_status(settings, db, now=now)
    assert off["enabled"] is False and off["level"] == "off"

    _budget(
        monkeypatch,
        cost_budget_monthly_cny=spent * 2,
        cost_warn_ratio=0.8,
        cost_guard_action="block",
    )
    ok = cost.budget_status(settings, db, now=now)
    assert ok["level"] == "ok" and ok["blocked"] is False
    assert abs(ok["ratio"] - 0.5) < 1e-3

    _budget(
        monkeypatch,
        cost_budget_monthly_cny=spent,
        cost_warn_ratio=0.8,
        cost_guard_action="block",
    )
    blocked = cost.budget_status(settings, db, now=now)
    assert blocked["level"] == "over" and blocked["blocked"] is True
    detail = cost.block_message(blocked)
    assert detail["code"] == "cost_budget_exceeded"
    assert blocked["month"] == "2026-11"

    _budget(
        monkeypatch,
        cost_budget_monthly_cny=spent,
        cost_warn_ratio=0.8,
        cost_guard_action="warn",
    )
    warned = cost.budget_status(settings, db, now=now)
    assert warned["level"] == "over" and warned["blocked"] is False
    db.close()


def test_budget_status_without_db_reports_unknown(monkeypatch):
    _budget(monkeypatch, cost_budget_monthly_cny=100)
    status = cost.budget_status(SimpleNamespace(usd_cny_rate=7.2), None)
    assert status["enabled"] is True
    assert status["level"] == "unknown"
    assert status["blocked"] is False

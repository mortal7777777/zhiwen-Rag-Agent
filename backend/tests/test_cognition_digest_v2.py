"""B2 schema v2：digest 结构化字段为唯一来源、字段上限、memory_read 拼装与检索兼容。"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import runtime_config
from app.agent.tools import memory as memory_mod
from app.cognition import schema
from app.cognition.digest import SkillDigestService
from app.cognition.render import METHODS_BRIEF_LIMIT, brief_text, render_methods_text
from app.cognition.search import search_nodes
from app.cognition.store import CognitionStore
from app.db import models  # noqa: F401
from app.db.database import Base


def _settings(tmp_path):
    return SimpleNamespace(
        data_dir=str(tmp_path / "data"),
        meta_dir=str(tmp_path / "meta"),
        cognition_enabled=True,
        learning_enabled=True,
        learning_auto_save_memory=True,
        learning_auto_enable_skills=True,
        learning_auto_save_knowledge=False,
        learning_review_days=180,
        learning_preference_review_days=365,
    )


def _digest_fields(**overrides) -> dict:
    data = {
        "id": "digest-abc12345",
        "type": "skill_digest",
        "title": "演示技能",
        "content": "优化前先做基线测量。",
        "scope": "global",
        "status": "active",
        "provenance": "external",
        "origin": "codex",
        "confidence": 0.8,
        "context": "性能优化",
        "skill_name": "alpha",
        "skill_source": "codex",
        "skill_slug": "alpha",
        "summary": "先测量再优化",
        "digest_version": 1,
    }
    data.update(overrides)
    return data


def test_schema_version_normalize_defaults_and_canonical():
    v1 = schema.normalize_node(_digest_fields())
    assert v1["schema_version"] == 1
    text1 = schema.canonical_node_file(v1)
    assert text1.count("schema_version:") == 1
    assert "schema_version: 1" in text1
    parsed1, err1 = schema.parse_node_file(text1)
    assert err1 is None and parsed1["schema_version"] == 1
    assert schema._extra_fields(v1) == {}

    v2 = schema.normalize_node(_digest_fields(schema_version=2))
    assert v2["schema_version"] == 2
    text2 = schema.canonical_node_file(v2)
    assert text2.count("schema_version:") == 1 and "schema_version: 2" in text2
    parsed2, err2 = schema.parse_node_file(text2)
    assert err2 is None and parsed2["schema_version"] == 2
    # 非法值回退 1
    assert schema.normalize_node(_digest_fields(schema_version="bad"))["schema_version"] == 1

    method = schema.normalize_node(
        {
            "id": "method-bbbb2222",
            "type": "method",
            "title": "方法",
            "content": "正文",
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.8,
        }
    )
    assert "schema_version" not in method
    assert "schema_version" not in schema.canonical_node_file(method)


def test_digest_content_limit_is_1500():
    assert schema.CONTENT_LIMITS["skill_digest"] == 1500
    store = CognitionStore(root="/nonexistent")
    assert store.validate_node(_digest_fields(content="字" * 1500)) == []
    errs = store.validate_node(_digest_fields(content="字" * 1501))
    assert any("正文超过上限 1500 字" in e for e in errs)


def _skill(tmp_path, name="alpha", source="codex"):
    path = tmp_path / "skills" / source / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# 技能正文\n\n测量再优化。" * 5, encoding="utf-8")
    return {
        "name": name,
        "path": str(path),
        "description": "alpha 技能描述",
        "primary_source": source,
        "source": source,
        "sources": [source],
        "when_to_use": "需要时",
        "when_not_to_use": "",
        "excerpt": "excerpt",
    }


def test_build_digest_node_v2_limits_and_content_is_principle(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    store = CognitionStore(tmp_path / "cognition")
    svc = SkillDigestService(_settings(tmp_path), store=store)
    skill = _skill(tmp_path)
    output = {
        "title": "先测量原则",
        "summary": "摘" * 200,
        "scope": "global",
        "principle": "原" * 260,
        "applicable_when": "适" * 200,
        "not_applicable_when": "不" * 200,
        "preconditions": "前" * 200,
        "steps_digest": [f"步骤{i}" + "长" * 150 for i in range(8)],
        "cautions": "注" * 200,
        "conflicts": "冲" * 200,
        "new_principle": False,
        "confidence": 0.8,
    }
    node = svc._build_digest_node(
        skill, output, origin="codex", slug="alpha", did="digest-abc12345", scope="global"
    )
    assert node["schema_version"] == 2
    assert node["digest_version"] == 1
    assert node["content"] == "原" * 200
    assert "步骤概要" not in node["content"] and "何时用" not in node["content"]
    assert len(node["summary"]) <= 80
    assert len(node["applicable_when"]) <= 120
    assert len(node["not_applicable_when"]) <= 120
    assert len(node["preconditions"]) <= 120
    assert len(node["cautions"]) <= 120
    assert len(node["conflicts"]) <= 120
    assert len(node["steps_digest"]) == 5
    assert all(len(s) <= 100 for s in node["steps_digest"])
    assert node["skill_content_hash"] == hashlib.sha256(
        open(skill["path"], "rb").read()
    ).hexdigest()
    assert store.validate_node(node) == []
    text = schema.canonical_node_file(node)
    assert text.count("schema_version:") == 1 and "schema_version: 2" in text


def test_memory_read_formats_v2_digest_fields_and_v1_content(tmp_path):
    v2 = schema.normalize_node(
        _digest_fields(
            schema_version=2,
            content="先建立基线再优化。",
            summary="先测量再优化",
            preconditions="可重复基准",
            steps_digest=["建立基线", "小步优化", "复测"],
            cautions="勿只看单次样本",
            conflicts="与一次性脚本冲突",
        )
    )
    body = memory_mod._format_node(v2)
    for needle in (
        "核心原则：先建立基线再优化。",
        "摘要：先测量再优化",
        "前提：可重复基准",
        "步骤概要：",
        "- 建立基线",
        "- 小步优化",
        "- 复测",
        "注意：勿只看单次样本",
        "冲突/差异：与一次性脚本冲突",
    ):
        assert needle in body, needle
    assert "何时用：性能优化" in body or "语境：性能优化" in body  # 头部字段照常
    # 旧 v1（无 schema_version）仍按 content 原文展示，不拼装结构化字段
    v1 = schema.normalize_node(
        _digest_fields(content="核心原则：旧格式正文\n何时用：性能优化\n步骤概要：\n- 旧步骤")
    )
    assert v1["schema_version"] == 1
    body1 = memory_mod._format_node(v1)
    assert "旧格式正文" in body1 and "旧步骤" in body1
    assert "摘要：" not in body1


def test_memory_read_tool_v2_digest_writes_and_reads(tmp_path, monkeypatch):
    store = CognitionStore(tmp_path / "cognition")
    v2 = schema.normalize_node(
        _digest_fields(
            schema_version=2,
            content="先建立基线再优化。",
            summary="先测量再优化",
            steps_digest=["建立基线", "复测"],
            cautions="勿只看单次样本",
        )
    )
    store.add_node(v2)
    assert "schema_version: 2" in store.read_file("methods/digests/codex/alpha.md")
    monkeypatch.setattr(memory_mod, "get_store", lambda settings: store)
    monkeypatch.setattr(memory_mod, "enabled_skill_keys", lambda db=None: {"alpha"})
    tool = memory_mod.make_memory_read_tool(
        SimpleNamespace(cognition_enabled=True, cognition_semantic_fallback=False), rag=None
    )
    out = tool.invoke({"id": "digest-abc12345"})
    assert out["ids"] == ["digest-abc12345"]
    for needle in (
        "核心原则：先建立基线再优化。",
        "摘要：先测量再优化",
        "步骤概要：",
        "- 复测",
        "注意：勿只看单次样本",
    ):
        assert needle in out["content"], needle


def test_search_still_matches_v2_structured_fields():
    v2 = schema.normalize_node(
        _digest_fields(
            schema_version=2,
            content="先建立基线再优化。",
            summary="性能基线测量",
            applicable_when="灰度发布前",
            steps_digest=["灰度发布流程", "回滚验证"],
            cautions="蓝屏特例需要人工介入",
        )
    )
    snap = SimpleNamespace(nodes={v2["id"]: v2})
    assert [m["id"] for m in search_nodes(snap, "灰度发布", min_score=0)["matches"]] == [
        v2["id"]
    ]
    assert [m["id"] for m in search_nodes(snap, "蓝屏特例", min_score=0)["matches"]] == [
        v2["id"]
    ]
    assert [m["id"] for m in search_nodes(snap, "性能基线", min_score=0)["matches"]] == [
        v2["id"]
    ]


def test_brief_text_limit_and_clause_boundary_cut():
    assert METHODS_BRIEF_LIMIT == 48
    long_text = "这是一句比较长的说明文字，" + "后面还有很长很长很长的补充内容需要被截断掉" * 3
    # 首个分句标点太靠前（< limit/3）不走分句裁剪，硬截断兜底
    hard_cut = brief_text(long_text, METHODS_BRIEF_LIMIT)
    assert len(hard_cut) == METHODS_BRIEF_LIMIT and hard_cut.endswith("…")
    clause_text = "这是一句足够长的说明文字用于测试，" + "后面还有很长很长很长的补充内容需要被截断掉" * 2
    brief = brief_text(clause_text, METHODS_BRIEF_LIMIT)
    assert brief == "这是一句足够长的说明文字用于测试…"
    assert len(brief) <= METHODS_BRIEF_LIMIT
    # 句号在限内：句末收尾，不带省略号
    assert brief_text("短句。后面还有很多内容超过上限" * 3, 20) == "短句"
    # 无限内标点：硬截断仍不超过上限
    hard = brief_text("字" * 100, 48)
    assert len(hard) == 48 and hard.endswith("…")
    assert brief_text("", 48) == ""


def test_render_methods_text_keeps_id_and_skill_view_with_short_brief():
    skill = {
        "name": "alpha-skill",
        "primary_source": "codex",
        "source": "codex",
        "sources": ["codex"],
        "when_to_use": "需要时",
    }
    digest = schema.normalize_node(
        _digest_fields(
            id="digest-abc12345",
            skill_name="alpha-skill",
            summary="这是一段很长的技能摘要" * 8,
        )
    )
    snap = SimpleNamespace(nodes={"digest-abc12345": digest})
    text = render_methods_text(snap, enabled_skills=[skill])
    line = [ln for ln in text.split("\n") if ln.startswith("- ")][0]
    assert "#digest-abc12345" in line
    assert 'skill_view(name="alpha-skill")' in line
    brief = line.split(" — ", 1)[1].split("（#", 1)[0]
    assert len(brief) <= METHODS_BRIEF_LIMIT


def test_write_digest_replacement_upgrades_v1_to_v2_and_bumps_versions(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime_config, "_overrides", {})
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    store = CognitionStore(tmp_path / "cognition")
    store.add_node(_digest_fields())  # v1 写入（schema_version 缺省 1）
    svc = SkillDigestService(_settings(tmp_path), store=store)
    skill = _skill(tmp_path)
    node = svc._build_digest_node(
        skill,
        {
            "title": "新版",
            "summary": "新摘要",
            "principle": "新原则",
            "applicable_when": "新场景",
            "steps_digest": ["步骤"],
            "confidence": 0.8,
        },
        origin="codex",
        slug="alpha",
        did="digest-abc12345",
        scope="global",
    )
    svc._write_digest(node, db=db)
    db.commit()
    updated = store.scan(force=True).nodes["digest-abc12345"]
    assert updated["schema_version"] == 2
    assert updated["digest_version"] == 2
    assert updated["content"] == "新原则"
    assert updated["summary"] == "新摘要"
    db.close()

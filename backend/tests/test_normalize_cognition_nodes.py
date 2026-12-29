"""B1 存量迁移脚本 normalize_cognition_nodes 单测（无模型、无 MySQL）。

覆盖：重复键检测与规范化等价、frontmatter 重复键修复、主题页条目块保留页首页尾、
解析失败/不等价跳过、learning_actions 引用扫描（applied before_snapshot、
proposed 节点 id 引用、_expected_block_hash）、整目录备份 + normalize_report.json、
apply 幂等。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.cognition import schema
from app.cognition.store import CognitionStore
from app.db import models  # noqa: F401 - 注册全部表
from app.db.database import Base
from app.db.models import LearningAction

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dev" / "normalize_cognition_nodes.py"
DIGEST_REL = "methods/digests/claude/agentarchitectureaudit.md"


def _load_module():
    spec = importlib.util.spec_from_file_location("normalize_cognition_nodes_mod", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _digest_node(nid: str = "digest-abc12345") -> dict:
    return schema.normalize_node(
        {
            "id": nid,
            "type": "skill_digest",
            "title": "Agent 架构审计",
            "content": "技能摘要正文。",
            "scope": "global",
            "status": "active",
            "provenance": "external",
            "origin": "claude",
            "confidence": 0.8,
            "context": "技能摘要",
            "skill_name": "agent-architecture-audit",
            "skill_source": "claude",
            "skill_slug": "agentarchitectureaudit",
            "skill_path": "/tmp/skills/audit/SKILL.md",
            "skill_content_hash": "abc123",
            "summary": "一句话摘要",
            "applicable_when": "审计 Agent 架构时",
            "not_applicable_when": "纯前端组件",
            "preconditions": ["有仓库"],
            "steps_digest": ["读入口", "查图结构", "列风险"],
            "cautions": ["不要空泛"],
            "generated_at": "2026-12-20T10:00:00",
            "generated_by": "codex",
            "skill_sources": ["claude"],
            "digest_version": 1,
        }
    )


def _fact_node(nid: str = "fact-self0001", title: str = "用户偏好", content: str = "正文。") -> dict:
    return schema.normalize_node(
        {
            "id": nid,
            "type": "fact",
            "title": title,
            "content": content,
            "scope": "global",
            "status": "active",
            "provenance": "self",
            "origin": "manual",
            "confidence": 0.9,
        }
    )


def _legacy_duplicated(text: str, keys: set[str]) -> str:
    """模拟修复前写入器：在 frontmatter 里把指定键原样再写一遍。"""
    lines = text.split("\n")
    assert lines[0] == "---"
    end = lines.index("---", 1)
    out: list[str] = []
    for line in lines[1:end]:
        out.append(line)
        if line.split(":", 1)[0] in keys:
            out.append(line)
    return "\n".join(["---", *out, *lines[end:]])


def _mem_db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def test_frontmatter_and_block_key_counts():
    mod = _load_module()
    node = _digest_node()
    canon = schema.canonical_node_file(node)
    legacy = _legacy_duplicated(canon, {"summary", "steps_digest"})
    keys = mod._frontmatter_keys(legacy)
    dup_keys, dup_extra = mod._duplicate_info(keys)
    assert dup_keys == ["steps_digest", "summary"]
    assert dup_extra == 2
    assert mod._duplicate_info(mod._frontmatter_keys(canon)) == ([], 0)
    page = schema.canonical_block(_fact_node()) + "\n\n" + schema.canonical_block(
        _fact_node("fact-self0002", title="另一条")
    )
    assert mod._duplicate_info_groups(mod._block_key_groups(page)) == ([], 0)
    legacy_block = page.replace("- confidence: 0.9", "- confidence: 0.9\n- confidence: 0.9", 1)
    assert mod._duplicate_info_groups(mod._block_key_groups(legacy_block)) == (
        ["confidence"],
        1,
    )


def test_plan_file_normalizes_duplicate_keys_and_keeps_fields_equivalent():
    mod = _load_module()
    node = _digest_node()
    canon = schema.canonical_node_file(node)
    legacy = _legacy_duplicated(canon, {"skill_name", "summary", "steps_digest"})
    plan = mod.plan_file(DIGEST_REL, legacy)
    assert plan["status"] == "ok"
    assert plan["changed"] is True
    assert plan["kind"] == "node"
    assert plan["duplicate_keys"] == ["skill_name", "steps_digest", "summary"]
    assert plan["duplicate_extra_lines"] == 3
    assert plan["delta_bytes"] < 0
    assert plan["_new_text"] == canon
    assert schema.parse_node_file(plan["_new_text"]) == (node, None)
    again = mod.plan_file(DIGEST_REL, plan["_new_text"])
    assert again["status"] == "ok"
    assert again["changed"] is False
    assert again["duplicate_keys"] == []


def test_plan_file_parse_error_and_mismatch(monkeypatch):
    mod = _load_module()
    broken = mod.plan_file(DIGEST_REL, "没有 frontmatter 的坏文件")
    assert broken["status"] == "parse_error"
    assert broken["changed"] is False
    assert "frontmatter" in broken["error"]
    assert broken["_new_text"] == ""

    node = _digest_node()
    canon = schema.canonical_node_file(node)
    tampered = canon.replace('"Agent 架构审计"', '"被篡改的标题"')
    monkeypatch.setattr(mod, "canonical_node_file", lambda _node: tampered)
    plan = mod.plan_file(DIGEST_REL, canon)
    assert plan["status"] == "mismatch"
    assert plan["changed"] is False
    assert plan["_new_text"] == ""


def test_plan_file_page_preserves_head_and_rebuilds_blocks():
    mod = _load_module()
    n1 = _fact_node()
    n2 = _fact_node("fact-self0002", title="另一条")
    block1 = schema.canonical_block(n1).replace(
        "- confidence: 0.9", "- confidence: 0.9\n- confidence: 0.9", 1
    )
    page = (
        "# 事实页\n\n<!-- 手工注释 -->\n\n"
        + block1
        + "\n\n"
        + schema.canonical_block(n2)
        + "\n"
    )
    plan = mod.plan_file("user/facts.md", page)
    assert plan["status"] == "ok"
    assert plan["kind"] == "page"
    assert plan["changed"] is True
    assert plan["duplicate_keys"] == ["confidence"]
    assert plan["duplicate_extra_lines"] == 1
    new_text = plan["_new_text"]
    assert new_text.startswith("# 事实页\n\n<!-- 手工注释 -->\n\n## fact-self0001 · ")
    nodes, errors = schema.parse_blocks(new_text)
    assert errors == []
    assert [schema.normalize_node(n) for n in nodes] == [n1, n2]
    assert mod._duplicate_info_groups(mod._block_key_groups(new_text)) == ([], 0)
    again = mod.plan_file("user/facts.md", new_text)
    assert again["changed"] is False


def test_iter_expected_hashes_nested():
    mod = _load_module()
    payload = {
        "node": {"id": "method-x"},
        "items": [{"_expected_block_hash": "h1"}, {"nested": {"_expected_block_hash": "h2"}}],
        "_expected_block_hash": "",
    }
    assert mod._iter_expected_hashes(payload) == ["h1", "h2"]


def test_build_plan_scan_actions_apply_backup_report_and_idempotent(tmp_path):
    mod = _load_module()
    store = CognitionStore(tmp_path / "cognition")
    node = _digest_node()
    canon = schema.canonical_node_file(node)
    legacy = _legacy_duplicated(canon, {"summary", "steps_digest"})
    digest_path = store._resolve(DIGEST_REL)
    digest_path.parent.mkdir(parents=True, exist_ok=True)
    digest_path.write_text(legacy, encoding="utf-8", newline="\n")
    fact = _fact_node()
    fact_path = store._resolve("user/facts.md")
    fact_path.parent.mkdir(parents=True, exist_ok=True)
    fact_path.write_text("# 事实页\n\n" + schema.canonical_block(fact) + "\n", encoding="utf-8", newline="\n")

    db = _mem_db()
    snapshot = {
        "files": [
            {
                "path": DIGEST_REL,
                "before": None,
                "before_hash": None,
                "after": canon,
                "after_hash": schema.file_hash(canon),
            }
        ],
        "node_ids": [node["id"]],
    }
    db.add_all(
        [
            LearningAction(
                trigger="digest",
                action_type="digest_update",
                status="applied",
                target_id=node["id"],
                payload_after=json.dumps({"node": node}, ensure_ascii=False),
                before_snapshot=json.dumps(snapshot, ensure_ascii=False),
            ),
            LearningAction(
                trigger="digest",
                action_type="method_add",
                status="proposed",
                target_id="method-new00001",
                payload_after=json.dumps(
                    {"node": {"id": "method-new00001", "links": {"sources": [node["id"]]}}},
                    ensure_ascii=False,
                ),
            ),
            LearningAction(
                trigger="digest",
                action_type="method_add",
                status="proposed",
                target_id="method-other001",
                payload_after=json.dumps(
                    {"node": {"id": "method-other001"}, "_expected_block_hash": "deadbeef"},
                    ensure_ascii=False,
                ),
            ),
        ]
    )
    db.commit()

    plan = mod.build_plan(store, db)
    assert plan["files_total"] == 2
    assert plan["files_with_duplicate_keys"] == 1
    assert plan["files_changed"] == 1
    assert plan["duplicate_keys_total"] == 2
    assert plan["duplicate_extra_lines_total"] == 2
    assert plan["delta_bytes_total"] < 0
    assert plan["parse_failures"] == []
    assert plan["mismatches"] == []
    summary = plan["actions_summary"]
    assert summary["applied_before_snapshot_refs"] == 1
    assert summary["applied_revertibility_lost"] == 1
    assert summary["expected_block_hash_refs"] == 1
    assert summary["non_applied_node_reference_refs"] == 1
    expected_ref = plan["actions"]["expected_block_hash_actions"][0]
    assert expected_ref["expected_block_hashes"] == ["deadbeef"]
    assert expected_ref["matches_migrated_target"] is False
    # dry-run 不写盘
    assert digest_path.read_text(encoding="utf-8") == legacy

    report = mod.apply_plan(store, plan, db=db)
    assert report["mode"] == "apply"
    assert report["written_files"] == 1
    assert report["skipped_files"] == 0
    assert report["errors"] == []
    assert report["scan_errors_after"] == []
    assert report["nodes_after"] == 2
    backup_dir = Path(report["backup_dir"])
    assert backup_dir.parent.name == "backups"
    assert (backup_dir / DIGEST_REL).read_text(encoding="utf-8") == legacy
    assert (backup_dir / "user" / "facts.md").exists()
    report_file = backup_dir / "normalize_report.json"
    saved = json.loads(report_file.read_text(encoding="utf-8"))
    assert saved["mode"] == "apply"
    assert saved["written_files"] == 1
    assert saved["actions_summary"] == summary

    assert digest_path.read_text(encoding="utf-8") == canon
    assert mod._duplicate_info(mod._frontmatter_keys(digest_path.read_text(encoding="utf-8"))) == (
        [],
        0,
    )
    snap = store.scan(force=True)
    assert snap.errors == []
    scanned = {k: v for k, v in snap.node(node["id"]).items() if not k.startswith("_")}
    assert scanned == node

    # 二次运行幂等
    plan2 = mod.build_plan(store, db)
    assert plan2["files_changed"] == 0
    assert plan2["files_with_duplicate_keys"] == 0
    report2 = mod.apply_plan(store, plan2, db=db)
    assert report2["written_files"] == 0
    assert report2["errors"] == []
    assert report2["nodes_after"] == 2
    db.close()


def test_apply_skips_parse_error_files(tmp_path):
    mod = _load_module()
    store = CognitionStore(tmp_path / "cognition")
    bad_path = store._resolve("notes/broken.md")
    bad_path.parent.mkdir(parents=True, exist_ok=True)
    bad_path.write_text("没有 frontmatter 的坏文件", encoding="utf-8", newline="\n")
    plan = mod.build_plan(store, None)
    assert plan["files_total"] == 1
    assert len(plan["parse_failures"]) == 1
    report = mod.apply_plan(store, plan, db=None)
    assert report["written_files"] == 0
    assert report["skipped_files"] == 1
    assert len(report["errors"]) == 1
    assert report["errors"][0]["path"] == "notes/broken.md"
    assert bad_path.read_text(encoding="utf-8") == "没有 frontmatter 的坏文件"
    assert (Path(report["backup_dir"]) / "normalize_report.json").exists()
    # 坏文件仍存在于扫描错误中（证明它被跳过、未被篡改）
    assert len(report["scan_errors_after"]) >= 1

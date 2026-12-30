"""索引兼容性：解析器版本 / 结构版本 / 嵌入维度的重建判定。"""

from __future__ import annotations

from app.rag.index_compat import evaluate_index_compat, parse_physical_index

PHYSICAL = "zhiwen_kb_current_bge_base_zh_v1_5_768_v4_20261124_095748"
PARSE = "ir-v1-2026-11-18"


def test_parse_physical_index():
    assert parse_physical_index(PHYSICAL) == (768, 4)
    assert parse_physical_index("no_version_here") == (None, None)
    assert parse_physical_index(None) == (None, None)


def test_current_manifest_has_no_rebuild_reason():
    manifest = {
        "parse_version": PARSE,
        "dimension": 768,
        "idx_schema_version": 4,
    }
    result = evaluate_index_compat(manifest, PHYSICAL, 768, PARSE, 4)
    assert result["rebuild_required"] is False
    assert result["rebuild_reasons"] == []
    assert result["schema_version"] == 4
    assert result["index_dimension"] == 768


def test_parse_upgrade_requires_rebuild():
    manifest = {"parse_version": "old", "dimension": 768, "idx_schema_version": 4}
    result = evaluate_index_compat(manifest, PHYSICAL, 768, PARSE, 4)
    assert result["parse_upgrade_required"] is True
    assert result["rebuild_required"] is True
    assert "解析器" in result["rebuild_reasons"][0]


def test_schema_upgrade_from_manifest():
    manifest = {"parse_version": PARSE, "dimension": 768, "idx_schema_version": 3}
    result = evaluate_index_compat(manifest, PHYSICAL, 768, PARSE, 4)
    assert result["schema_upgrade_required"] is True
    assert "结构" in result["rebuild_reasons"][0]


def test_schema_falls_back_to_physical_index_name():
    manifest = {"parse_version": PARSE}  # 旧 manifest 没有 dimension/schema
    old_physical = "zhiwen_kb_current_x_768_v3_20260101_000000"
    result = evaluate_index_compat(manifest, old_physical, 768, PARSE, 4)
    assert result["schema_version"] == 3
    assert result["schema_upgrade_required"] is True
    assert result["dimension_mismatch"] is False


def test_dimension_mismatch_requires_rebuild():
    manifest = {"parse_version": PARSE, "dimension": 768, "idx_schema_version": 4}
    result = evaluate_index_compat(manifest, PHYSICAL, 1024, PARSE, 4)
    assert result["dimension_mismatch"] is True
    assert any("768 → 1024" in r for r in result["rebuild_reasons"])


def test_empty_manifest_does_not_report_version_changes():
    result = evaluate_index_compat({}, None, 768, PARSE, 4)
    assert result["rebuild_required"] is False
    assert result["rebuild_reasons"] == []


def test_manifest_without_index_prompts_rebuild():
    manifest = {"parse_version": PARSE, "dimension": 768, "idx_schema_version": 4}
    result = evaluate_index_compat(manifest, None, 768, PARSE, 4)
    assert result["rebuild_required"] is True
    assert any("索引不存在" in r for r in result["rebuild_reasons"])

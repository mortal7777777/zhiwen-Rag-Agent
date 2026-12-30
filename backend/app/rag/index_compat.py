"""索引兼容性：解析器版本 / 索引结构版本 / 嵌入维度 vs 当前运行配置。

纯函数，便于单测；`service/docs.py:index_health` 只负责传入运行时值。
旧 manifest 可能没有 dimension/idx_schema_version：从物理索引名
`{逻辑名}_{模型}_{维度}_v{schema}_{时间戳}` 回退解析。
"""

from __future__ import annotations

import re

_PHYSICAL_RE = re.compile(r"_(\d+)_v(\d+)_\d{8}_\d{6}$")


def parse_physical_index(name: str | None) -> tuple[int | None, int | None]:
    """返回 (维度, 结构版本)；名字不符合约定时返回 (None, None)。"""
    match = _PHYSICAL_RE.search(name or "")
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _as_int(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def evaluate_index_compat(
    manifest: dict,
    physical_index: str | None,
    model_dimension: int | None,
    parse_schema: str,
    idx_schema: int,
) -> dict:
    index_dimension, index_schema = parse_physical_index(physical_index)
    manifest_dimension = _as_int(manifest.get("dimension"))
    manifest_schema = _as_int(manifest.get("idx_schema_version"))
    parse_version = str(manifest.get("parse_version") or "")
    has_manifest = bool(manifest)

    parse_upgrade_required = has_manifest and parse_version != parse_schema
    schema_ref = manifest_schema if manifest_schema is not None else index_schema
    schema_upgrade_required = (
        has_manifest
        and schema_ref is not None
        and int(schema_ref) != int(idx_schema)
    )
    dimension_ref = manifest_dimension if manifest_dimension is not None else index_dimension
    dimension_mismatch = bool(
        model_dimension and dimension_ref and int(model_dimension) != int(dimension_ref)
    )
    # 恢复场景：账本/文档都在，但 OpenSearch 索引未备份（或别名丢了）
    index_missing = has_manifest and not physical_index

    reasons: list[str] = []
    if index_missing:
        reasons.append("索引不存在（账本与文档已就绪，OpenSearch 未备份），需重建索引")
    if parse_upgrade_required:
        reasons.append(
            f"解析器版本已升级（{parse_version or '未知'} → {parse_schema}），需重建索引"
        )
    if schema_upgrade_required:
        reasons.append(
            f"索引结构版本已变化（v{schema_ref} → v{idx_schema}），需重建索引"
        )
    if dimension_mismatch:
        reasons.append(
            f"嵌入维度已变化（{dimension_ref} → {model_dimension}），必须重建索引"
        )

    return {
        "rebuild_required": bool(reasons),
        "rebuild_reasons": reasons,
        "parse_upgrade_required": parse_upgrade_required,
        "schema_upgrade_required": schema_upgrade_required,
        "dimension_mismatch": dimension_mismatch,
        "schema_version": schema_ref,
        "current_schema_version": int(idx_schema),
        "index_dimension": index_dimension,
        "model_dimension": model_dimension,
    }

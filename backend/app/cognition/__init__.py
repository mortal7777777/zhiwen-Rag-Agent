"""个人认知库 V2：文件正本（Markdown + 元数据 + 链接）、派生索引与按需检索。

模块划分（与设计稿 §4 对应）：
- `schema`：节点模型/校验/ID/规范块与单节点文件渲染解析；
- `store`：目录、跨进程锁、原子写、备份、扫描缓存、节点 CRUD、INDEX 重建；
- `render`：``cognition_root`` / ``cognition_methods`` D 块渲染与预算降级；
- `search`：内存关键词（CJK 二元组 + ASCII 词）检索 + 语义兜底；
- `migration`：旧 ``memories`` 表一次性迁移（脚本入口在 scripts/dev）。
"""

from .schema import (  # noqa: F401
    ALL_STATUSES,
    FILE_STATUSES,
    NODE_TYPES,
    block_hash,
    canonical_block,
    canonical_node_file,
    digest_node_id,
    file_hash,
    make_node_id,
    normalize_date,
    normalize_node,
    parse_blocks,
    parse_node_file,
    scope_parts,
)

__all__ = [
    "ALL_STATUSES",
    "FILE_STATUSES",
    "NODE_TYPES",
    "block_hash",
    "canonical_block",
    "canonical_node_file",
    "digest_node_id",
    "file_hash",
    "make_node_id",
    "normalize_date",
    "normalize_node",
    "parse_blocks",
    "parse_node_file",
    "scope_parts",
]

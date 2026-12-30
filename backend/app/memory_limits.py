"""长期记忆读取/扫描上限的统一口径。

此前各路径各写各的上限（召回 500、去重 1000、整合/导出 2000、AGENTS.md 导出 300），
超出后静默丢弃较老条目；整合还从"全部记忆（含归档）"里按 updated_at 截断，
归档一多就会把 active 挤掉。这里统一为一处，超限处显式打 WARNING。
"""

from __future__ import annotations

# 去重 / 整合 / 导出 / 列表接口等批量操作的扫描上限
MEMORY_BULK_SCAN_LIMIT = 5000

# 每轮语义召回（及 memory_read 语义查找）的默认扫描上限（受 memory_recall_scan_limit 覆盖）
MEMORY_RECALL_SCAN_DEFAULT = 2000

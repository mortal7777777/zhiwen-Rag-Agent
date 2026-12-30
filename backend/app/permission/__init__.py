"""权限模型 v2（Phase 0 起）：路径保护、工作区信任、子进程环境白名单、只读命令策略。

模块划分（与设计稿 §3.1 一致）：
- paths.py         真实路径规范化 + 受保护路径分类 + 工作区根校验与默认工作区解析
- trust.py         工作区信任状态（app_meta.workspace_trust，工作区外存储）
- env.py           子进程环境变量白名单构建器
- command_policy.py 严格 T0 只读命令解析器（Git Bash/POSIX）
- capabilities.py  能力分类 + 四模式规范化（manual/auto/readonly/bypass）
- rules.py         作用域化规则模型（app_meta.permission_rules）+ 旧 command_allowlist 兼容/迁移
- engine.py        单一决策入口 PermissionEngine + 策略快照（permission_policy_snapshot）
- classifier.py    可选分类器（Phase 3：LLM 槽/缓存/会话阻断回退；默认关闭）
- plan_bundle.py   计划确认权限包（Phase 2：本次计划执行段 allow 规则，policy_source=plan_bundle）
- mcp_trust.py     MCP 只读信任清单（C6）
- audit.py         权限决定审计（meta_dir/audit/*.jsonl）
- snapshot.py      覆盖写 pre-image 快照（meta_dir/workspace_backup）+ 操作清单/回滚
"""

from __future__ import annotations

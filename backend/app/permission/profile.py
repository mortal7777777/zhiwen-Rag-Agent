"""权限档位：日常档（类 Claude Code）与严格档（工作区信任 + 文件隔离）。

- 默认日常档：不要求工作区信任；只读文件工具可访问工作区外普通路径（密钥/
  控制面路径仍硬拒绝）；工作区内/外普通文件写、改、删同 auto 既有语义直接
  放行（修改 Windows 系统目录仍弹一次高风险确认）；工作区外只读系统诊断命令
  按 T0 扩展白名单自动放行。
- 严格档（``permission_strict_mode=true``）：保留权限模型 v2 原有行为——
  工作区必须信任、文件工具锁定工作区、bash T0 不允许工作区外路径。

读点统一走 ``effective_or(settings, "permission_strict_mode", True)``：settings
缺少该字段的旧测试替身默认按严格档处理（fail-closed）；真实 Settings 默认
``permission_strict_mode=False``（日常档）。
"""

from __future__ import annotations


def strict_mode_enabled(settings) -> bool:
    """是否启用严格档；读取失败/缺少字段时保守返回 True。"""
    if settings is None:
        return True
    try:
        from ..runtime_config import effective_or

        return bool(effective_or(settings, "permission_strict_mode", True))
    except Exception:  # noqa: BLE001
        return True


def daily_mode_enabled(settings) -> bool:
    return not strict_mode_enabled(settings)

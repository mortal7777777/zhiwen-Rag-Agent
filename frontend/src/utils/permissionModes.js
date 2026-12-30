/**
 * 权限模式（tool_permission_mode）的展示元数据与规则计数（纯函数，Node 可测）。
 *
 * 权限模型 v2（2026-12-22）后端取值：manual / auto / readonly / bypass
 * （旧值兼容映射：ask→manual、acceptedits→auto、allow→bypass）。
 * 前端 chip tooltip 用一句话说明「该模式会自动放行什么」，并显示当前生效规则数
 * （后端 GET /settings 的 permission_summary 提供内置只读命令数/规则数/只读工具数等）。
 */

export const PERMISSION_MODE_META = {
  manual: {
    key: 'manual',
    label: '每次确认',
    description:
      '敏感操作逐项弹卡确认；内置只读命令与已记住的规则可直接执行',
  },
  auto: {
    key: 'auto',
    label: '自动（推荐）',
    description:
      '已信任工作区内的读写/删除、严格只读命令与已记住的规则自动执行；未知命令、越界与高风险操作仍需确认',
  },
  readonly: {
    key: 'readonly',
    label: '只读模式',
    description:
      '只允许只读/检索/计划流程类工具；写文件、执行命令、数据写入等直接拒绝（不进审批卡）',
  },
  bypass: {
    key: 'bypass',
    label: 'Bypass（高级）',
    description:
      '跳过普通敏感操作确认（host 下等价本机用户权限）；高危命令、控制面/密钥路径仍不可绕过',
  },
}

export const PERMISSION_MODE_KEYS = Object.keys(PERMISSION_MODE_META)

const LEGACY_MODE_ALIASES = {
  ask: 'manual',
  acceptedits: 'auto',
  allow: 'bypass',
}

export function normalizePermissionMode(mode) {
  const raw = String(mode || '').trim().toLowerCase()
  const mapped = LEGACY_MODE_ALIASES[raw] || raw
  return PERMISSION_MODE_META[mapped] ? mapped : 'manual'
}

export function permissionModeMeta(mode) {
  return PERMISSION_MODE_META[normalizePermissionMode(mode)]
}

export function permissionModeLabel(mode) {
  return permissionModeMeta(mode).label
}

/** 执行环境文案（与审批模式正交）：host=本机，docker=命令沙箱。 */
export function permissionEnvLabel(env) {
  return String(env || '').trim().toLowerCase() === 'docker' ? 'Docker' : '本机'
}

function safeInt(value) {
  const n = Number(value)
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0
}

/**
 * 当前模式生效的规则数与明细。
 * summary 来自 GET /settings.permission_summary：
 * {mode, execution_env, allowlist_count, builtin_readonly_commands,
 *  readonly_safe_tools, sensitive_tools, file_edit_tools, rules_count,
 *  legacy_allowlist_rules, sandbox_auto_allow, bypass_host_warning}
 */
export function permissionRuleCount(mode, summary) {
  const s = summary || {}
  const key = normalizePermissionMode(mode)
  const allowlist = safeInt(s.allowlist_count)
  const builtin = safeInt(s.builtin_readonly_commands)
  const rules = safeInt(s.rules_count)
  const legacy = safeInt(s.legacy_allowlist_rules)
  const sandbox = s.sandbox_auto_allow ? 1 : 0
  if (key === 'readonly') {
    const tools = safeInt(s.readonly_safe_tools)
    return { count: tools, detail: `只读/检索工具 ${tools} 个（写/命令直接拒绝）` }
  }
  if (key === 'bypass') {
    const tools = safeInt(s.sensitive_tools)
    return {
      count: tools,
      detail: `普通敏感操作 ${tools} 类免确认（高危命令/控制面除外）`,
    }
  }
  if (key === 'auto') {
    const parts = [
      `内置只读命令 ${builtin} 个`,
      `规则 ${rules} 条`,
      '工作区读写自动 1 类',
    ]
    if (legacy > 0) parts.push(`旧白名单兼容 ${legacy} 条`)
    if (sandbox) parts.push('沙箱命令免确认 1 条')
    return {
      count: builtin + rules + legacy + 1 + sandbox,
      detail: parts.join(' · '),
    }
  }
  // manual
  const parts = [`内置只读命令 ${builtin} 个`, `规则 ${rules} 条`]
  if (legacy > 0) parts.push(`旧白名单兼容 ${legacy} 条`)
  if (allowlist > 0 && legacy === 0) parts.push(`旧白名单 ${allowlist} 条`)
  if (sandbox) parts.push('沙箱命令免确认 1 条')
  return { count: builtin + rules + legacy + sandbox, detail: parts.join(' · ') }
}

/** 输入区权限 chip 的悬浮说明：一句话说明自动放行什么 + 当前模式/环境/规则数。 */
export function permissionTooltip(mode, summary) {
  const meta = permissionModeMeta(mode)
  const s = summary || {}
  const env = permissionEnvLabel(s.execution_env)
  const { count, detail } = permissionRuleCount(meta.key, s)
  const rules = count > 0 ? `当前生效 ${count} 条规则（${detail}）。` : ''
  const warn =
    meta.key === 'bypass' && (s.execution_env || 'host') !== 'docker'
      ? 'Bypass 在 host 下等价本机用户权限，请谨慎使用。'
      : ''
  return `${meta.label} · ${env}：${meta.description}。${warn}${rules}点击切换模式或进入规则管理。`
}

/** 下拉菜单选项（设置页与聊天页共用顺序）。 */
export const PERMISSION_MODE_OPTIONS = PERMISSION_MODE_KEYS.map((key) => ({
  value: key,
  label: PERMISSION_MODE_META[key].label,
  description: PERMISSION_MODE_META[key].description,
}))

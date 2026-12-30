'use strict'

/**
 * 通知深链与托盘等待提示的纯逻辑（Electron 主进程与 check_attention.cjs 共用）。
 *
 * - parseNotifyPayload：渲染进程 shell:notify 载荷 → 规范化字段（长度上限沿用原实现）
 * - waitingSuffix：托盘提示里的「N 个会话等待输入」
 * - notificationTarget：通知点击后的定位目标（convId + kind）
 * - notificationActions / actionForIndex：审批/计划通知上的直接确认按钮（Windows/macOS）
 * - parseNotificationActionPayload：渲染进程回报「通知按钮未能自动处理」的回退载荷
 */

const ALLOWED_KINDS = new Set(['approval', 'question', 'plan', 'done'])

function normalizeConversationId(value) {
  const n = Number(value)
  return Number.isInteger(n) && n > 0 ? n : 0
}

function normalizeKind(value) {
  const k = String(value || '').trim().toLowerCase()
  return ALLOWED_KINDS.has(k) ? k : ''
}

/** 渲染进程 shell:notify 载荷 → 主进程通知参数。 */
function parseNotifyPayload(payload) {
  const p = payload && typeof payload === 'object' ? payload : {}
  return {
    title: String(p.title || '知问').slice(0, 80),
    body: String(p.body || '').slice(0, 240),
    convId: normalizeConversationId(p.convId),
    kind: normalizeKind(p.kind),
    quickActions: p.quickActions === true,
  }
}

/**
 * 通知上的直接操作按钮：仅「单一批次且可一键决定」的审批/计划通知提供
 * （由渲染进程算好 quickActions 传入；混合批次、高危操作、提问不提供）。
 * 点击后经渲染进程走与界面完全相同的 /agent/resume 流程（不含「永久记住」）。
 */
function notificationActions(kind, quickActions) {
  if (!quickActions) return []
  if (kind === 'approval') {
    return [
      { type: 'button', text: '批准' },
      { type: 'button', text: '拒绝' },
    ]
  }
  if (kind === 'plan') {
    return [
      { type: 'button', text: '确认执行' },
      { type: 'button', text: '拒绝' },
    ]
  }
  return []
}

/** 按钮下标 → 动作（0=同意，1=拒绝，其余忽略）。 */
function actionForIndex(index) {
  const n = Number(index)
  if (n === 0) return 'approve'
  if (n === 1) return 'reject'
  return ''
}

/** 渲染进程回报通知按钮失败（需弹回界面）的载荷规范化。 */
function parseNotificationActionPayload(payload) {
  const p = payload && typeof payload === 'object' ? payload : {}
  const action = actionForIndex(p.action === 'reject' ? 1 : p.action === 'approve' ? 0 : -1)
  return {
    convId: normalizeConversationId(p.convId),
    kind: normalizeKind(p.kind),
    action,
  }
}

/** 托盘提示里的等待后缀（0 = 不显示）。 */
function waitingSuffix(count) {
  const n = Math.max(0, Math.floor(Number(count) || 0))
  return n > 0 ? ` · ${n} 个会话等待输入` : ''
}

/** shell:set-waiting 载荷 → 非负整数等待会话数（容忍 {count} 与纯数字）。 */
function normalizeWaitingCount(payload) {
  const raw = payload && typeof payload === 'object' ? payload.count : payload
  const n = Math.floor(Number(raw) || 0)
  return n > 0 ? Math.min(n, 999) : 0
}

/** 通知点击目标：有合法 convId 时返回 {convId, kind}，否则 null（仅聚焦窗口）。 */
function notificationTarget(parsed) {
  const item = parsed && typeof parsed === 'object' ? parsed : {}
  const convId = normalizeConversationId(item.convId)
  if (!convId) return null
  return { convId, kind: normalizeKind(item.kind) }
}

// ---------------- Windows 自定义 toast XML（2026-12-21）----------------
// Electron Windows 提示会把任意非结构化 activation（含右键菜单/关闭按钮的
// dismiss）当作实例 click 事件；把正文点击与快捷按钮编码成结构化 action
// arguments（type=action&action=...&tag=随机 id），统一经
// Notification.handleActivation 的原始 arguments 分发；实例 click 不再绑定跳转。

function xmlEscape(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;')
}

function toastArguments({ tag, action }) {
  return `type=action&action=${encodeURIComponent(String(action))}&tag=${encodeURIComponent(String(tag))}`
}

/**
 * 生成 Windows ToastGeneric XML：正文点击=open，按钮 action=0/1。
 * 调用方需保证 tag 仅含 [A-Za-z0-9_-]（最长 64）。
 */
function buildToastXml({ tag, title, body, actions = [] } = {}) {
  const safeTag = String(tag || '').trim().slice(0, 64) || 'zhiwen_notify'
  const openArgs = toastArguments({ tag: safeTag, action: 'open' })
  const lines = [
    `<toast launch="${xmlEscape(openArgs)}">`,
    '  <visual>',
    '    <binding template="ToastGeneric">',
    `      <text>${xmlEscape(title || '知问')}</text>`,
  ]
  if (body) lines.push(`      <text>${xmlEscape(body)}</text>`)
  lines.push('    </binding>', '  </visual>')
  const buttons = (Array.isArray(actions) ? actions : []).filter(Boolean)
  if (buttons.length) {
    lines.push('  <actions>')
    buttons.forEach((item, index) => {
      const args = toastArguments({ tag: safeTag, action: index })
      lines.push(
        `    <action content="${xmlEscape(item.text || '')}" arguments="${xmlEscape(args)}" activationType="foreground"/>`
      )
    })
    lines.push('  </actions>')
  }
  lines.push('</toast>')
  return lines.join('\n')
}

function parseToastArguments(raw) {
  const out = {}
  for (const part of String(raw || '').split('&')) {
    if (!part) continue
    const index = part.indexOf('=')
    const key = index >= 0 ? part.slice(0, index) : part
    const value = index >= 0 ? part.slice(index + 1) : ''
    let decoded = value
    try {
      decoded = decodeURIComponent(value)
    } catch {
      decoded = value
    }
    out[String(key || '').trim()] = decoded
  }
  return out
}

/**
 * 解析 Electron handleActivation 的 details（或原始 arguments 字符串）。
 * 只识别自定义 toast 的结构化 arguments；dismiss/未知/右键激活一律返回 kind=''。
 */
function parseToastActivation(input) {
  const details = typeof input === 'string' ? { arguments: input } : input || {}
  const raw = String(details.arguments || '')
  const args = parseToastArguments(raw)
  const tag = String(args.tag || '').trim()
  if (!tag) {
    return { kind: '', tag: '', action: '', raw }
  }
  const rawAction = String(args.action || '').trim()
  if (rawAction === 'open') {
    return { kind: 'open', tag, action: '', raw }
  }
  const action = actionForIndex(rawAction)
  if (!action) {
    return { kind: '', tag, action: '', raw }
  }
  return { kind: 'action', tag, action, raw }
}

module.exports = {
  parseNotifyPayload,
  waitingSuffix,
  normalizeWaitingCount,
  notificationTarget,
  notificationActions,
  actionForIndex,
  parseNotificationActionPayload,
  normalizeConversationId,
  normalizeKind,
  xmlEscape,
  buildToastXml,
  parseToastActivation,
}

'use strict'

/**
 * 退出/关闭窗口前的运行态确认（纯逻辑，便于 scripts/check_quit.cjs 单测）。
 *
 * 触发条件（任一）：
 * - 对话任务正在生成（主进程 busyActive 由 SSE 设置）；
 * - 有终端命令正在运行（包括面板已收起或在后台标签页运行的命令）。
 * 窗口关闭且开启「关闭到托盘」时提供第三种选择：收进托盘继续运行。
 */

function normalizeCommands(commands) {
  const list = Array.isArray(commands) ? commands : []
  const out = []
  for (const item of list) {
    const text =
      typeof item === 'string'
        ? item
        : item && typeof item === 'object'
          ? String(item.command || '')
          : ''
    const line = text
      .split(/\r?\n/)
      .map((part) => part.trim())
      .find(Boolean)
    if (line) out.push(line.replace(/\s+/g, ' '))
  }
  return out
}

/** 归一化按会话分组的运行中进程（本地终端 + 后端 bash_bg 合并后的统一结构）。 */
function normalizeGroups(groups) {
  const list = Array.isArray(groups) ? groups : []
  const out = []
  for (const group of list) {
    if (!group || typeof group !== 'object') continue
    const convId = group.conv_id != null ? group.conv_id : group.conversation_id != null ? group.conversation_id : null
    const title =
      String(group.title || '').trim() ||
      (convId != null ? `会话 #${convId}` : '未归属会话')
    const commands = []
    for (const item of Array.isArray(group.commands) ? group.commands : []) {
      const text =
        typeof item === 'string'
          ? item
          : item && typeof item === 'object'
            ? String(item.command || '')
            : ''
      const line = text
        .split(/\r?\n/)
        .map((part) => part.trim())
        .find(Boolean)
      if (!line) continue
      commands.push({
        id: item && typeof item === 'object' ? String(item.id || '') : '',
        command: line.replace(/\s+/g, ' '),
        kind: item && typeof item === 'object' && item.kind === 'bash_bg' ? 'bash_bg' : 'terminal',
        origin: item && typeof item === 'object' ? String(item.origin || '') : '',
      })
    }
    if (commands.length) out.push({ convId, title, commands })
  }
  return out
}

function hasRunningWork({
  busyActive = false,
  terminalCount = 0,
  terminalCommands,
  runningGroups,
} = {}) {
  if (busyActive) return true
  if (normalizeGroups(runningGroups).length > 0) return true
  const count = Array.isArray(terminalCommands)
    ? normalizeCommands(terminalCommands).length
    : Number(terminalCount) || 0
  return count > 0
}

function shortCommand(command, max = 28) {
  const text = String(command || '')
  if (text.length <= max) return text
  return `${text.slice(0, Math.max(1, max - 1))}…`
}

function shortTitle(title, max = 18) {
  const text = String(title || '').trim() || '未命名会话'
  if (text.length <= max) return text
  return `${text.slice(0, Math.max(1, max - 1))}…`
}

/** 生成 Electron dialog.showMessageBox 参数与按钮动作映射；无运行任务返回 null。 */
function buildQuitPrompt({
  busyActive = false,
  terminalCommands = [],
  terminalCount = 0,
  runningGroups,
  allowMinimizeToTray = false,
} = {}) {
  const groups = normalizeGroups(runningGroups)
  const commands = normalizeCommands(terminalCommands)
  const groupCount = groups.reduce((sum, group) => sum + group.commands.length, 0)
  const count = groupCount || commands.length || Number(terminalCount) || 0
  if (!busyActive && count <= 0) return null
  const parts = []
  if (busyActive) parts.push('有对话任务正在生成')
  if (groupCount > 0) {
    parts.push(`有 ${groupCount} 个终端/后台进程正在运行`)
  } else if (count > 0) {
    const shown = commands.slice(0, 3).map((item) => shortCommand(item)).join('、')
    const suffix = commands.length > 3 ? ' 等' : ''
    parts.push(
      shown
        ? `有 ${count} 个终端命令正在运行（${shown}${suffix}）`
        : `有 ${count} 个终端命令正在运行`,
    )
  }
  const allowTray = !!allowMinimizeToTray
  const buttons = allowTray ? ['取消', '收进托盘继续运行', '退出并终止'] : ['取消', '退出并终止']
  const actions = allowTray ? ['cancel', 'tray', 'quit'] : ['cancel', 'quit']
  const tail = allowTray
    ? '收进托盘会继续在后台运行；退出并终止会停止这些任务和终端进程。'
    : '退出并终止会停止这些任务和终端进程。'
  let detail = `${parts.join('；')}。`
  if (groups.length) {
    const lines = groups.slice(0, 5).map((group) => {
      const shown = group.commands
        .slice(0, 3)
        .map((item) => shortCommand(item.kind === 'bash_bg' ? `[后台] ${item.command}` : item.command))
        .join('、')
      const more = group.commands.length > 3 ? `（等 ${group.commands.length} 个）` : ''
      return `「${shortTitle(group.title)}」：${shown}${more}`
    })
    if (groups.length > 5) lines.push(`…另有 ${groups.length - 5} 个会话`)
    detail += `\n${lines.join('\n')}`
  }
  return {
    type: 'warning',
    title: '知问',
    message: '仍有任务或终端程序正在运行',
    detail: `${detail}\n${tail}`,
    buttons,
    actions,
    defaultId: 0,
    cancelId: 0,
    noLink: true,
  }
}

function actionForResponse(prompt, response) {
  if (!prompt || !Array.isArray(prompt.actions)) return 'cancel'
  const index = Number(response)
  return prompt.actions[index] || 'cancel'
}

module.exports = {
  hasRunningWork,
  buildQuitPrompt,
  actionForResponse,
  normalizeCommands,
  normalizeGroups,
}

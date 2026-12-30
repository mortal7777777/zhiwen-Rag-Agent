/**
 * Ctrl/⌘+K 快速切换面板纯逻辑：统一检索会话 + 操作 + 斜杠命令 + 设置页签 + 供应商。
 * 组件只负责输入/键盘/请求调度（CommandPalette.vue）；Node 自检 check_shortcuts.mjs。
 */
import { SLASH_COMMANDS } from '../composables/useSlashCommands.js'

/** 与 App.vue 设置页签一一对应（desktop 仅在桌面壳内显示）。 */
export const SETTINGS_TABS = [
  { key: 'appearance', label: '外观', desc: '主题、界面风格、字体与内容布局', keywords: 'theme 主题 布局 外观 风格 字体 内容宽度' },
  { key: 'models', label: '模型', desc: '对话 / 视觉 / 子代理模型 + 供应商', keywords: 'model provider 模型 供应商 api key 温度 视觉 子代理' },
  { key: 'skills', label: '技能', desc: '本机 Skills 管理 / 索引与沙箱', keywords: 'skills 技能 沙箱' },
  { key: 'tools', label: '工具与审批', desc: '受控执行 / 审批 / 联网搜索 / 预算 / MCP / 高级选项', keywords: 'tools mcp approval 工具 审批 白名单 权限 规则 分类器 沙箱 联网 搜索 searxng 预算 高级' },
  { key: 'knowledge', label: '知识库', desc: '检索参数 / 嵌入与重排模型 / 文档解析', keywords: 'knowledge kb 知识库 检索 嵌入 重排 文档解析 ocr 元数据' },
  { key: 'memory', label: '认知与学习', desc: '学习与复盘 / 认知库索引 / 技能消化 / 上下文窗口', keywords: 'memory cognition learning 记忆 认知 学习 复盘 记录 索引 注入 技能消化 上下文 摘要 检查点 长期记忆' },
  { key: 'extensions', label: '扩展', desc: '知识库 / OCR 按需启用或安装', keywords: 'extensions 知识库 ocr 扩展 安装' },
  { key: 'maintenance', label: '系统与维护', desc: '运行自检 / 存储占用 / 保留策略 / 访问令牌', keywords: 'maintenance 维护 自检 清理 存储 令牌 token' },
  { key: 'desktop', label: '应用设置', desc: '版本更新 / 启动项 / 快捷键与全局热键 / 通知 / 本机后端', keywords: 'desktop 桌面 应用 设置 更新 托盘 通知 热键 快捷键 shortcut 键位 hotkey 后端', desktopOnly: true },
]

/** 面板内置操作（与斜杠命令互补的高频入口）。 */
export const PALETTE_ACTIONS = [
  { id: 'new-chat', label: '新建会话', desc: '开启一段新对话', keywords: 'new chat 新建 会话', hint: 'Ctrl+N' },
  { id: 'find', label: '会话内查找', desc: '在当前对话中搜索并高亮关键词', keywords: 'find search 查找 搜索 高亮', hint: 'Ctrl+F' },
  { id: 'context', label: '上下文占用', desc: '查看发送 token / 摘要 / 缓存命中率', keywords: 'context 上下文 占用 token', hint: '' },
  { id: 'compact', label: '压缩上下文', desc: '保留近期消息，较早对话并入滚动摘要', keywords: 'compact 压缩 摘要 上下文', hint: '' },
  { id: 'timeline', label: '会话快照', desc: '查看检查点并回滚', keywords: 'timeline snapshot 快照 回滚', hint: '' },
  { id: 'cycle-permission', label: '切换敏感操作确认模式', desc: '每次确认 → 自动接受编辑 → 自动批准', keywords: 'permission 权限 审批 模式', hint: 'Shift+Tab' },
  { id: 'toggle-inspector', label: '显示 / 隐藏会话面板', desc: '右侧项目、任务、上下文面板', keywords: 'inspector panel 面板', hint: 'Ctrl+Shift+B' },
  { id: 'help', label: '命令与快捷键帮助', desc: '查看全部斜杠命令与快捷键', keywords: 'help 帮助 快捷键 命令', hint: '?' },
]

function workspaceName(path) {
  if (!path) return ''
  const trimmed = String(path).replace(/[\\/]+$/, '')
  const index = Math.max(trimmed.lastIndexOf('\\'), trimmed.lastIndexOf('/'))
  return (index >= 0 ? trimmed.slice(index + 1) : trimmed) || String(path)
}

function includesQuery(text, q) {
  if (!q) return true
  return String(text || '').toLowerCase().includes(q)
}

/** 会话候选：空查询显示最近会话；有查询时合并本标题命中 + 后端搜索结果（去重，带片段）。 */
export function paletteSessionItems({ query = '', sessions = [], searchResults = [] } = {}) {
  const q = String(query || '').trim().toLowerCase()
  const list = Array.isArray(sessions) ? sessions.filter(Boolean) : []
  const out = []
  const seen = new Set()
  const push = (session, snippet = '') => {
    if (!session || session.id == null || seen.has(session.id)) return
    seen.add(session.id)
    const ws = workspaceName(session.project_dir)
    out.push({
      kind: 'session',
      id: `session:${session.id}`,
      session,
      label: session.title || '新会话',
      desc: snippet || (ws ? `工作区：${ws}` : `会话 #${session.id}`),
    })
  }
  if (q) {
    for (const item of Array.isArray(searchResults) ? searchResults : []) {
      push(item, item?.snippet || '')
    }
    for (const item of list) {
      if (includesQuery(item.title, q)) push(item)
    }
    return out.slice(0, 12)
  }
  for (const item of list.slice(0, 6)) push(item)
  return out
}

/**
 * 生成分组后的面板条目。
 * 分组：会话 / 操作 / 命令 / 设置 / 供应商。
 */
export function buildPaletteSections({
  query = '',
  sessions = [],
  searchResults = [],
  providers = [],
  permissionMode = 'ask',
  isDesktop = false,
} = {}) {
  const q = String(query || '').trim().toLowerCase()
  const sections = []

  const sessionItems = paletteSessionItems({ query, sessions, searchResults })
  if (sessionItems.length) sections.push({ id: 'sessions', title: '会话', items: sessionItems })

  const actionItems = PALETTE_ACTIONS.filter(
    (a) => includesQuery(a.label, q) || includesQuery(a.desc, q) || includesQuery(a.keywords, q),
  ).map((a) => ({
    kind: 'action',
    id: `action:${a.id}`,
    action: a.id,
    label: a.label,
    desc:
      a.id === 'cycle-permission' && permissionMode
        ? `${a.desc}（当前：${permissionMode}）`
        : a.desc,
    hint: a.hint || '',
  }))
  if (actionItems.length) sections.push({ id: 'actions', title: '操作', items: actionItems })

  const commandItems = SLASH_COMMANDS.filter(
    (c) =>
      includesQuery(c.name, q) || includesQuery(c.desc, q) || includesQuery(c.usage, q),
  ).map((c) => ({
    kind: 'command',
    id: `command:${c.name}`,
    command: c.name,
    label: `${c.name}${c.usage || ''}`,
    desc: c.desc,
  }))
  if (commandItems.length) sections.push({ id: 'commands', title: '命令', items: commandItems })

  const settingsItems = SETTINGS_TABS.filter((t) => isDesktop || !t.desktopOnly)
    .filter(
      (t) =>
        includesQuery(t.label, q) ||
        includesQuery(`设置 ${t.label}`, q) ||
        includesQuery(t.desc, q) ||
        includesQuery(t.keywords, q),
    )
    .map((t) => ({
      kind: 'settings',
      id: `settings:${t.key}`,
      key: t.key,
      label: `设置 · ${t.label}`,
      desc: t.desc,
    }))
  if (settingsItems.length) sections.push({ id: 'settings', title: '设置', items: settingsItems })

  const providerItems = (Array.isArray(providers) ? providers : [])
    .filter(
      (p) =>
        p &&
        p.id &&
        (includesQuery(p.name, q) ||
          includesQuery(`供应商 ${p.name || ''}`, q) ||
          includesQuery(p.model, q) ||
          q === ''),
    )
    .slice(0, 6)
    .map((p) => ({
      kind: 'provider',
      id: `provider:${p.id}`,
      providerId: p.id,
      label: `供应商 · ${p.name || p.id}`,
      desc: p.model || '未设模型',
    }))
  if (providerItems.length) sections.push({ id: 'providers', title: '切换供应商', items: providerItems })

  return sections
}

/** 分组 → 可选中条目扁平数组（键盘上下移动的索引空间）。 */
export function flattenPaletteSections(sections) {
  const out = []
  for (const section of sections || []) {
    for (const item of section.items || []) out.push(item)
  }
  return out
}

/** 上下移动选中项（循环）。 */
export function movePaletteIndex(length, current, delta) {
  if (!length || length < 1) return 0
  const cur = Number.isFinite(current) ? current : 0
  return (((cur + delta) % length) + length) % length
}

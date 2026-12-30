/**
 * 输入框斜杠命令（CLI 同款命令的网页版映射）。
 *
 * 与 backend/cli/input.py 的 COMMANDS 对齐可执行项；CLI 专属命令（/exit、
 * /output 分页、/sandbox 等）在网页端没有对应动作，不在此列出。
 * `run(arg, ctx)` 返回 true 表示已处理；ctx 由 ChatView 提供（动作 + 状态）。
 */

export const SLASH_COMMANDS = [
  {
    name: '/help',
    usage: '',
    desc: '查看命令帮助',
    run: (arg, ctx) => {
      ctx.showHelp()
      return true
    },
  },
  {
    name: '/new',
    usage: '',
    desc: '开启新会话',
    run: (arg, ctx) => {
      ctx.startNewChat()
      return true
    },
  },
  {
    name: '/model',
    usage: ' [序号|名称]',
    desc: '查看或切换对话供应商',
    run: (arg, ctx) => {
      const providers = ctx.providers() || []
      if (!providers.length) {
        ctx.info('还没有配置对话供应商（设置 → 模型）')
        return true
      }
      const key = String(arg || '').trim()
      if (!key) {
        const lines = providers.map(
          (p, i) => `${i + 1}. ${p.name}${p.model ? ` · ${p.model}` : ''}`,
        )
        ctx.info(
          `当前供应商：${ctx.state().provider || '未知'}（/model 序号 切换）\n${lines.join('；')}`,
        )
        return true
      }
      if (['manage', '管理'].includes(key.toLowerCase())) {
        ctx.openSettings('models')
        return true
      }
      const index = Number(key)
      let target
      if (Number.isInteger(index) && index >= 1 && index <= providers.length) {
        target = providers[index - 1]
      } else {
        const lowered = key.toLowerCase()
        target =
          providers.find((p) => String(p.id) === key) ||
          providers.find((p) => String(p.name || '').toLowerCase().includes(lowered))
      }
      if (!target) {
        ctx.warn(`没有匹配的供应商：${key}（/model 查看列表）`)
        return true
      }
      ctx.switchProvider(target.id)
      return true
    },
  },
  {
    name: '/tools',
    usage: ' auto|knowledge|web|none',
    desc: '切换工具模式（自动/知识库/联网/关闭）',
    run: (arg, ctx) => {
      const mode = String(arg || '').trim().toLowerCase()
      if (!mode) {
        const s = ctx.state()
        ctx.info(
          `当前：模式=${s.toolMode} · 联网=${s.web ? '开' : '关'} · 知识库=${s.kb ? '开' : '关'}`,
        )
        return true
      }
      const applied = ctx.setTools(mode)
      if (!applied) ctx.warn('用法：/tools auto|knowledge|web|none')
      return true
    },
  },
  {
    name: '/todos',
    usage: '',
    desc: '查看任务清单（打开右侧面板）',
    run: (arg, ctx) => {
      ctx.openPlanPanel()
      return true
    },
  },
  {
    name: '/status',
    usage: '',
    desc: '查看当前会话与工具状态',
    run: (arg, ctx) => {
      const s = ctx.state()
      ctx.info(
        `会话=${s.activeId ?? '新会话'} · 模式=${s.toolMode} · 联网=${s.web ? '开' : '关'}` +
          ` · 知识库=${s.kb ? '开' : '关'} · 范围=${s.scope || '全部'}` +
          ` · 供应商=${s.provider || '未知'}${s.model ? `（${s.model}）` : ''}`,
      )
      return true
    },
  },
  {
    name: '/cost',
    usage: '',
    desc: '打开运行记录（用量/成本/回放）',
    run: (arg, ctx) => {
      ctx.go('/runs')
      return true
    },
  },
  {
    name: '/context',
    usage: '',
    desc: '查看上下文占用（右侧面板）',
    run: (arg, ctx) => {
      ctx.openContext()
      return true
    },
  },
  {
    name: '/compact',
    usage: '',
    desc: '手动压缩上下文',
    run: (arg, ctx) => {
      ctx.compact()
      return true
    },
  },
  {
    name: '/timeline',
    usage: '',
    desc: '打开会话快照时间线（可回滚）',
    run: (arg, ctx) => {
      ctx.openTimeline()
      return true
    },
  },
  {
    name: '/rewind',
    usage: '',
    desc: '回退到历史消息（等同 /timeline）',
    run: (arg, ctx) => {
      ctx.openTimeline()
      return true
    },
  },
  {
    name: '/export',
    usage: '',
    desc: '导出当前会话为 Markdown',
    run: (arg, ctx) => {
      ctx.exportCurrent()
      return true
    },
  },
  {
    name: '/resume',
    usage: '',
    desc: '展开左侧会话列表（选择要恢复的会话）',
    run: (arg, ctx) => {
      ctx.expandSessions()
      return true
    },
  },
  {
    name: '/memory',
    usage: '',
    desc: '打开认知与学习设置',
    run: (arg, ctx) => {
      ctx.openSettings('memory')
      return true
    },
  },
  {
    name: '/mcp',
    usage: '',
    desc: '打开 MCP 设置',
    run: (arg, ctx) => {
      ctx.openSettings('tools')
      return true
    },
  },
  {
    name: '/skills',
    usage: '',
    desc: '打开技能管理',
    run: (arg, ctx) => {
      ctx.openSettings('skills')
      return true
    },
  },
  {
    name: '/doctor',
    usage: '',
    desc: '打开维护/诊断设置',
    run: (arg, ctx) => {
      ctx.openSettings('maintenance')
      return true
    },
  },
  {
    name: '/clear',
    usage: '',
    desc: '清空输入框并滚回最新',
    run: (arg, ctx) => {
      ctx.clearComposer()
      return true
    },
  },
]

/** 命令面板候选：只按命令名做前缀匹配（含参数时菜单自动关闭）。 */
export function slashMatches(text) {
  const word = String(text || '').trimStart()
  if (!word.startsWith('/') || /\s/.test(word)) return []
  return SLASH_COMMANDS.filter((c) => c.name.startsWith(word))
}

/** 执行一行斜杠命令；未知命令给出提示并返回 true（不当作普通提问发送）。 */
export function runSlashCommand(text, ctx) {
  const raw = String(text || '').trim()
  if (!raw.startsWith('/')) return false
  const [name, ...rest] = raw.split(/\s+/)
  const command = SLASH_COMMANDS.find((c) => c.name === name)
  const arg = rest.join(' ')
  if (!command) {
    ctx.warn(`未知命令：${name}（输入 / 查看命令）`)
    return true
  }
  try {
    return command.run(arg, ctx) !== false
  } catch (error) {
    ctx.warn(`命令执行失败：${error?.message || error}`)
    return true
  }
}

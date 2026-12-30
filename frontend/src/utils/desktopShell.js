/** 桌面壳薄桥（Electron 主窗口 preload 注入 window.zhiwenShell；浏览器环境为 no-op）。
 *
 * 只包含出站能力：主进程侧还会校验 sender 与 origin。桌面端没运行时这些调用
 * 静默跳过，逻辑检查（Node）与普通浏览器也不受影响。
 */

const bridge = typeof window !== 'undefined' ? window.zhiwenShell : undefined

function clipText(text, max = 96) {
  const flat = String(text ?? '').replace(/\s+/g, ' ').trim()
  return flat.length > max ? `${flat.slice(0, max - 1)}…` : flat
}

function opPreview(op) {
  const summary = String(op?.summary || '').trim()
  const args = op?.arguments && typeof op.arguments === 'object' ? op.arguments : {}
  const command = String(args.command || '').trim()
  if (command) {
    const clipped = clipText(command, 72)
    if (summary && !summary.includes(clipped)) return clipText(`${summary}：${command}`, 96)
    return clipped
  }
  const path = String(args.path || '').trim()
  if (summary) {
    if (path && !summary.includes(path)) return clipText(`${summary}（${path}）`, 96)
    return clipText(summary, 96)
  }
  return clipText(path || String(op?.name || '需要确认的操作'), 96)
}

/**
 * 挂起（审批 / 计划 / 提问）通知载荷。
 * quickActions=true 时主进程会在通知上附加直接操作按钮（仅单一批次、非高危、非提问，
 * 且能定位到会话）；混合批次与高危操作只提示点击前往界面处理。
 */
export function suspendedNotifyPayload({ ops, plan, questions, convId } = {}) {
  const opList = Array.isArray(ops) ? ops.filter(Boolean) : []
  const questionList = Array.isArray(questions) ? questions.filter(Boolean) : []
  const hasOps = opList.length > 0
  const hasPlan = !!(plan && Array.isArray(plan.steps) && plan.steps.length)
  const hasQuestions = questionList.length > 0
  const kind = hasOps ? 'approval' : hasPlan ? 'plan' : hasQuestions ? 'question' : 'approval'
  const hasConv = Number.isFinite(Number(convId)) && Number(convId) > 0
  const hasHighRisk = opList.some((op) => String(op.risk || '').toLowerCase() === 'high')
  const quickActions =
    hasConv &&
    ((kind === 'approval' && hasOps && !hasPlan && !hasQuestions && !hasHighRisk) ||
      (kind === 'plan' && hasPlan && !hasOps && !hasQuestions))

  let body
  if (kind === 'approval') {
    if (hasHighRisk) {
      body = '高危操作待确认 · 点击前往审批'
    } else if (quickActions) {
      const preview = opPreview(opList[0])
      body =
        opList.length > 1
          ? `待确认：${preview} 等 ${opList.length} 项操作`
          : `待确认：${preview}`
    } else {
      body = '有操作待你确认 · 点击前往审批'
    }
  } else if (kind === 'plan') {
    const summary = String(plan?.summary || plan?.steps?.[0] || '').trim()
    body = quickActions
      ? summary
        ? `计划待确认：${clipText(summary, 70)}`
        : '计划待确认 · 请确认执行'
      : '计划待确认 · 点击前往查看'
  } else if (kind === 'question') {
    // 提问载荷形状：{ call_id, questions: [{ question, options... }] }（兼容测试里的扁平形态）
    const firstAsk = questionList[0]
    const firstQuestion = Array.isArray(firstAsk?.questions) ? firstAsk.questions[0] : firstAsk
    const q = String(firstQuestion?.question || '').trim()
    body = q
      ? `有待回答的问题：${clipText(q, 60)} · 点击前往回答`
      : '有待回答的问题 · 点击前往回答'
  } else {
    body = '有操作待你确认 · 点击前往审批'
  }
  return {
    title: '知问',
    body: clipText(body, 180),
    convId,
    kind,
    quickActions,
  }
}

/** 回答完成通知载荷。 */
export function doneNotifyPayload(convId) {
  return {
    title: '知问',
    body: '回答已完成 · 点击查看',
    convId,
    kind: 'done',
    quickActions: false,
  }
}

export const desktopShell = {
  available: !!bridge,

  /** 桌面应用实际版本号（Electron app.getVersion；浏览器返回空串）。 */
  async getAppVersion() {
    if (!bridge) return ''
    try {
      if (typeof bridge.getAppVersion === 'function') {
        const result = await bridge.getAppVersion()
        if (typeof result === 'string') return result.trim()
        if (result && typeof result.version === 'string') return result.version.trim()
      }
      if (typeof bridge.getDesktopConfig === 'function') {
        const info = await bridge.getDesktopConfig()
        return String(info?.version || '').trim()
      }
    } catch {
      // 桥不可用时由调用方回退后端 /api/health.version
    }
    return ''
  },

  /**
   * 系统通知。主进程会在窗口已聚焦时自动忽略（避免打扰）。
   * payload 可带 convId + kind（approval/question/plan/done）：点击通知时
   * 主进程会打开对应会话并定位等待卡；quickActions=true 时主进程在通知上
   * 附加「批准/拒绝」或「确认执行/拒绝」按钮（Windows/macOS）。
   */
  notify(payload) {
    try {
      bridge?.notify?.(payload)
    } catch {
      // 桌面桥不可用时忽略
    }
  },

  /** 任务栏闪烁提醒（待确认场景）。 */
  attention() {
    try {
      bridge?.attention?.()
    } catch {
      // 忽略
    }
  },

  /** 运行态：任务栏不确定进度 + 阻止显示器休眠 + 托盘提示。 */
  setBusy(active) {
    try {
      bridge?.setBusy?.(!!active)
    } catch {
      // 忽略
    }
  },

  /** 等待输入的会话数：主进程托盘提示显示「N 个会话等待输入」。 */
  setWaiting(count) {
    try {
      bridge?.setWaiting?.(Number(count) || 0)
    } catch {
      // 忽略
    }
  },

  /** 桌面端打开应用日志目录（设置/错误卡片「查看日志」）；浏览器返回 false。 */
  openLogs() {
    if (!bridge?.openLogs) return false
    try {
      bridge.openLogs()
      return true
    } catch {
      return false
    }
  },

  /**
   * 用系统默认程序打开工作区内的文件（「在编辑器中打开」；主进程校验路径边界）。
   * 返回 Promise<{ok, error?}>；浏览器环境返回 {ok:false, error:'desktop_only'}。
   */
  openPath(payload) {
    if (!bridge?.openPath) return Promise.resolve({ ok: false, error: 'desktop_only' })
    try {
      return bridge.openPath(payload)
    } catch (error) {
      return Promise.resolve({ ok: false, error: String(error?.message || error) })
    }
  },

  /** 诊断包：读取桌面端日志尾部（无桌面桥返回空列表）。 */
  async readDiagnosticsLogs(payload = {}) {
    if (!bridge?.readDiagnosticsLogs) {
      return { ok: false, error: 'desktop_only', files: [] }
    }
    try {
      return await bridge.readDiagnosticsLogs(payload)
    } catch (error) {
      return { ok: false, error: String(error?.message || error), files: [] }
    }
  },

  /**
   * 订阅主进程「打开会话」事件（点击通知 / 深链）：回调收到 { convId, kind }。
   * 返回取消订阅函数；浏览器环境返回 no-op。
   */
  onOpenConversation(callback) {
    if (typeof callback !== 'function') return () => {}
    try {
      return bridge?.onOpenConversation?.(callback) || (() => {})
    } catch {
      return () => {}
    }
  },

  /**
   * 订阅通知按钮点击（批准/拒绝、确认执行/拒绝）：回调收到 { convId, kind, action }。
   * 返回取消订阅函数；浏览器环境返回 no-op。
   */
  onNotificationAction(callback) {
    if (typeof callback !== 'function') return () => {}
    try {
      return bridge?.onNotificationAction?.(callback) || (() => {})
    } catch {
      return () => {}
    }
  },

  /** 后台未能自动处理通知按钮：请主进程弹回窗口并定位到待确认卡。 */
  notificationActionFallback(payload) {
    try {
      bridge?.notificationActionFallback?.(payload)
    } catch {
      // 忽略
    }
  },
}

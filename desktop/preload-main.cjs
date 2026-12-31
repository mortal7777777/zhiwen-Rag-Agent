'use strict'

/** 主窗口薄桥：只暴露窄能力（通知 / 任务栏提醒 / 运行态 / 受控文件引用 / 本地终端），不暴露 ipcRenderer。 */

const { contextBridge, ipcRenderer } = require('electron')

// 让页面 CSS 知道自己在桌面壳里（--titlebar-h / 标题条样式）。
// preload 运行于文档极早期，documentElement 可能尚未创建，DOMContentLoaded 再兜底。
function markDesktop() {
  try {
    document.documentElement.dataset.desktop = '1'
  } catch {
    // 忽略
  }
}
if (document.documentElement) markDesktop()
document.addEventListener('DOMContentLoaded', markDesktop, { once: true })

contextBridge.exposeInMainWorld('zhiwenShell', {
  notify: (payload) =>
    ipcRenderer.send('shell:notify', {
      title: String((payload && payload.title) || '知问'),
      body: String((payload && payload.body) || ''),
      // 通知深链：点击通知时定位到对应会话与等待卡（kind: approval/question/plan/done）
      convId: Number((payload && payload.convId) || 0) || 0,
      kind: String((payload && payload.kind) || ''),
      quickActions: payload && payload.quickActions === true,
    }),
  attention: () => ipcRenderer.send('shell:attention'),
  setBusy: (active) => ipcRenderer.send('shell:set-busy', !!active),
  // 等待输入的会话数 → 托盘提示（「N 个会话等待输入」）
  setWaiting: (count) =>
    ipcRenderer.send('shell:set-waiting', { count: Number(count) || 0 }),
  // 主进程要求打开指定会话（点击通知 / 深链）→ 渲染进程切换会话并定位等待卡
  onOpenConversation: (callback) => {
    if (typeof callback !== 'function') return () => {}
    const handler = (_event, payload) => callback(payload)
    ipcRenderer.on('shell:open-conversation', handler)
    return () => ipcRenderer.removeListener('shell:open-conversation', handler)
  },
  // 通知上的「批准/拒绝」「确认执行/拒绝」按钮 → 渲染进程走正常 resume 流程
  onNotificationAction: (callback) => {
    if (typeof callback !== 'function') return () => {}
    const handler = (_event, payload) => callback(payload)
    ipcRenderer.on('shell:notification-action', handler)
    return () => ipcRenderer.removeListener('shell:notification-action', handler)
  },
  // 后台无法自动处理通知按钮时回报主进程：弹回窗口并定位待确认卡
  notificationActionFallback: (payload) =>
    ipcRenderer.send('shell:notification-action-fallback', {
      convId: Number((payload && payload.convId) || 0) || 0,
      kind: String((payload && payload.kind) || ''),
      action: String((payload && payload.action) || ''),
    }),
  setTitleBarTheme: (payload) =>
    ipcRenderer.send('shell:titlebar', {
      color: String((payload && payload.color) || ''),
      symbolColor: String((payload && payload.symbolColor) || ''),
    }),
  // 主界面主题 / 风格 / 字体快照：主进程持久化并用于启动页 / 原生标题栏
  setAppearance: (payload) =>
    ipcRenderer.send('shell:appearance', payload && typeof payload === 'object' ? payload : {}),
  // C3：全局 API Token（桌面端 per-launch 内存令牌；主进程经同步 IPC 返回，不落 localStorage）。
  // 每次请求实时读取，主进程更新令牌后已打开窗口无需重载即可使用新令牌。
  getApiToken: () => {
    try {
      return String(ipcRenderer.sendSync('shell:get-api-token') || '')
    } catch {
      return ''
    }
  },
  // 应用设置面板
  getAppVersion: () => ipcRenderer.invoke('shell:get-app-version'),
  getDesktopConfig: () => ipcRenderer.invoke('shell:get-desktop-config'),
  saveDesktopConfig: (patch) => ipcRenderer.invoke('shell:save-desktop-config', patch || {}),
  resetDesktopConfig: () => ipcRenderer.invoke('shell:reset-desktop-config'),
  checkForUpdates: () => ipcRenderer.invoke('shell:check-updates'),
  getUpdateState: () => ipcRenderer.invoke('shell:get-update-state'),
  openUpdatePage: () => ipcRenderer.invoke('shell:open-update-page'),
  installUpdate: () => ipcRenderer.invoke('shell:install-update'),
  onUpdateState: (callback) => {
    if (typeof callback !== 'function') return () => {}
    const handler = (_event, state) => callback(state)
    ipcRenderer.on('shell:update-state', handler)
    return () => ipcRenderer.removeListener('shell:update-state', handler)
  },
  openConnectionSettings: () => ipcRenderer.invoke('shell:open-connection-settings'),
  openLogs: () => ipcRenderer.invoke('shell:open-logs'),
  // 扩展安装包选择：主进程负责文件对话框与 sha256 计算（不暴露任意文件读取）
  pickExtensionPackage: () => ipcRenderer.invoke('shell:pick-extension-package'),
  // 正文文件引用：主进程负责 projectRoot 边界、敏感文件与大小校验。
  revealPath: (payload) =>
    ipcRenderer.invoke('shell:reveal-path', {
      path: String((payload && payload.path) || ''),
      baseDir: String((payload && payload.baseDir) || ''),
    }),
  readFilePath: (payload) =>
    ipcRenderer.invoke('shell:read-file', {
      path: String((payload && payload.path) || ''),
      baseDir: String((payload && payload.baseDir) || ''),
    }),
  // 在系统默认编辑器中打开工作区文本/代码文件（改动审查用；主进程校验路径边界）
  openPath: (payload) =>
    ipcRenderer.invoke('shell:open-path', {
      path: String((payload && payload.path) || ''),
      baseDir: String((payload && payload.baseDir) || ''),
    }),
  // 工作区作用域（用户选定的工作区可在仓库外）：打开目录 / 定位文件 / 预览 / 编辑器打开
  openDirectory: (payload) =>
    ipcRenderer.invoke('shell:open-directory', {
      path: String((payload && payload.path) || ''),
    }),
  revealWorkspacePath: (payload) =>
    ipcRenderer.invoke('shell:reveal-workspace-path', {
      workspace: String((payload && payload.workspace) || ''),
      path: String((payload && payload.path) || ''),
    }),
  readWorkspacePath: (payload) =>
    ipcRenderer.invoke('shell:read-workspace-path', {
      workspace: String((payload && payload.workspace) || ''),
      path: String((payload && payload.path) || ''),
    }),
  openWorkspacePath: (payload) =>
    ipcRenderer.invoke('shell:open-workspace-path', {
      workspace: String((payload && payload.workspace) || ''),
      path: String((payload && payload.path) || ''),
    }),
  // 诊断包：读取桌面端日志目录尾部（最多 5 个文件，主进程限长）
  readDiagnosticsLogs: (payload) =>
    ipcRenderer.invoke('shell:read-diagnostics-logs', payload || {}),
  // 桌面端本地终端：执行单条命令并流式接收输出/退出事件
  terminalInfo: () => ipcRenderer.invoke('shell:terminal-info'),
  terminalRun: (payload) =>
    ipcRenderer.invoke('shell:terminal-run', {
      id: String((payload && payload.id) || ''),
      command: String((payload && payload.command) || ''),
      cwd: String((payload && payload.cwd) || ''),
      conversationId: Number((payload && payload.conversationId) || 0) || null,
      conversationTitle: String((payload && payload.conversationTitle) || ''),
      tabId: String((payload && payload.tabId) || ''),
      origin: String((payload && payload.origin) || 'manual'),
    }),
  terminalKill: (payload) =>
    ipcRenderer.invoke('shell:terminal-kill', {
      id: String((payload && payload.id) || ''),
    }),
  terminalActive: () => ipcRenderer.invoke('shell:terminal-active'),
  terminalInstanceId: () => ipcRenderer.invoke('shell:terminal-instance-id'),
  onTerminalEvent: (callback) => {
    if (typeof callback !== 'function') return () => {}
    const handler = (_event, payload) => callback(payload)
    ipcRenderer.on('shell:terminal-event', handler)
    return () => ipcRenderer.removeListener('shell:terminal-event', handler)
  },
  // 退出确认选择「退出并终止」：主进程先让渲染层把运行中进程标记为 interrupted/app_quit
  // 并同步到后端，再 killAll；渲染层处理完调用 quitReady（主进程有超时兜底）。
  onQuitPrepare: (callback) => {
    if (typeof callback !== 'function') return () => {}
    const handler = (_event, payload) => callback(payload || {})
    ipcRenderer.on('shell:prepare-quit', handler)
    return () => ipcRenderer.removeListener('shell:prepare-quit', handler)
  },
  quitReady: (payload) => ipcRenderer.send('shell:quit-ready', payload || {}),
})

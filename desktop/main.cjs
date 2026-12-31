'use strict'

/** 知问桌面端主进程：单实例、boot 窗口 → 主窗口、安全策略、IPC、退出时序。 */

const { app, BrowserWindow, Menu, Notification, Tray, dialog, globalShortcut, ipcMain, nativeImage, nativeTheme, net, powerSaveBlocker, session, shell } = require('electron')
const { autoUpdater } = require('electron-updater')
const crypto = require('crypto')
const fs = require('fs')
const http = require('http')
const https = require('https')
const os = require('os')
const path = require('path')

const config = require('./lib/config.cjs')
const probe = require('./lib/probe.cjs')
const updates = require('./lib/updates.cjs')
const fileLinks = require('./lib/file-links.cjs')
const terminal = require('./lib/terminal.cjs')
const quitGuard = require('./lib/quit-guard.cjs')
const backendSource = require('./lib/backend-source.cjs')
const startup = require('./lib/startup.cjs')
const attention = require('./lib/attention.cjs')
const { BootFlow } = require('./lib/bootflow.cjs')

const APP_ID = 'com.zhiwen.desktop'
const BOOT_STATE_CHANNEL = 'boot:state'
const devRepoRoot = path.resolve(__dirname, '..')
const SHOT_DIR = process.env.ZHIWEN_SHOT_DIR || ''
const ICON_256 = path.join(__dirname, 'assets', 'icon-256.png')
const TRAY_ICON = path.join(__dirname, 'assets', 'tray-32.png')

// 统一 dev/打包版本的 userData 路径（%APPDATA%\zhiwen-desktop），配置互通；
// ZHIWEN_APP_NAME 仅供开发/验证时隔离第二实例（独立 userData 与单实例锁）
app.setName(process.env.ZHIWEN_APP_NAME || 'zhiwen-desktop')
app.setAppUserModelId(APP_ID)

let currentConfig = null
let bootWindow = null
let mainWindow = null
// C3：当前主窗口的 API Token（桌面端 per-launch 内存令牌；仅经 preload/IPC 提供给渲染层，不落盘）
let mainWindowToken = ''
let bootflow = null
let quitting = false
let quitConfirmed = false
let quitPromptOpen = false
let quitGateRunning = false
let quitReadyResolver = null
let autoQuitScheduled = false
// 本次 Electron 启动实例 id：桌面终端登记 owner_instance + 重启后 reconcile 用
const INSTANCE_ID = `desk_${crypto.randomUUID()}`
let tray = null
let busyActive = false
// 渲染进程同步的「等待输入」会话数（审批 / 计划确认 / 提问）
let waitingSessionCount = 0
let powerBlockerId = null
let lastFlowPhase = 'idle'
let lastFlowMessage = ''
let suppressQuitOnClose = false
let allowedShellOrigin = ''
let activeHotkey = ''
let pendingConvId = null
let pendingConvKind = ''
// 保留最近发出的通知对象，避免被 GC 后 Windows 通知点击/按钮事件丢失（有上限）
const activeNotifications = new Set()
// Windows 自定义 toast tag → 跳转目标（结构化 activation 只认这里的 tag）
const notificationTargets = new Map()
const NOTIFICATION_TARGET_MAX = 200
let lastFlowState = null
let bootInitialState = null
let bootAutoStart = null
let bootAutoStartRunner = null

const UPDATE_REPO = 'mortal7777777/zhiwen-Rag-Agent'
const UPDATE_RELEASES_PAGE = `https://github.com/${UPDATE_REPO}/releases`
const UPDATE_RELEASES_API = `https://api.github.com/repos/${UPDATE_REPO}/releases?per_page=30`
// idle | checking | up-to-date | available | downloading | downloaded | error
let updateState = {
  status: 'idle',
  manual: false,
  currentVersion: '',
  version: '',
  progress: 0,
  message: '',
  checkedAt: 0,
}
let updateCheckPhase = 'idle' // idle | checking | settled
let updateCheckWatchdog = null
let updateDialogOpen = false

const gotLock = app.requestSingleInstanceLock()
if (!gotLock) {
  app.quit()
} else {
  app.on('second-instance', (_event, argv) => {
    showAppWindow()
    const link = parseDeepLink(argv)
    if (link) applyDeepLink(link)
  })

  app.whenReady().then(async () => {
    currentConfig = config.load()
    installAppMenu()
    bootflow = createBootFlow()
    registerIpc()
    createTray()
    registerGlobalHotkey(currentConfig.globalHotkey)
    applyLoginItem(currentConfig.launchAtLogin)
    registerProtocolClient()
    setupAutoUpdater()
    registerNotificationActivation()
    const initialLink = parseDeepLink(process.argv)
    if (initialLink) {
      pendingConvId = initialLink.conv
      pendingConvKind = initialLink.kind || ''
    }

    if (process.env.ZHIWEN_AUTOSTART === '1') {
      createBootWindow({
        autoStart: { mode: currentConfig.mode, remoteBaseUrl: currentConfig.remoteBaseUrl },
      })
      return
    }

    // 启动决策：
    // - 首次使用 / 配置不全 → 显示启动器，由用户手动选择并点击启动；
    // - 已有有效配置 → 静默按上次连接方式直接启动（不显示启动器），
    //   核心就绪后由 BootFlow 直接打开主窗口；运行期失败时再回退启动器显示错误。
    const last = lastConnectionTarget()
    const decision = resolveStartupDecision(last)
    if (decision.mode === 'direct' && decision.target) {
      bootflow.run(decision.target.mode, {
        remoteBaseUrl: decision.target.remoteBaseUrl,
      })
      return
    }
    createBootWindow()
  })
}

/** 结合当前配置与本地资源判断：静默直启还是显示启动器。 */
function resolveStartupDecision(last) {
  const paths = resolveProjectPaths()
  return startup.resolveStartDecision({
    config: currentConfig,
    lastTarget: last,
    validateRemoteUrl: config.validateRemoteUrl,
    hasBackend: !!(paths.backendCore || paths.repoRoot),
    hasDist: fs.existsSync(path.join(paths.distDir, 'index.html')),
  })
}

app.on('window-all-closed', () => {
  app.quit()
})

app.on('will-quit', () => {
  terminal.killAll()
  try {
    globalShortcut.unregisterAll()
  } catch {
    // 忽略
  }
  activeHotkey = ''
  if (powerBlockerId != null) {
    try {
      powerSaveBlocker.stop(powerBlockerId)
    } catch {
      // 忽略
    }
    powerBlockerId = null
  }
  if (tray) {
    try {
      tray.destroy()
    } catch {
      // 忽略
    }
    tray = null
  }
})

/** 是否有对话任务在生成，或终端（含后台标签/已收起面板）有命令运行。 */
function hasRunningWork() {
  return quitGuard.hasRunningWork({
    busyActive,
    terminalCommands: terminal.activeCommands(),
  })
}

function backendApiBase() {
  if (!currentConfig) return ''
  if (currentConfig.mode === 'remote') {
    return String(currentConfig.remoteBaseUrl || '').trim().replace(/\/+$/, '')
  }
  return 'http://127.0.0.1:8000'
}

function backendApiToken() {
  if (bootflow && bootflow.effectiveToken) return bootflow.effectiveToken
  if (currentConfig && currentConfig.apiToken) return currentConfig.apiToken
  return process.env.ZHIWEN_API_TOKEN || ''
}

function httpGetJsonWithHeaders(urlString, headers, timeoutMs = 900) {
  return new Promise((resolve) => {
    let url
    try {
      url = new URL(urlString)
    } catch {
      return resolve({ ok: false, error: 'bad-url' })
    }
    const mod = url.protocol === 'https:' ? https : http
    const req = mod.get(url, { timeout: timeoutMs, headers }, (res) => {
      const chunks = []
      let size = 0
      res.on('data', (chunk) => {
        size += chunk.length
        if (size <= 128 * 1024) chunks.push(chunk)
      })
      res.on('end', () => {
        let body = null
        try {
          body = JSON.parse(Buffer.concat(chunks).toString('utf8'))
        } catch {
          // 非 JSON 按失败处理
        }
        resolve({ ok: true, statusCode: res.statusCode, body })
      })
    })
    req.on('timeout', () => req.destroy(new Error('timeout')))
    req.on('error', (err) => resolve({ ok: false, error: err && err.message ? err.message : 'error' }))
  })
}

/** 后端登记表里运行中的进程（含 bash_bg）；后端不可达返回 null（退回本地列表）。 */
async function fetchBackendRunningGroups(timeoutMs = 900) {
  const base = backendApiBase()
  if (!base) return null
  try {
    const token = backendApiToken()
    const headers = { accept: 'application/json' }
    if (token) headers.authorization = `Bearer ${token}`
    const result = await httpGetJsonWithHeaders(
      `${base}/api/session-processes/running`,
      headers,
      timeoutMs,
    )
    if (
      !result.ok ||
      result.statusCode !== 200 ||
      !result.body ||
      !Array.isArray(result.body.groups)
    ) {
      return null
    }
    return result.body.groups
  } catch {
    return null
  }
}

/** 汇总本地终端 + 后端进程（bash_bg 等），按会话分组供退出/关闭确认弹窗使用。 */
async function collectRunningWork() {
  const local = terminal.activeCommands()
  const localIds = new Set(local.map((item) => String(item.id)))
  const backendGroups = await fetchBackendRunningGroups()
  const byConv = new Map()
  const ensureGroup = (convId, title) => {
    const key = convId != null ? String(convId) : 'none'
    if (!byConv.has(key)) {
      byConv.set(key, { conv_id: convId, title: String(title || ''), commands: [] })
    }
    const group = byConv.get(key)
    if (!group.title && title) group.title = String(title)
    return group
  }
  if (backendGroups) {
    for (const raw of backendGroups) {
      const convId = raw.conv_id != null ? raw.conv_id : raw.conversation_id != null ? raw.conversation_id : null
      const group = ensureGroup(convId, raw.title || '')
      for (const item of Array.isArray(raw.commands) ? raw.commands : []) {
        if (localIds.has(String(item.id || ''))) continue
        group.commands.push({
          id: item.id,
          command: item.command,
          kind: item.kind || 'terminal',
          origin: item.origin || '',
        })
      }
    }
  }
  for (const item of local) {
    const convId = item.conversationId != null ? item.conversationId : null
    const group = ensureGroup(convId, item.conversationTitle || '')
    group.commands.push({
      id: item.id,
      command: item.command,
      kind: 'terminal',
      origin: item.origin || 'manual',
    })
  }
  const groups = [...byConv.values()].filter((group) => group.commands.length > 0)
  for (const group of groups) {
    if (!group.title) {
      group.title = group.conv_id != null ? `会话 #${group.conv_id}` : '未归属会话'
    }
  }
  const total = groups.reduce((sum, group) => sum + group.commands.length, 0)
  return { busyActive, groups, total }
}

function visibleDialogParent() {
  for (const win of [mainWindow, bootWindow]) {
    if (win && !win.isDestroyed() && win.isVisible()) return win
  }
  return null
}

/** 弹窗确认正在运行的任务/终端进程；返回 cancel | tray | quit | none。 */
async function promptRunningWork({ allowMinimizeToTray = false, work = null } = {}) {
  if (quitPromptOpen) return 'cancel'
  const running = work || (await collectRunningWork())
  const prompt = quitGuard.buildQuitPrompt({
    busyActive: running.busyActive,
    terminalCommands: terminal.activeCommands(),
    runningGroups: running.groups,
    allowMinimizeToTray,
  })
  if (!prompt) return 'none'
  quitPromptOpen = true
  try {
    const options = {
      type: prompt.type,
      title: prompt.title,
      message: prompt.message,
      detail: prompt.detail,
      buttons: prompt.buttons,
      defaultId: prompt.defaultId,
      cancelId: prompt.cancelId,
      noLink: prompt.noLink,
    }
    const parent = visibleDialogParent()
    const result = parent
      ? await dialog.showMessageBox(parent, options)
      : await dialog.showMessageBox(options)
    return quitGuard.actionForResponse(prompt, result.response)
  } catch {
    return 'cancel'
  } finally {
    quitPromptOpen = false
  }
}

/** 通知渲染层把运行中的本地终端块标记为 interrupted/app_quit 并同步后端，等回执或超时。 */
function prepareRendererQuit(deadlineMs = 800) {
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
  if (!win || win.webContents.isDestroyed()) return Promise.resolve()
  return new Promise((resolve) => {
    let settled = false
    const timer = setTimeout(() => finish(), deadlineMs + 250)
    function finish() {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (quitReadyResolver === finish) quitReadyResolver = null
      resolve()
    }
    quitReadyResolver = finish
    try {
      win.webContents.send('shell:prepare-quit', { deadlineMs })
    } catch {
      finish()
    }
  })
}

function hideWindowToTray({ notifyHint = false } = {}) {
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
  if (!win) return
  win.hide()
  updateTrayTooltip()
  if (notifyHint && currentConfig && !currentConfig.trayHintShown) {
    notifyUser(
      '知问仍在后台运行',
      '窗口已收进系统托盘，生成任务会继续。右键托盘图标可退出知问。',
      { force: true },
    )
    try {
      currentConfig = config.save({ trayHintShown: true })
    } catch {
      // 配置写失败不影响收起
    }
  }
}

async function handleWindowCloseRequest() {
  if (quitGateRunning || quitPromptOpen) return
  quitGateRunning = true
  try {
    const minimizeToTray = currentConfig && currentConfig.minimizeToTray !== false
    const work = await collectRunningWork()
    if (!work.busyActive && work.total === 0) {
      if (minimizeToTray) hideWindowToTray({ notifyHint: true })
      else {
        quitConfirmed = true
        app.quit()
      }
      return
    }
    const action = await promptRunningWork({ allowMinimizeToTray: minimizeToTray, work })
    if (action === 'tray') {
      hideWindowToTray()
      return
    }
    if (action === 'quit' || action === 'none') {
      await prepareRendererQuit(800)
      quitConfirmed = true
      app.quit()
    }
  } finally {
    quitGateRunning = false
  }
}

async function handleQuitWithRunningWork() {
  if (quitGateRunning || quitPromptOpen) return
  quitGateRunning = true
  try {
    const work = await collectRunningWork()
    if (!work.busyActive && work.total === 0) {
      quitConfirmed = true
      app.quit()
      return
    }
    const action = await promptRunningWork({ allowMinimizeToTray: false, work })
    if (action === 'quit' || action === 'none') {
      await prepareRendererQuit(800)
      quitConfirmed = true
      app.quit()
    }
  } finally {
    quitGateRunning = false
  }
}

// 退出时序：自己拉起的后端先收进程树（等端口释放），attached 的后端不杀
app.on('before-quit', (event) => {
  if (quitting) return
  // 运行态检查是异步的（要合并后端 bash_bg）：先拦下退出，由 gate 决定放行或确认
  if (!quitConfirmed) {
    event.preventDefault()
    void handleQuitWithRunningWork()
    return
  }
  quitting = true
  if (bootflow && bootflow.ownsBackend) {
    event.preventDefault()
    bootflow
      .shutdown()
      .catch(() => {})
      .finally(() => app.quit())
    setTimeout(() => app.quit(), 8000)
  }
})

function createBootFlow() {
  return new BootFlow({
    config: () => currentConfig,
    probe,
    validateRemoteUrl: config.validateRemoteUrl,
    paths: () => resolveProjectPaths(),
    logsDir: config.logsDir(),
    onState: handleFlowState,
    onReady: (payload) => handleFlowReady(payload),
    onBackendLost: handleBackendLost,
  })
}

/** 上一次成功连接的 mode/url（没有则返回 null）。 */
function lastConnectionTarget() {
  if (!currentConfig) return null
  const last = currentConfig.lastConnected || {}
  const mode = last.mode === 'remote' || last.mode === 'local' ? last.mode : ''
  if (!mode) return null
  return {
    mode,
    remoteBaseUrl:
      mode === 'remote'
        ? String(last.remoteBaseUrl || currentConfig.remoteBaseUrl || '').trim()
        : '',
  }
}

/** 连接成功：记住本次 mode/url（下次静默复用），再打开主窗口。 */
function handleFlowReady(payload) {
  const mode = payload && payload.mode === 'remote' ? 'remote' : 'local'
  const targetUrl =
    mode === 'remote'
      ? String((payload && payload.remoteBaseUrl) || currentConfig.remoteBaseUrl || '').trim()
      : ''
  try {
    currentConfig = config.save({
      setupComplete: true,
      mode,
      remoteBaseUrl: mode === 'remote' ? targetUrl : currentConfig.remoteBaseUrl,
      lastConnected: { mode, remoteBaseUrl: targetUrl, at: Date.now() },
    })
  } catch {
    // 配置写失败不阻断进入主界面
  }
  openMainWindow(payload.url, payload.token)
}

/**
 * 路径解析：
 * - 开发模式：仓库 = desktop 的上一级，dist = frontend/dist；
 * - 打包模式：dist 随包（resources/frontend-dist）；仓库根取自设置 projectRoot（可选）。
 * 后端来源优先级（阶段 2B）：内置冻结核心 sidecar（随包 resources/backend-core，
 * 开发模式 desktop/backend-core，可用 ZHIWEN_BACKEND_CORE 覆盖）→ 仓库 backend +
 * 本机 Python（开发/回退）→ remote 模式。冻结核心的 data/meta/logs 指向 userData。
 */
function resolveProjectPaths() {
  const configuredRoot =
    currentConfig && typeof currentConfig.projectRoot === 'string'
      ? currentConfig.projectRoot.trim()
      : ''
  const workspaceRoot = app.isPackaged ? configuredRoot : devRepoRoot
  const source = backendSource.resolveBackendSource({
    projectRoot: configuredRoot,
    isPackaged: app.isPackaged,
    resourcesPath: app.isPackaged ? process.resourcesPath : '',
    devRepoRoot,
    userDataDir: config.userDataDir(),
    env: process.env,
  })
  return {
    repoRoot: workspaceRoot,
    distDir: app.isPackaged
      ? path.join(process.resourcesPath, 'frontend-dist')
      : path.join(devRepoRoot, 'frontend', 'dist'),
    backendDir: source.kind === 'repo' ? source.backendDir : '',
    backendCore: source.kind === 'frozen' ? source.exePath : '',
    backendKind: source.kind,
    envLocalFile: source.envLocalFile,
    coreEnv: source.coreEnv,
  }
}

/** 原生标题栏按钮区配色：优先复用主界面最近一次主题 token（与启动器一致）。 */
function titleBarOverlayColors() {
  const appearance = currentConfig && currentConfig.appearance
  const color =
    appearance && /^#[0-9a-fA-F]{6}$/.test(appearance.color || '')
      ? appearance.color
      : ''
  if (color) {
    const symbolColor = /^#[0-9a-fA-F]{6}$/.test(appearance.symbolColor || '')
      ? appearance.symbolColor
      : nativeTheme.shouldUseDarkColors
        ? '#98a2b3'
        : '#4b5563'
    return { color, symbolColor, height: 40 }
  }
  return nativeTheme.shouldUseDarkColors
    ? { color: '#0f1115', symbolColor: '#98a2b3', height: 40 }
    : { color: '#f5f6f8', symbolColor: '#4b5563', height: 40 }
}

function createBootWindow({ settings = false, autoStart = null, initialState = null } = {}) {
  if (bootWindow && !bootWindow.isDestroyed()) {
    if (bootWindow.isMinimized()) bootWindow.restore()
    bootWindow.show()
    bootWindow.focus()
    return
  }
  const overlay = titleBarOverlayColors()
  bootInitialState = initialState || null
  bootAutoStart = autoStart || null
  bootAutoStartRunner = null
  bootWindow = new BrowserWindow({
    width: 760,
    height: 680,
    minWidth: 640,
    minHeight: 560,
    show: false,
    autoHideMenuBar: true,
    title: '知问 ZhiWen',
    icon: ICON_256,
    titleBarStyle: 'hidden',
    titleBarOverlay: overlay,
    backgroundColor: overlay.color,
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      spellcheck: false,
    },
  })
  const bootQuery = {}
  if (settings) bootQuery.settings = '1'
  if (autoStart) bootQuery.auto = '1'
  bootWindow.loadFile(
    path.join(__dirname, 'boot', 'index.html'),
    Object.keys(bootQuery).length ? { query: bootQuery } : undefined
  )
  bootWindow.once('ready-to-show', () => {
    if (bootWindow && !bootWindow.isDestroyed()) bootWindow.show()
  })
  bootWindow.webContents.setWindowOpenHandler(({ url }) => {
    safeOpenExternal(url)
    return { action: 'deny' }
  })
  // 自动恢复路径：boot.js 初始化完成（注册 onState + 读完状态）后发 ready，
  // 主进程再启动 BootFlow；兜底 1.2s 计时避免 preload/页面异常时永远不启动。
  let autoStarted = false
  const runAutoStart = () => {
    if (autoStarted) return
    autoStarted = true
    const target = bootAutoStart
    bootAutoStart = null
    bootAutoStartRunner = null
    if (!target || !bootflow || bootflow.running) return
    bootflow.run(target.mode === 'remote' ? 'remote' : 'local', {
      remoteBaseUrl: target.remoteBaseUrl || '',
    })
  }
  bootAutoStartRunner = runAutoStart
  if (autoStart) {
    bootWindow.webContents.once('did-finish-load', () => {
      setTimeout(() => {
        if (bootWindow && !bootWindow.isDestroyed() && bootAutoStartRunner) bootAutoStartRunner()
      }, 1200)
    })
  }
  const onThemeUpdated = () => {
    if (!bootWindow || bootWindow.isDestroyed()) return
    try {
      bootWindow.setTitleBarOverlay(titleBarOverlayColors())
    } catch {
      // 忽略
    }
  }
  nativeTheme.on('updated', onThemeUpdated)
  bootWindow.on('closed', () => {
    nativeTheme.removeListener('updated', onThemeUpdated)
    bootWindow = null
    bootInitialState = null
    bootAutoStart = null
    bootAutoStartRunner = null
  })
}

function handleFlowState(state) {
  console.log('[state]', state.phase, '-', state.message)
  lastFlowPhase = state.phase
  lastFlowMessage = state.message || ''
  lastFlowState = state
  updateTrayTooltip()
  if (bootWindow && !bootWindow.isDestroyed()) {
    bootWindow.webContents.send(BOOT_STATE_CHANNEL, state)
  } else if (state.phase === 'error' && !quitting) {
    // 静默启动失败（服务拉不起来/端口冲突等）：此时才把启动器带上错误亮出来
    createBootWindow({ initialState: state })
  }
  if (state.phase === 'error') {
    shot('boot-error', 120)
    maybeAutoQuitAfterError()
  } else {
    // boot 窗口在进入主界面后马上关闭，截图延迟必须小
    shot('boot-' + state.phase, 60)
  }
}

function maybeAutoQuitAfterError() {
  const ms = Number(process.env.ZHIWEN_AUTO_QUIT_MS || 0)
  if (!ms || autoQuitScheduled) return
  autoQuitScheduled = true
  setTimeout(() => app.quit(), 2500)
}

function openMainWindow(url, token) {
  mainWindowToken = String(token || '')
  if (mainWindow && !mainWindow.isDestroyed()) return
  const winCfg = currentConfig.window || {}
  const options = {
    width: winCfg.width || 1280,
    height: winCfg.height || 800,
    minWidth: 960,
    minHeight: 640,
    show: false,
    autoHideMenuBar: true,
    title: '知问 ZhiWen',
    icon: ICON_256,
    titleBarStyle: 'hidden',
    // 初始跟随系统深浅色；前端挂载后会经 shell:titlebar 按界面主题校正
    titleBarOverlay: titleBarOverlayColors(),
    backgroundColor: nativeTheme.shouldUseDarkColors ? '#0e1014' : '#ffffff',
    webPreferences: {
      preload: path.join(__dirname, 'preload-main.cjs'),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      spellcheck: false,
      // 最小化/被遮挡时不要节流渲染：SSE 增量与打字机不能断
      backgroundThrottling: false,
    },
  }
  if (Number.isFinite(winCfg.x) && Number.isFinite(winCfg.y)) {
    options.x = winCfg.x
    options.y = winCfg.y
  }
  mainWindow = new BrowserWindow(options)
  if (winCfg.maximized) mainWindow.maximize()

  let allowedOrigin = ''
  try {
    allowedOrigin = new URL(url).origin
  } catch {
    // url 由 bootflow 保证合法
  }
  allowedShellOrigin = allowedOrigin
  const wc = mainWindow.webContents
  wc.setWindowOpenHandler(({ url: target }) => {
    safeOpenExternal(target)
    return { action: 'deny' }
  })
  const guardNavigation = (event, target) => {
    let origin = ''
    try {
      origin = new URL(target).origin
    } catch {
      // 非法 URL 一律拦下
    }
    if (origin && origin === allowedOrigin) return
    event.preventDefault()
    safeOpenExternal(target)
  }
  wc.on('will-navigate', guardNavigation)
  wc.on('will-redirect', guardNavigation)

  let shown = false
  let destroyingForError = false

  const reveal = () => {
    if (shown || !mainWindow || mainWindow.isDestroyed()) return
    shown = true
    mainWindow.show()
    mainWindow.focus()
    updateTrayTooltip()
    if (bootflow) bootflow.markOnline()
    if (bootWindow && !bootWindow.isDestroyed()) bootWindow.close()
    shot('main-online')
    if (pendingConvId) {
      const convId = pendingConvId
      const kind = pendingConvKind
      pendingConvId = null
      pendingConvKind = ''
      navigateToConversation(convId, kind)
    }
    // 稳态截图（等首屏设置/会话数据加载完成）
    setTimeout(() => shot('main-steady', 0), 3000)
    scheduleAutoQuit()
  }

  // C3：不再用 executeJavaScript 把 token 写进 localStorage（明文落盘）；
  // 渲染层经 preload 的 shell:get-api-token（同步 IPC）按需读取主进程内存中的令牌
  wc.on('did-finish-load', () => {
    reveal()
  })

  wc.on('did-fail-load', (_event, code, description, validatedURL, isMainFrame) => {
    if (!isMainFrame || code === -3 || shown) return
    destroyingForError = true
    if (bootflow) bootflow.reportLoadError('界面加载失败', `${description}（${validatedURL || url}）`)
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.destroy()
    mainWindow = null
  })

  wc.on('render-process-gone', (_event, details) => {
    const reason = details && details.reason ? details.reason : 'unknown'
    if (shown) {
      const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
      dialog
        .showMessageBox(win, { type: 'error', title: '知问', message: '界面进程异常退出', detail: '原因：' + reason })
        .catch(() => {})
      return
    }
    destroyingForError = true
    if (bootflow) bootflow.reportLoadError('界面进程启动失败', '原因：' + reason)
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.destroy()
    mainWindow = null
  })

  mainWindow.on('focus', () => mainWindow && !mainWindow.isDestroyed() && mainWindow.flashFrame(false))
  mainWindow.on('close', (event) => {
    persistBounds(mainWindow)
    if (quitting || destroyingForError) return
    // 运行态检查是异步的（合并后端 bash_bg）：统一由 gate 决定收托盘 / 确认终止
    event.preventDefault()
    void handleWindowCloseRequest()
  })
  mainWindow.on('closed', () => {
    terminal.killAll()
    setBusyState(false)
    mainWindow = null
    mainWindowToken = ''
    if (suppressQuitOnClose) {
      suppressQuitOnClose = false
      return
    }
    if (!quitting && !destroyingForError) app.quit()
  })

  mainWindow.loadURL(url)

  // preload 极早期 documentElement 可能未就绪，标题栏高度用注入样式兜底
  mainWindow.webContents
    .insertCSS('html { --titlebar-h: 40px; }')
    .catch(() => {})

  // 开发验证：确认主窗口薄桥可用，并走一遍通知/运行态链路
  if (process.env.ZHIWEN_VERIFY_BRIDGE === '1') {
    setTimeout(async () => {
      try {
        const ok = await wc.executeJavaScript(
          "typeof window.zhiwenShell === 'object' && !!window.zhiwenShell"
        )
        console.log('[verify] shell bridge:', ok)
        if (ok) {
          await wc.executeJavaScript(
            "window.zhiwenShell.notify({ title: '知问测试', body: '通知链路验证' }); window.zhiwenShell.setBusy(true)"
          )
          setTimeout(() => {
            wc.executeJavaScript("window.zhiwenShell.setBusy(false)").catch(() => {})
          }, 1500)
          // 关闭到托盘：close 应被拦截为 hide，应用不退出
          setTimeout(() => {
            try {
              mainWindow.close()
              setTimeout(() => {
                const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
                console.log('[verify] close-to-tray:', win ? !win.isVisible() : 'window-gone', 'tray:', !!tray)
                if (win) {
                  win.show()
                  win.focus()
                }
              }, 600)
            } catch (err) {
              console.log('[verify] close-to-tray failed', err && err.message ? err.message : err)
            }
          }, 2600)
        }
      } catch (err) {
        console.log('[verify] failed', err && err.message ? err.message : err)
      }
    }, 1200)
  }

  // 开发验证：应用设置面板（读取配置 + 打开设置 → 应用设置页并截图）
  if (process.env.ZHIWEN_SHOW_DESKTOP_SETTINGS === '1') {
    setTimeout(async () => {
      try {
        const cfg = await wc.executeJavaScript(
          "window.zhiwenShell && window.zhiwenShell.getDesktopConfig ? window.zhiwenShell.getDesktopConfig() : null"
        )
        console.log('[verify] desktop config:', JSON.stringify(cfg))
        await wc.executeJavaScript(`(function(){
          const gear = document.querySelector('button[aria-label="打开设置"]')
          if (gear) gear.click()
          setTimeout(function(){
            const tabs = Array.from(document.querySelectorAll('.settings-tab'))
            const target = tabs.find(function(t){ return (t.textContent || '').includes('应用设置') })
            if (target) target.click()
          }, 400)
          return true
        })()`)
        setTimeout(() => shot('settings-desktop', 0), 1400)
        // 手动触发一次检查更新，验证打包版的 electron-updater + GitHub 兜底链路
        if (process.env.ZHIWEN_CHECK_UPDATES === '1') {
          setTimeout(async () => {
            try {
              const before = await wc.executeJavaScript('window.zhiwenShell.getUpdateState()')
              console.log('[verify] update state before:', JSON.stringify(before))
              const started = await wc.executeJavaScript('window.zhiwenShell.checkForUpdates()')
              console.log('[verify] update check started:', JSON.stringify(started))
              setTimeout(async () => {
                const after = await wc.executeJavaScript('window.zhiwenShell.getUpdateState()')
                console.log('[verify] update state settled:', JSON.stringify(after))
                shot('update-check', 0)
              }, 10000)
            } catch (err) {
              console.log('[verify] update check failed', err && err.message ? err.message : err)
            }
          }, 2200)
        }
      } catch (err) {
        console.log('[verify] settings pane failed', err && err.message ? err.message : err)
      }
    }, 1500)
  }

  // 开发验证：设置窗口（settings 模式）+ 深链解析
  if (process.env.ZHIWEN_VERIFY_P1 === '1') {
    setTimeout(() => {
      openSettingsWindow()
      setTimeout(async () => {
        try {
          if (SHOT_DIR && bootWindow && !bootWindow.isDestroyed()) {
            const image = await bootWindow.capturePage()
            fs.mkdirSync(SHOT_DIR, { recursive: true })
            fs.writeFileSync(path.join(SHOT_DIR, `settings-window-${Date.now()}.png`), image.toPNG())
            console.log('[verify] settings window shot')
          }
        } catch (err) {
          console.log('[verify] settings shot failed', err && err.message ? err.message : err)
        }
        const link = parseDeepLink(['zhiwen://chat?conv=42'])
        console.log('[verify] deeplink parse:', JSON.stringify(link))
        applyDeepLink(link)
        // 设置页「保存并应用」重连：主窗应被销毁后重建（boot 流程就绪后自动关本窗）
        setTimeout(() => {
          if (bootWindow && !bootWindow.isDestroyed()) {
            bootWindow.webContents
              .executeJavaScript("document.getElementById('btnStart').click(); true")
              .catch(() => {})
            console.log('[verify] settings apply clicked')
          }
        }, 1500)
      }, 1000)
    }, 6000)
  }
}

function handleBackendLost(info) {
  const detail = info && info.code != null ? `退出码：${info.code}` : info && info.error ? info.error.message : ''
  notifyUser('本机后端已退出', (detail ? detail + '，' : '') + '正在回到启动页，可重连', { force: true })
  // 应用内重连：销毁主窗、回到 boot 页并重新跑启动流程（不重启整个应用）
  if (bootWindow && !bootWindow.isDestroyed()) {
    if (bootflow) bootflow.run(currentConfig.mode)
    return
  }
  suppressQuitOnClose = true
  if (mainWindow && !mainWindow.isDestroyed()) mainWindow.destroy()
  mainWindow = null
  createBootWindow({
    autoStart: { mode: currentConfig.mode, remoteBaseUrl: currentConfig.remoteBaseUrl },
  })
}

function persistBounds(win) {
  if (!win || win.isDestroyed()) return
  try {
    const maximized = win.isMaximized()
    const b = maximized ? win.getNormalBounds() : win.getBounds()
    currentConfig = config.save({ window: { x: b.x, y: b.y, width: b.width, height: b.height, maximized } })
  } catch {
    // 窗口位置记忆失败不阻断退出
  }
}

function safeOpenExternal(target) {
  try {
    const u = new URL(target)
    if (u.protocol === 'http:' || u.protocol === 'https:') shell.openExternal(target)
  } catch {
    // 非 http(s) 链接不打开
  }
}

function shot(name, delayMs = 300) {
  if (!SHOT_DIR) return
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : bootWindow
  if (!win || win.isDestroyed()) return
  setTimeout(async () => {
    if (!win || win.isDestroyed()) {
      console.log('[shot] skipped (window closed):', name)
      return
    }
    try {
      const image = await win.capturePage()
      fs.mkdirSync(SHOT_DIR, { recursive: true })
      fs.writeFileSync(path.join(SHOT_DIR, `${name}-${Date.now()}.png`), image.toPNG())
      console.log('[shot] saved:', name)
    } catch (err) {
      console.log('[shot] failed:', name, err && err.message ? err.message : err)
    }
  }, delayMs)
}

function scheduleAutoQuit() {
  if (autoQuitScheduled) return
  const ms = Number(process.env.ZHIWEN_AUTO_QUIT_MS || 0)
  if (!ms) return
  autoQuitScheduled = true
  setTimeout(() => app.quit(), ms)
}

function installAppMenu() {
  const isDev = !app.isPackaged
  const viewItems = [
    {
      label: '重新加载',
      accelerator: 'CmdOrCtrl+R',
      click: () => {
        const win = focusedWindow()
        if (win) win.reload()
      },
    },
    { type: 'separator' },
    { role: 'zoomIn', label: '放大' },
    { role: 'zoomOut', label: '缩小' },
    { role: 'resetZoom', label: '实际大小' },
    { type: 'separator' },
    { role: 'togglefullscreen', label: '全屏' },
  ]
  if (isDev) {
    viewItems.push({ type: 'separator' })
    viewItems.push({
      label: '开发者工具',
      accelerator: 'F12',
      click: () => {
        const win = focusedWindow()
        if (win) win.webContents.toggleDevTools()
      },
    })
  }
  Menu.setApplicationMenu(
    Menu.buildFromTemplate([
      {
        label: '知问',
        submenu: [
          { label: '连接设置…', click: () => openSettingsWindow() },
          { label: '检查更新…', click: () => checkForUpdates(true) },
          { type: 'separator' },
          { label: '打开日志目录', click: () => shell.openPath(config.logsDir()) },
          { type: 'separator' },
          { role: 'quit', label: '退出' },
        ],
      },
      {
        label: '编辑',
        submenu: [
          { role: 'undo', label: '撤销' },
          { role: 'redo', label: '重做' },
          { type: 'separator' },
          { role: 'cut', label: '剪切' },
          { role: 'copy', label: '复制' },
          { role: 'paste', label: '粘贴' },
          { role: 'selectAll', label: '全选' },
        ],
      },
      { label: '视图', submenu: viewItems },
      {
        label: '帮助',
        submenu: [
          {
            label: '关于知问桌面端',
            click: () =>
              dialog.showMessageBox({
                type: 'info',
                title: '知问 ZhiWen',
                message: '知问 ZhiWen 桌面客户端',
                detail: `版本 v${app.getVersion()}`,
              }),
          },
        ],
      },
    ])
  )
}

function focusedWindow() {
  const win = BrowserWindow.getFocusedWindow()
  if (win && !win.isDestroyed()) return win
  if (mainWindow && !mainWindow.isDestroyed()) return mainWindow
  if (bootWindow && !bootWindow.isDestroyed()) return bootWindow
  return null
}

function openSettingsWindow() {
  if (bootWindow && !bootWindow.isDestroyed()) {
    bootWindow.show()
    bootWindow.focus()
    return
  }
  createBootWindow({ settings: true })
}

/** 注册全局热键（空字符串 = 取消）；失败时尝试恢复原热键并返回 false。 */
function registerGlobalHotkey(accel) {
  const previous = activeHotkey
  try {
    if (activeHotkey) globalShortcut.unregister(activeHotkey)
  } catch {
    // 忽略
  }
  activeHotkey = ''
  if (!accel) return true
  try {
    const ok = globalShortcut.register(accel, () => toggleAppWindow())
    if (!ok) throw new Error('register returned false')
    activeHotkey = accel
    console.log('[hotkey] registered', accel)
    return true
  } catch (err) {
    console.log('[hotkey] failed', accel, err && err.message ? err.message : err)
    if (previous) {
      try {
        if (globalShortcut.register(previous, () => toggleAppWindow())) activeHotkey = previous
      } catch {
        // 恢复失败则保持无热键
      }
    }
    return false
  }
}

function toggleAppWindow() {
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : bootWindow
  if (!win || win.isDestroyed()) {
    showAppWindow()
    return
  }
  if (win.isVisible() && win.isFocused()) {
    win.hide()
  } else {
    if (win.isMinimized()) win.restore()
    win.show()
    win.focus()
  }
}

function applyLoginItem(enabled) {
  try {
    app.setLoginItemSettings({
      openAtLogin: !!enabled,
      path: process.execPath,
      args: process.defaultApp ? [path.resolve(process.argv[1])] : [],
    })
    console.log('[login-item]', !!enabled)
  } catch (err) {
    console.log('[login-item] failed', err && err.message ? err.message : err)
  }
}

function updateSnapshot() {
  return { ...updateState, currentVersion: app.getVersion() }
}

function pushUpdateState(patch) {
  updateState = { ...updateState, ...patch }
  const snapshot = updateSnapshot()
  updateTrayTooltip()
  if (mainWindow && !mainWindow.isDestroyed()) {
    try {
      mainWindow.webContents.send('shell:update-state', snapshot)
    } catch {
      // 窗口正在销毁时忽略
    }
  }
  return snapshot
}

function clearUpdateWatchdog() {
  if (updateCheckWatchdog) {
    clearTimeout(updateCheckWatchdog)
    updateCheckWatchdog = null
  }
}

function showUpdateDialog({
  type = 'info',
  message,
  detail = '',
  buttons = ['知道了'],
  openUrl = '',
  onResponse,
} = {}) {
  if (updateDialogOpen) return false
  updateDialogOpen = true
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
  const options = {
    type,
    title: '知问',
    message: String(message || ''),
    detail: String(detail || ''),
    buttons,
    defaultId: 0,
    cancelId: buttons.length - 1,
    noLink: true,
  }
  const promise = win ? dialog.showMessageBox(win, options) : dialog.showMessageBox(options)
  promise
    .then(({ response }) => {
      if (openUrl && response === 0) safeOpenExternal(openUrl)
      if (typeof onResponse === 'function') onResponse(response)
    })
    .catch(() => {})
    .finally(() => {
      updateDialogOpen = false
    })
  return true
}

function quitAndInstallUpdate() {
  try {
    autoUpdater.quitAndInstall(false, true)
  } catch (err) {
    console.log('[updater] quitAndInstall failed', err && err.message ? err.message : err)
    app.quit()
  }
}

function promptInstallUpdate(version) {
  showUpdateDialog({
    type: 'info',
    message: `新版本${version ? ' v' + version : ''}已就绪`,
    detail: '退出知问后会自动安装；也可以现在重启立即更新。',
    buttons: ['立即重启并更新', '稍后'],
    onResponse: (index) => {
      if (index === 0) quitAndInstallUpdate()
    },
  })
}

function friendlyUpdateError(err) {
  const message = err && err.message ? err.message : String(err || '')
  if (/Cannot find latest\.yml|404|HttpError/i.test(message)) return '自动更新源暂无可用的版本信息'
  if (/ENOTFOUND|ECONN|ETIMEDOUT|EAI_AGAIN|timeout|超时/i.test(message)) return '网络连接失败'
  return message || '未知错误'
}

/** 用 Electron net 取 GitHub Releases；系统代理失败（403/限流/超时）后直连重试。 */
function requestJson(url, sessionRef, timeoutMs) {
  return new Promise((resolve, reject) => {
    let settled = false
    const finish = (fn, value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      fn(value)
    }
    const options = { url, method: 'GET' }
    if (sessionRef) options.session = sessionRef
    const request = net.request(options)
    request.setHeader('User-Agent', 'zhiwen-desktop')
    request.setHeader('Accept', 'application/vnd.github+json')
    const timer = setTimeout(() => {
      try {
        request.abort()
      } catch {
        // 忽略
      }
      finish(reject, new Error('请求超时'))
    }, timeoutMs)
    request.on('response', (response) => {
      const chunks = []
      response.on('data', (chunk) => chunks.push(Buffer.from(chunk)))
      response.on('end', () => {
        const body = Buffer.concat(chunks).toString('utf8')
        if (response.statusCode >= 200 && response.statusCode < 300) {
          try {
            finish(resolve, JSON.parse(body))
          } catch {
            finish(reject, new Error('发布页返回格式异常'))
          }
        } else {
          const err = new Error(`GitHub HTTP ${response.statusCode}`)
          err.statusCode = response.statusCode
          err.body = body.slice(0, 200)
          finish(reject, err)
        }
      })
    })
    request.on('error', (err) => finish(reject, err))
    request.end()
  })
}

let updateDirectSession = null
async function getUpdateDirectSession() {
  if (updateDirectSession) return updateDirectSession
  try {
    const direct = session.fromPartition('zhiwen-update-direct')
    await direct.setProxy({ mode: 'direct' })
    updateDirectSession = direct
  } catch (err) {
    console.log('[updater] direct session unavailable', err && err.message ? err.message : err)
  }
  return updateDirectSession
}

async function fetchJson(url, timeoutMs = 9000) {
  try {
    return await requestJson(url, null, timeoutMs)
  } catch (firstErr) {
    console.log('[updater] proxy request failed', firstErr && firstErr.message ? firstErr.message : firstErr)
    const direct = await getUpdateDirectSession()
    if (!direct) throw firstErr
    return requestJson(url, direct, timeoutMs)
  }
}

function finishUpToDate() {
  clearUpdateWatchdog()
  updateCheckPhase = 'settled'
  const manual = updateState.manual
  pushUpdateState({
    status: 'up-to-date',
    manual: false,
    progress: 0,
    message: `已是最新版本 v${app.getVersion()}`,
    checkedAt: Date.now(),
  })
  if (manual) {
    showUpdateDialog({
      message: '已是最新版本',
      detail: `当前版本 v${app.getVersion()}，没有可用的更新。`,
    })
  }
}

async function runGithubFallback(manual) {
  const manualCheck = !!manual
  pushUpdateState({
    status: 'checking',
    manual: manualCheck,
    progress: 0,
    message: '自动更新源不可用，正在查询发布页…',
  })
  let releases
  try {
    releases = await fetchJson(UPDATE_RELEASES_API)
  } catch (err) {
    const detail = friendlyUpdateError(err)
    console.log('[updater] fallback failed', detail)
    pushUpdateState({
      status: 'error',
      manual: false,
      message: `检查更新失败：${detail}`,
      checkedAt: Date.now(),
    })
    if (manualCheck) {
      showUpdateDialog({
        type: 'error',
        message: '检查更新失败',
        detail: `${detail}\n\n可稍后重试，或打开发布页查看最新版本。`,
        buttons: ['打开发布页', '关闭'],
        openUrl: UPDATE_RELEASES_PAGE,
      })
    }
    return
  }
  const newer = updates.pickNewerRelease(releases, app.getVersion())
  if (newer && newer.version) {
    const releaseUrl =
      (newer.release && newer.release.html_url) ||
      `${UPDATE_RELEASES_PAGE}/tag/v${newer.version}`
    pushUpdateState({
      status: 'available',
      manual: false,
      version: newer.version,
      progress: 0,
      message: `发现新版本 v${newer.version}，可前往发布页手动下载`,
      checkedAt: Date.now(),
    })
    if (manualCheck) {
      showUpdateDialog({
        message: `发现新版本 v${newer.version}`,
        detail: '自动更新源暂不可用，可前往 GitHub Releases 下载安装包。',
        buttons: ['前往下载', '稍后'],
        openUrl: releaseUrl,
      })
    } else {
      notifyUser('发现新版本 ' + newer.version, '可打开知问发布页下载安装包。', { force: true })
    }
    return
  }
  pushUpdateState({
    status: 'up-to-date',
    manual: false,
    progress: 0,
    message: `已是最新版本 v${app.getVersion()}`,
    checkedAt: Date.now(),
  })
  if (manualCheck) {
    showUpdateDialog({
      message: '已是最新版本',
      detail: `当前版本 v${app.getVersion()}，发布页没有更新的桌面安装包。`,
    })
  }
}

function handleUpdateError(err) {
  const message = err && err.message ? err.message : String(err || '')
  console.log('[updater] error', message)
  if (updateState.status === 'downloading' || updateState.status === 'available') {
    clearUpdateWatchdog()
    updateCheckPhase = 'settled'
    const manual = updateState.manual
    pushUpdateState({
      status: 'available',
      manual: false,
      message: '自动下载失败，可前往发布页手动下载',
    })
    if (manual) {
      showUpdateDialog({
        type: 'warning',
        message: '更新下载失败',
        detail: message,
        buttons: ['打开发布页', '稍后'],
        openUrl: UPDATE_RELEASES_PAGE,
      })
    } else {
      notifyUser('更新下载失败', '可打开发布页手动下载新版本。', { force: true })
    }
    return
  }
  if (updateCheckPhase !== 'checking') return
  updateCheckPhase = 'settled'
  clearUpdateWatchdog()
  runGithubFallback(updateState.manual)
}

function setupAutoUpdater() {
  updateState.currentVersion = app.getVersion()
  if (!app.isPackaged) {
    console.log('[updater] dev mode: auto update disabled')
    return
  }
  autoUpdater.autoDownload = true
  autoUpdater.autoInstallOnAppQuit = true
  autoUpdater.logger = {
    info: (m) => console.log('[updater]', m),
    warn: (m) => console.log('[updater]', m),
    error: (m) => console.log('[updater]', m),
    debug: () => {},
  }
  autoUpdater.on('checking-for-update', () => {
    pushUpdateState({ status: 'checking', progress: 0, message: '正在检查更新…' })
  })
  autoUpdater.on('update-available', (info) => {
    clearUpdateWatchdog()
    updateCheckPhase = 'settled'
    const version = info && info.version ? info.version : ''
    pushUpdateState({
      status: 'available',
      version,
      progress: 0,
      message: `发现新版本 v${version}，正在后台下载…`,
    })
    notifyUser('发现新版本 ' + version, '正在后台下载更新…', { force: true })
  })
  autoUpdater.on('update-not-available', () => {
    finishUpToDate()
  })
  autoUpdater.on('download-progress', (progress) => {
    const percent = Math.round((progress && progress.percent) || 0)
    pushUpdateState({
      status: 'downloading',
      progress: percent,
      message: `正在下载更新 ${percent}%`,
    })
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.setProgressBar(Math.min(1, percent / 100))
    }
  })
  autoUpdater.on('update-downloaded', (info) => {
    clearUpdateWatchdog()
    updateCheckPhase = 'settled'
    const version = info && info.version ? info.version : updateState.version
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.setProgressBar(-1)
    pushUpdateState({
      status: 'downloaded',
      version,
      progress: 100,
      message: `新版本 v${version} 已下载，退出后自动安装`,
      checkedAt: Date.now(),
    })
    if (updateState.manual) {
      promptInstallUpdate(version)
    } else {
      notifyUser('更新已就绪', `v${version} 已下载，退出知问后自动安装。`, { force: true })
    }
  })
  autoUpdater.on('error', (err) => {
    handleUpdateError(err)
  })
  // 启动 15 秒后静默检查一次（可在应用设置里关闭；不阻塞界面）
  if (currentConfig.autoCheckUpdates !== false) {
    setTimeout(() => checkForUpdates(false), 15000)
  }
}

function checkForUpdates(manual) {
  const isManual = !!manual
  if (!app.isPackaged) {
    const snapshot = pushUpdateState({
      status: 'error',
      manual: false,
      currentVersion: app.getVersion(),
      message: '开发模式不支持自动更新',
      checkedAt: Date.now(),
    })
    if (isManual) {
      showUpdateDialog({
        message: '开发模式不支持自动更新',
        detail: '请使用安装后的打包版本（桌面快捷方式启动）检查更新。',
      })
    }
    return snapshot
  }
  if (updateState.status === 'downloaded') {
    if (isManual) promptInstallUpdate(updateState.version)
    return updateSnapshot()
  }
  if (updateCheckPhase === 'checking' || updateState.status === 'downloading') {
    if (isManual) {
      showUpdateDialog({
        message: updateState.status === 'downloading' ? '正在下载更新' : '正在检查更新',
        detail: updateState.message || '请稍候…',
      })
    }
    return updateSnapshot()
  }
  updateCheckPhase = 'checking'
  clearUpdateWatchdog()
  updateCheckWatchdog = setTimeout(() => {
    if (updateCheckPhase === 'checking') handleUpdateError(new Error('检查更新超时'))
  }, 20000)
  pushUpdateState({
    status: 'checking',
    manual: isManual,
    progress: 0,
    version: '',
    message: '正在检查更新…',
    checkedAt: 0,
  })
  try {
    autoUpdater.checkForUpdates().catch((err) => handleUpdateError(err))
  } catch (err) {
    handleUpdateError(err)
  }
  return updateSnapshot()
}


function desktopConfigSnapshot() {
  return {
    // 当前连接模式（本机 / 远程服务器）：应用设置页据此区分能力与文案
    mode: currentConfig.mode === 'remote' ? 'remote' : 'local',
    launchAtLogin: currentConfig.launchAtLogin === true,
    notifications: currentConfig.notifications !== false,
    minimizeToTray: currentConfig.minimizeToTray !== false,
    autoCheckUpdates: currentConfig.autoCheckUpdates !== false,
    globalHotkey: currentConfig.globalHotkey || '',
    projectRoot: currentConfig.projectRoot || '',
  }
}

function applyDesktopConfigPatch(patch) {
  const p = patch && typeof patch === 'object' ? patch : {}
  const nextHotkey =
    typeof p.globalHotkey === 'string' ? p.globalHotkey.trim() : currentConfig.globalHotkey
  if (nextHotkey !== currentConfig.globalHotkey && !registerGlobalHotkey(nextHotkey)) {
    return { ok: false, error: '全局快捷键无效或已被其他应用占用', config: desktopConfigSnapshot() }
  }
  currentConfig = config.save({
    launchAtLogin:
      typeof p.launchAtLogin === 'boolean' ? p.launchAtLogin : currentConfig.launchAtLogin,
    notifications:
      typeof p.notifications === 'boolean' ? p.notifications : currentConfig.notifications,
    minimizeToTray:
      typeof p.minimizeToTray === 'boolean' ? p.minimizeToTray : currentConfig.minimizeToTray,
    autoCheckUpdates:
      typeof p.autoCheckUpdates === 'boolean' ? p.autoCheckUpdates : currentConfig.autoCheckUpdates,
    globalHotkey: nextHotkey,
    projectRoot: typeof p.projectRoot === 'string' ? p.projectRoot.trim() : currentConfig.projectRoot,
  })
  applyLoginItem(currentConfig.launchAtLogin)
  updateTrayTooltip()
  return { ok: true, error: '', config: desktopConfigSnapshot() }
}

function registerProtocolClient() {
  try {
    if (process.defaultApp && process.argv.length >= 2) {
      app.setAsDefaultProtocolClient('zhiwen', process.execPath, [path.resolve(process.argv[1])])
    } else {
      app.setAsDefaultProtocolClient('zhiwen')
    }
    console.log('[protocol] registered zhiwen://')
  } catch (err) {
    console.log('[protocol] failed', err && err.message ? err.message : err)
  }
}

/** 解析 zhiwen://chat?conv=<id>（也接受 zhiwen://open?conv=<id>，可选 kind）。 */
function parseDeepLink(argv) {
  const url = (argv || []).find((arg) => typeof arg === 'string' && arg.startsWith('zhiwen://'))
  if (!url) return null
  try {
    const parsed = new URL(url)
    const conv = Number(parsed.searchParams.get('conv'))
    const kind = attention.normalizeKind(parsed.searchParams.get('kind'))
    if (Number.isFinite(conv) && conv > 0) return kind ? { conv, kind } : { conv }
  } catch {
    // 非法 URL 忽略
  }
  return null
}

function applyDeepLink(link) {
  if (!link || !link.conv) return
  focusConversation(link.conv, link.kind || '')
}

function navigateToConversation(convId, kind = '') {
  if (!mainWindow || mainWindow.isDestroyed() || !allowedShellOrigin) return
  const normalizedKind = attention.normalizeKind(kind)
  const suffix = normalizedKind ? `&kind=${encodeURIComponent(normalizedKind)}` : ''
  const target = `${allowedShellOrigin}/?conv=${convId}${suffix}`
  console.log('[deeplink] navigate ->', target)
  mainWindow.loadURL(target)
}

/**
 * 让渲染进程打开指定会话并定位等待卡（通知点击 / 深链共用）。
 * 主窗口已加载：走 IPC（不整页刷新，保留当前 SPA 状态）；否则记为 pendingConvId，
 * 由主窗口 reveal 后按 ?conv= 深链打开。
 */
function focusConversation(convId, kind = '') {
  const id = attention.normalizeConversationId(convId)
  if (!id) return
  const normalizedKind = attention.normalizeKind(kind)
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
  if (win && allowedShellOrigin && !win.webContents.isLoading()) {
    console.log('[open-conversation]', id, normalizedKind || '-')
    win.webContents.send('shell:open-conversation', { convId: id, kind: normalizedKind })
    return
  }
  pendingConvId = id
  pendingConvKind = normalizedKind
  if (win && allowedShellOrigin) navigateToConversation(id, normalizedKind)
}

function createTray() {
  try {
    let image = nativeImage.createFromPath(TRAY_ICON)
    if (image.isEmpty()) image = nativeImage.createFromPath(ICON_256)
    if (image.isEmpty()) {
      console.log('[tray] icon missing, tray disabled')
      return
    }
    tray = new Tray(image)
    tray.setToolTip(trayStatusText())
    tray.on('click', () => showAppWindow())
    tray.on('double-click', () => showAppWindow())
    tray.on('right-click', () => tray.popUpContextMenu(buildTrayMenu()))
    console.log('[tray] ready')
  } catch (err) {
    console.log('[tray] failed', err && err.message ? err.message : err)
  }
}

function buildTrayMenu() {
  const items = [
    { label: '打开知问', click: () => showAppWindow() },
    { label: '连接设置…', click: () => openSettingsWindow() },
    { label: '检查更新', click: () => checkForUpdates(true) },
    { label: '打开发布页', click: () => safeOpenExternal(UPDATE_RELEASES_PAGE) },
  ]
  if (updateState.status === 'downloaded') {
    items.push({ label: '重启并安装更新', click: () => quitAndInstallUpdate() })
  }
  items.push(
    { label: trayStatusText(), enabled: false },
    { type: 'separator' },
    { label: '打开日志目录', click: () => shell.openPath(config.logsDir()) },
    { type: 'separator' },
    { label: '退出', click: () => app.quit() }
  )
  return Menu.buildFromTemplate(items)
}

function trayStatusText() {
  const modeLabel = currentConfig && currentConfig.mode === 'remote' ? '远程模式' : '本地模式'
  const phaseMap = {
    idle: '未启动',
    checking: '检查环境',
    starting: '启动后端',
    probing: '连接服务器',
    waiting: '等待就绪',
    loading: '打开界面',
    online: '已连接',
    error: '连接失败',
  }
  const phase = phaseMap[lastFlowPhase] || lastFlowPhase
  let extra = busyActive ? ' · 生成中' : ''
  const runningTerminals = terminal.activeCount()
  if (runningTerminals > 0) extra += ` · 终端 ${runningTerminals} 运行中`
  if (updateState.status === 'downloaded') extra += ' · 更新就绪'
  else if (updateState.status === 'downloading') extra += ` · 更新下载 ${updateState.progress}%`
  else if (updateState.status === 'checking') extra += ' · 检查更新'
  extra += attention.waitingSuffix(waitingSessionCount)
  return `知问 ZhiWen · ${modeLabel} · ${phase}${extra}`
}

function updateTrayTooltip() {
  if (!tray) return
  try {
    tray.setToolTip(trayStatusText())
  } catch {
    // 托盘已销毁时忽略
  }
}

function showAppWindow() {
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : bootWindow
  if (win && !win.isDestroyed()) {
    if (win.isMinimized()) win.restore()
    win.show()
    win.focus()
    return
  }
  if (bootflow && bootflow.running) return
  const last = lastConnectionTarget()
  const decision = resolveStartupDecision(last)
  if (decision.mode === 'direct' && decision.target && bootflow) {
    bootflow.run(decision.target.mode, {
      remoteBaseUrl: decision.target.remoteBaseUrl,
    })
    return
  }
  createBootWindow()
}

/** 通知按钮直接决定：发给渲染进程走正常审批/计划确认流程，失败则回退到界面。 */
function dispatchNotificationAction({ convId, kind = '', action = '' } = {}) {
  const id = attention.normalizeConversationId(convId)
  const normalizedKind = attention.normalizeKind(kind)
  if (!id || !action) return
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
  if (win && allowedShellOrigin && !win.webContents.isLoading()) {
    console.log('[notify] action', id, normalizedKind || '-', action)
    win.webContents.send('shell:notification-action', {
      convId: id,
      kind: normalizedKind,
      action,
    })
    return
  }
  // 渲染进程尚未就绪（冷启动/加载中）：弹回窗口并定位到待确认卡
  showAppWindow()
  focusConversation(id, normalizedKind)
}

function rememberNotification(notification) {
  activeNotifications.add(notification)
  while (activeNotifications.size > 40) {
    const oldest = activeNotifications.values().next().value
    activeNotifications.delete(oldest)
  }
}

function rememberNotificationTarget(tag, entry) {
  const key = String(tag || '')
  if (!key) return
  notificationTargets.delete(key) // 重新插入以保持最旧在前
  notificationTargets.set(key, entry)
  while (notificationTargets.size > NOTIFICATION_TARGET_MAX) {
    notificationTargets.delete(notificationTargets.keys().next().value)
  }
}

/**
 * Windows 全局通知激活：只处理自定义 toast 的结构化 arguments。
 * 正文点击（action=open）打开窗口并定位会话；按钮（action=0/1）走审批/计划直接决定；
 * dismiss/右键/无 tag 激活不触发任何跳转（修复右键或关闭按钮误跳会话）。
 */
function registerNotificationActivation() {
  if (process.platform !== 'win32') return
  if (typeof Notification.handleActivation !== 'function') return
  Notification.handleActivation((details) => {
    const parsed = attention.parseToastActivation(details)
    if (!parsed.tag || !parsed.kind) return
    const entry = notificationTargets.get(parsed.tag)
    if (parsed.kind === 'open') {
      showAppWindow()
      if (entry && entry.target) focusConversation(entry.target.convId, entry.target.kind)
      return
    }
    if (parsed.kind === 'action') {
      if (!entry || !entry.target) return
      notificationTargets.delete(parsed.tag) // 一次按钮决定只派发一次
      dispatchNotificationAction({
        convId: entry.target.convId,
        kind: entry.target.kind,
        action: parsed.action,
      })
    }
  })
}

function notifyUser(title, body, { force = false, convId = 0, kind = '', quickActions = false } = {}) {
  if (currentConfig && currentConfig.notifications === false) return
  const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
  const focused = win && win.isVisible() && win.isFocused()
  if (!force && focused) return
  try {
    // 通知深链：点击后聚焦窗口并切到对应会话/等待卡（无 convId 时只聚焦窗口）
    const target = attention.notificationTarget({ convId, kind })
    const actions =
      target && (process.platform === 'win32' || process.platform === 'darwin')
        ? attention.notificationActions(target.kind, quickActions)
        : []
    // Windows：自定义 toastXml + 结构化 action arguments。不绑定实例 click，
    // 避免 Electron 把 dismiss/右键/关闭按钮等非结构化激活也当 click 误跳转。
    if (process.platform === 'win32' && typeof Notification.handleActivation === 'function') {
      const tag = `zw_${crypto.randomBytes(12).toString('hex')}`
      rememberNotificationTarget(tag, { target, createdAt: Date.now() })
      const toastXml = attention.buildToastXml({ tag, title, body, actions })
      const notification = new Notification({ toastXml, id: tag })
      rememberNotification(notification)
      notification.on('failed', (_event, error) => {
        activeNotifications.delete(notification)
        notificationTargets.delete(tag)
        console.log('[notify] failed', error || 'unknown')
      })
      notification.show()
      return
    }
    const options = { title, body, icon: ICON_256 }
    if (actions.length) options.actions = actions
    const notification = new Notification(options)
    rememberNotification(notification)
    let acted = false
    notification.on('click', () => {
      activeNotifications.delete(notification)
      if (acted) return
      showAppWindow()
      if (target) focusConversation(target.convId, target.kind)
    })
    if (actions.length) {
      notification.on('action', (event, legacyIndex) => {
        activeNotifications.delete(notification)
        const index = event && typeof event.actionIndex === 'number' ? event.actionIndex : legacyIndex
        const action = attention.actionForIndex(index)
        if (!action || !target) return
        acted = true
        // 不抢焦点：渲染进程在后台完成审批/计划确认；失败会回报并回退到界面
        dispatchNotificationAction({ convId: target.convId, kind: target.kind, action })
      })
    }
    notification.on('failed', (_event, error) => {
      activeNotifications.delete(notification)
      console.log('[notify] failed', error || 'unknown')
    })
    notification.show()
  } catch (err) {
    console.log('[notify] failed', err && err.message ? err.message : err)
  }
}

function setBusyState(active) {
  busyActive = active
  console.log('[busy]', active)
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setProgressBar(active ? 2 : -1)
  }
  if (active) {
    if (powerBlockerId == null) powerBlockerId = powerSaveBlocker.start('prevent-display-sleep')
  } else if (powerBlockerId != null) {
    try {
      powerSaveBlocker.stop(powerBlockerId)
    } catch {
      // 忽略
    }
    powerBlockerId = null
  }
  updateTrayTooltip()
}

async function collectDetection() {
  const paths = resolveProjectPaths()
  const py = probe.detectPython(currentConfig, paths.repoRoot)
  const distExists = fs.existsSync(path.join(paths.distDir, 'index.html'))
  const live = await probe.probeLivez('http://127.0.0.1:8000', 1200)
  let backend = 'free'
  if (live.ok) backend = 'running'
  else if (await probe.portInUse(8000)) backend = 'occupied'
  const hasEnvLocalFile =
    typeof paths.envLocalFile === 'string' && paths.envLocalFile !== ''
  const token = probe.resolveEffectiveToken(
    currentConfig,
    paths.repoRoot,
    hasEnvLocalFile ? paths.envLocalFile : ''
  )
  const staticPort =
    Number.parseInt(process.env.ZHIWEN_STATIC_PORT || '', 10) || 17800
  return {
    python: py,
    backendKind: paths.backendKind || '',
    backendCore: paths.backendCore || '',
    distExists,
    backend,
    tokenSource: token.source,
    projectRoot: paths.repoRoot,
    packaged: app.isPackaged,
    // 主界面运行时静态端口是桌面端自己占用的，不算冲突
    staticPortInUse: !(bootflow && bootflow.online) && (await probe.portInUse(staticPort)),
  }
}

function fromBoot(event) {
  return !!bootWindow && !bootWindow.isDestroyed() && event.sender === bootWindow.webContents
}

function registerIpc() {
  ipcMain.on('boot:page-ready', (event) => {
    if (!fromBoot(event)) return
    if (bootAutoStartRunner) bootAutoStartRunner()
  })

  ipcMain.handle('boot:get-state', async (event) => {
    if (!fromBoot(event)) throw new Error('forbidden')
    return {
      config: currentConfig,
      detected: await collectDetection(),
      fakeState: process.env.ZHIWEN_FAKE_STATE || '',
      initialState: bootInitialState || null,
    }
  })

  ipcMain.handle('boot:save-config', (event, patch) => {
    if (!fromBoot(event)) throw new Error('forbidden')
    const p = patch && typeof patch === 'object' ? patch : {}
    const nextMode = p.mode === 'remote' ? 'remote' : 'local'
    const nextUrl =
      typeof p.remoteBaseUrl === 'string' ? p.remoteBaseUrl.trim() : currentConfig.remoteBaseUrl
    if (nextMode === 'remote') {
      const err = config.validateRemoteUrl(nextUrl)
      if (err) return { ok: false, error: err, config: currentConfig }
    }
    const nextHotkey =
      typeof p.globalHotkey === 'string' ? p.globalHotkey.trim() : currentConfig.globalHotkey
    if (nextHotkey !== currentConfig.globalHotkey && !registerGlobalHotkey(nextHotkey)) {
      return { ok: false, error: '全局快捷键无效或已被其他应用占用', config: currentConfig }
    }
    currentConfig = config.save({
      mode: nextMode,
      remoteBaseUrl: nextUrl,
      pythonPath: typeof p.pythonPath === 'string' ? p.pythonPath.trim() : currentConfig.pythonPath,
      apiToken: typeof p.apiToken === 'string' ? p.apiToken : currentConfig.apiToken,
      launchAtLogin:
        typeof p.launchAtLogin === 'boolean' ? p.launchAtLogin : currentConfig.launchAtLogin,
      notifications:
        typeof p.notifications === 'boolean' ? p.notifications : currentConfig.notifications,
      projectRoot:
        typeof p.projectRoot === 'string' ? p.projectRoot.trim() : currentConfig.projectRoot,
      globalHotkey: nextHotkey,
    })
    applyLoginItem(currentConfig.launchAtLogin)
    return { ok: true, error: '', config: currentConfig }
  })

  ipcMain.handle('boot:start', (event, payload) => {
    if (!fromBoot(event)) throw new Error('forbidden')
    if (!bootflow || bootflow.running) return { ok: false }
    const mode = payload && payload.mode === 'remote' ? 'remote' : 'local'
    currentConfig = config.save({ mode })
    bootInitialState = null
    // 设置页应用：先销毁旧主窗，再由启动流程创建新窗口（不退出应用）
    if (mainWindow && !mainWindow.isDestroyed()) {
      suppressQuitOnClose = true
      mainWindow.destroy()
      mainWindow = null
    }
    bootflow.run(mode)
    return { ok: true }
  })

  ipcMain.handle('boot:open-logs', async (event) => {
    if (!fromBoot(event)) throw new Error('forbidden')
    try {
      fs.mkdirSync(config.logsDir(), { recursive: true })
      await shell.openPath(config.logsDir())
    } catch {
      // 打开失败静默
    }
    return { ok: true }
  })

  ipcMain.handle('boot:quit', (event) => {
    if (!fromBoot(event)) throw new Error('forbidden')
    app.quit()
    return { ok: true }
  })

  ipcMain.handle('boot:close-window', (event) => {
    if (!fromBoot(event)) throw new Error('forbidden')
    if (bootWindow && !bootWindow.isDestroyed()) bootWindow.close()
    return { ok: true }
  })

  // 主窗口薄桥（preload-main.cjs）：只接收出站指令，且必须来自主窗口的合法 origin
  ipcMain.on('shell:notify', (event, payload) => {
    if (!fromMain(event)) return
    const parsed = attention.parseNotifyPayload(payload)
    console.log(
      '[shell] notify:',
      parsed.title,
      '-',
      parsed.body,
      parsed.convId ? `(conv=${parsed.convId} kind=${parsed.kind || '-'})` : ''
    )
    notifyUser(parsed.title, parsed.body, {
      convId: parsed.convId,
      kind: parsed.kind,
      quickActions: parsed.quickActions,
    })
  })
  // 通知按钮无法在后台自动处理（状态已变化/另一会话生成中等）：弹回窗口定位待确认卡
  ipcMain.on('shell:notification-action-fallback', (event, payload) => {
    if (!fromMain(event)) return
    const parsed = attention.parseNotificationActionPayload(payload)
    if (!parsed.convId) return
    showAppWindow()
    focusConversation(parsed.convId, parsed.kind)
  })
  ipcMain.on('shell:attention', (event) => {
    if (!fromMain(event)) return
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.flashFrame(true)
      updateTrayTooltip()
    }
  })
  ipcMain.on('shell:set-busy', (event, active) => {
    if (!fromMain(event)) return
    setBusyState(!!active)
  })
  // 等待输入的会话数：托盘提示显示「N 个会话等待输入」
  ipcMain.on('shell:set-waiting', (event, payload) => {
    if (!fromMain(event)) return
    const next = attention.normalizeWaitingCount(payload)
    if (next === waitingSessionCount) return
    waitingSessionCount = next
    updateTrayTooltip()
  })

  // 隐藏式标题栏：按界面主题同步原生窗口按钮区的底色/符号色
  ipcMain.on('shell:titlebar', (event, payload) => {
    if (!fromMain(event)) return
    if (!mainWindow || mainWindow.isDestroyed()) return
    const color = String((payload && payload.color) || '').trim()
    const symbol = String((payload && payload.symbolColor) || '').trim()
    if (!/^#[0-9a-fA-F]{6}$/.test(color)) return
    try {
      mainWindow.setTitleBarOverlay({
        color,
        symbolColor: /^#[0-9a-fA-F]{6}$/.test(symbol) ? symbol : color,
        height: 40,
      })
      console.log('[titlebar]', color, symbol)
    } catch (err) {
      console.log('[titlebar] failed', err && err.message ? err.message : err)
    }
  })

  // 主界面外观（主题 / 风格 / 字体 / 计算后的 token）：同步给启动器和原生标题栏，
  // 保存到 config.json，下次启动即使不显示启动器也能直接按同一风格渲染。
  ipcMain.on('shell:appearance', (event, payload) => {
    if (!fromMain(event)) return
    try {
      const appearance = config.sanitizeAppearance(payload)
      if (!appearance) return
      currentConfig = config.save({ appearance })
      const overlay = titleBarOverlayColors()
      for (const win of [mainWindow, bootWindow]) {
        if (!win || win.isDestroyed()) continue
        try {
          win.setTitleBarOverlay(overlay)
        } catch {
          // 忽略
        }
      }
    } catch (err) {
      console.log('[appearance] failed', err && err.message ? err.message : err)
    }
  })

  // C3：渲染层通过 preload-main.cjs 的 getApiToken() 同步取本次启动的 API Token
  //（仅主窗口合法 origin；令牌只存在主进程内存，不写 localStorage / config.json 明文）
  ipcMain.on('shell:get-api-token', (event) => {
    event.returnValue = fromMain(event) ? mainWindowToken : ''
  })

  // 应用设置面板（主设置页「应用设置」）
  ipcMain.handle('shell:get-app-version', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return app.getVersion()
  })
  ipcMain.handle('shell:get-desktop-config', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return {
      version: app.getVersion(),
      packaged: app.isPackaged,
      config: desktopConfigSnapshot(),
      effectiveProjectRoot: resolveProjectPaths().repoRoot,
    }
  })
  ipcMain.handle('shell:save-desktop-config', (event, patch) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return applyDesktopConfigPatch(patch)
  })
  ipcMain.handle('shell:reset-desktop-config', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    const d = config.DEFAULTS
    return applyDesktopConfigPatch({
      launchAtLogin: d.launchAtLogin,
      notifications: d.notifications,
      minimizeToTray: d.minimizeToTray,
      autoCheckUpdates: d.autoCheckUpdates,
      globalHotkey: d.globalHotkey,
      projectRoot: d.projectRoot,
    })
  })
  ipcMain.handle('shell:check-updates', async (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return checkForUpdates(true)
  })
  ipcMain.handle('shell:get-update-state', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return updateSnapshot()
  })
  ipcMain.handle('shell:open-update-page', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    safeOpenExternal(UPDATE_RELEASES_PAGE)
    return { ok: true }
  })
  ipcMain.handle('shell:install-update', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    if (updateState.status !== 'downloaded') {
      return { ok: false, error: '更新尚未下载完成' }
    }
    quitAndInstallUpdate()
    return { ok: true }
  })
  ipcMain.handle('shell:open-connection-settings', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    openSettingsWindow()
    return { ok: true }
  })
  ipcMain.handle('shell:open-logs', async (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    try {
      fs.mkdirSync(config.logsDir(), { recursive: true })
      await shell.openPath(config.logsDir())
    } catch {
      // 打开失败静默
    }
    return { ok: true }
  })

  // 扩展包选择：主进程弹出文件对话框并计算 sha256（扩展安装必做校验）。
  ipcMain.handle('shell:pick-extension-package', async (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    try {
      const options = {
        title: '选择扩展安装包',
        properties: ['openFile'],
        filters: [
          { name: '扩展安装包', extensions: ['zip', 'tar', 'gz', 'tgz', 'bz2', 'xz'] },
          { name: '所有文件', extensions: ['*'] },
        ],
      }
      const win = mainWindow && !mainWindow.isDestroyed() ? mainWindow : null
      const result = win
        ? await dialog.showOpenDialog(win, options)
        : await dialog.showOpenDialog(options)
      if (result.canceled || !result.filePaths || !result.filePaths.length) {
        return { ok: false, canceled: true }
      }
      const filePath = result.filePaths[0]
      const stat = await fs.promises.stat(filePath)
      if (!stat.isFile()) return { ok: false, error: '请选择扩展安装包文件' }
      const sha256 = await new Promise((resolve, reject) => {
        const hash = crypto.createHash('sha256')
        const stream = fs.createReadStream(filePath)
        stream.on('data', (chunk) => hash.update(chunk))
        stream.on('error', reject)
        stream.on('end', () => resolve(hash.digest('hex')))
      })
      return {
        ok: true,
        path: filePath,
        name: path.basename(filePath),
        size: stat.size,
        sha256,
      }
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : '选择扩展安装包失败' }
    }
  })

  // 正文里的本地文件引用：只允许本地模式、projectRoot 内的真实路径。
  // reveal 只选中文件，绝不调用 shell.openPath（避免误运行 .exe）。
  ipcMain.handle('shell:reveal-path', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return revealLocalFile(payload)
  })
  ipcMain.handle('shell:read-file', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return readLocalFile(payload)
  })
  ipcMain.handle('shell:open-path', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return openLocalFileInEditor(payload)
  })
  ipcMain.handle('shell:open-directory', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return openLocalDirectory(payload)
  })
  ipcMain.handle('shell:reveal-workspace-path', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return revealWorkspacePath(payload)
  })
  ipcMain.handle('shell:read-workspace-path', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return readWorkspacePath(payload)
  })
  ipcMain.handle('shell:open-workspace-path', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return openWorkspacePath(payload)
  })
  ipcMain.handle('shell:read-diagnostics-logs', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return readDiagnosticsLogs(payload || {})
  })

  // 桌面端本地终端：主进程执行命令并流式回传，仅本地模式可用
  ipcMain.handle('shell:terminal-info', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    const modeError = terminalModeError()
    const shell = terminal.findShell()
    return {
      ok: !modeError && !!shell,
      error: modeError || (shell ? '' : '未找到可用的 Bash（Windows 请安装 Git for Windows）'),
      shell: shell ? shell.label : '',
      defaultCwd: terminalDefaultCwd(),
      instanceId: INSTANCE_ID,
      activeIds: terminal.activeIds(),
    }
  })
  ipcMain.handle('shell:terminal-active', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return { instanceId: INSTANCE_ID, activeIds: terminal.activeIds() }
  })
  ipcMain.handle('shell:terminal-instance-id', (event) => {
    if (!fromMain(event)) throw new Error('forbidden')
    return INSTANCE_ID
  })
  ipcMain.on('shell:quit-ready', (event) => {
    if (!fromMain(event)) return
    if (quitReadyResolver) quitReadyResolver()
  })
  ipcMain.handle('shell:terminal-run', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    const modeError = terminalModeError()
    if (modeError) return { ok: false, error: modeError }
    const p = payload && typeof payload === 'object' ? payload : {}
    const res = terminal.runCommand(
      {
        id: typeof p.id === 'string' ? p.id : '',
        command: typeof p.command === 'string' ? p.command : '',
        cwd: typeof p.cwd === 'string' ? p.cwd : '',
        conversationId: p.conversationId,
        conversationTitle: typeof p.conversationTitle === 'string' ? p.conversationTitle : '',
        tabId: typeof p.tabId === 'string' ? p.tabId : '',
        origin: p.origin === 'assistant' ? 'assistant' : 'manual',
      },
      {
        defaultCwd: terminalDefaultCwd(),
        onEvent: sendTerminalEvent,
      },
    )
    updateTrayTooltip()
    return res
  })
  ipcMain.handle('shell:terminal-kill', (event, payload) => {
    if (!fromMain(event)) throw new Error('forbidden')
    const p = payload && typeof payload === 'object' ? payload : {}
    const res = terminal.killCommand(typeof p.id === 'string' ? p.id : '')
    updateTrayTooltip()
    return res
  })
}

function terminalModeError() {
  if (!currentConfig) return '应用尚未就绪'
  if (currentConfig.mode !== 'local') {
    return '远程模式下终端在服务器上，无法在本机执行；请改用会话内命令工具'
  }
  return ''
}

function terminalDefaultCwd() {
  const root = resolveProjectPaths().repoRoot
  try {
    if (root && fs.statSync(root).isDirectory()) return root
  } catch {
    // 回退 home
  }
  return os.homedir()
}

function sendTerminalEvent(payload) {
  if (payload && payload.type === 'exit') updateTrayTooltip()
  if (!mainWindow || mainWindow.isDestroyed()) return
  mainWindow.webContents.send('shell:terminal-event', payload)
}

function fileLinkPayload(payload) {
  const p = payload && typeof payload === 'object' ? payload : {}
  return {
    rawPath: typeof p.path === 'string' ? p.path : '',
    baseDir: typeof p.baseDir === 'string' ? p.baseDir : '',
  }
}

function fileLinkModeError() {
  if (!currentConfig) return '应用尚未就绪'
  if (currentConfig.mode !== 'local') {
    return '远程模式下文件在服务器上，无法在本机打开；请使用服务器侧的文件工具'
  }
  return ''
}

function formatBytes(value) {
  const size = Number(value) || 0
  if (size >= 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`
  if (size >= 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${size} B`
}

function resolveFileLinkTarget(payload) {
  const { rawPath, baseDir } = fileLinkPayload(payload)
  return fileLinks.resolveLocalTarget(rawPath, {
    baseDir,
    projectRoot: resolveProjectPaths().repoRoot,
  })
}

function revealLocalFile(payload) {
  const modeError = fileLinkModeError()
  if (modeError) return { ok: false, error: modeError }
  try {
    const target = resolveFileLinkTarget(payload)
    shell.showItemInFolder(target.absPath)
    return { ok: true, path: target.absPath }
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : '无法打开文件所在位置' }
  }
}

function readLocalFile(payload) {
  const modeError = fileLinkModeError()
  if (modeError) return { ok: false, error: modeError }
  try {
    const target = resolveFileLinkTarget(payload)
    if (!target.stat.isFile()) return { ok: false, error: '目标不是文件' }
    if (fileLinks.isSensitive(target.absPath)) {
      return { ok: false, error: '该文件包含敏感信息，已阻止预览（可 Alt+单击在文件夹中显示）' }
    }
    const limit = fileLinks.maxBytesForKind(target.kind)
    if (!limit) {
      return { ok: false, error: '该类型不支持应用内预览，可在文件夹中显示' }
    }
    if (target.stat.size > limit) {
      return {
        ok: false,
        error: `文件过大（${formatBytes(target.stat.size)}），请使用「在文件夹中显示」`,
      }
    }
    const buffer = fs.readFileSync(target.absPath)
    // 精确切片：Buffer 可能来自共享池，直接传 buffer.buffer 会带上无关字节。
    const data = buffer.buffer.slice(
      buffer.byteOffset,
      buffer.byteOffset + buffer.byteLength
    )
    return {
      ok: true,
      name: target.name,
      path: target.absPath,
      ext: target.ext,
      kind: target.kind,
      size: target.stat.size,
      mtime: target.stat.mtime.toISOString(),
      mime: fileLinks.mimeForPath(target.absPath),
      data,
    }
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : '读取文件失败' }
  }
}

// 在系统默认编辑器/关联程序中打开工作区内的文本/代码文件（改动审查「在编辑器中打开」）。
// 仅本地模式，路径仍受 resolveLocalTarget 的项目根 + 敏感文件边界保护。
async function openLocalFileInEditor(payload) {
  const modeError = fileLinkModeError()
  if (modeError) return { ok: false, error: modeError }
  try {
    const target = resolveFileLinkTarget(payload)
    if (!target.stat.isFile()) return { ok: false, error: '目标不是文件' }
    if (fileLinks.isSensitive(target.absPath)) {
      return { ok: false, error: '该文件包含敏感信息，已阻止在编辑器中打开' }
    }
    if (target.kind !== 'text' && target.kind !== 'markdown') {
      return { ok: false, error: '仅支持在编辑器中打开文本/代码文件' }
    }
    const result = await shell.openPath(target.absPath)
    if (result) return { ok: false, path: target.absPath, error: String(result) }
    return { ok: true, path: target.absPath }
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : '无法在编辑器中打开文件' }
  }
}

function resolveWorkspaceLinkTarget(payload) {
  const p = payload && typeof payload === 'object' ? payload : {}
  return fileLinks.resolveWorkspaceTarget(
    typeof p.path === 'string' ? p.path : '',
    { workspace: typeof p.workspace === 'string' ? p.workspace : '' }
  )
}

// 打开一个本地目录（资源管理器）；仅本地模式，必须是绝对路径且真实存在为目录。
async function openLocalDirectory(payload) {
  const modeError = fileLinkModeError()
  if (modeError) return { ok: false, error: modeError }
  try {
    const p = payload && typeof payload === 'object' ? payload : {}
    const raw = String(p.path || '').trim()
    if (!raw) return { ok: false, error: '缺少目录路径' }
    if (raw.includes('\0')) return { ok: false, error: '目录路径包含非法字符' }
    if (/^\\\\/.test(raw)) return { ok: false, error: '不支持网络共享路径' }
    if (!path.isAbsolute(raw)) return { ok: false, error: '目录必须是绝对路径' }
    const real = fs.realpathSync(raw)
    if (!fs.statSync(real).isDirectory()) return { ok: false, error: '目标不是目录' }
    const result = await shell.openPath(real)
    if (result) return { ok: false, path: real, error: String(result) }
    return { ok: true, path: real }
  } catch {
    return { ok: false, error: '目录不存在或不可访问' }
  }
}

// 在工作区作用域内定位：目录直接打开资源管理器，文件用 showItemInFolder 选中（不执行）。
async function revealWorkspacePath(payload) {
  const modeError = fileLinkModeError()
  if (modeError) return { ok: false, error: modeError }
  try {
    const target = resolveWorkspaceLinkTarget(payload)
    if (target.stat.isDirectory()) {
      const result = await shell.openPath(target.absPath)
      if (result) return { ok: false, path: target.absPath, error: String(result) }
      return { ok: true, path: target.absPath }
    }
    shell.showItemInFolder(target.absPath)
    return { ok: true, path: target.absPath }
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : '无法打开文件所在位置' }
  }
}

// 读取工作区内文件（预览；与 readLocalFile 口径一致：敏感文件与超大文件拒绝）
function readWorkspacePath(payload) {
  const modeError = fileLinkModeError()
  if (modeError) return { ok: false, error: modeError }
  try {
    const target = resolveWorkspaceLinkTarget(payload)
    if (!target.stat.isFile()) return { ok: false, error: '目标不是文件' }
    if (fileLinks.isSensitive(target.absPath)) {
      return { ok: false, error: '该文件包含敏感信息，已阻止预览（可在文件夹中显示）' }
    }
    const limit = fileLinks.maxBytesForKind(target.kind)
    if (!limit) {
      return { ok: false, error: '该类型不支持应用内预览，可在文件夹中显示' }
    }
    if (target.stat.size > limit) {
      return {
        ok: false,
        error: `文件过大（${formatBytes(target.stat.size)}），请使用「在文件夹中显示」`,
      }
    }
    const buffer = fs.readFileSync(target.absPath)
    const data = buffer.buffer.slice(
      buffer.byteOffset,
      buffer.byteOffset + buffer.byteLength
    )
    return {
      ok: true,
      name: target.name,
      path: target.absPath,
      ext: target.ext,
      kind: target.kind,
      size: target.stat.size,
      mtime: target.stat.mtime.toISOString(),
      mime: fileLinks.mimeForPath(target.absPath),
      data,
    }
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : '读取文件失败' }
  }
}

async function openWorkspacePath(payload) {
  const modeError = fileLinkModeError()
  if (modeError) return { ok: false, error: modeError }
  try {
    const target = resolveWorkspaceLinkTarget(payload)
    if (!target.stat.isFile()) return { ok: false, error: '目标不是文件' }
    if (fileLinks.isSensitive(target.absPath)) {
      return { ok: false, error: '该文件包含敏感信息，已阻止在编辑器中打开' }
    }
    if (target.kind !== 'text' && target.kind !== 'markdown') {
      return { ok: false, error: '仅支持在编辑器中打开文本/代码文件' }
    }
    const result = await shell.openPath(target.absPath)
    if (result) return { ok: false, path: target.absPath, error: String(result) }
    return { ok: true, path: target.absPath }
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : '无法在编辑器中打开文件' }
  }
}

// 诊断包（C1）：读取桌面端日志目录里最近几个 .log/.txt 的尾部（脱敏在后端统一做）。
function readLogTailFile(file, { maxLines = 160, maxBytes = 200000, maxChars = 60000 } = {}) {
  try {
    const stat = fs.statSync(file)
    if (!stat.isFile()) return null
    const start = Math.max(0, stat.size - maxBytes)
    const length = stat.size - start
    const buffer = Buffer.alloc(length)
    const fd = fs.openSync(file, 'r')
    try {
      fs.readSync(fd, buffer, 0, length, start)
    } finally {
      fs.closeSync(fd)
    }
    let lines = buffer.toString('utf8').split(/\r?\n/)
    if (start > 0 && lines.length) lines.shift() // 去掉可能被截断的首行
    let truncated = start > 0 || lines.length > maxLines
    lines = lines.slice(-maxLines)
    let text = lines.join('\n')
    if (text.length > maxChars) {
      text = text.slice(-maxChars)
      truncated = true
      lines = text.split('\n')
    }
    return { name: path.basename(file), size: stat.size, truncated, lines }
  } catch {
    return null
  }
}

function readDiagnosticsLogs(payload = {}) {
  const dir = config.logsDir()
  const maxFiles = Math.min(Math.max(Number(payload && payload.maxFiles) || 5, 1), 8)
  let entries = []
  try {
    entries = fs
      .readdirSync(dir, { withFileTypes: true })
      .filter((entry) => entry.isFile() && /\.(log|txt)$/i.test(entry.name))
      .map((entry) => {
        const full = path.join(dir, entry.name)
        let mtime = 0
        try {
          mtime = fs.statSync(full).mtimeMs
        } catch {
          // 忽略单项 stat 失败
        }
        return { full, mtime }
      })
      .sort((a, b) => b.mtime - a.mtime)
      .slice(0, maxFiles)
  } catch {
    entries = []
  }
  const files = entries.map((item) => readLogTailFile(item.full)).filter(Boolean)
  return {
    ok: true,
    appVersion: app.getVersion(),
    platform: process.platform,
    files,
  }
}

function fromMain(event) {
  if (!mainWindow || mainWindow.isDestroyed() || event.sender !== mainWindow.webContents) return false
  const frameUrl = event.senderFrame ? event.senderFrame.url : ''
  return !allowedShellOrigin || frameUrl.startsWith(allowedShellOrigin)
}

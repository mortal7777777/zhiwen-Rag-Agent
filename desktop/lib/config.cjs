'use strict'

/** 桌面端配置：userData/config.json（原子写入；坏文件备份后回默认值）。 */

const fs = require('fs')
const path = require('path')
const { app } = require('electron')

const DEFAULTS = Object.freeze({
  version: 1,
  mode: 'local',
  // 首次使用显示启动向导；完成过一次成功连接后，后续优先静默复用上次连接方式
  setupComplete: false,
  lastConnected: { mode: '', remoteBaseUrl: '', at: 0 },
  // 主界面最近一次外观快照（token 值），供启动页/原生标题栏保持同风格
  appearance: null,
  remoteBaseUrl: 'http://127.0.0.1:5173',
  pythonPath: '',
  apiToken: '',
  minimizeToTray: true,
  globalHotkey: 'Control+Alt+Z',
  launchAtLogin: false,
  notifications: true,
  autoCheckUpdates: true,
  trayHintShown: false,
  projectRoot: '',
  window: { x: null, y: null, width: 1280, height: 800, maximized: false },
})

function userDataDir() {
  return app.getPath('userData')
}

function configPath() {
  return path.join(userDataDir(), 'config.json')
}

function logsDir() {
  return path.join(userDataDir(), 'logs')
}

const APPEARANCE_VAR_NAMES = new Set([
  '--bg-app', '--bg-sidebar', '--bg-panel', '--bg-chat', '--bg-card', '--bg-card-2',
  '--border', '--border-strong', '--text-1', '--text-2', '--text-3',
  '--primary', '--primary-text', '--primary-grad', '--primary-solid', '--primary-soft',
  '--text-on-brand', '--radius-sm', '--radius-md', '--radius-lg', '--shadow-soft',
  '--shadow-pop', '--font-ui', '--font-display', '--font-mono', '--success',
  '--success-text', '--warning', '--warning-text', '--warning-bg', '--warning-border',
  '--danger', '--danger-text', '--danger-bg', '--danger-border', '--focus-ring',
])

function _hexColor(value) {
  const text = typeof value === 'string' ? value.trim() : ''
  return /^#[0-9a-fA-F]{6}$/.test(text) ? text : ''
}

function sanitizeAppearance(raw) {
  if (!raw || typeof raw !== 'object') return null
  const vars = {}
  if (raw.vars && typeof raw.vars === 'object') {
    for (const [key, value] of Object.entries(raw.vars)) {
      if (!APPEARANCE_VAR_NAMES.has(key)) continue
      const text = String(value == null ? '' : value).trim().slice(0, 300)
      if (text) vars[key] = text
    }
  }
  const out = {
    theme: ['light', 'dark', 'system'].includes(raw.theme) ? raw.theme : 'system',
    resolvedTheme: raw.resolvedTheme === 'dark' ? 'dark' : 'light',
    style: typeof raw.style === 'string' ? raw.style.slice(0, 40) : 'default',
    font: typeof raw.font === 'string' ? raw.font.slice(0, 40) : 'auto',
    color: _hexColor(raw.color),
    symbolColor: _hexColor(raw.symbolColor),
    vars,
  }
  return out.color || Object.keys(vars).length ? out : null
}

function normalize(raw) {
  const c = raw && typeof raw === 'object' ? raw : {}
  const win = c.window && typeof c.window === 'object' ? c.window : {}
  const last = c.lastConnected && typeof c.lastConnected === 'object' ? c.lastConnected : {}
  const lastMode = last.mode === 'remote' || last.mode === 'local' ? last.mode : ''
  return {
    version: 1,
    mode: c.mode === 'remote' ? 'remote' : 'local',
    setupComplete: c.setupComplete === true,
    lastConnected: {
      mode: lastMode,
      remoteBaseUrl:
        lastMode === 'remote' && typeof last.remoteBaseUrl === 'string'
          ? last.remoteBaseUrl.trim().slice(0, 500)
          : '',
      at: Number.isFinite(last.at) && last.at > 0 ? last.at : 0,
    },
    appearance: sanitizeAppearance(c.appearance),
    remoteBaseUrl:
      typeof c.remoteBaseUrl === 'string' && c.remoteBaseUrl.trim()
        ? c.remoteBaseUrl.trim()
        : DEFAULTS.remoteBaseUrl,
    pythonPath: typeof c.pythonPath === 'string' ? c.pythonPath.trim() : '',
    apiToken: typeof c.apiToken === 'string' ? c.apiToken.trim() : '',
    minimizeToTray: c.minimizeToTray !== false,
    globalHotkey:
      typeof c.globalHotkey === 'string' && c.globalHotkey.trim()
        ? c.globalHotkey.trim()
        : DEFAULTS.globalHotkey,
    launchAtLogin: c.launchAtLogin === true,
    notifications: c.notifications !== false,
    autoCheckUpdates: c.autoCheckUpdates !== false,
    trayHintShown: c.trayHintShown === true,
    projectRoot: typeof c.projectRoot === 'string' ? c.projectRoot.trim() : '',
    window: {
      x: Number.isFinite(win.x) ? win.x : null,
      y: Number.isFinite(win.y) ? win.y : null,
      width: Number.isFinite(win.width) && win.width >= 800 ? win.width : DEFAULTS.window.width,
      height: Number.isFinite(win.height) && win.height >= 500 ? win.height : DEFAULTS.window.height,
      maximized: win.maximized === true,
    },
  }
}

function load() {
  const file = configPath()
  try {
    const raw = JSON.parse(fs.readFileSync(file, 'utf8'))
    // 0.3.10 及更早版本没有 setupComplete / lastConnected：已有配置即视为已初始化，
    // 升级后第一次启动直接沿用旧 mode，不重新弹启动器。
    if (raw && typeof raw === 'object' && raw.setupComplete === undefined) {
      const savedRoot = typeof raw.projectRoot === 'string' ? raw.projectRoot.trim() : ''
      const savedMode = raw.mode === 'remote' ? 'remote' : 'local'
      if (savedRoot || savedMode === 'remote' || raw.lastConnected) {
        raw.setupComplete = true
        raw.lastConnected = raw.lastConnected || {
          mode: savedMode,
          remoteBaseUrl: savedMode === 'remote' ? String(raw.remoteBaseUrl || '').trim() : '',
          at: 0,
        }
      }
    }
    return normalize(raw)
  } catch (err) {
    if (err && err.code !== 'ENOENT') {
      try {
        fs.copyFileSync(file, file + '.bad')
      } catch {
        // 备份失败不影响启动
      }
    }
    return normalize({})
  }
}

function save(patch) {
  const current = load()
  const p = patch && typeof patch === 'object' ? patch : {}
  const next = normalize({
    ...current,
    ...p,
    lastConnected: {
      ...current.lastConnected,
      ...(p.lastConnected && typeof p.lastConnected === 'object' ? p.lastConnected : {}),
    },
    window: { ...current.window, ...(p.window && typeof p.window === 'object' ? p.window : {}) },
  })
  const file = configPath()
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const tmp = file + '.tmp'
  fs.writeFileSync(tmp, JSON.stringify(next, null, 2), 'utf8')
  fs.renameSync(tmp, file)
  return next
}

/** 远程地址校验：仅 http(s)；非本机地址必须 https（避免明文令牌出网）。返回错误文案或 null。 */
function validateRemoteUrl(value) {
  let url
  try {
    url = new URL(String(value || '').trim())
  } catch {
    return '地址格式不正确（示例：http://127.0.0.1:5173）'
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return '仅支持 http(s) 地址'
  const host = url.hostname.toLowerCase()
  const isLocal = host === 'localhost' || host === '127.0.0.1' || host === '::1' || host === '[::1]'
  if (!isLocal && url.protocol !== 'https:') return '非本机地址必须使用 https'
  return null
}

module.exports = {
  DEFAULTS,
  load,
  save,
  validateRemoteUrl,
  configPath,
  logsDir,
  userDataDir,
  sanitizeAppearance,
}

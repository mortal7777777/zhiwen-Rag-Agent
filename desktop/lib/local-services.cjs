'use strict'

/**
 * 桌面端本地核心服务编排（仅 MySQL）。
 *
 * 扩展服务（OpenSearch / OCR Worker）已收敛到后端 extension_supervisor，
 * 由后端按「设置 → 扩展」的开关自行拉起 / 停止；桌面端只保留：
 * - MySQL：Windows 服务 MySQL*，未监听时尝试 Start-Service（需管理员/服务自启权限）
 * 后端 uvicorn 仍由 BootFlow 的 Sidecar 负责（需要跟踪归属并在退出时清理）。
 */

const net = require('net')
const { spawnSync } = require('child_process')

const PORTS = Object.freeze({ mysql: 3306 })
const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

class LocalStackError extends Error {
  constructor(title, detail = '', hint = '') {
    super(title)
    this.name = 'LocalStackError'
    this.title = title
    this.detail = detail
    this.hint = hint
  }
}

function probePort(port, host = '127.0.0.1', timeoutMs = 400) {
  return new Promise((resolve) => {
    const socket = net.connect({ port, host })
    let settled = false
    const done = (value) => {
      if (settled) return
      settled = true
      socket.destroy()
      resolve(value)
    }
    socket.setTimeout(timeoutMs)
    socket.once('connect', () => done(true))
    socket.once('timeout', () => done(false))
    socket.once('error', () => done(false))
  })
}

class LocalServiceManager {
  constructor({
    probe = null,
    platform = process.platform,
    spawnSyncFn = spawnSync,
  } = {}) {
    // repoRoot / pythonPath / logsDir 等旧参数保留接收但不再使用
    this.probe = probe
    this.platform = platform
    this.spawnSyncFn = spawnSyncFn
  }

  async portOpen(port) {
    if (this.probe && typeof this.probe.portInUse === 'function') {
      return this.probe.portInUse(port)
    }
    return probePort(port)
  }

  async waitPort(port, timeoutMs, intervalMs = 1000) {
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      if (await this.portOpen(port)) return true
      await delay(intervalMs)
    }
    return this.portOpen(port)
  }

  /** 查询当前端口状态（供启动页徽标/诊断用）。 */
  async inspect() {
    return { mysql: await this.portOpen(PORTS.mysql) }
  }

  /**
   * 幂等确保核心依赖运行（仅 MySQL）。onEvent 接收 { phase, message } 供 BootFlow 推到启动页。
   * 扩展服务由后端按开关自行拉起，这里忽略旧扩展参数以保证调用方平滑升级。
   */
  async ensure(_options = {}, onEvent = () => {}) {
    return { mysql: await this.ensureMysql(onEvent) }
  }

  async ensureMysql(onEvent = () => {}) {
    if (await this.portOpen(PORTS.mysql)) return { status: 'reused' }
    onEvent({ phase: 'checking', message: 'MySQL 未运行，正在启动 Windows 服务…' })
    if (this.platform !== 'win32') {
      throw new LocalStackError(
        'MySQL 未运行',
        '当前系统不支持自动启动 Windows MySQL 服务',
        '请先启动 MySQL，或改用远程服务器模式',
      )
    }
    const script = [
      "$ErrorActionPreference='Stop'",
      "$s = Get-Service -Name 'MySQL*' -ErrorAction SilentlyContinue | Select-Object -First 1",
      "if (-not $s) { Write-Output 'NO_MYSQL_SERVICE'; exit 3 }",
      "if ($s.Status -ne 'Running') { Start-Service -Name $s.Name -ErrorAction Stop }",
      'Write-Output $s.Name',
    ].join('; ')
    const r = this.spawnSyncFn(
      'powershell.exe',
      ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', script],
      { encoding: 'utf8', timeout: 20000, windowsHide: true },
    )
    const out = String(r.stdout || '').trim()
    const errText = String(r.stderr || (r.error && r.error.message) || '').trim()
    if (r.error || r.status !== 0 || out === 'NO_MYSQL_SERVICE') {
      throw new LocalStackError(
        'MySQL 服务未启动',
        out === 'NO_MYSQL_SERVICE' ? '未找到 MySQL* Windows 服务' : errText || '启动 MySQL 服务失败',
        '请确认 MySQL 已安装且服务可启动（可能需要管理员权限；可将 MySQL 服务设为自动启动后重试）',
      )
    }
    if (!(await this.waitPort(PORTS.mysql, 30000))) {
      throw new LocalStackError(
        'MySQL 启动超时',
        '等待 127.0.0.1:3306 监听超过 30 秒',
        '请查看 MySQL 服务日志，或管理员运行 services.msc 启动',
      )
    }
    return { status: 'started', service: out }
  }
}

module.exports = {
  PORTS,
  LocalServiceManager,
  LocalStackError,
  probePort,
}

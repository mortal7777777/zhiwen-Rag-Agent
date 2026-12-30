'use strict'

/**
 * 桌面端本地终端执行器（主进程用，不依赖 Electron，可在 Node 单测）。
 *
 * - 用 Git Bash（Windows）/ POSIX bash 执行单条命令，cwd 指定工作目录；
 * - 每条命令单独起一个子进程，流式回传 stdout/stderr；包装脚本在命令结束后
 *   输出标记行（退出码 + 最终 PWD），用于取得退出码与 cd 后的工作目录；
 * - 用户取消（killCommand）会杀掉整棵进程树并标记 cancelled；
 * - 单次输出超过上限截断，避免大日志占满内存与 IPC。
 */

const { spawn } = require('child_process')
const { StringDecoder } = require('string_decoder')
const fs = require('fs')
const os = require('os')
const path = require('path')

const MARKER_PREFIX = '__ZHIWEN_TERMINAL_DONE_'
const MAX_COMMAND_LENGTH = 20000
const MAX_OUTPUT_BYTES = 1536 * 1024
const MAX_TAIL_BYTES = 64 * 1024
const MAX_ID_LENGTH = 64

const activeRuns = new Map()

function isFile(filePath) {
  try {
    return fs.statSync(filePath).isFile()
  } catch {
    return false
  }
}

function findOnPath(names) {
  const raw = process.env.PATH || process.env.Path || ''
  for (const entry of raw.split(path.delimiter)) {
    const dir = String(entry || '').trim().replace(/^"(.*)"$/, '$1')
    if (!dir) continue
    for (const name of names) {
      const candidate = path.join(dir, name)
      if (isFile(candidate)) return candidate
    }
  }
  return ''
}

/** 定位可用 shell：Windows 只选 Git Bash，绝不落到 System32 的 WSL 启动器。 */
function findShell() {
  const override = String(process.env.ZHIWEN_TERMINAL_SHELL || '').trim()
  if (override && isFile(override)) {
    return { path: path.resolve(override), label: 'bash' }
  }
  if (process.platform === 'win32') {
    const candidates = []
    // PATH 里通常直接带着 Git\usr\bin 或 Git\bin
    const bashOnPath = findOnPath(['bash.exe'])
    if (bashOnPath) candidates.push(bashOnPath)
    const git = findOnPath(['git.exe', 'git'])
    if (git) {
      // 从 git 可执行文件逐级向上找 Git 根（兼容自定义安装目录，如 D:\...\Git\mingw64\bin\git.exe）
      let dir = path.dirname(git)
      for (let i = 0; i < 5; i += 1) {
        candidates.push(
          path.join(dir, 'bin', 'bash.exe'),
          path.join(dir, 'usr', 'bin', 'bash.exe'),
          path.join(dir, 'bash.exe'),
        )
        const parent = path.dirname(dir)
        if (parent === dir) break
        dir = parent
      }
    }
    const roots = [
      process.env.ProgramFiles,
      process.env['ProgramFiles(x86)'],
      process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, 'Programs') : '',
    ].filter(Boolean)
    for (const root of roots) {
      candidates.push(
        path.join(root, 'Git', 'bin', 'bash.exe'),
        path.join(root, 'Git', 'usr', 'bin', 'bash.exe'),
      )
    }
    for (const candidate of candidates) {
      const resolved = path.resolve(candidate)
      if (/\\windows\\system32\\bash\.exe$/i.test(resolved)) continue
      if (isFile(resolved)) return { path: resolved, label: 'Git Bash' }
    }
    return null
  }
  const candidates = [process.env.SHELL, '/bin/bash', '/usr/bin/bash', '/bin/sh']
  for (const candidate of candidates) {
    if (candidate && isFile(candidate)) {
      return { path: candidate, label: path.basename(candidate) || 'sh' }
    }
  }
  return null
}

/** Windows 下把 Git Bash 的 /c/... 路径转回 C:\...（避免下一次 cwd 解析错位）。 */
function normalizeCwd(raw) {
  const value = String(raw || '').trim()
  if (!value) return ''
  if (process.platform === 'win32') {
    const drive = /^\/([a-zA-Z])(?:\/(.*))?$/.exec(value)
    if (drive) {
      const rest = (drive[2] || '').replace(/\//g, '\\')
      return `${drive[1].toUpperCase()}:\\${rest}`
    }
  }
  return value
}

function resolveWorkdir(cwd, defaultCwd) {
  let raw = String(cwd || '').trim()
  if (!raw) raw = String(defaultCwd || '').trim()
  if (!raw) raw = os.homedir()
  raw = raw.replace(/^"(.*)"$/, '$1')
  const resolved = path.resolve(normalizeCwd(raw))
  try {
    const stat = fs.statSync(resolved)
    if (!stat.isDirectory()) return { error: `工作目录不是文件夹：${resolved}` }
  } catch {
    return { error: `工作目录不存在：${resolved}` }
  }
  return { cwd: resolved }
}

function buildScript(marker) {
  return [
    'eval "$ZHIWEN_TERMINAL_COMMAND"',
    '__zw_code=$?',
    '__zw_cwd="$PWD"',
    'if command -v cygpath >/dev/null 2>&1; then __zw_cwd="$(cygpath -w "$PWD" 2>/dev/null || printf %s "$PWD")"; fi',
    `printf '${marker}%s\\037%s\\n' "$__zw_code" "$__zw_cwd"`,
    'exit "$__zw_code"',
  ].join('\n')
}

const OSC_RE = /\u001b\][^\u0007]*(?:\u0007|\u001b\\)/g
const CSI_RE = /\u001b\[[0-?]*[ -/]*[@-~]/g
const ESC_RE = /\u001b[@-_]/g

/** 去掉终端控制序列并把 CR/CRLF 规整为 LF，供纯文本 <pre> 展示与失败分析。 */
function stripAnsi(text) {
  return String(text || '')
    .replace(OSC_RE, '')
    .replace(CSI_RE, '')
    .replace(ESC_RE, '')
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n')
}

function truncateToBytes(text, maxBytes) {
  if (maxBytes <= 0) return ''
  if (Buffer.byteLength(text, 'utf8') <= maxBytes) return text
  let used = 0
  let out = ''
  for (const ch of text) {
    const size = Buffer.byteLength(ch, 'utf8')
    if (used + size > maxBytes) break
    out += ch
    used += size
  }
  return out
}

function runCommand(payload, options = {}) {
  const p = payload && typeof payload === 'object' ? payload : {}
  const id = String(p.id || '').trim()
  if (!id || id.length > MAX_ID_LENGTH || !/^[A-Za-z0-9_-]+$/.test(id)) {
    return { ok: false, error: '无效的终端任务 ID' }
  }
  if (activeRuns.has(id)) return { ok: false, error: '终端任务 ID 重复' }
  const command = String(p.command || '')
  if (!command.trim()) return { ok: false, error: '命令为空' }
  if (command.length > MAX_COMMAND_LENGTH) {
    return { ok: false, error: `命令过长（最多 ${MAX_COMMAND_LENGTH} 字符）` }
  }
  const shell = options.shell || findShell()
  if (!shell) {
    return {
      ok: false,
      error: '未找到可用的 Bash（Windows 请安装 Git for Windows / Git Bash）',
    }
  }
  const workdir = resolveWorkdir(p.cwd, options.defaultCwd)
  if (workdir.error) return { ok: false, error: workdir.error }

  const marker = `${MARKER_PREFIX}${id}__`
  const script = buildScript(marker)
  const onEvent = typeof options.onEvent === 'function' ? options.onEvent : () => {}

  let proc
  try {
    proc = spawn(shell.path, ['-c', script], {
      cwd: workdir.cwd,
      env: {
        ...process.env,
        ZHIWEN_TERMINAL_COMMAND: command,
        TERM: 'dumb',
        NO_COLOR: '1',
        PAGER: 'cat',
        GIT_PAGER: 'cat',
      },
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'pipe'],
    })
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : '启动终端失败' }
  }

  const rawConvId = Number(p.conversationId)
  const runMeta = {
    conversationId: Number.isFinite(rawConvId) && rawConvId > 0 ? rawConvId : null,
    conversationTitle: String(p.conversationTitle || '').slice(0, 200),
    tabId: String(p.tabId || '').slice(0, 64),
    origin: p.origin === 'assistant' ? 'assistant' : 'manual',
  }
  const run = {
    id,
    command,
    cwd: workdir.cwd,
    shell: shell.label,
    proc,
    startedAt: Date.now(),
    ...runMeta,
    tail: '',
    cancelled: false,
    finalized: false,
    exitCode: null,
    signal: null,
    exitTimer: null,
    spawnError: '',
    totalBytes: 0,
    truncatedNotified: false,
    meta: null,
    pending: '',
    stdoutDecoder: new StringDecoder('utf8'),
    stderrDecoder: new StringDecoder('utf8'),
    onEvent,
    marker,
  }
  activeRuns.set(id, run)

  function notifyTruncated() {
    if (run.truncatedNotified) return
    run.truncatedNotified = true
    onEvent({
      type: 'data',
      id,
      stream: 'system',
      text: '\n…（输出过长，后续内容已截断）\n',
    })
  }

  function emitOutput(stream, rawText) {
    if (!rawText) return
    const clean = stripAnsi(rawText)
    if (!clean) return
    if (run.totalBytes >= MAX_OUTPUT_BYTES) {
      notifyTruncated()
      return
    }
    const remaining = MAX_OUTPUT_BYTES - run.totalBytes
    const part = truncateToBytes(clean, remaining)
    if (part) {
      run.totalBytes += Buffer.byteLength(part, 'utf8')
      run.tail += part
      if (run.tail.length > MAX_TAIL_BYTES) {
        run.tail = run.tail.slice(run.tail.length - MAX_TAIL_BYTES)
      }
      onEvent({ type: 'data', id, stream, text: part })
    }
    if (part.length < clean.length) notifyTruncated()
  }

  function parseMetaLine(line) {
    const clean = stripAnsi(line).replace(/\n/g, '')
    if (!clean.startsWith(marker)) return
    const sep = clean.indexOf('\u001f')
    if (sep < 0) return
    const codeText = clean.slice(marker.length, sep).trim()
    const code = Number.parseInt(codeText, 10)
    const cwdText = normalizeCwd(clean.slice(sep + 1).trim())
    if (Number.isFinite(code)) run.meta = { code, cwd: cwdText }
  }

  function feedStdout(text) {
    if (!text) return
    if (run.meta) return
    run.pending += text
    const idx = run.pending.indexOf(marker)
    if (idx >= 0) {
      if (idx > 0) emitOutput('stdout', run.pending.slice(0, idx))
      const rest = run.pending.slice(idx)
      const nl = rest.indexOf('\n')
      if (nl < 0) {
        run.pending = rest
        return
      }
      parseMetaLine(rest.slice(0, nl))
      run.pending = ''
      return
    }
    // 标记可能被拆在两个 chunk 之间：保留末尾可能是标记前缀的部分
    let hold = 0
    const maxHold = Math.min(marker.length - 1, run.pending.length)
    for (let i = maxHold; i > 0; i -= 1) {
      if (marker.startsWith(run.pending.slice(run.pending.length - i))) {
        hold = i
        break
      }
    }
    if (run.pending.length > hold) {
      emitOutput('stdout', run.pending.slice(0, run.pending.length - hold))
      run.pending = run.pending.slice(run.pending.length - hold)
    }
  }

  function flushStdout() {
    const tail = run.stdoutDecoder.end()
    if (tail) feedStdout(tail)
    if (!run.pending) return
    if (!run.meta) {
      const idx = run.pending.indexOf(marker)
      if (idx >= 0) {
        if (idx > 0) emitOutput('stdout', run.pending.slice(0, idx))
        parseMetaLine(run.pending.slice(idx).split('\n')[0])
      } else {
        emitOutput('stdout', run.pending)
      }
    }
    run.pending = ''
  }

  function flushStderr() {
    const tail = run.stderrDecoder.end()
    if (tail) emitOutput('stderr', tail)
  }

  function finalize() {
    if (run.finalized) return
    run.finalized = true
    if (run.exitTimer) {
      clearTimeout(run.exitTimer)
      run.exitTimer = null
    }
    activeRuns.delete(id)
    flushStdout()
    flushStderr()
    try {
      proc.stdout?.destroy()
      proc.stderr?.destroy()
    } catch {
      // 流已关闭
    }
    let code = run.meta ? run.meta.code : run.exitCode
    let error = run.spawnError || ''
    if (!run.meta && !error && run.signal) {
      error = `命令被信号终止（${run.signal}）`
    }
    if (!run.meta && code == null && !error && !run.cancelled) {
      error = '命令退出状态未知'
    }
    if (code == null) code = null
    onEvent({
      type: 'exit',
      id,
      exitCode: code,
      cwd: run.meta?.cwd || run.cwd,
      durationMs: Math.max(0, Date.now() - run.startedAt),
      cancelled: !!run.cancelled,
      error,
    })
  }

  proc.stdout?.on('data', (chunk) => feedStdout(run.stdoutDecoder.write(chunk)))
  proc.stderr?.on('data', (chunk) => emitOutput('stderr', run.stderrDecoder.write(chunk)))
  proc.on('error', (err) => {
    run.spawnError = err && err.message ? err.message : '启动终端失败'
    finalize()
  })
  proc.on('exit', (code, signal) => {
    run.exitCode = typeof code === 'number' ? code : null
    run.signal = signal || null
    if (!run.finalized) {
      run.exitTimer = setTimeout(finalize, 150)
    }
  })
  proc.on('close', finalize)

  return {
    ok: true,
    id,
    cwd: workdir.cwd,
    shell: shell.label,
    pid: proc.pid || null,
    startedAt: run.startedAt,
  }
}

function killCommand(id) {
  const key = String(id || '').trim()
  const run = activeRuns.get(key)
  if (!run) return { ok: false, error: '没有运行中的终端命令' }
  run.cancelled = true
  const proc = run.proc
  if (!proc || proc.exitCode != null) return { ok: true }
  try {
    if (process.platform === 'win32') {
      const killer = spawnProbeTaskkill(proc.pid)
      if (killer && typeof killer.on === 'function') {
        killer.on('error', () => {
          try {
            proc.kill()
          } catch {
            // 忽略
          }
        })
      }
    } else {
      try {
        proc.kill('SIGTERM')
      } catch {
        // 忽略
      }
      const timer = setTimeout(() => {
        if (!activeRuns.has(key)) return
        try {
          proc.kill('SIGKILL')
        } catch {
          // 忽略
        }
      }, 1500)
      if (timer && typeof timer.unref === 'function') timer.unref()
    }
  } catch {
    try {
      proc.kill()
    } catch {
      // 忽略
    }
  }
  return { ok: true }
}

function spawnProbeTaskkill(pid) {
  try {
    return spawn('taskkill', ['/PID', String(pid), '/T', '/F'], {
      windowsHide: true,
      stdio: 'ignore',
    })
  } catch {
    return null
  }
}

function killAll() {
  for (const id of [...activeRuns.keys()]) killCommand(id)
}

function activeCount() {
  return activeRuns.size
}

/** 当前运行中的终端命令摘要（退出确认提示/托盘状态用）。 */
function activeCommands() {
  return [...activeRuns.values()].map((run) => ({
    id: run.id,
    command: run.command,
    cwd: run.cwd,
    startedAt: run.startedAt,
    conversationId: run.conversationId || null,
    conversationTitle: run.conversationTitle || '',
    tabId: run.tabId || '',
    origin: run.origin || 'manual',
  }))
}

/** 仍在运行的终端任务 id 列表（启动对账 reconcile 的 alive_ids）。 */
function activeIds() {
  return [...activeRuns.keys()]
}

/** 运行中任务的尾部输出环形缓冲（刷新渲染层时的展示恢复用，不作为持久化权威）。 */
function tailOf(id) {
  const run = activeRuns.get(String(id || '').trim())
  return run ? run.tail : ''
}

module.exports = {
  MARKER_PREFIX,
  MAX_COMMAND_LENGTH,
  MAX_OUTPUT_BYTES,
  MAX_TAIL_BYTES,
  findShell,
  normalizeCwd,
  resolveWorkdir,
  buildScript,
  stripAnsi,
  runCommand,
  killCommand,
  killAll,
  activeCount,
  activeCommands,
  activeIds,
  tailOf,
}

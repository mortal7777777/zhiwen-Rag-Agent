'use strict'

/**
 * boot 状态机：检查环境 → （local）启动 MySQL + 后端 → 等待 livez → 进入界面
 * / （remote）探活 → 进入界面。OpenSearch/知识库/模型/OCR 由后端在打开界面后
 * 分阶段后台加载，不阻塞主窗口显示（前端横幅展示启动状态）。
 * 扩展服务（OpenSearch / OCR Worker）由后端 extension_supervisor 按开关自行编排，
 * 桌面端只保留核心依赖（MySQL）、后端 sidecar 与静态服务。
 * 只做编排，具体能力来自 probe / Sidecar / createStaticServer。
 */

const crypto = require('crypto')
const fs = require('fs')
const path = require('path')

const { Sidecar } = require('./sidecar.cjs')
const { createStaticServer } = require('./server.cjs')
const { LocalServiceManager } = require('./local-services.cjs')

const BACKEND_BASE = 'http://127.0.0.1:8000'
const WAIT_TIMEOUT_MS = 120_000
const POLL_INTERVAL_MS = 1_000
const REMOTE_PROBE_TIMEOUT_MS = 30_000

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

/**
 * 解释 /api/capabilities 探测结果（仅用于启动页提示；扩展启动由后端负责）：
 * - ok：按后端快照读取 knowledge_base / ocr 开关；
 * - legacy（旧后端 404）：沿用旧默认 kb=true, ocr=false；
 * - 401 / 网络错误 / 其它 HTTP 错误：不再静默回退旧默认值（会把 OCR 判成关闭），
 *   返回 warning 交由后端按自己保存的开关编排。
 */
function classifyCapabilities(caps) {
  if (caps && caps.ok && caps.body && Array.isArray(caps.body.extensions)) {
    const kb = caps.body.extensions.find((ext) => ext.id === 'knowledge_base')
    const ocr = caps.body.extensions.find((ext) => ext.id === 'ocr')
    return {
      ok: true,
      legacy: false,
      kbEnabled: kb ? kb.enabled !== false : false,
      ocrEnabled: ocr ? !!ocr.enabled : false,
      warning: '',
    }
  }
  if (caps && (caps.kind === 'legacy' || caps.statusCode === 404)) {
    return { ok: true, legacy: true, kbEnabled: true, ocrEnabled: false, warning: '' }
  }
  let warning = '能力状态读取失败，由后端按已保存的扩展开关自行编排服务'
  if (caps && (caps.kind === 'unauthorized' || caps.statusCode === 401)) {
    warning = '后端拒绝了能力状态探测（HTTP 401：API Token 不匹配），请检查访问令牌'
  } else if (caps && caps.kind === 'network_error') {
    warning = `能力状态探测失败（${caps.error || '网络错误'}），由后端按已保存的扩展开关自行编排服务`
  } else if (caps && caps.statusCode) {
    warning = `能力状态探测返回 HTTP ${caps.statusCode}，由后端按已保存的扩展开关自行编排服务`
  }
  return { ok: false, legacy: false, kbEnabled: null, ocrEnabled: null, warning }
}

class BootFlow {
  constructor(opts) {
    this.getConfig = opts.config
    this.probe = opts.probe
    this.validateRemoteUrl = opts.validateRemoteUrl
    this.getPaths = opts.paths || (() => ({
      repoRoot: opts.repoRoot,
      distDir: opts.distDir,
      backendDir: opts.backendDir,
    }))
    this.logsDir = opts.logsDir
    this.sidecar = null
    this.sidecarBackendDir = ''
    this.onState = opts.onState || (() => {})
    this.onReady = opts.onReady || (() => {})
    this.onBackendLost = opts.onBackendLost || (() => {})
    this.createLocalStack =
      opts.createLocalStack ||
      ((paths, pythonPath) =>
        new LocalServiceManager({
          repoRoot: paths.repoRoot,
          pythonPath,
          logsDir: this.logsDir,
          probe: this.probe,
        }))
    this.sidecar = null
    this.staticServer = null
    this.running = false
    this.runId = 0
    this.online = false
    this.ownsBackend = false
    this.quitting = false
    this.effectiveToken = ''
    this.lastExitInfo = null
  }

  /** 路径（仓库根/dist/backend）可能随设置变化，sidecar 按当前 backendDir 惰性创建。 */
  ensureSidecar() {
    const paths = this.getPaths()
    if (!this.sidecar || this.sidecarBackendDir !== paths.backendDir) {
      this.sidecar = new Sidecar({ backendDir: paths.backendDir, logsDir: this.logsDir })
      this.sidecar.onExit = (info) => this.handleSidecarExit(info)
      this.sidecarBackendDir = paths.backendDir
    }
    return this.sidecar
  }

  emit(phase, message, extra = {}) {
    this.onState({ phase, message, ...extra })
  }

  async run(mode, options = {}) {
    if (this.running) return
    this.running = true
    this.runId += 1
    const runId = this.runId
    this.online = false
    this.lastExitInfo = null
    const remoteBaseUrl =
      options && typeof options.remoteBaseUrl === 'string'
        ? options.remoteBaseUrl.trim()
        : ''
    try {
      await this.resetForRun()
      if (runId !== this.runId) return
      if (mode === 'remote') await this.runRemote(runId, remoteBaseUrl)
      else await this.runLocal(runId)
    } catch (err) {
      this.fail('启动失败', err && err.message ? err.message : String(err))
    } finally {
      if (runId === this.runId) this.running = false
    }
  }

  async resetForRun() {
    if (this.ownsBackend) {
      this.ownsBackend = false
      if (this.sidecar) await this.sidecar.stop()
      await this.waitPortFree(5000)
    }
  }

  async runLocal(runId) {
    const config = this.getConfig()
    const fake = process.env.ZHIWEN_FAKE_STATE || ''
    const paths = this.getPaths()
    const repoRoot = paths.repoRoot || ''
    const backendDir = paths.backendDir || (repoRoot ? path.join(repoRoot, 'backend') : '')
    const backendCore =
      paths.backendCore && fs.existsSync(paths.backendCore) ? paths.backendCore : ''
    const useFrozen = !!backendCore
    if (!useFrozen && !backendDir) {
      return this.fail(
        '未找到内置核心后端 / 未配置项目根目录',
        '未找到随包内置的冻结核心后端（resources/backend-core），也未配置知问仓库位置（含 backend 的 rag_knowledge_base 目录）。\n请安装完整桌面版、在「连接设置」填写项目根目录，或改用「远程服务器」模式。'
      )
    }
    const hasEnvLocalFile =
      typeof paths.envLocalFile === 'string' && paths.envLocalFile !== ''
    const envLocalFile = hasEnvLocalFile
      ? paths.envLocalFile
      : backendDir
        ? path.join(backendDir, '.env.local')
        : ''
    const envBase = envLocalFile ? this.probe.readEnvLocal(envLocalFile) || {} : {}
    this.effectiveToken = ''

    this.emit('checking', '检查本地环境…')
    await delay(150)

    if (fake === 'dist-missing' || !fs.existsSync(path.join(paths.distDir, 'index.html'))) {
      return this.fail(
        '前端构建产物不存在',
        `未找到 ${path.join(paths.distDir, 'index.html')}。\n请先在 frontend 目录执行 npm run build，然后重试。`
      )
    }

    if (fake === 'port-busy') {
      return this.fail(
        '端口 8000 已被其他进程占用',
        '占用进程 PID：9999（对方未通过知问健康检查，桌面端不会自动结束别人的进程）。\n可运行 stop_all.bat 清理，或改用「远程服务器」模式。'
      )
    }

    // 冻结核心不依赖本机 Python；仓库模式才需要解释器与依赖检查
    const py = useFrozen
      ? { exists: false, path: '', source: '' }
      : this.probe.detectPython(config, repoRoot)
    // 显式 MYSQL_URL（环境变量或 .env.local）→ MySQL；否则后端走本地 SQLite，无需拉起 MySQL
    const wantsMysql = !!(
      String(process.env.MYSQL_URL || '').trim() || String(envBase.MYSQL_URL || '').trim()
    )
    const stack =
      !fake && wantsMysql && typeof this.createLocalStack === 'function'
        ? this.createLocalStack(paths, py.exists ? py.path : '')
        : null
    const stackEvent = (ev) => {
      if (ev && ev.message) this.emit(ev.phase || 'checking', ev.message)
    }

    const live = await this.probe.probeLivez(BACKEND_BASE, 1500)
    if (live.ok) {
      this.emit('checking', '检测到已运行的知问后端，直接复用并检查扩展依赖…')
      this.ownsBackend = false
      // 复用的后端不由本次桌面启动：按其环境/.env.local/配置/首启生成的 .api_token 解析令牌
      this.effectiveToken = this.probe.resolveEffectiveToken(
        config,
        repoRoot,
        hasEnvLocalFile ? envLocalFile : '',
        this.localTokenFiles(paths, envBase, useFrozen, repoRoot)
      ).token
    } else {
      const occupied = fake === 'port-busy' ? true : await this.probe.portInUse(8000)
      if (occupied) {
        const pid = fake === 'port-busy' ? 9999 : await this.probe.findPidOnPort(8000)
        return this.fail(
          '端口 8000 已被其他进程占用',
          `占用进程 PID：${pid == null ? '未知' : pid}（对方未通过知问健康检查，桌面端不会自动结束别人的进程）。\n可运行 stop_all.bat 清理，或改用「远程服务器」模式。`
        )
      }
      if (!useFrozen) {
        if (!py.exists) {
          return this.fail(
            '找不到 Python 解释器',
            `检测到的路径：${py.path}\n请设置环境变量 ZHIWEN_PYTHON，或编辑仓库根 .zhiwen-python 指向本机 python.exe。`
          )
        }
        this.emit('checking', `Python 解释器：${py.path}（来源：${py.source}）`)
        const deps = this.probe.checkPythonDeps(py.path)
        if (!deps.ok) {
          return this.fail(
            'Python 依赖不完整（缺 fastapi / uvicorn）',
            `${py.path}\n请运行：${py.path} -m pip install -r ${path.join(backendDir, 'requirements.txt')}\n（${deps.error || 'import 检查失败'}）`
          )
        }
      }

      // 显式 MySQL 配置先于后端启动：MySQL 不可用时后端 init_db 会降级，后续再拉起也连不上。
      if (stack) {
        try {
          await stack.ensure({}, stackEvent)
        } catch (err) {
          if (err && err.name === 'LocalStackError') {
            return this.fail(err.title || '本地核心服务启动失败', [err.detail, err.hint].filter(Boolean).join('\n'))
          }
          throw err
        }
      } else if (!wantsMysql && !fake) {
        this.emit('checking', '使用本地 SQLite 数据库（跳过 MySQL）')
      }

      const extraEnv = {}
      // C3：桌面端每次启动生成仅存在于内存的 per-launch token 注入本次后端（不落
      // config.json / localStorage），经 preload/IPC 提供给渲染层；显式 ZHIWEN_API_TOKEN
      //（进程环境或 .env.local）仍可覆盖。
      const explicitToken = String(
        process.env.ZHIWEN_API_TOKEN || envBase.ZHIWEN_API_TOKEN || ''
      ).trim()
      if (explicitToken) {
        this.effectiveToken = explicitToken
      } else {
        this.effectiveToken = crypto.randomBytes(32).toString('hex')
        extraEnv.ZHIWEN_API_TOKEN = this.effectiveToken
      }
      if (useFrozen) {
        this.emit('starting', '正在启动内置核心后端（冻结 sidecar）…')
        const coreEnv = paths.coreEnv && typeof paths.coreEnv === 'object' ? paths.coreEnv : {}
        try {
          this.ensureSidecar().startFrozen({
            exePath: backendCore,
            envBase,
            extraEnv: { ...coreEnv, ...extraEnv },
            cwd: coreEnv.ZHIWEN_USER_DATA || this.logsDir,
          })
        } catch (err) {
          return this.fail(
            '启动内置核心后端失败',
            err && err.message ? err.message : String(err)
          )
        }
      } else {
        this.emit('starting', '正在启动本机后端（uvicorn）…')
        try {
          this.ensureSidecar().start({ pythonPath: py.path, envBase, extraEnv })
        } catch (err) {
          return this.fail('启动后端失败', err && err.message ? err.message : String(err))
        }
      }
      this.ownsBackend = true

      this.emit('waiting', '等待后端就绪（/api/livez）…')
      const startedAt = Date.now()
      const timeoutMs = fake === 'spawn-timeout' ? 6000 : WAIT_TIMEOUT_MS
      let announced = 0
      let becameLive = false
      while (this.runId === runId) {
        if (this.lastExitInfo) {
          const info = this.lastExitInfo
          const classified = this.ensureSidecar().classifyEarlyExit()
          const suffix =
            info.code != null
              ? `（退出码 ${info.code}）`
              : info.error
                ? `（${info.error.message}）`
                : ''
          return this.fail('后端进程提前退出' + suffix, classified.hint || '请查看日志尾部定位原因。', {
            logTail: classified.tail,
          })
        }
        const r = await this.probe.probeLivez(BACKEND_BASE, 1200)
        if (r.ok) {
          becameLive = true
          break
        }
        if (this.lastExitInfo) continue
        const waited = Date.now() - startedAt
        if (waited > timeoutMs) {
          return this.fail(
            '后端未在预期时间内就绪',
            '请检查日志尾部；常见原因：端口冲突、依赖缺失、数据库不可用或数据目录不可写。',
            { logTail: this.ensureSidecar().getLogTail(50) }
          )
        }
        const secs = Math.floor(waited / 1000)
        if (secs >= announced + 5) {
          announced = secs
          this.emit('waiting', `等待后端就绪…已等待 ${secs}s`)
        }
        await delay(POLL_INTERVAL_MS)
      }
      if (this.runId !== runId) return
      if (!becameLive && fake === 'spawn-timeout') {
        return this.fail('后端未在预期时间内就绪', '模拟超时：等待 /api/livez 超过 6 秒')
      }
    }

    // 读取能力开关（仅用于启动页提示；扩展服务由后端 Supervisor 按开关自行拉起）。
    // 必须带当前有效令牌，否则设置 ZHIWEN_API_TOKEN 后会 401 并丢失真实开关。
    const caps =
      typeof this.probe.probeCapabilities === 'function'
        ? await this.probe.probeCapabilities(BACKEND_BASE, 1500, this.effectiveToken)
        : null
    const info = classifyCapabilities(caps)
    if (info.warning) {
      this.emit('checking', info.warning)
    } else {
      this.emit(
        'checking',
        info.kbEnabled === false
          ? '知识库扩展未启用：按核心轻量模式启动…'
          : '扩展服务由后端按已启用开关自行拉起…'
      )
    }

    // 启动门控只等核心 /api/livez（2026-12-17 启动优化）：
    // 不再等 /api/readyz 的 OpenSearch 就绪——知识库/模型/OCR 由后端在打开界面后
    // 分阶段后台加载，前端通过启动状态横幅展示进度，避免 OpenSearch 冷启动拖住主窗口。
    this.emit('loading', '正在打开知问界面…')
    return this.finishLocal(runId)
  }

  async runRemote(runId, remoteBaseUrlOverride = '') {
    const config = this.getConfig()
    const targetUrl = remoteBaseUrlOverride || config.remoteBaseUrl
    const urlError = this.validateRemoteUrl(targetUrl)
    if (urlError) return this.fail('服务器地址无效', urlError)
    const base = String(targetUrl).replace(/\/+$/, '')
    this.effectiveToken = config.apiToken || ''
    this.emit('probing', `正在连接 ${base} …`)
    const startedAt = Date.now()
    while (this.runId === runId) {
      const r = await this.probe.probeLivez(base, 2500)
      if (r.ok) {
        const rz = await this.probe.probeReadyz(base, 2500)
        const readyzDegraded = rz.ok ? null : rz.statusCode || 'unreachable'
        if (readyzDegraded) {
          this.emit('checking', '服务器已连接，但依赖服务未完全就绪（可进入后重试）')
          await delay(300)
        }
        this.emit('loading', '正在打开知问界面…')
        this.onReady({
          url: base,
          token: this.effectiveToken,
          mode: 'remote',
          remoteBaseUrl: base,
          readyzDegraded,
        })
        return
      }
      if (Date.now() - startedAt > REMOTE_PROBE_TIMEOUT_MS) {
        return this.fail(
          '无法连接到服务器',
          `30 秒内未能通过健康检查：${base}/api/livez\n请确认服务已启动、地址与协议正确（非本机地址必须使用 https）。`
        )
      }
      await delay(1000)
    }
  }

  /** 复用已有后端时可能存放首启自动令牌的文件（<data_dir>/.api_token，按优先级）。 */
  localTokenFiles(paths, envBase, useFrozen, repoRoot) {
    const dirs = []
    const add = (value) => {
      const text = String(value || '').trim()
      if (text && !dirs.includes(text)) dirs.push(text)
    }
    add(process.env.DATA_DIR)
    add(envBase && envBase.DATA_DIR)
    if (useFrozen) {
      const coreEnv = paths && paths.coreEnv && typeof paths.coreEnv === 'object' ? paths.coreEnv : {}
      const userData = coreEnv.ZHIWEN_USER_DATA || this.logsDir
      if (userData) add(path.join(userData, 'data'))
    } else if (repoRoot) {
      add(path.join(repoRoot, 'data'))
    }
    return dirs.map((dir) => path.join(dir, '.api_token'))
  }

  async finishLocal(runId, extra = {}) {
    let url = ''
    try {
      if (!this.staticServer) {
        this.staticServer = createStaticServer({ distDir: this.getPaths().distDir })
      }
      const started = await this.staticServer.start()
      url = started.url
    } catch {
      return this.fail(
        '本地端口 17800 被占用',
        '桌面端需要固定端口加载界面（保证登录状态与界面偏好不丢失）。请释放 17800 端口，或改用「远程服务器」模式。'
      )
    }
    if (this.runId !== runId) return
    if (!this.effectiveToken) {
      const paths = this.getPaths()
      const hasEnvLocalFile =
        typeof paths.envLocalFile === 'string' && paths.envLocalFile !== ''
      const envLocalFile = hasEnvLocalFile ? paths.envLocalFile : ''
      const envBase = envLocalFile ? this.probe.readEnvLocal(envLocalFile) || {} : {}
      this.effectiveToken = this.probe.resolveEffectiveToken(
        this.getConfig(),
        paths.repoRoot || '',
        envLocalFile,
        this.localTokenFiles(paths, envBase, Boolean(paths.backendCore), paths.repoRoot || '')
      ).token
    }
    this.emit('loading', '正在打开知问界面…', { readyzDegraded: extra.readyzDegraded || null })
    this.onReady({
      url,
      token: this.effectiveToken,
      mode: 'local',
      remoteBaseUrl: '',
      readyzDegraded: extra.readyzDegraded || null,
    })
  }

  fail(message, detail, extra = {}) {
    if (this.ownsBackend) {
      this.ownsBackend = false
      if (this.sidecar) this.sidecar.stop().catch(() => {})
    }
    this.emit('error', message, { detail: detail || '', ...extra })
  }

  handleSidecarExit(info) {
    if (!this.ownsBackend || this.quitting) return
    if (this.online) {
      this.onBackendLost(info)
      return
    }
    this.lastExitInfo = info
  }

  reportLoadError(message, detail) {
    this.running = false
    this.online = false
    this.emit('error', message, { detail: detail || '' })
  }

  markOnline() {
    this.online = true
    this.emit('online', '已就绪')
  }

  async shutdown() {
    this.quitting = true
    if (this.staticServer) {
      try {
        await this.staticServer.stop()
      } catch {
        // 忽略
      }
    }
    if (this.ownsBackend) {
      if (this.sidecar) await this.sidecar.stop()
      await this.waitPortFree(5000)
    }
  }

  async waitPortFree(timeoutMs) {
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      if (!(await this.probe.portInUse(8000))) return true
      await delay(200)
    }
    return false
  }
}

module.exports = { BootFlow, classifyCapabilities }

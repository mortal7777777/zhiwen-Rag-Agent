'use strict'

/**
 * 冻结核心后端 sidecar 冒烟（需先运行 npm run build:core 生成 desktop/backend-core/）：
 *   node scripts/smoke_backend_core.cjs [--exe <path>] [--keep]
 *
 * 验证：
 * - 用独立临时 userData（DATA_DIR/META_DIR/ZHIWEN_LOG_DIR）与最小 PATH（不含 conda/Python）
 *   从非仓库 cwd 启动冻结 exe，不依赖仓库 backend / conda Python / 本机 MySQL；
 * - /api/livez、/api/readyz 就绪；能力快照 KB/OCR 默认关闭；
 * - 建会话 → 本地 mock OpenAI 模型发一条消息（/api/agent/chat）→ 用户/助手消息落 SQLite；
 * - 数据/日志落在临时 userData（zhiwen.db、logs/app.log）。
 */

const assert = require('assert')
const fs = require('fs')
const http = require('http')
const net = require('net')
const os = require('os')
const path = require('path')
const { spawn, spawnSync } = require('child_process')

const EXE_NAME =
  process.platform === 'win32' ? 'zhiwen-backend-core.exe' : 'zhiwen-backend-core'

function argValue(name) {
  const idx = process.argv.indexOf(name)
  return idx >= 0 ? String(process.argv[idx + 1] || '') : ''
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port
      server.close(() => resolve(port))
    })
  })
}

function httpRequest({ method = 'GET', url, body = null, timeoutMs = 15000, headers = {} }) {
  return new Promise((resolve, reject) => {
    const target = new URL(url)
    const payload = body == null ? null : Buffer.from(JSON.stringify(body), 'utf8')
    const requestHeaders = { ...headers }
    if (payload) {
      requestHeaders['content-type'] = 'application/json'
      requestHeaders['content-length'] = payload.length
    }
    const req = http.request(
      {
        hostname: target.hostname,
        port: target.port,
        path: target.pathname + target.search,
        method,
        timeout: timeoutMs,
        headers: requestHeaders,
      },
      (res) => {
        const chunks = []
        res.on('data', (c) => chunks.push(c))
        res.on('end', () => {
          const text = Buffer.concat(chunks).toString('utf8')
          let json = null
          try {
            json = JSON.parse(text)
          } catch {
            // 非 JSON 响应
          }
          resolve({ statusCode: res.statusCode, text, json })
        })
      }
    )
    req.on('timeout', () => req.destroy(new Error('timeout')))
    req.on('error', reject)
    if (payload) req.write(payload)
    req.end()
  })
}

function startMockOpenAI() {
  return new Promise((resolve, reject) => {
    const server = http.createServer((req, res) => {
      if (req.method === 'POST' && String(req.url || '').endsWith('/chat/completions')) {
        let raw = ''
        req.on('data', (c) => {
          raw += c
        })
        req.on('end', () => {
          let body = {}
          try {
            body = JSON.parse(raw || '{}')
          } catch {
            // 忽略
          }
          const model = body.model || 'mock-model'
          const content = '你好'
          const created = Math.floor(Date.now() / 1000)
          if (body.stream) {
            res.writeHead(200, {
              'content-type': 'text/event-stream',
              'cache-control': 'no-cache',
              connection: 'keep-alive',
            })
            const base = {
              id: 'chatcmpl-smoke',
              object: 'chat.completion.chunk',
              created,
              model,
            }
            const chunks = [
              { ...base, choices: [{ index: 0, delta: { role: 'assistant', content: '' }, finish_reason: null }] },
              { ...base, choices: [{ index: 0, delta: { content }, finish_reason: null }] },
              {
                ...base,
                choices: [{ index: 0, delta: {}, finish_reason: 'stop' }],
                usage: { prompt_tokens: 5, completion_tokens: 2, total_tokens: 7 },
              },
            ]
            for (const chunk of chunks) res.write('data: ' + JSON.stringify(chunk) + '\n\n')
            res.write('data: [DONE]\n\n')
            res.end()
          } else {
            const payload = JSON.stringify({
              id: 'chatcmpl-smoke',
              object: 'chat.completion',
              created,
              model,
              choices: [{ index: 0, message: { role: 'assistant', content }, finish_reason: 'stop' }],
              usage: { prompt_tokens: 5, completion_tokens: 2, total_tokens: 7 },
            })
            res.writeHead(200, {
              'content-type': 'application/json',
              'content-length': Buffer.byteLength(payload),
            })
            res.end(payload)
          }
        })
        return
      }
      res.writeHead(404, { 'content-type': 'application/json' })
      res.end('{}')
    })
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
}

function killTree(child) {
  if (!child || child.exitCode != null) return Promise.resolve()
  return new Promise((resolve) => {
    if (process.platform === 'win32') {
      try {
        spawnSync('taskkill', ['/F', '/T', '/PID', String(child.pid)], {
          windowsHide: true,
          stdio: 'ignore',
        })
      } catch {
        child.kill()
      }
    } else {
      try {
        child.kill('SIGTERM')
      } catch {
        // 忽略
      }
    }
    const timer = setTimeout(() => {
      try {
        child.kill()
      } catch {
        // 忽略
      }
      resolve()
    }, 5000)
    child.once('exit', () => {
      clearTimeout(timer)
      resolve()
    })
  })
}

async function main() {
  const root = path.resolve(__dirname, '..')
  const requested = argValue('--exe')
  const exe = requested
    ? path.resolve(requested)
    : path.join(root, 'backend-core', EXE_NAME)
  if (!fs.existsSync(exe)) {
    throw new Error(
      `未找到冻结核心后端：${exe}\n请先构建：npm run build:core（需要 requirements-build-core.txt 依赖）`
    )
  }
  const keep = process.argv.includes('--keep')
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'zhiwen-core-smoke-'))
  const dataDir = path.join(tmp, 'data')
  const metaDir = path.join(tmp, 'meta')
  const logsDir = path.join(tmp, 'logs')
  const mock = await startMockOpenAI()
  const mockPort = mock.address().port
  const port = await freePort()
  const base = `http://127.0.0.1:${port}`

  // 最小环境：不含 conda/Python 路径、不含仓库 .env.local；cwd 用临时目录
  const sysRoot = process.env.SystemRoot || process.env.WINDIR || 'C:\\Windows'
  const env = {
    SystemRoot: sysRoot,
    WINDIR: sysRoot,
    ComSpec: process.env.ComSpec || path.join(sysRoot, 'System32', 'cmd.exe'),
    PATHEXT: process.env.PATHEXT || '.COM;.EXE;.BAT;.CMD',
    PATH:
      process.platform === 'win32'
        ? `${path.join(sysRoot, 'System32')};${sysRoot}`
        : '/usr/bin:/bin',
    TEMP: process.env.TEMP || tmp,
    TMP: process.env.TMP || tmp,
    USERPROFILE: process.env.USERPROFILE || tmp,
    HOME: process.env.HOME || tmp,
    APPDATA: tmp,
    LOCALAPPDATA: tmp,
    ZHIWEN_USER_DATA: tmp,
    DATA_DIR: dataDir,
    META_DIR: metaDir,
    ZHIWEN_LOG_DIR: logsDir,
    ZHIWEN_HOST: '127.0.0.1',
    ZHIWEN_PORT: String(port),
    ZHIWEN_SUPERVISE_EXTENSIONS: '0',
    DEEPSEEK_BASE_URL: `http://127.0.0.1:${mockPort}/v1`,
    DEEPSEEK_API_KEY: 'smoke-dummy-key',
    DEEPSEEK_MODEL: 'mock-model',
    PYTHONUNBUFFERED: '1',
  }

  let output = ''
  const child = spawn(exe, [], {
    cwd: tmp,
    env,
    windowsHide: true,
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  child.stdout.on('data', (c) => {
    output += c.toString('utf8')
    if (output.length > 200000) output = output.slice(-100000)
  })
  child.stderr.on('data', (c) => {
    output += c.toString('utf8')
    if (output.length > 200000) output = output.slice(-100000)
  })

  try {
    console.log(`[smoke] exe: ${exe}`)
    console.log(`[smoke] port: ${port}, temp userData: ${tmp}`)
    let ready = false
    const deadline = Date.now() + 90000
    while (Date.now() < deadline) {
      if (child.exitCode != null) {
        throw new Error(`冻结核心后端提前退出（exit ${child.exitCode}）：\n${output.slice(-4000)}`)
      }
      try {
        const live = await httpRequest({ url: base + '/api/livez', timeoutMs: 1500 })
        if (live.statusCode === 200 && live.json && live.json.status === 'ok') {
          const rz = await httpRequest({ url: base + '/api/readyz', timeoutMs: 3000 })
          if (rz.statusCode === 200 && rz.json && rz.json.status === 'ok') {
            ready = true
            break
          }
        }
      } catch {
        // 尚未监听
      }
      await delay(300)
    }
    if (!ready) {
      throw new Error(`等待冻结核心后端就绪超时：\n${output.slice(-4000)}`)
    }
    console.log('[smoke] livez/readyz: ok')

    // C3：API Token 默认开启；冻结核心首启会在 DATA_DIR 生成 .api_token（桌面壳同样按此解析）
    const tokenFile = path.join(dataDir, '.api_token')
    let tokenDeadline = Date.now() + 5000
    while (!fs.existsSync(tokenFile) && Date.now() < tokenDeadline) {
      await delay(100)
    }
    assert.ok(fs.existsSync(tokenFile), '未在 DATA_DIR 生成 .api_token（C3 默认开启）')
    const apiToken = fs.readFileSync(tokenFile, 'utf8').trim()
    assert.ok(apiToken, '.api_token 为空')
    const authHeaders = { authorization: `Bearer ${apiToken}` }
    const noAuth = await httpRequest({ url: base + '/api/capabilities' })
    assert.strictEqual(noAuth.statusCode, 401, '无令牌访问受保护接口应返回 401')
    console.log('[smoke] API Token: 无令牌 401，带令牌放行')

    const caps = await httpRequest({ url: base + '/api/capabilities', headers: authHeaders })
    assert.strictEqual(caps.statusCode, 200)
    const ext = Object.fromEntries(
      ((caps.json && caps.json.extensions) || []).map((e) => [e.id, e.enabled])
    )
    assert.strictEqual(ext.knowledge_base, false)
    assert.strictEqual(ext.ocr, false)
    console.log('[smoke] capabilities: knowledge_base=false, ocr=false')

    const created = await httpRequest({
      method: 'POST',
      url: base + '/api/conversations',
      body: { title: '冻结核心冒烟' },
      headers: authHeaders,
    })
    assert.strictEqual(created.statusCode, 200, created.text)
    const convId = created.json && created.json.id
    assert.ok(convId, '创建会话未返回 id')
    console.log(`[smoke] 创建会话: id=${convId}`)

    const list = await httpRequest({ url: base + '/api/conversations', headers: authHeaders })
    assert.strictEqual(list.statusCode, 200)
    assert.ok(Array.isArray(list.json) && list.json.some((c) => c.id === convId))

    const chat = await httpRequest({
      method: 'POST',
      url: base + '/api/agent/chat',
      body: {
        question: '只回复两个字：你好',
        conversation_id: convId,
        tool_mode: 'none',
      },
      timeoutMs: 60000,
      headers: authHeaders,
    })
    assert.strictEqual(chat.statusCode, 200, chat.text.slice(0, 800))
    assert.strictEqual(chat.json && chat.json.answer, '你好')
    console.log('[smoke] 发消息: answer=你好')

    const msgs = await httpRequest({
      url: base + `/api/conversations/${convId}/messages`,
      headers: authHeaders,
    })
    assert.strictEqual(msgs.statusCode, 200)
    const roles = (msgs.json || []).map((m) => m.role)
    assert.ok(roles.includes('user') && roles.includes('assistant'), `roles=${roles}`)
    assert.ok(fs.existsSync(path.join(dataDir, 'zhiwen.db')), '未在 DATA_DIR 生成 zhiwen.db')
    assert.ok(fs.existsSync(path.join(logsDir, 'app.log')), '未在 ZHIWEN_LOG_DIR 生成 app.log')
    console.log('[smoke] SQLite 落库与 app.log 验证通过')

    console.log('smoke_backend_core: ok')
  } catch (err) {
    console.error('[smoke] 失败：', err && err.message ? err.message : err)
    if (output) {
      console.error('--- backend output tail ---')
      console.error(output.slice(-4000))
    }
    process.exitCode = 1
  } finally {
    await killTree(child)
    mock.close()
    if (!keep && !process.argv.includes('--keep')) {
      try {
        fs.rmSync(tmp, { recursive: true, force: true })
      } catch {
        // 清理失败不影响结果
      }
    } else {
      console.log(`[smoke] 保留临时目录：${tmp}`)
    }
  }
}

main().catch((err) => {
  console.error(err)
  process.exit(1)
})

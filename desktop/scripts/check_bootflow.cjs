'use strict'

/** 启动编排自检：probeCapabilities 带令牌 + 401/404/网络错误分类 + BootFlow 提示。 */
const assert = require('assert')
const http = require('http')
const probe = require('../lib/probe.cjs')
const { classifyCapabilities } = require('../lib/bootflow.cjs')

function listen(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler)
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
}

function close(server) {
  return new Promise((resolve) => server.close(() => resolve()))
}

function baseUrl(server) {
  return `http://127.0.0.1:${server.address().port}`
}

;(async () => {
  // 1) 带有效 token 探测成功（Authorization: Bearer）
  const snapshot = {
    version: 1,
    core: { id: 'agent_core', enabled: true },
    extensions: [
      { id: 'knowledge_base', enabled: true, installed: true },
      { id: 'ocr', enabled: true, installed: true },
    ],
  }
  let seenAuth = ''
  const server = await listen((req, res) => {
    if (req.url === '/api/capabilities') {
      seenAuth = String(req.headers.authorization || '')
      if (seenAuth !== 'Bearer secret-token') {
        res.writeHead(401, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ detail: '未授权：缺少或错误的 API Token' }))
        return
      }
      res.writeHead(200, { 'content-type': 'application/json' })
      res.end(JSON.stringify(snapshot))
      return
    }
    res.writeHead(404, { 'content-type': 'application/json' })
    res.end(JSON.stringify({ detail: 'Not Found' }))
  })
  const base = baseUrl(server)
  const ok = await probe.probeCapabilities(base, 1500, 'secret-token')
  assert.strictEqual(seenAuth, 'Bearer secret-token')
  assert.strictEqual(ok.ok, true)
  assert.strictEqual(ok.kind, 'ok')
  const infoOk = classifyCapabilities(ok)
  assert.strictEqual(infoOk.ok, true)
  assert.strictEqual(infoOk.legacy, false)
  assert.strictEqual(infoOk.kbEnabled, true)
  assert.strictEqual(infoOk.ocrEnabled, true)
  assert.strictEqual(infoOk.warning, '')

  // 2) 缺 token → 401 unauthorized（不再被当成旧后端回退）
  const unauthorized = await probe.probeCapabilities(base, 1500)
  assert.strictEqual(unauthorized.ok, false)
  assert.strictEqual(unauthorized.kind, 'unauthorized')
  assert.strictEqual(unauthorized.statusCode, 401)
  const infoUnauthorized = classifyCapabilities(unauthorized)
  assert.strictEqual(infoUnauthorized.ok, false)
  assert.strictEqual(infoUnauthorized.legacy, false)
  assert.strictEqual(infoUnauthorized.kbEnabled, null)
  assert.strictEqual(infoUnauthorized.ocrEnabled, null)
  assert.ok(infoUnauthorized.warning.includes('401'))
  await close(server)

  // 3) 旧后端 404 → legacy 回退 kb=true, ocr=false（仅 404 走旧默认值）
  const legacyServer = await listen((req, res) => {
    res.writeHead(404, { 'content-type': 'application/json' })
    res.end(JSON.stringify({ detail: 'Not Found' }))
  })
  const legacy = await probe.probeCapabilities(baseUrl(legacyServer), 1500, 'secret-token')
  assert.strictEqual(legacy.ok, false)
  assert.strictEqual(legacy.kind, 'legacy')
  const infoLegacy = classifyCapabilities(legacy)
  assert.strictEqual(infoLegacy.ok, true)
  assert.strictEqual(infoLegacy.legacy, true)
  assert.strictEqual(infoLegacy.kbEnabled, true)
  assert.strictEqual(infoLegacy.ocrEnabled, false)
  await close(legacyServer)

  // 4) 连接失败 → network_error，提示错误而不是静默回退
  const network = await probe.probeCapabilities(baseUrl({ address: () => ({ port: 1 }) }), 200)
  assert.strictEqual(network.ok, false)
  assert.strictEqual(network.kind, 'network_error')
  const infoNetwork = classifyCapabilities(network)
  assert.strictEqual(infoNetwork.ok, false)
  assert.strictEqual(infoNetwork.legacy, false)
  assert.ok(infoNetwork.warning.includes('能力状态探测失败'))

  // 5) 无效响应体（200 但缺 extensions）→ 不当作成功
  const infoInvalid = classifyCapabilities({
    ok: false,
    kind: 'invalid_body',
    statusCode: 200,
    body: { hello: 'world' },
  })
  assert.strictEqual(infoInvalid.ok, false)
  assert.strictEqual(infoInvalid.kbEnabled, null)

  console.log('check_bootflow: ok')
})().catch((err) => {
  console.error(err)
  process.exit(1)
})

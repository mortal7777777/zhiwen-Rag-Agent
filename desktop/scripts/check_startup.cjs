'use strict'

/** 启动决策自检：首次使用/配置不全显示启动器，已配置有效则静默直启。 */
const assert = require('assert')
const { resolveStartDecision } = require('../lib/startup.cjs')

const okValidate = () => null
const errValidate = () => '必须为 http(s) 地址'

// 1) 首次使用 → 启动器
let d = resolveStartDecision({ config: { setupComplete: false }, lastTarget: null })
assert.strictEqual(d.mode, 'boot')
assert.strictEqual(d.reason, 'first_run')

// 2) 已完成初始化但没有 lastConnected → 启动器
d = resolveStartDecision({ config: { setupComplete: true }, lastTarget: null })
assert.strictEqual(d.mode, 'boot')
assert.strictEqual(d.reason, 'missing_last_connection')

// 3) 本地已配置且资源齐全 → 直启（不关心服务当前是否运行）
d = resolveStartDecision({
  config: { setupComplete: true },
  lastTarget: { mode: 'local', remoteBaseUrl: '' },
  validateRemoteUrl: okValidate,
  hasBackend: true,
  hasDist: true,
})
assert.strictEqual(d.mode, 'direct')
assert.deepStrictEqual(d.target, { mode: 'local', remoteBaseUrl: '' })

// 4) 本地缺后端来源或前端产物 → 启动器
d = resolveStartDecision({
  config: { setupComplete: true },
  lastTarget: { mode: 'local' },
  validateRemoteUrl: okValidate,
  hasBackend: false,
  hasDist: true,
})
assert.strictEqual(d.mode, 'boot')
assert.strictEqual(d.reason, 'missing_backend')
d = resolveStartDecision({
  config: { setupComplete: true },
  lastTarget: { mode: 'local' },
  validateRemoteUrl: okValidate,
  hasBackend: true,
  hasDist: false,
})
assert.strictEqual(d.mode, 'boot')
assert.strictEqual(d.reason, 'missing_frontend')

// 5) 远程有效地址 → 直启；无效地址 → 启动器
d = resolveStartDecision({
  config: { setupComplete: true },
  lastTarget: { mode: 'remote', remoteBaseUrl: 'https://kb.example.com/' },
  validateRemoteUrl: okValidate,
})
assert.strictEqual(d.mode, 'direct')
assert.deepStrictEqual(d.target, {
  mode: 'remote',
  remoteBaseUrl: 'https://kb.example.com/',
})
d = resolveStartDecision({
  config: { setupComplete: true },
  lastTarget: { mode: 'remote', remoteBaseUrl: 'ftp://bad' },
  validateRemoteUrl: errValidate,
})
assert.strictEqual(d.mode, 'boot')
assert.strictEqual(d.reason, 'invalid_remote_url')

// 6) 未知 mode → 视为配置不全
d = resolveStartDecision({
  config: { setupComplete: true },
  lastTarget: { mode: 'weird' },
})
assert.strictEqual(d.mode, 'boot')

console.log('check_startup: ok')

'use strict'

/** 本地核心服务编排（仅 MySQL）纯逻辑自检：复用快路径 / 启动路径 / 错误提示。 */
const assert = require('assert')
const {
  LocalServiceManager,
  LocalStackError,
  PORTS,
} = require('../lib/local-services.cjs')

;(async () => {
  assert.deepStrictEqual({ ...PORTS }, { mysql: 3306 })

  // 端口已监听：复用分支不应触发任何进程启动
  let spawnCalls = 0
  const mgr = new LocalServiceManager({
    probe: { portInUse: async () => true },
    spawnSyncFn: () => {
      spawnCalls += 1
      throw new Error('should not spawn')
    },
  })
  const reused = await mgr.ensure({ knowledgeBaseEnabled: true, ocrEnabled: true })
  assert.strictEqual(reused.mysql.status, 'reused')
  assert.deepStrictEqual(Object.keys(reused), ['mysql'])
  assert.strictEqual(spawnCalls, 0)
  assert.deepStrictEqual(await mgr.inspect(), { mysql: true })

  // 非 Windows 且 MySQL 未运行：给出可操作的 LocalStackError
  const nonWin = new LocalServiceManager({
    probe: { portInUse: async () => false },
    platform: 'linux',
    spawnSyncFn: () => {
      throw new Error('should not spawn')
    },
  })
  await assert.rejects(
    () => nonWin.ensure({}, () => {}),
    (err) => err instanceof LocalStackError && err.title === 'MySQL 未运行',
  )

  // Windows 启动服务成功后等待端口就绪
  const starter = new LocalServiceManager({
    probe: { portInUse: async () => false },
    platform: 'win32',
    spawnSyncFn: () => ({ status: 0, stdout: 'MySQL93\r\n', stderr: '' }),
  })
  starter.waitPort = async () => true
  const started = await starter.ensure({ knowledgeBaseEnabled: false, ocrEnabled: false }, () => {})
  assert.strictEqual(started.mysql.status, 'started')
  assert.strictEqual(started.mysql.service, 'MySQL93')

  // 找不到 MySQL 服务时给出明确错误
  const missing = new LocalServiceManager({
    probe: { portInUse: async () => false },
    platform: 'win32',
    spawnSyncFn: () => ({ status: 3, stdout: 'NO_MYSQL_SERVICE', stderr: '' }),
  })
  await assert.rejects(
    () => missing.ensure({}, () => {}),
    (err) => err instanceof LocalStackError && err.title === 'MySQL 服务未启动',
  )

  console.log('check_local_stack: ok')
})().catch((err) => {
  console.error(err)
  process.exit(1)
})

'use strict'

/** 本机后端来源优先级自检（冻结核心 → 仓库 + 本机 Python；冻结核心配置隔离）。 */
const assert = require('assert')
const fs = require('fs')
const os = require('os')
const path = require('path')
const backendSource = require('../lib/backend-source.cjs')
const probe = require('../lib/probe.cjs')

const EXE = backendSource.CORE_EXE_NAME

function mustExist(expected) {
  return (target) => path.resolve(String(target)) === path.resolve(expected)
}

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'zhiwen-core-source-'))
try {
  const devRepo = path.join(tmp, 'repo')
  const resources = path.join(tmp, 'resources')
  const userData = path.join(tmp, 'userdata')
  const devCore = path.join(devRepo, 'desktop', 'backend-core', EXE)
  const packagedCore = path.join(resources, 'backend-core', EXE)
  fs.mkdirSync(path.dirname(devCore), { recursive: true })
  fs.mkdirSync(path.dirname(packagedCore), { recursive: true })
  fs.writeFileSync(devCore, 'x')
  fs.writeFileSync(packagedCore, 'x')

  // 1) 开发模式：desktop/backend-core 存在 → 冻结核心优先
  const devFrozen = backendSource.resolveBackendSource({
    isPackaged: false,
    devRepoRoot: devRepo,
    userDataDir: userData,
    env: {},
  })
  assert.strictEqual(devFrozen.kind, 'frozen')
  assert.strictEqual(path.resolve(devFrozen.exePath), path.resolve(devCore))
  assert.strictEqual(devFrozen.backendDir, '')
  assert.strictEqual(path.resolve(devFrozen.envLocalFile), path.resolve(path.join(userData, '.env.local')))
  // DATA_DIR / META_DIR 由冻结核心按扩展工作区/ userData 默认解析，桌面端不再显式注入
  assert.strictEqual(devFrozen.coreEnv.DATA_DIR, undefined)
  assert.strictEqual(devFrozen.coreEnv.META_DIR, undefined)
  assert.strictEqual(path.resolve(devFrozen.coreEnv.ZHIWEN_USER_DATA), path.resolve(userData))
  assert.strictEqual(path.resolve(devFrozen.coreEnv.ZHIWEN_LOG_DIR), path.resolve(path.join(userData, 'logs')))
  // 冻结核心的 .env.local 绝不能指向仓库 backend/.env.local
  assert.ok(!devFrozen.envLocalFile.replace(/\\/g, '/').includes('/backend/'))

  // 2) 打包模式：resources/backend-core 存在 → 冻结核心（即使配置了 projectRoot）
  const packedFrozen = backendSource.resolveBackendSource({
    projectRoot: path.join(tmp, 'configured-repo'),
    isPackaged: true,
    resourcesPath: resources,
    devRepoRoot: devRepo,
    userDataDir: userData,
    env: {},
  })
  assert.strictEqual(packedFrozen.kind, 'frozen')
  assert.strictEqual(path.resolve(packedFrozen.exePath), path.resolve(packagedCore))

  // 3) 显式 ZHIWEN_BACKEND_CORE 优先级最高
  const overrideExe = path.join(tmp, 'custom-core.exe')
  fs.writeFileSync(overrideExe, 'x')
  const overridden = backendSource.resolveBackendCoreExe({
    isPackaged: true,
    resourcesPath: resources,
    devRepoRoot: devRepo,
    env: { ZHIWEN_BACKEND_CORE: overrideExe },
  })
  assert.strictEqual(path.resolve(overridden), path.resolve(overrideExe))

  // 4) 找不到冻结核心 → 开发模式回退仓库 + 本机 Python
  const noCoreExists = () => false
  const devRepoFallback = backendSource.resolveBackendSource({
    isPackaged: false,
    devRepoRoot: devRepo,
    userDataDir: userData,
    env: {},
    existsSync: noCoreExists,
  })
  assert.strictEqual(devRepoFallback.kind, 'repo')
  assert.strictEqual(path.resolve(devRepoFallback.repoRoot), path.resolve(devRepo))
  assert.strictEqual(path.resolve(devRepoFallback.backendDir), path.resolve(path.join(devRepo, 'backend')))
  assert.strictEqual(
    path.resolve(devRepoFallback.envLocalFile),
    path.resolve(path.join(devRepo, 'backend', '.env.local'))
  )
  assert.strictEqual(devRepoFallback.coreEnv, null)

  // 5) 打包模式找不到冻结核心但配置了 projectRoot → 回退仓库
  const packedRepo = backendSource.resolveBackendSource({
    projectRoot: path.join(tmp, 'configured-repo'),
    isPackaged: true,
    resourcesPath: resources,
    devRepoRoot: devRepo,
    userDataDir: userData,
    env: {},
    existsSync: noCoreExists,
  })
  assert.strictEqual(packedRepo.kind, 'repo')
  assert.strictEqual(
    path.resolve(packedRepo.backendDir),
    path.resolve(path.join(tmp, 'configured-repo', 'backend'))
  )

  // 6) 都没有 → none
  const none = backendSource.resolveBackendSource({
    projectRoot: '',
    isPackaged: true,
    resourcesPath: resources,
    devRepoRoot: devRepo,
    userDataDir: userData,
    env: {},
    existsSync: noCoreExists,
  })
  assert.strictEqual(none.kind, 'none')
  assert.strictEqual(none.exePath, '')

  // 7) 令牌解析：传入 envLocalFile 时只读该文件（冻结核心不读仓库 .env.local）
  const repoEnvFile = path.join(tmp, 'repo-env.local')
  const userEnvFile = path.join(tmp, 'user-env.local')
  fs.writeFileSync(repoEnvFile, 'ZHIWEN_API_TOKEN=repo-token\n')
  fs.writeFileSync(userEnvFile, 'OTHER=1\n')
  const savedToken = process.env.ZHIWEN_API_TOKEN
  delete process.env.ZHIWEN_API_TOKEN
  try {
    const fromUser = probe.resolveEffectiveToken({ apiToken: '' }, devRepo, userEnvFile)
    assert.strictEqual(fromUser.token, '')
    const fallbackCfg = probe.resolveEffectiveToken({ apiToken: 'cfg-token' }, devRepo, userEnvFile)
    assert.strictEqual(fallbackCfg.token, 'cfg-token')
    const fromRepo = probe.resolveEffectiveToken({ apiToken: '' }, devRepo, repoEnvFile)
    assert.strictEqual(fromRepo.token, 'repo-token')
    // 复用已有后端：无 env/.env.local/配置时回退读取 <data_dir>/.api_token（首启自动生成）
    const dataDir = path.join(tmp, 'data')
    fs.mkdirSync(dataDir, { recursive: true })
    const tokenFile = path.join(dataDir, '.api_token')
    fs.writeFileSync(tokenFile, '\uFEFFfile-token\n')
    const fromFile = probe.resolveEffectiveToken({ apiToken: '' }, devRepo, userEnvFile, [tokenFile])
    assert.strictEqual(fromFile.token, 'file-token')
    assert.strictEqual(fromFile.source, tokenFile)
    const cfgWins = probe.resolveEffectiveToken({ apiToken: 'cfg-token' }, devRepo, userEnvFile, [tokenFile])
    assert.strictEqual(cfgWins.token, 'cfg-token')
    const missingFile = probe.resolveEffectiveToken({ apiToken: '' }, devRepo, userEnvFile, [
      path.join(dataDir, 'missing'),
    ])
    assert.strictEqual(missingFile.token, '')
  } finally {
    if (savedToken != null) process.env.ZHIWEN_API_TOKEN = savedToken
  }

  // 8) coreEnv 生成（空 userData 返回空对象，不误写相对路径）
  assert.deepStrictEqual(backendSource.buildCoreEnv(''), {})
  const rootEnv = backendSource.buildCoreEnv(path.join(tmp, 'userdata'), '/repo/root')
  assert.strictEqual(path.resolve(rootEnv.ZHIWEN_PROJECT_ROOT), path.resolve('/repo/root'))
  console.log('check_core_source: ok')
} finally {
  try {
    fs.rmSync(tmp, { recursive: true, force: true })
  } catch {
    // 清理失败不影响结果
  }
}

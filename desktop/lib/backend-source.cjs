'use strict'

/**
 * 本机后端来源解析（阶段 2B；纯逻辑 + 可注入 fs，便于 scripts/check_core_source.cjs 单测）。
 *
 * 优先级：
 *   1. 内置冻结核心 sidecar（打包后 resources/backend-core/zhiwen-backend-core.exe；
 *      开发模式 desktop/backend-core/...；可用 ZHIWEN_BACKEND_CORE 显式覆盖）
 *   2. 仓库 backend + 本机 Python（开发模式 / 打包版配置了 projectRoot 的回退路径）
 *   3. 无（由 BootFlow 提示配置项目根目录或改用远程服务器）
 *
 * 冻结核心的 userData 目录（data/meta/logs 与可选 .env.local）由桌面端注入，
 * 不读取只读安装资源目录或仓库 .env.local。
 */

const fs = require('fs')
const path = require('path')

const CORE_EXE_NAME =
  process.platform === 'win32' ? 'zhiwen-backend-core.exe' : 'zhiwen-backend-core'

function resolveBackendCoreExe({
  isPackaged = false,
  resourcesPath = '',
  devRepoRoot = '',
  env = process.env,
  existsSync = fs.existsSync,
  exeName = CORE_EXE_NAME,
} = {}) {
  const override = String((env && env.ZHIWEN_BACKEND_CORE) || '').trim()
  const candidates = []
  if (override) candidates.push(override)
  if (isPackaged && resourcesPath) {
    candidates.push(path.join(resourcesPath, 'backend-core', exeName))
  }
  if (!isPackaged && devRepoRoot) {
    candidates.push(path.join(devRepoRoot, 'desktop', 'backend-core', exeName))
  }
  for (const candidate of candidates) {
    try {
      if (existsSync(candidate)) return candidate
    } catch {
      // 忽略探测异常
    }
  }
  return ''
}

/** 冻结核心的用户可写目录（与 Electron userData 一致）；配置了仓库根则透传供「接入已有服务」探测。
 *  DATA_DIR / META_DIR 由冻结核心入口解析（优先复用接入工作区声明的 data/meta，否则回落 userData），
 *  这里不再显式注入，避免把 userData 默认值变成「显式覆盖」而挡住扩展工作区绑定。 */
function buildCoreEnv(userDataDir, projectRoot = '') {
  const base = String(userDataDir || '').trim()
  if (!base) return {}
  const env = {
    ZHIWEN_USER_DATA: base,
    ZHIWEN_LOG_DIR: path.join(base, 'logs'),
  }
  const root = String(projectRoot || '').trim()
  if (root) env.ZHIWEN_PROJECT_ROOT = root
  return env
}

function resolveBackendSource({
  projectRoot = '',
  isPackaged = false,
  resourcesPath = '',
  devRepoRoot = '',
  userDataDir = '',
  env = process.env,
  existsSync = fs.existsSync,
  exeName = CORE_EXE_NAME,
} = {}) {
  const coreExe = resolveBackendCoreExe({
    isPackaged,
    resourcesPath,
    devRepoRoot,
    env,
    existsSync,
    exeName,
  })
  if (coreExe) {
    return {
      kind: 'frozen',
      exePath: coreExe,
      repoRoot: '',
      backendDir: '',
      // 冻结核心只读 userData 下的 .env.local，绝不读仓库或只读安装目录
      envLocalFile: userDataDir ? path.join(userDataDir, '.env.local') : '',
      coreEnv: buildCoreEnv(userDataDir, projectRoot),
    }
  }
  const root = isPackaged
    ? String(projectRoot || '').trim()
    : String(devRepoRoot || '').trim()
  if (root) {
    return {
      kind: 'repo',
      exePath: '',
      repoRoot: root,
      backendDir: path.join(root, 'backend'),
      envLocalFile: path.join(root, 'backend', '.env.local'),
      coreEnv: null,
    }
  }
  return {
    kind: 'none',
    exePath: '',
    repoRoot: '',
    backendDir: '',
    envLocalFile: '',
    coreEnv: null,
  }
}

module.exports = {
  CORE_EXE_NAME,
  resolveBackendCoreExe,
  resolveBackendSource,
  buildCoreEnv,
}

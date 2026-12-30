'use strict'

/**
 * 跨平台定位构建用 Python 并调用 build_backend_core.py：
 *   node scripts/build_core.cjs [--no-clean] [--skip-forbidden-check]
 *
 * 解释器优先级：ZHIWEN_PYTHON > 仓库根 .zhiwen-python 首行 >
 * Windows 默认 conda 环境 D:\conda_envs\pytorch_env\python.exe > python3 > python
 */

const fs = require('fs')
const path = require('path')
const { spawnSync } = require('child_process')

const DESKTOP = path.resolve(__dirname, '..')
const REPO = path.dirname(DESKTOP)
const SCRIPT = path.join(__dirname, 'build_backend_core.py')

function readPointer() {
  const file = path.join(REPO, '.zhiwen-python')
  try {
    const first = fs.readFileSync(file, 'utf8').split(/\r?\n/)[0] || ''
    return first.replace(/^\uFEFF/, '').trim()
  } catch {
    return ''
  }
}

function works(command) {
  if (!command) return false
  const looksLikePath = command.includes('/') || command.includes('\\')
  if (looksLikePath && !fs.existsSync(command)) return false
  try {
    const result = spawnSync(command, ['--version'], { stdio: 'ignore' })
    return result.status === 0
  } catch {
    return false
  }
}

function findPython() {
  const candidates = []
  if (process.env.ZHIWEN_PYTHON) candidates.push(process.env.ZHIWEN_PYTHON.trim())
  candidates.push(readPointer())
  if (process.platform === 'win32') {
    candidates.push('D:\\conda_envs\\pytorch_env\\python.exe')
  }
  candidates.push('python3', 'python')
  for (const candidate of candidates) {
    if (works(candidate)) return candidate
  }
  return ''
}

function main() {
  if (!fs.existsSync(SCRIPT)) {
    console.error(`缺少构建脚本：${SCRIPT}`)
    return 1
  }
  const python = findPython()
  if (!python) {
    console.error(
      '未找到可用 Python（需安装 desktop/requirements-build-core.txt）：' +
        '可设置 ZHIWEN_PYTHON 或在仓库根创建 .zhiwen-python',
    )
    return 1
  }
  console.log(`[build-core] Python: ${python}`)
  const result = spawnSync(
    python,
    [SCRIPT, ...process.argv.slice(2)],
    { cwd: REPO, stdio: 'inherit' },
  )
  if (result.error) {
    console.error(`[build-core] 启动失败：${result.error.message}`)
    return 1
  }
  return typeof result.status === 'number' ? result.status : 1
}

process.exit(main())

'use strict'

/**
 * 桌面端本机发版脚本（frontend build → 冻结 core → NSIS 安装包 + 免安装 zip；可选直发 GitHub Release）。
 *
 *   node scripts/release.cjs                         # 全量本地构建
 *   node scripts/release.cjs --bump patch            # 升版本（package.json + lock）后构建
 *   node scripts/release.cjs --skip-frontend         # 仅重建核心与安装包
 *   node scripts/release.cjs --publish               # 构建后上传 GitHub Release（需 gh 登录）
 *   node scripts/release.cjs --publish --skip-build  # 只补传已有产物
 *
 * 本机 --publish 直接发布即可让已安装的桌面端通过 electron-updater 收到更新；
 * 推 tag `desktop-v<version>` 也可交给 .github/workflows/desktop-release.yml 自动发布。
 */

const fs = require('fs')
const path = require('path')
const { spawnSync } = require('child_process')

const DESKTOP = path.resolve(__dirname, '..')
const FRONTEND = path.resolve(DESKTOP, '..', 'frontend')
const PKG_FILE = path.join(DESKTOP, 'package.json')
const LOCK_FILE = path.join(DESKTOP, 'package-lock.json')

function parseArgs(argv) {
  const opts = {
    bump: '',
    publish: false,
    skipBuild: false,
    skipFrontend: false,
    skipCore: false,
    skipDist: false,
  }
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    if (arg === '--help' || arg === '-h') {
      const text = fs.readFileSync(__filename, 'utf8')
      const start = text.indexOf('/**')
      const end = text.indexOf('*/', start)
      console.log(text.slice(start + 3, end).replace(/^ \* ?/gm, '').trim())
      process.exit(0)
    } else if (arg === '--publish') {
      opts.publish = true
    } else if (arg === '--skip-build') {
      opts.skipBuild = true
    } else if (arg === '--skip-frontend') {
      opts.skipFrontend = true
    } else if (arg === '--skip-core') {
      opts.skipCore = true
    } else if (arg === '--skip-dist') {
      opts.skipDist = true
    } else if (arg === '--bump') {
      opts.bump = String(argv[i + 1] || '').trim()
      i += 1
      if (!opts.bump) throw new Error('--bump 需要参数：patch | minor | major | x.y.z')
    } else {
      throw new Error(`未知参数：${arg}`)
    }
  }
  return opts
}

function readJson(file) {
  return JSON.parse(fs.readFileSync(file, 'utf8'))
}

function writeJson(file, data) {
  fs.writeFileSync(file, JSON.stringify(data, null, 2) + '\n', 'utf8')
}

function bumpVersion(pkg, spec) {
  const parts = String(pkg.version || '').split('.').map((x) => Number(x))
  if (parts.length !== 3 || parts.some((x) => !Number.isInteger(x) || x < 0)) {
    throw new Error(`package.json 版本号无效：${pkg.version}`)
  }
  const explicit = spec.match(/^(\d+)\.(\d+)\.(\d+)$/)
  if (explicit) {
    return `${Number(explicit[1])}.${Number(explicit[2])}.${Number(explicit[3])}`
  }
  let [major, minor, patch] = parts
  if (spec === 'patch') patch += 1
  else if (spec === 'minor') {
    minor += 1
    patch = 0
  } else if (spec === 'major') {
    major += 1
    minor = 0
    patch = 0
  } else {
    throw new Error(`--bump 仅支持 patch | minor | major | x.y.z，收到：${spec}`)
  }
  return `${major}.${minor}.${patch}`
}

function applyBump(spec) {
  const pkg = readJson(PKG_FILE)
  const next = bumpVersion(pkg, spec)
  pkg.version = next
  writeJson(PKG_FILE, pkg)
  try {
    const lock = readJson(LOCK_FILE)
    lock.version = next
    if (lock.packages && lock.packages['']) lock.packages[''].version = next
    writeJson(LOCK_FILE, lock)
  } catch (err) {
    console.warn(`[release] 更新 package-lock.json 失败（忽略）：${err.message}`)
  }
  console.log(`[release] 版本已更新为 ${next}`)
  return next
}

function runNpm(args, cwd) {
  const result = spawnSync('npm', args, {
    cwd,
    stdio: 'inherit',
    shell: process.platform === 'win32',
  })
  if (result.error) throw result.error
  if (result.status !== 0) throw new Error(`npm ${args.join(' ')} 失败（exit ${result.status}）`)
}

function runNode(script, args, cwd) {
  const result = spawnSync(process.execPath, [script, ...args], { cwd, stdio: 'inherit' })
  if (result.error) throw result.error
  if (result.status !== 0) throw new Error(`${path.basename(script)} 失败（exit ${result.status}）`)
}

function formatMB(file) {
  return `${(fs.statSync(file).size / 1024 / 1024).toFixed(1)} MB`
}

function artifactFiles(version) {
  return [
    path.join(DESKTOP, 'release', `zhiwen-setup-${version}.exe`),
    path.join(DESKTOP, 'release', `zhiwen-portable-${version}-win-x64.zip`),
    path.join(DESKTOP, 'release', 'latest.yml'),
    path.join(DESKTOP, 'release', `zhiwen-setup-${version}.exe.blockmap`),
  ]
}

function verifyArtifacts(version) {
  const files = artifactFiles(version).filter((file) => fs.existsSync(file))
  const exe = path.join(DESKTOP, 'release', `zhiwen-setup-${version}.exe`)
  const zip = path.join(DESKTOP, 'release', `zhiwen-portable-${version}-win-x64.zip`)
  const latest = path.join(DESKTOP, 'release', 'latest.yml')
  if (!fs.existsSync(exe)) throw new Error(`缺少安装包：${exe}`)
  if (!fs.existsSync(zip)) throw new Error(`缺少免安装 zip：${zip}`)
  if (!fs.existsSync(latest)) throw new Error(`缺少更新元数据：${latest}`)
  const meta = fs.readFileSync(latest, 'utf8')
  if (!new RegExp(`^version:\\s*${version.replace(/\./g, '\\.')}\\s*$`, 'm').test(meta)) {
    throw new Error(`latest.yml 版本与 package.json (${version}) 不一致：\n${meta.trim()}`)
  }
  console.log(`[release] 安装包：${exe}（${formatMB(exe)}）`)
  console.log(`[release] 免安装 zip：${zip}（${formatMB(zip)}）`)
  console.log(`[release] 更新元数据：${latest}`)
  return files
}

function runGh(args) {
  const result = spawnSync('gh', args, { stdio: 'inherit' })
  if (result.error) throw new Error(`无法执行 gh：${result.error.message}`)
  return typeof result.status === 'number' ? result.status : 1
}

function publishGitHub(version, files) {
  const repoInfo = (() => {
    try {
      const out = spawnSync('gh', ['repo', 'view', '--json', 'nameWithOwner', '-q', '.nameWithOwner'], {
        encoding: 'utf8',
      })
      return out.status === 0 ? out.stdout.trim() : ''
    } catch {
      return ''
    }
  })()
  if (!repoInfo) {
    throw new Error('gh 不可用或未登录：请先运行 gh auth login')
  }
  const tag = `desktop-v${version}`
  const view = spawnSync('gh', ['release', 'view', tag], { stdio: 'ignore' })
  if (view.status === 0) {
    console.log(`[release] GitHub Release ${tag} 已存在，覆盖上传产物…`)
    runGh(['release', 'upload', tag, ...files, '--clobber'])
  } else {
    console.log(`[release] 创建 GitHub Release ${tag}…`)
    runGh([
      'release',
      'create',
      tag,
      '--title',
      `知问 ZhiWen v${version}`,
      '--generate-notes',
      '--latest',
      ...files,
    ])
  }
  // 确保它是 latest release（electron-updater 直接查 latest 时能命中 latest.yml）
  try {
    runGh(['release', 'edit', tag, '--latest'])
  } catch (err) {
    console.warn(`[release] 标记 latest 失败（忽略）：${err.message}`)
  }
  console.log(`[release] 已发布：https://github.com/${repoInfo}/releases/tag/${tag}`)
}

function main() {
  const opts = parseArgs(process.argv.slice(2))
  if (opts.bump) applyBump(opts.bump)
  const version = String(readJson(PKG_FILE).version || '')
  if (!version) throw new Error('package.json 缺少 version')

  if (!opts.skipBuild) {
    if (!opts.skipFrontend) {
      console.log('[release] 1/3 构建前端 frontend/dist…')
      runNpm(['run', 'build'], FRONTEND)
    }
    if (!opts.skipCore) {
      console.log('[release] 2/3 重建冻结后端 backend-core…')
      runNode(path.join(__dirname, 'build_core.cjs'), [], DESKTOP)
    }
    if (!opts.skipDist) {
      console.log('[release] 3/3 electron-builder 打包 NSIS 安装包与免安装 zip…')
      runNpm(['run', 'dist'], DESKTOP)
    }
  }

  const files = verifyArtifacts(version)
  if (opts.publish) {
    publishGitHub(version, files)
    return
  }
  console.log('')
  console.log(`[release] 本地构建完成：v${version}`)
  console.log('  - 直接安装：运行上面的安装包；已安装旧版会按版本检测覆盖升级。')
  console.log('  - 免安装：解压上面的 portable zip 后直接运行 ZhiWen.exe。')
  console.log('  - 发布给自动更新（任选其一）：')
  console.log(`      node scripts/release.cjs --publish`)
  console.log(`      git add desktop/package.json desktop/package-lock.json`)
  console.log(`      git commit -m "chore(desktop): release v${version}"`)
  console.log(`      git tag desktop-v${version} && git push origin HEAD desktop-v${version}`)
}

try {
  main()
} catch (err) {
  console.error(`[release] 失败：${err && err.message ? err.message : err}`)
  process.exit(1)
}

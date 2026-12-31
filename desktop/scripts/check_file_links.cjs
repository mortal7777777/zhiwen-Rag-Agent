'use strict'

/** 文件链接路径解析自检：node scripts/check_file_links.cjs */

const assert = require('assert')
const fs = require('fs')
const os = require('os')
const path = require('path')
const { pathToFileURL } = require('url')

const fileLinks = require(path.join(__dirname, '..', 'lib', 'file-links.cjs'))

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'zhiwen-file-links-'))
const root = path.join(tmp, 'root')
const project = path.join(root, 'project')
const outside = path.join(tmp, 'outside')
fs.mkdirSync(path.join(project, 'desktop', 'release'), { recursive: true })
fs.mkdirSync(outside, { recursive: true })

const markdown = path.join(project, 'notes.md')
fs.writeFileSync(markdown, '# 标题\n')
const chinese = path.join(project, '项目 文件.md')
fs.writeFileSync(chinese, '# 中文\n')
const exe = path.join(project, 'desktop', 'release', 'zhiwen-setup-0.3.4.exe')
fs.writeFileSync(exe, 'not-a-real-exe')
const outsideFile = path.join(outside, 'secret.txt')
fs.writeFileSync(outsideFile, 'outside\n')

try {
  assert.strictEqual(fileLinks.classifyFile('a.md'), 'markdown')
  assert.strictEqual(fileLinks.classifyFile('a.PDF'), 'pdf')
  assert.strictEqual(fileLinks.classifyFile('a.png'), 'image')
  assert.strictEqual(fileLinks.classifyFile('a.docx'), 'docx')
  assert.strictEqual(fileLinks.classifyFile('a.epub'), 'epub')
  assert.strictEqual(fileLinks.classifyFile('a.py'), 'text')
  assert.strictEqual(fileLinks.classifyFile('a.exe'), 'binary')
  assert.strictEqual(fileLinks.maxBytesForKind('text'), 2 * 1024 * 1024)
  assert.strictEqual(fileLinks.maxBytesForKind('image'), 20 * 1024 * 1024)
  assert.strictEqual(fileLinks.maxBytesForKind('pdf'), 80 * 1024 * 1024)
  assert.strictEqual(fileLinks.maxBytesForKind('binary'), 0)

  assert.strictEqual(fileLinks.isSensitive('.env'), true)
  assert.strictEqual(fileLinks.isSensitive('.env.local'), true)
  assert.strictEqual(fileLinks.isSensitive('C:\\repo\\.git\\config'), true)
  assert.strictEqual(fileLinks.isSensitive('C:\\repo\\certs\\server.pem'), true)
  assert.strictEqual(fileLinks.isSensitive('C:\\repo\\README.md'), false)

  const rel = fileLinks.resolveLocalTarget('notes.md', {
    baseDir: project,
    projectRoot: root,
  })
  assert.strictEqual(rel.absPath, fs.realpathSync(markdown))
  assert.strictEqual(rel.kind, 'markdown')

  const nested = fileLinks.resolveLocalTarget('desktop/release/zhiwen-setup-0.3.4.exe', {
    baseDir: project,
    projectRoot: root,
  })
  assert.strictEqual(nested.absPath, fs.realpathSync(exe))
  assert.strictEqual(nested.kind, 'binary')

  const spaced = fileLinks.resolveLocalTarget('项目 文件.md', {
    baseDir: project,
    projectRoot: root,
  })
  assert.strictEqual(spaced.kind, 'markdown')

  const viaUrl = fileLinks.resolveLocalTarget(pathToFileURL(markdown).href, {
    baseDir: project,
    projectRoot: root,
  })
  assert.strictEqual(viaUrl.absPath, fs.realpathSync(markdown))

  assert.throws(
    () => fileLinks.resolveLocalTarget('../../outside/secret.txt', {
      baseDir: project,
      projectRoot: root,
    }),
    /不在项目根目录内/
  )
  assert.throws(
    () => fileLinks.resolveLocalTarget(outsideFile, {
      baseDir: project,
      projectRoot: root,
    }),
    /不在项目根目录内/
  )
  assert.throws(
    () => fileLinks.resolveLocalTarget('missing.md', {
      baseDir: project,
      projectRoot: root,
    }),
    /不存在或不可访问/
  )
  assert.throws(
    () => fileLinks.resolveLocalTarget('notes.md', {
      baseDir: outside,
      projectRoot: root,
    }),
    /会话工作区不在项目根目录内/
  )
  assert.throws(
    () => fileLinks.resolveLocalTarget('', { projectRoot: root }),
    /不能为空/
  )
  assert.throws(
    () => fileLinks.resolveLocalTarget('\\\\server\\share\\a.txt', { projectRoot: root }),
    /网络共享路径/
  )
  assert.throws(
    () => fileLinks.resolveLocalTarget('notes.md', { projectRoot: '' }),
    /项目根目录未配置/
  )

  // 符号链接逃逸：Windows 无开发者模式时创建可能失败，失败则跳过。
  try {
    const link = path.join(project, 'escape.txt')
    fs.symlinkSync(outsideFile, link, 'file')
    assert.throws(
      () => fileLinks.resolveLocalTarget('escape.txt', {
        baseDir: project,
        projectRoot: root,
      }),
      /不在项目根目录内/
    )
  } catch (err) {
    if (err && err.code !== 'EPERM' && err.code !== 'EACCES' && err.code !== 'EEXIST') {
      throw err
    }
  }

  // 工作区作用域路径解析：允许工作区在 projectRoot 之外，但严格限制在工作区内
  const outsideNote = path.join(outside, 'readme.md')
  fs.writeFileSync(outsideNote, '# outside workspace\n')
  const wsRel = fileLinks.resolveWorkspaceTarget('readme.md', { workspace: outside })
  assert.strictEqual(wsRel.absPath, fs.realpathSync(outsideNote))
  const wsAbs = fileLinks.resolveWorkspaceTarget(outsideNote, { workspace: outside })
  assert.strictEqual(wsAbs.absPath, fs.realpathSync(outsideNote))
  assert.throws(
    () => fileLinks.resolveWorkspaceTarget('../root/project/notes.md', { workspace: outside }),
    /不在工作区内/
  )
  assert.throws(
    () => fileLinks.resolveWorkspaceTarget(markdown, { workspace: outside }),
    /不在工作区内/
  )
  assert.throws(
    () => fileLinks.resolveWorkspaceTarget('readme.md', { workspace: '' }),
    /工作区未配置/
  )

  // 正文短路径 / `:行号` 回退：直接路径不存在时按工作区内路径段后缀唯一匹配
  fs.mkdirSync(path.join(project, 'backend', 'app', 'agent', 'nodes'), { recursive: true })
  fs.mkdirSync(path.join(project, 'frontend', 'src', 'views'), { recursive: true })
  fs.mkdirSync(path.join(project, 'backend', '.mcp-servers', 'site-packages'), { recursive: true })
  fs.mkdirSync(path.join(project, 'node_modules', 'pkg'), { recursive: true })
  fs.mkdirSync(path.join(project, 'a'), { recursive: true })
  fs.mkdirSync(path.join(project, 'b'), { recursive: true })
  fs.mkdirSync(path.join(project, 'api'), { recursive: true })
  const apiAuth = path.join(project, 'backend', 'app', 'api_auth.py')
  fs.writeFileSync(apiAuth, 'x\n')
  const toolsPy = path.join(project, 'backend', 'app', 'agent', 'nodes', 'tools.py')
  fs.writeFileSync(toolsPy, 'x\n')
  const chatView = path.join(project, 'frontend', 'src', 'views', 'ChatView.vue')
  fs.writeFileSync(chatView, 'x\n')
  fs.writeFileSync(path.join(project, 'backend', '.mcp-servers', 'site-packages', 'api_auth.py'), 'x\n')
  fs.writeFileSync(path.join(project, 'node_modules', 'pkg', 'ChatView.vue'), 'x\n')
  fs.writeFileSync(path.join(project, 'a', 'dup.py'), 'x\n')
  fs.writeFileSync(path.join(project, 'b', 'dup.py'), 'x\n')
  const shallowExtensions = path.join(project, 'extensions.py')
  fs.writeFileSync(shallowExtensions, 'x\n')
  fs.writeFileSync(path.join(project, 'api', 'extensions.py'), 'x\n')
  const vendorOnly = 'vendor_only_marker.py'
  fs.writeFileSync(path.join(project, 'backend', '.mcp-servers', 'site-packages', vendorOnly), 'x\n')

  assert.strictEqual(
    fileLinks.resolveWorkspaceTarget('api_auth.py', { workspace: project }).absPath,
    fs.realpathSync(apiAuth)
  )
  assert.strictEqual(
    fileLinks.resolveWorkspaceTarget('agent/nodes/tools.py', { workspace: project }).absPath,
    fs.realpathSync(toolsPy)
  )
  assert.strictEqual(
    fileLinks.resolveWorkspaceTarget('backend/app/api_auth.py:12-20', { workspace: project }).absPath,
    fs.realpathSync(apiAuth)
  )
  assert.strictEqual(
    fileLinks.resolveLocalTarget('api_auth.py:12', { baseDir: project, projectRoot: root }).absPath,
    fs.realpathSync(apiAuth)
  )
  assert.strictEqual(
    fileLinks.resolveWorkspaceTarget('ChatView.vue', { workspace: project }).absPath,
    fs.realpathSync(chatView)
  )
  assert.strictEqual(
    fileLinks.resolveWorkspaceTarget('extensions.py', { workspace: project }).absPath,
    fs.realpathSync(shallowExtensions)
  )
  assert.throws(
    () => fileLinks.resolveWorkspaceTarget('dup.py', { workspace: project }),
    /匹配到多个同名文件/
  )
  assert.throws(
    () => fileLinks.resolveWorkspaceTarget(vendorOnly, { workspace: project }),
    /不存在或不可访问/
  )

  console.log('check_file_links: ok')
} finally {
  fs.rmSync(tmp, { recursive: true, force: true })
}

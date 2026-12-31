import assert from 'node:assert/strict'
import {
  fileKind,
  fileNameFromPath,
  isLocalFileHref,
  isPreviewable,
  normalizeFileHref,
  splitPlainFilePaths,
} from '../src/utils/fileLinks.js'

assert.equal(fileKind('a.md'), 'markdown')
assert.equal(fileKind('a.PDF'), 'pdf')
assert.equal(fileKind('a.png'), 'image')
assert.equal(fileKind('a.docx'), 'docx')
assert.equal(fileKind('a.epub'), 'epub')
assert.equal(fileKind('a.py'), 'text')
assert.equal(fileKind('a.exe'), 'binary')
assert.equal(fileKind('.md'), 'markdown')
assert.equal(isPreviewable('markdown'), true)
assert.equal(isPreviewable('binary'), false)
assert.equal(fileNameFromPath('desktop/release/a.exe'), 'a.exe')
assert.equal(fileNameFromPath('C:\\tmp\\a b.pdf'), 'a b.pdf')

assert.equal(isLocalFileHref('desktop/release/zhiwen-setup-0.3.4.exe'), true)
assert.equal(isLocalFileHref('./notes/a.md'), true)
assert.equal(isLocalFileHref('../notes/a.md'), true)
assert.equal(isLocalFileHref('C:\\Users\\demo\\a.pdf'), true)
assert.equal(isLocalFileHref('file:///C:/Users/demo/a.pdf'), true)
assert.equal(isLocalFileHref('a.exe'), true)
assert.equal(isLocalFileHref('https://example.com/a.js'), false)
assert.equal(isLocalFileHref('http://example.com/a.js'), false)
assert.equal(isLocalFileHref('mailto:a@example.com'), false)
assert.equal(isLocalFileHref('javascript:alert(1)'), false)
assert.equal(isLocalFileHref('data:text/plain,x'), false)
assert.equal(isLocalFileHref('#cite-1'), false)
assert.equal(isLocalFileHref('0.3.4'), false)
assert.equal(isLocalFileHref('foo'), false)
assert.equal(isLocalFileHref('release/foo'), false)
assert.equal(isLocalFileHref('\\\\server\\share\\a.txt'), false)
assert.equal(normalizeFileHref('desktop/my%20file.exe'), 'desktop/my file.exe')

// 审查模式常见的 `路径:行号` 引用：链接目标是去掉行号后的文件路径
assert.equal(isLocalFileHref('foo.py:12'), true)
assert.equal(isLocalFileHref('foo.py:12-20'), true)
assert.equal(isLocalFileHref('backend/app/api_auth.py:243-262'), true)
assert.equal(isLocalFileHref('backend/app/api_auth.py#L243-L262'), true)
assert.equal(normalizeFileHref('backend/app/api_auth.py:243-262'), 'backend/app/api_auth.py')
assert.equal(normalizeFileHref('api/settings.py:419 /settings/import'), 'api/settings.py')
assert.equal(normalizeFileHref('desktop/main.cjs:594-596、701-703'), 'desktop/main.cjs')
assert.equal(normalizeFileHref('C:\\Users\\demo\\a.pdf:12'), 'C:\\Users\\demo\\a.pdf')
assert.equal(isLocalFileHref(':977 /permission-rules/import-allowlist'), false)
// 通配符是模式不是文件，不生成文件链接
assert.equal(isLocalFileHref('preload*.cjs'), false)
assert.equal(isLocalFileHref('check_*.mjs'), false)

const one = splitPlainFilePaths('见 desktop/release/zhiwen-setup-0.3.4.exe，已完成')
assert.deepEqual(one, [
  { text: '见 ' },
  { path: 'desktop/release/zhiwen-setup-0.3.4.exe' },
  { text: '，已完成' },
])

const two = splitPlainFilePaths('下载 https://example.com/a.js 和 desktop/notes/a.md 两个')
assert.deepEqual(
  two.filter((part) => part.path),
  [{ path: 'desktop/notes/a.md' }],
)
assert.equal(two.some((part) => part.text?.includes('https://example.com/a.js')), true)

const three = splitPlainFilePaths('版本 0.3.4，foo/bar 不是文件，C:\\Users\\a b\\file.pdf 是')
assert.deepEqual(
  three.filter((part) => part.path).map((part) => part.path),
  ['C:\\Users\\a b\\file.pdf'],
)

const four = splitPlainFilePaths('./my-notes/a.md 和 ../other/b.txt')
assert.deepEqual(
  four.filter((part) => part.path).map((part) => part.path),
  ['./my-notes/a.md', '../other/b.txt'],
)

const five = splitPlainFilePaths('普通文本没有路径')
assert.deepEqual(five, [{ text: '普通文本没有路径' }])

console.log('check_file_links: ok')

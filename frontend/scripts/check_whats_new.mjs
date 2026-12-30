/**
 * What's New 解析与已读记忆纯逻辑检查：node scripts/check_whats_new.mjs
 */
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  CHANGELOG_URL,
  GITHUB_ISSUES_URL,
  WHATS_NEW_SEEN_KEY,
  findChangelogEntry,
  latestChangelogEntry,
  markWhatsNewSeen,
  normalizeVersion,
  parseChangelogEntries,
  readWhatsNewSeen,
  resolveWhatsNewEntry,
  shouldShowWhatsNew,
} from '../src/utils/whatsNew.js'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const repoChangelog = path.resolve(__dirname, '../../CHANGELOG.md')

let failures = 0
function test(name, fn) {
  try {
    fn()
    console.log(`  ok ${name}`)
  } catch (error) {
    failures += 1
    console.error(`  FAIL ${name}: ${error.message}`)
  }
}

function memoryStorage(initial = {}) {
  const data = { ...initial }
  return {
    getItem: (key) => (key in data ? data[key] : null),
    setItem: (key, value) => {
      data[key] = String(value)
    },
    data,
  }
}

const sample = `# Changelog

## [1.1.0] — 2026-12-20

First entry body.

### Added
- foo

## [1.0.0] — 2026-11-25

Second entry body.
`

console.log("What's New 检查")

test('解析多个版本条目并截取正文', () => {
  const entries = parseChangelogEntries(sample)
  assert.equal(entries.length, 2)
  assert.equal(entries[0].version, '1.1.0')
  assert.match(entries[0].body, /First entry body/)
  assert.doesNotMatch(entries[0].body, /Second entry/)
  assert.equal(entries[1].version, '1.0.0')
  assert.match(entries[1].body, /Second entry body/)
})

// CHANGELOG.md 本地维护且被 .gitignore 忽略（CI/干净检出不含此文件）
if (fs.existsSync(repoChangelog)) {
  test('仓库 CHANGELOG.md 能解析出桌面端与服务器版条目', () => {
    const raw = fs.readFileSync(repoChangelog, 'utf8')
    const entry = latestChangelogEntry(raw)
    assert.ok(entry, '应解析出最新条目')
    assert.equal(entry.version, '0.3.29')
    assert.ok(entry.body.length > 100)
    const serverEntry = findChangelogEntry(raw, '1.0.0')
    assert.ok(serverEntry, '服务器版 1.0.0 条目应保留')
    assert.match(serverEntry.body, /服务器版 1\.0/)
  })
} else {
  console.log('  skip 仓库 CHANGELOG.md（本地维护，干净检出无此文件）')
}

test('空输入/无版本段返回 null', () => {
  assert.equal(latestChangelogEntry(''), null)
  assert.equal(latestChangelogEntry('# Changelog\n\nnothing'), null)
})

test('按实际版本解析 What\'s New（不再固定显示 1.0.0）', () => {
  assert.equal(normalizeVersion(' v0.3.22 '), '0.3.22')
  const desktop = resolveWhatsNewEntry(sample, 'v1.0.0')
  assert.equal(desktop.version, '1.0.0')
  assert.match(desktop.body, /Second entry body/)
  const fallback = resolveWhatsNewEntry(sample, '0.3.22')
  assert.equal(fallback.version, '0.3.22')
  assert.match(fallback.body, /First entry body/)
  assert.equal(resolveWhatsNewEntry(sample, ''), null)
})

test('已读记忆：首次显示、标记后不再显示、新版本再显示', () => {
  const storage = memoryStorage()
  assert.equal(shouldShowWhatsNew('0.3.22', storage), true)
  markWhatsNewSeen('v0.3.22', storage)
  assert.equal(storage.data[WHATS_NEW_SEEN_KEY], '0.3.22')
  assert.equal(readWhatsNewSeen(storage), '0.3.22')
  assert.equal(shouldShowWhatsNew('0.3.22', storage), false)
  assert.equal(shouldShowWhatsNew('0.3.23', storage), true)
  assert.equal(shouldShowWhatsNew('', storage), false)
})

test('链接指向仓库 Issues 与 CHANGELOG', () => {
  assert.match(GITHUB_ISSUES_URL, /github\.com\/.+\/issues$/)
  assert.match(CHANGELOG_URL, /CHANGELOG\.md$/)
})

if (failures) {
  console.error(`失败 ${failures} 项`)
  process.exit(1)
}
console.log('全部通过')

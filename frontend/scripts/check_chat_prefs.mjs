/**
 * 输入区偏好初始化检查：node scripts/check_chat_prefs.mjs
 *
 * 覆盖手测发现的回归：
 * - 全新浏览器（无 rag_chat_prefs）默认 auto 时，知识库/联网应是开启的；
 * - 手动模式保存的 useKnowledgeBase=true 恢复时不能被 toolMode watcher 重置为 false；
 * - 知识库扩展关闭时始终关掉知识库开关。
 */
import assert from 'node:assert/strict'
import { CHAT_PREFS_KEY, normalizeChatPrefs } from '../src/utils/chatPrefs.js'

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

console.log('输入区偏好检查')

test('全新浏览器（无缓存）：默认自动模式，联网/知识库随能力开启', () => {
  assert.deepEqual(normalizeChatPrefs(null, true), {
    toolMode: 'auto',
    useWebSearch: true,
    useKnowledgeBase: true,
  })
  assert.deepEqual(normalizeChatPrefs(null, false), {
    toolMode: 'auto',
    useWebSearch: true,
    useKnowledgeBase: false,
  })
})

test('自动模式保存值：忽略旧开关，联网与知识库均开', () => {
  const res = normalizeChatPrefs(
    { toolMode: 'auto', useWebSearch: false, useKnowledgeBase: false },
    true,
  )
  assert.deepEqual(res, { toolMode: 'auto', useWebSearch: true, useKnowledgeBase: true })
})

test('手动模式保存值：按各自勾选恢复', () => {
  assert.deepEqual(
    normalizeChatPrefs({ toolMode: 'manual', useWebSearch: true, useKnowledgeBase: true }, true),
    { toolMode: 'manual', useWebSearch: true, useKnowledgeBase: true },
  )
  assert.deepEqual(
    normalizeChatPrefs({ toolMode: 'manual', useWebSearch: true, useKnowledgeBase: true }, false),
    { toolMode: 'manual', useWebSearch: true, useKnowledgeBase: false },
  )
  assert.deepEqual(
    normalizeChatPrefs({ toolMode: 'manual', useWebSearch: false, useKnowledgeBase: false }, true),
    { toolMode: 'manual', useWebSearch: false, useKnowledgeBase: false },
  )
})

test('未知/损坏值回退自动模式', () => {
  assert.equal(normalizeChatPrefs({ toolMode: 'weird' }, true).toolMode, 'auto')
  assert.equal(normalizeChatPrefs({ toolMode: 'weird' }, true).useKnowledgeBase, true)
  assert.equal(normalizeChatPrefs('bad', true).useWebSearch, true)
  assert.equal(CHAT_PREFS_KEY, 'rag_chat_prefs')
})

if (failures) {
  console.error(`失败 ${failures} 项`)
  process.exit(1)
}
console.log('全部通过')

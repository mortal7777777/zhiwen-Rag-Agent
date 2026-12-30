/**
 * 会话排序（等待/运行优先）纯逻辑检查：node scripts/check_session_sort.mjs
 */
import assert from 'node:assert/strict'
import {
  SESSION_SORT_KEY,
  SESSION_SORT_OPTIONS,
  attentionRank,
  familyAttentionRank,
  normalizeSessionSort,
  readSessionSort,
  splitUrgentFamilies,
  writeSessionSort,
} from '../src/utils/sessionSort.js'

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

console.log('会话排序检查')

test('排序选项包含两种且规范化只认 attention', () => {
  assert.deepEqual(
    SESSION_SORT_OPTIONS.map((o) => o.key),
    ['updated', 'attention'],
  )
  assert.equal(normalizeSessionSort('attention'), 'attention')
  assert.equal(normalizeSessionSort('weird'), 'updated')
  assert.equal(normalizeSessionSort(null), 'updated')
})

test('读写 localStorage 并持久化', () => {
  const storage = memoryStorage()
  assert.equal(readSessionSort(storage), 'updated')
  const saved = writeSessionSort('attention', storage)
  assert.equal(saved, 'attention')
  assert.equal(storage.data[SESSION_SORT_KEY], 'attention')
  assert.equal(readSessionSort(storage), 'attention')
})

test('attentionRank：等待 0 / 运行 1 / 其它 2', () => {
  assert.equal(attentionRank({ state: 'waiting' }), 0)
  assert.equal(attentionRank({ state: 'running' }), 1)
  assert.equal(attentionRank({ state: 'completed' }), 2)
  assert.equal(attentionRank({ state: 'idle' }), 2)
  assert.equal(attentionRank(null), 2)
})

test('familyAttentionRank 取后代里最紧急状态', () => {
  const dots = { 1: { state: 'idle' }, 2: { state: 'running' }, 3: { state: 'waiting' } }
  const members = [{ id: 1 }, { id: 2 }, { id: 3 }]
  assert.equal(familyAttentionRank(members, (m) => dots[m.id]), 0)
  assert.equal(familyAttentionRank([{ id: 1 }, { id: 2 }], (m) => dots[m.id]), 1)
  assert.equal(familyAttentionRank([{ id: 1 }], (m) => dots[m.id]), 2)
})

test('splitUrgentFamilies：updated 模式不拆分', () => {
  const families = [{ root: { id: 1 }, members: [{ id: 1 }] }]
  const { urgent, rest } = splitUrgentFamilies(families, {
    mode: 'updated',
    dotFor: () => ({ state: 'waiting' }),
  })
  assert.equal(urgent.length, 0)
  assert.equal(rest.length, 1)
})

test('splitUrgentFamilies：等待 → 运行中 → 时间倒序，其余保持原序', () => {
  const dots = {
    1: { state: 'idle' },
    2: { state: 'running' },
    3: { state: 'waiting' },
    4: { state: 'running' },
    5: { state: 'completed' },
  }
  const times = { 1: 100, 2: 50, 3: 10, 4: 80, 5: 20 }
  const fam = (id) => ({ root: { id }, members: [{ id }] })
  const families = [fam(1), fam(2), fam(3), fam(4), fam(5)]
  const { urgent, rest } = splitUrgentFamilies(families, {
    mode: 'attention',
    dotFor: (s) => dots[s.id],
    latestTime: (f) => times[f.root.id],
  })
  assert.deepEqual(urgent.map((f) => f.root.id), [3, 4, 2])
  assert.deepEqual(rest.map((f) => f.root.id), [1, 5])
})

test('splitUrgentFamilies：子会话等待确认让家族整体提前', () => {
  const dots = { 1: { state: 'idle' }, 2: { state: 'waiting' } }
  const child = { root: { id: 1 }, members: [{ id: 1 }, { id: 2 }] }
  const plain = { root: { id: 9 }, members: [{ id: 9 }] }
  const { urgent, rest } = splitUrgentFamilies([plain, child], {
    mode: 'attention',
    getMembers: (f) => f.members,
    dotFor: (s) => dots[s.id],
    latestTime: () => 0,
  })
  assert.deepEqual(urgent, [child])
  assert.deepEqual(rest, [plain])
})

if (failures) {
  console.error(`失败 ${failures} 项`)
  process.exit(1)
}
console.log('全部通过')

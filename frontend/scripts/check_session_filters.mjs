/**
 * 会话列表注意力筛选纯逻辑检查（Node，无浏览器/后端）。
 */
import {
  SESSION_FILTERS,
  filterSessionTree,
  matchesSessionFilter,
  sessionFilterCounts,
} from '../src/utils/sessionFilters.js'
import { countWaitingSessions, dotFor } from '../src/utils/sessionStatus.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('会话列表筛选检查')

check(
  '筛选定义：全部 / 运行中 / 等待确认',
  SESSION_FILTERS.map((f) => f.key).join(',') === 'all,running,waiting',
)
check('all 匹配任何状态', matchesSessionFilter(null, 'all') && matchesSessionFilter({ state: 'running' }, 'all'))
check('running 只匹配运行中', matchesSessionFilter({ state: 'running' }, 'running') && !matchesSessionFilter({ state: 'waiting' }, 'running'))
check(
  'waiting 匹配等待确认与未读完成/失败',
  matchesSessionFilter({ state: 'waiting' }, 'waiting') &&
    matchesSessionFilter({ state: 'completed' }, 'waiting') &&
    matchesSessionFilter({ state: 'failed' }, 'waiting') &&
    !matchesSessionFilter({ state: 'running' }, 'waiting'),
)
check('无状态灯不命中筛选', !matchesSessionFilter(null, 'running') && !matchesSessionFilter(null, 'waiting'))

const sessions = [
  { id: 1, title: '父会话' },
  { id: 2, title: '子会话', parent_conversation_id: 1 },
  { id: 3, title: '孙会话', parent_conversation_id: 2 },
  { id: 4, title: '独立会话' },
]
const onlyGrandchild = filterSessionTree(sessions, (s) => s.id === 3)
check(
  '命中子会话时保留祖先链',
  onlyGrandchild.map((s) => s.id).join(',') === '1,2,3',
)
const onlyParent = filterSessionTree(sessions, (s) => s.id === 1)
check(
  '父会话命中时保留后代',
  onlyParent.map((s) => s.id).join(',') === '1,2,3',
)
check('无命中返回空数组', filterSessionTree(sessions, () => false).length === 0)
check('全部命中保持原列表', filterSessionTree(sessions, () => true).length === 4)

const dots = {
  1: { state: 'running' },
  2: { state: 'waiting' },
  3: null,
  4: { state: 'completed' },
}
const counts = sessionFilterCounts(sessions, (s) => (s.id === 1 ? dots[1] : s.id === 2 ? dots[2] : s.id === 4 ? dots[4] : null))
check('筛选计数：all/running/waiting', counts.all === 4 && counts.running === 1 && counts.waiting === 2, JSON.stringify(counts))

// 等待输入会话数（托盘提示口径）
const ws = [
  { id: 1, title: '运行中' },
  { id: 2, title: '等待审批' },
  { id: 3, title: '已完成未读' },
  { id: 4, title: '交接等待', handoff_status: 'waiting_approval' },
]
const statuses = {
  1: { state: 'running', updated_at: '2026-12-18T00:00:00Z' },
  2: { state: 'waiting', waiting: { kind: 'approval' }, updated_at: '2026-12-18T00:00:00Z' },
  3: { state: 'completed', completed_at: '2026-12-18T00:00:05Z', updated_at: '2026-12-18T00:00:05Z' },
}
check(
  '等待数：轮询等待 + 交接等待（不含运行/未读完成）',
  countWaitingSessions(ws, statuses, { lastSeen: {} }) === 2,
  String(countWaitingSessions(ws, statuses, { lastSeen: {} })),
)
check(
  '等待数：当前会话即时挂起计入',
  countWaitingSessions([{ id: 9 }], {}, { activeId: 9, activeWaitingKind: 'question' }) === 1,
)
check(
  '等待数：当前会话已读运行不计入',
  countWaitingSessions([{ id: 9 }], { 9: { state: 'running' } }, { activeId: 9, activeRunning: true }) === 0,
)
check('dotFor 口径一致：等待计划', dotFor({ state: 'waiting', waiting: { kind: 'plan' } }).state === 'waiting')

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')

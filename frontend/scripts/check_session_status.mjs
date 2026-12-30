/**
 * 会话状态灯纯逻辑检查（Node，无浏览器/后端）。
 */
import {
  LAST_SEEN_KEY,
  dotFor,
  isUnread,
  mergeStatuses,
  parseStatuses,
  readLastSeen,
  writeLastSeen,
} from '../src/utils/sessionStatus.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

const iso = (s) => new Date(Date.UTC(2026, 11, 10, 0, 0, s)).toISOString()

console.log('会话状态灯检查')

const parsed = parseStatuses({
  statuses: {
    12: { state: 'running', updated_at: iso(1) },
    bad: { state: 'running' },
    13: { state: 'waiting', waiting: { kind: 'question' } },
  },
})
check('解析为数字键', parsed[12]?.state === 'running' && parsed[13]?.state === 'waiting')
check('非法 id 忽略', Object.keys(parsed).length === 2)

const merged = mergeStatuses(
  {
    1: { state: 'running', updated_at: iso(1) },
    2: { state: 'waiting', updated_at: iso(1), waiting: { kind: 'approval' } },
    3: { state: 'completed', completed_at: iso(1), updated_at: iso(1) },
    4: { state: 'running', updated_at: iso(5) },
  },
  {
    3: { state: 'completed', completed_at: iso(1), updated_at: iso(1) },
    4: { state: 'running', updated_at: iso(4) },
  },
)
check('缺席的 running/waiting 清掉', !merged[1] && !merged[2])
check('缺席的 completed 保留', merged[3]?.state === 'completed')
check('更旧的更新忽略', merged[4]?.updated_at === iso(5))

check(
  '当前会话生成中即时显示',
  dotFor(null, { active: true, loading: true })?.key === 'running',
)
check(
  '当前会话挂起按类型显示',
  dotFor(null, { active: true, activeWaitingKind: 'question' })?.key === 'waiting-question',
)
check(
  '非当前会话 running',
  dotFor({ state: 'running' }, {})?.key === 'running',
)
check(
  '等待审批',
  dotFor({ state: 'waiting', waiting: { kind: 'approval' } }, {})?.key ===
    'waiting-approval',
)
check(
  '等待回答',
  dotFor({ state: 'waiting', waiting: { kind: 'question' } }, {})?.key ===
    'waiting-question',
)
check(
  '完成未读',
  dotFor({ state: 'completed', completed_at: iso(9), updated_at: iso(9) }, {
    lastSeen: Date.parse(iso(1)),
  })?.key === 'completed',
)
check(
  '完成已读不亮',
  dotFor({ state: 'completed', completed_at: iso(9), updated_at: iso(9) }, {
    lastSeen: Date.parse(iso(9)) + 1,
  }) === null,
)
check(
  '失败未读红灯',
  dotFor({ state: 'failed', updated_at: iso(9) }, { lastSeen: 0 })?.key === 'failed',
)
check(
  'handoff 待审批兜底',
  dotFor(null, { handoffStatus: 'waiting_approval' })?.key === 'waiting-approval',
)
check(
  'handoff 完成未读',
  dotFor(null, {
    handoffStatus: 'done',
    handoffUpdatedAt: iso(9),
    lastSeen: 0,
  })?.key === 'completed',
)
check(
  'handoff 完成已读不亮',
  dotFor(null, {
    handoffStatus: 'done',
    handoffUpdatedAt: iso(9),
    lastSeen: Date.parse(iso(9)) + 1,
  }) === null,
)
check('handoff 取消无灯', dotFor(null, { handoffStatus: 'cancelled' }) === null)

check(
  '未读判定只看终态',
  isUnread({ state: 'running', updated_at: iso(9) }, 0) === false &&
    isUnread({ state: 'completed', completed_at: iso(9) }, Date.parse(iso(1))) === true,
)

const storage = {
  data: {},
  getItem(key) {
    return this.data[key] ?? null
  },
  setItem(key, value) {
    this.data[key] = String(value)
  },
}
check('初始 lastSeen 为空', Object.keys(readLastSeen(storage)).length === 0)
writeLastSeen({ 5: Date.now() }, storage)
check('写入并读取 lastSeen', Number(readLastSeen(storage)['5']) > 0)
check('存储键名稳定', LAST_SEEN_KEY in storage.data || storage.data[LAST_SEEN_KEY])

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')

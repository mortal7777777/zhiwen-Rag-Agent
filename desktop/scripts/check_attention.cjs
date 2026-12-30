'use strict'

/** 通知深链与托盘等待提示纯逻辑自检：node scripts/check_attention.cjs */
const assert = require('assert')
const attention = require('../lib/attention.cjs')

// 通知载荷规范化：默认值 + 长度上限 + 类型清洗
const full = attention.parseNotifyPayload({
  title: '知问',
  body: '有操作待你确认',
  convId: 42,
  kind: 'approval',
})
assert.deepStrictEqual(full, {
  title: '知问',
  body: '有操作待你确认',
  convId: 42,
  kind: 'approval',
  quickActions: false,
})
assert.strictEqual(
  attention.parseNotifyPayload({ title: '知问', convId: 42, kind: 'approval', quickActions: true }).quickActions,
  true
)
assert.strictEqual(attention.parseNotifyPayload({ quickActions: 'yes' }).quickActions, false)

const empty = attention.parseNotifyPayload(null)
assert.strictEqual(empty.title, '知问')
assert.strictEqual(empty.body, '')
assert.strictEqual(empty.convId, 0)
assert.strictEqual(empty.kind, '')
assert.strictEqual(empty.quickActions, false)

const bad = attention.parseNotifyPayload({
  title: 'x'.repeat(200),
  body: 'y'.repeat(400),
  convId: 'not-a-number',
  kind: 'drop table',
})
assert.strictEqual(bad.title.length, 80)
assert.strictEqual(bad.body.length, 240)
assert.strictEqual(bad.convId, 0)
assert.strictEqual(bad.kind, '')

assert.strictEqual(attention.parseNotifyPayload({ convId: -3 }).convId, 0)
assert.strictEqual(attention.parseNotifyPayload({ convId: 7.5 }).convId, 0)
assert.strictEqual(attention.parseNotifyPayload({ kind: 'QUESTION' }).kind, 'question')
assert.strictEqual(attention.parseNotifyPayload({ kind: 'done' }).kind, 'done')
assert.strictEqual(attention.parseNotifyPayload({ kind: 'plan' }).kind, 'plan')

// 通知点击目标：无 convId → 仅聚焦窗口；有 → 定位会话与等待卡
assert.strictEqual(attention.notificationTarget(full).convId, 42)
assert.strictEqual(attention.notificationTarget(full).kind, 'approval')
// 未知 kind 清洗为空串（仍定位会话、按通用待确认卡处理）
assert.deepStrictEqual(attention.notificationTarget({ convId: 9, kind: 'weird' }), {
  convId: 9,
  kind: '',
})
assert.strictEqual(attention.notificationTarget({ convId: 0, kind: 'done' }), null)
assert.strictEqual(attention.notificationTarget(null), null)

// 托盘等待后缀
assert.strictEqual(attention.waitingSuffix(0), '')
assert.strictEqual(attention.waitingSuffix(1), ' · 1 个会话等待输入')
assert.strictEqual(attention.waitingSuffix(3), ' · 3 个会话等待输入')
assert.strictEqual(attention.waitingSuffix(-2), '')

// 等待计数清洗（{count} / 纯数字 / 坏值）
assert.strictEqual(attention.normalizeWaitingCount({ count: 2 }), 2)
assert.strictEqual(attention.normalizeWaitingCount(5), 5)
assert.strictEqual(attention.normalizeWaitingCount({ count: -1 }), 0)
assert.strictEqual(attention.normalizeWaitingCount('junk'), 0)
assert.strictEqual(attention.normalizeWaitingCount({ count: 5000 }), 999)

// 通知按钮：仅 quickActions 的审批/计划提供
assert.deepStrictEqual(attention.notificationActions('approval', true), [
  { type: 'button', text: '批准' },
  { type: 'button', text: '拒绝' },
])
assert.deepStrictEqual(attention.notificationActions('plan', true), [
  { type: 'button', text: '确认执行' },
  { type: 'button', text: '拒绝' },
])
assert.deepStrictEqual(attention.notificationActions('approval', false), [])
assert.deepStrictEqual(attention.notificationActions('question', true), [])
assert.deepStrictEqual(attention.notificationActions('done', true), [])
assert.deepStrictEqual(attention.notificationActions('', true), [])
assert.strictEqual(attention.actionForIndex(0), 'approve')
assert.strictEqual(attention.actionForIndex(1), 'reject')
assert.strictEqual(attention.actionForIndex(2), '')
assert.strictEqual(attention.actionForIndex('x'), '')
assert.deepStrictEqual(
  attention.parseNotificationActionPayload({ convId: '12', kind: 'PLAN', action: 'reject' }),
  { convId: 12, kind: 'plan', action: 'reject' }
)
assert.deepStrictEqual(attention.parseNotificationActionPayload({ convId: -1, kind: 'x', action: 'drop' }), {
  convId: 0,
  kind: '',
  action: '',
})

// 自定义 Windows toast XML：结构化 arguments 区分正文打开 / 按钮 / 无关激活
{
  const xml = attention.buildToastXml({
    tag: 'zw_abc123',
    title: '知问 & <测试>',
    body: '待确认 "操作"',
    actions: attention.notificationActions('approval', true),
  })
  assert.match(xml, /^<toast launch="type=action&amp;action=open&amp;tag=zw_abc123">/)
  assert.match(xml, /<text>知问 &amp; &lt;测试&gt;<\/text>/)
  assert.match(xml, /<text>待确认 &quot;操作&quot;<\/text>/)
  assert.match(xml, /<action content="批准" arguments="type=action&amp;action=0&amp;tag=zw_abc123" activationType="foreground"\/>/)
  assert.match(xml, /<action content="拒绝" arguments="type=action&amp;action=1&amp;tag=zw_abc123" activationType="foreground"\/>/)
  const noActions = attention.buildToastXml({ tag: 'zw_x', title: '知问', body: '已完成' })
  assert.doesNotMatch(noActions, /<actions>/)
  assert.ok(!xml.includes('<script'))

  assert.deepStrictEqual(attention.parseToastActivation({
    type: 'action',
    arguments: 'type=action&action=open&tag=zw_abc123',
  }), {
    kind: 'open',
    tag: 'zw_abc123',
    action: '',
    raw: 'type=action&action=open&tag=zw_abc123',
  })
  assert.deepStrictEqual(attention.parseToastActivation({
    type: 'action',
    actionIndex: 0,
    arguments: 'type=action&action=0&tag=zw_abc123',
  }), {
    kind: 'action',
    tag: 'zw_abc123',
    action: 'approve',
    raw: 'type=action&action=0&tag=zw_abc123',
  })
  assert.strictEqual(
    attention.parseToastActivation({ type: 'action', arguments: 'type=action&action=1&tag=zw_abc123' }).action,
    'reject'
  )
  // 右键 / 关闭按钮（dismiss）或空参数：绝不当作跳转或按钮
  assert.strictEqual(attention.parseToastActivation({ type: 'click', arguments: 'dismiss' }).kind, '')
  assert.strictEqual(attention.parseToastActivation({ type: 'click', arguments: '' }).kind, '')
  assert.strictEqual(attention.parseToastActivation({ type: 'click' }).kind, '')
  assert.strictEqual(attention.parseToastActivation('').kind, '')
  assert.strictEqual(attention.parseToastActivation({ arguments: 'type=action&action=9&tag=zw_abc123' }).kind, '')
  assert.strictEqual(attention.parseToastActivation({ arguments: 'type=action&action=open&tag=' }).kind, '')
}

console.log('check_attention: ok')

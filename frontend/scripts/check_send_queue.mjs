/**
 * 生成中发送队列纯逻辑检查（Node，无浏览器/后端）。
 */
import {
  enqueue,
  peekFor,
  queueKey,
  removeAt,
  insertAt,
  clear,
  dropConversation,
  rekey,
  take,
} from '../src/utils/sendQueue.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('发送队列检查')

let items = []
items = enqueue(items, { conversationId: 7, text: 'a' }, 'a', 1)
items = enqueue(items, { conversationId: 7, text: 'b' }, 'b', 2)
check('队头先入先出', items[0].text === 'a' && items[1].text === 'b')
check('会话键取 conversationId', items[0].key === 7)
check('新会话键为 new', enqueue([], { conversationId: null }, 'x')[0].key === 'new')
check('queueKey(null) 为 new', queueKey(null) === 'new')

check('空闲且会话匹配才可发', !!peekFor(items, 7, { loading: false, suspended: false }))
check('生成中不发', peekFor(items, 7, { loading: true }) === null)
check('挂起中不发', peekFor(items, 7, { suspended: true }) === null)
check('会话不匹配不发', peekFor(items, 8, {}) === null)

let next = take(items, items[0])
check('take 移除指定条目', next.length === 1 && next[0].text === 'b')
check('take 不存在的条目原样返回', take(items, {}) === items)
check('removeAt 按下标删除', removeAt(items, 1)[0].text === 'a')
const restored = insertAt(removeAt(items, 1), 1, items[1])
check('insertAt 按原下标插回（撤销移除）', restored.map((x) => x.text).join('') === 'ab')
check('insertAt 越界下标夹到末尾', insertAt(items, 99, { text: 'z' }).at(-1).text === 'z')
check('insertAt 负数下标归零', insertAt(items, -5, { text: 'z' })[0].text === 'z')
check('clear 清空', clear().length === 0)

const mixed = enqueue(enqueue([], { conversationId: 1 }, 'a'), { conversationId: 2 }, 'b')
check('dropConversation 只删该会话', dropConversation(mixed, 1).length === 1)
check('dropConversation 保留其他会话', dropConversation(mixed, 1)[0].key === 2)

const rekeyed = rekey(enqueue([], { conversationId: null }, 'x'), 'new', 42)
check('rekey 改队列键', rekeyed[0].key === 42)
check('rekey 同步快照 conversationId', rekeyed[0].snapshot.conversationId === 42)
check('rekey 非目标键不动', rekeyed.length === 1)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')

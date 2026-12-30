/**
 * 改动撤销目标推导检查（Node，无浏览器/后端）。
 */
import {
  applyUndoTarget,
  deriveChangeUndoTargets,
} from '../src/composables/useInspectorModel.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('改动撤销目标检查')

const changes = [
  { key: 'a', path: 'notes/a.md', action: 'write', content: 'hello world' },
  { key: 'b', path: 'notes/a.md', action: 'edit', oldText: 'world', newText: 'there' },
  { key: 'c', path: 'notes/a.md', action: 'write', content: 'replacement' },
  { key: 'd', path: 'notes/a.md', action: 'delete' },
  { key: 'e', path: 'notes/b.md', action: 'write', content: 'new file' },
  { key: 'f', path: 'notes/c.md', action: 'edit', oldText: 'x', newText: 'y' },
]
const targets = deriveChangeUndoTargets(changes)
check('首次 write 无旧内容：不可撤销并说明', targets[0].undoable === false && /未记录写入前内容/.test(targets[0].reason))
check('edit 可反向撤销', targets[1].undoable === true && targets[1].mode === 'reverse-edit')
check('后续 write 的旧内容=上次已知状态（hello there）', targets[2].undoable === true && targets[2].mode === 'content' && targets[2].content === 'hello there', JSON.stringify(targets[2]))
check('delete 可恢复已知内容（上次 write 的内容）', targets[3].undoable === true && targets[3].content === 'replacement')
check('另一文件首次 write 仍不可撤销', targets[4].undoable === false)
check('首次 edit 也可反向撤销', targets[5].undoable === true && targets[5].mode === 'reverse-edit')

// 反向应用 edit
const editTarget = targets[1]
const applied = applyUndoTarget('hello there', editTarget)
check('reverse-edit 反向替换成功', applied.ok === true && applied.content === 'hello world', JSON.stringify(applied))
const mismatch = applyUndoTarget('something else', editTarget)
check('当前内容不含片段 → 拒绝写入', mismatch.ok === false && /已变化/.test(mismatch.error))
const replaceAll = applyUndoTarget('a-b-a', {
  undoable: true,
  mode: 'reverse-edit',
  oldText: 'X',
  newText: 'a',
  replaceAll: true,
})
check('replace_all 反向替换全部', replaceAll.ok && replaceAll.content === 'X-b-X')

// 撤销新建文件（写入后又删除再写：旧状态不存在 → delete）
const writeDelete = deriveChangeUndoTargets([
  { path: 't.md', action: 'write', content: 'one' },
  { path: 't.md', action: 'write', content: 'two' },
])
check('第二次 write 可写回内容', writeDelete[1].mode === 'content' && writeDelete[1].content === 'one')
const createdAfterDelete = deriveChangeUndoTargets([
  { path: 'u.md', action: 'delete' },
  { path: 'u.md', action: 'write', content: 'x' },
])
check('首次 delete 不可撤销（无旧内容）', createdAfterDelete[0].undoable === false)
check('delete 后再 write：旧状态=不存在 → 撤销为删除', createdAfterDelete[1].mode === 'delete' && applyUndoTarget('x', createdAfterDelete[1]).delete === true)
check('content 模式直接返回旧内容', applyUndoTarget('now', { undoable: true, mode: 'content', content: 'old' }).content === 'old')
check('不可撤销目标拒绝', applyUndoTarget('now', { undoable: false, reason: '无旧内容' }).ok === false)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')

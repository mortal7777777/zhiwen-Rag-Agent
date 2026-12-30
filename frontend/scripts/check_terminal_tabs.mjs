/**
 * 右侧多标签终端状态机自检（Node，无浏览器/Electron）：
 * - 每个标签页独立运行命令（可并行），同一标签页忙碌时手动命令拒绝、助手命令自动新开标签；
 * - 标签页按会话分桶：切换会话只切换当前可见桶，不停止其他会话的进程；
 *   新会话首条消息创建会话后 new 桶迁移到真实会话 id；
 * - 后台标签页输出记未读、退出更新块状态与 cwd；停止/关闭运行中标签需显式 killRunning；
 * - 关闭最后一个标签页会收起面板并保留一个空标签。
 */
import assert from 'node:assert'

const store = new Map()
globalThis.localStorage = {
  getItem: (key) => (store.has(key) ? store.get(key) : null),
  setItem: (key, value) => store.set(key, String(value)),
  removeItem: (key) => store.delete(key),
}

const listeners = []
const liveRuns = new Map()
let quitPrepareHandler = null
let quitReadyPayload = null
globalThis.window = {
  zhiwenShell: {
    terminalInfo: async () => ({ shell: 'Git Bash', defaultCwd: '/work' }),
    terminalRun: async (payload) => {
      liveRuns.set(payload.id, payload)
      return { ok: true, cwd: payload.cwd || '/work', pid: 1000 + liveRuns.size }
    },
    terminalKill: (payload) => {
      liveRuns.delete(payload.id)
      return { ok: true }
    },
    onTerminalEvent: (callback) => {
      listeners.push(callback)
      return () => {
        const index = listeners.indexOf(callback)
        if (index >= 0) listeners.splice(index, 1)
      }
    },
    onQuitPrepare: (callback) => {
      quitPrepareHandler = callback
      return () => {}
    },
    quitReady: (payload) => {
      quitReadyPayload = payload
    },
  },
}

const terminal = await import('../src/composables/useTerminal.js')

function emit(event) {
  if (event && event.type === 'exit') liveRuns.delete(event.id)
  for (const callback of listeners) callback(event)
}

assert.strictEqual(terminal.terminalSupported(), true)
terminal.initTerminal()
await terminal.ensureTerminalInfo()
assert.strictEqual(terminal.terminalState.shell, 'Git Bash')
assert.strictEqual(terminal.terminalState.defaultCwd, '/work')
assert.strictEqual(terminal.terminalState.tabs.length, 1)

// 1. 首条命令更新默认标签标题，面板自动打开
const tab1 = terminal.terminalState.tabs[0]
const res1 = await terminal.runCommand({ command: 'npm run dev' })
assert.strictEqual(res1.ok, true)
assert.strictEqual(tab1.runningId, res1.block.id)
assert.strictEqual(tab1.title, 'npm run dev')
assert.strictEqual(terminal.terminalState.open, true)
assert.strictEqual(terminal.terminalRunningCount.value, 1)
assert.ok(liveRuns.has(res1.block.id))
assert.strictEqual(liveRuns.get(res1.block.id).tabId, tab1.id)
assert.strictEqual(liveRuns.get(res1.block.id).origin, 'manual')

// 2. 同一标签页忙碌时手动命令被拒绝
const busyManual = await terminal.runCommand({ command: 'echo 2' })
assert.strictEqual(busyManual.ok, false)
assert.ok(busyManual.error.includes('正在运行命令'))

// 3. 助手代码块命令在忙碌标签页上自动新开标签页并并行运行
const res2 = await terminal.runAssistantCommand('pytest -q', { cwd: '/work/sub' })
assert.strictEqual(res2.ok, true)
assert.strictEqual(terminal.terminalState.tabs.length, 2)
const tab2 = terminal.terminalState.tabs[1]
assert.strictEqual(terminal.terminalState.activeTabId, tab2.id)
assert.notStrictEqual(tab2.id, tab1.id)
assert.strictEqual(tab2.title, 'pytest -q')
assert.strictEqual(tab2.cwd, '/work/sub')
assert.strictEqual(liveRuns.get(res2.block.id).origin, 'assistant')
assert.strictEqual(terminal.terminalRunningCount.value, 2)

// 4. 后台标签输出记未读；退出事件更新状态与 cwd，清除运行态
emit({ type: 'data', id: res1.block.id, text: 'ready\n' })
assert.strictEqual(tab1.blocks[0].output, 'ready\n')
assert.strictEqual(tab1.unread, true)
assert.strictEqual(tab2.unread, false)
emit({
  type: 'exit',
  id: res1.block.id,
  exitCode: 0,
  cwd: '/work/next',
  durationMs: 1200,
  cancelled: false,
})
assert.strictEqual(tab1.blocks[0].status, 'done')
assert.strictEqual(tab1.runningId, '')
assert.strictEqual(tab1.cwd, '/work/next')
assert.strictEqual(terminal.terminalRunningCount.value, 1)

// 5. 切换标签清未读；关闭运行中标签默认拒绝，显式 killRunning 才允许
terminal.selectTerminalTab(tab1.id)
assert.strictEqual(tab1.unread, false)
const closeBlocked = terminal.closeTerminalTab(tab2.id)
assert.strictEqual(closeBlocked.ok, false)
assert.strictEqual(terminal.terminalState.tabs.length, 2)
const closeKilled = terminal.closeTerminalTab(tab2.id, { killRunning: true })
assert.strictEqual(closeKilled.ok, true)
assert.strictEqual(liveRuns.size, 0)
assert.strictEqual(terminal.terminalState.tabs.length, 1)
assert.strictEqual(terminal.terminalState.activeTabId, tab1.id)

// 6. 清空已完成块；切到已有会话：进入独立会话桶（不在新对话桶里残留/复用标签）
terminal.clearBlocks()
assert.strictEqual(tab1.blocks.length, 0)
terminal.setTerminalContext({ conversationId: 7, workspace: '/workspace/demo', title: '会话7' })
assert.strictEqual(terminal.terminalState.context.conversationId, 7)
assert.strictEqual(terminal.terminalState.context.conversationTitle, '会话7')
assert.strictEqual(terminal.terminalState.tabs.length, 1)
assert.notStrictEqual(terminal.terminalState.tabs[0].id, tab1.id)
const tab7 = terminal.terminalState.tabs[0]
assert.strictEqual(tab7.cwd, '/workspace/demo')
const tab7b = terminal.createTerminalTab()
assert.strictEqual(terminal.terminalState.tabs.length, 2)
assert.strictEqual(tab7b.cwd, '/workspace/demo')
assert.strictEqual(terminal.terminalState.activeTabId, tab7b.id)
// 切回新对话桶：原来的 tab1 仍保留，cwd 未被会话7切换污染
terminal.setTerminalContext({ conversationId: null, workspace: '' })
assert.strictEqual(terminal.terminalState.tabs.length, 1)
assert.strictEqual(terminal.terminalState.tabs[0].id, tab1.id)
assert.strictEqual(tab1.cwd, '/work')

// 7. 会话桶隔离运行：会话7 与 新对话 各自运行互不影响
terminal.setTerminalContext({ conversationId: 7, workspace: '/workspace/demo', title: '会话7' })
terminal.selectTerminalTab(tab7.id)
const res7 = await terminal.runCommand({ command: 'sleep 30' })
assert.strictEqual(res7.ok, true)
assert.strictEqual(terminal.terminalRunningCountFor(7), 1)
assert.strictEqual(terminal.terminalRunningCountFor(null), 0)
terminal.setTerminalContext({ conversationId: null, workspace: '' })
const resNew = await terminal.runCommand({ command: 'python serve.py' })
assert.strictEqual(resNew.ok, true)
assert.strictEqual(terminal.terminalRunningCount.value, 2)
assert.strictEqual(terminal.terminalRunningCountFor(7), 1)
assert.strictEqual(terminal.terminalRunningCountFor(null), 1)
// 会话7 的标签仍显示运行中，新对话当前标签独立
terminal.setTerminalContext({ conversationId: 7, workspace: '/workspace/demo', title: '会话7' })
assert.strictEqual(terminal.terminalState.tabs.find((t) => t.id === tab7.id).runningId, res7.block.id)
// 停止会话7 只影响会话7 的本地命令
assert.strictEqual(terminal.stopConversationCommands(7), 1)
assert.strictEqual(terminal.terminalRunningCountFor(7), 0)
assert.strictEqual(terminal.terminalRunningCountFor(null), 1)
assert.ok(liveRuns.has(resNew.block.id))
assert.ok(!liveRuns.has(res7.block.id))
// 完成新对话命令
emit({ type: 'exit', id: resNew.block.id, exitCode: 0, cwd: '/work', durationMs: 10, cancelled: true })

// 8. 新会话首条消息创建会话后：new 桶迁移到真实会话 id（运行中块归属更新）
terminal.setTerminalContext({ conversationId: null, workspace: '' })
const resMigrate = await terminal.runCommand({ command: 'echo migrate && sleep 5' })
assert.strictEqual(resMigrate.ok, true)
assert.strictEqual(resMigrate.block.conversationId, null)
terminal.setTerminalContext({ conversationId: 9, workspace: '/workspace/demo', title: '新会话9' })
assert.strictEqual(terminal.terminalState.sessions.new, undefined)
assert.strictEqual(terminal.terminalState.sessions['9'] !== undefined, true)
const migratedTab = terminal.terminalState.tabs.find((t) => t.runningId === resMigrate.block.id)
assert.ok(migratedTab, '迁移后会话9 桶应保留运行中的块')
assert.strictEqual(resMigrate.block.conversationId, 9)
emit({ type: 'exit', id: resMigrate.block.id, exitCode: 0, cwd: '/workspace/demo', durationMs: 10, cancelled: false })
assert.strictEqual(terminal.terminalRunningCountFor(9), 0)

// 9. 关闭某个会话的最后一个标签页：自动补空标签并收起面板（只影响当前桶）
terminal.setTerminalContext({ conversationId: 7, workspace: '/workspace/demo', title: '会话7' })
const tabs7 = [...terminal.terminalState.tabs]
for (const tab of tabs7) {
  const res = terminal.closeTerminalTab(tab.id)
  assert.strictEqual(res.ok, true)
  if (res.closedPanel) assert.strictEqual(res.closedPanel, true)
}
assert.strictEqual(terminal.terminalState.open, false)
assert.strictEqual(terminal.terminalState.tabs.length, 1)
assert.strictEqual(terminal.terminalState.tabs[0].blocks.length, 0)
// 其他会话桶不受影响
assert.strictEqual(terminal.terminalState.sessions['9'].tabs.length >= 1, true)

// 10. 运行中标签页可停止：调用 bridge.terminalKill，exit(cancelled) 收尾
terminal.openPanel()
const res4 = await terminal.runCommand({ command: 'sleep 30' })
assert.strictEqual(res4.ok, true)
const tab4 = terminal.terminalState.tabs[0]
assert.strictEqual(liveRuns.size, 1)
const killResult = await terminal.killRunningCommand()
assert.strictEqual(killResult.ok, true)
assert.strictEqual(liveRuns.size, 0)
emit({
  type: 'exit',
  id: res4.block.id,
  exitCode: 130,
  cwd: '/workspace/demo',
  durationMs: 500,
  cancelled: true,
})
assert.strictEqual(tab4.runningId, '')
assert.strictEqual(tab4.blocks[0].status, 'cancelled')
assert.strictEqual(terminal.terminalRunningCount.value, 0)

// 11. 删除会话时丢弃其终端桶
terminal.dropTerminalSession(7)
assert.strictEqual(terminal.terminalState.sessions['7'], undefined)

// 12. 退出确认「退出并终止」：prepare-quit 把运行中块标记 interrupted 并回执 quit-ready
terminal.setTerminalContext({ conversationId: null, workspace: '' })
const resQuit = await terminal.runCommand({ command: 'sleep 30' })
assert.strictEqual(resQuit.ok, true)
assert.strictEqual(terminal.terminalRunningCount.value, 1)
assert.strictEqual(typeof quitPrepareHandler, 'function')
quitPrepareHandler({ deadlineMs: 800 })
const quitDeadline = Date.now() + 2500
while (quitReadyPayload == null && Date.now() < quitDeadline) {
  await new Promise((resolve) => setTimeout(resolve, 20))
}
assert.strictEqual(await terminal.formatBlockStatus(resQuit.block) !== '', true)
assert.strictEqual(resQuit.block.status, 'interrupted')
assert.strictEqual(terminal.formatBlockStatus(resQuit.block), '已中断')
assert.strictEqual(terminal.terminalRunningCount.value, 0)
assert.strictEqual(quitReadyPayload && quitReadyPayload.ok, true)
// 已中断后到达的 exit 事件不再改状态
emit({ type: 'exit', id: resQuit.block.id, exitCode: 143, cwd: '/work', durationMs: 5, cancelled: true })
assert.strictEqual(resQuit.block.status, 'interrupted')

console.log('check_terminal_tabs: ok')

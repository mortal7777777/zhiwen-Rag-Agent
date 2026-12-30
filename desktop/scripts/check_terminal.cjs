'use strict'

/** 桌面端本地终端执行器自检：node scripts/check_terminal.cjs */

const assert = require('assert')
const fs = require('fs')
const os = require('os')
const path = require('path')

const terminal = require(path.join(__dirname, '..', 'lib', 'terminal.cjs'))

// ---- 纯函数 ----
assert.strictEqual(terminal.normalizeCwd('/c/Users/demo'), 'C:\\Users\\demo')
assert.strictEqual(terminal.normalizeCwd('C:\\Users\\demo'), 'C:\\Users\\demo')
assert.strictEqual(terminal.stripAnsi('\u001b[31mred\u001b[0m\r\nnext'), 'red\nnext')
assert.strictEqual(terminal.stripAnsi('\u001b]0;title\u0007ok'), 'ok')
assert.ok(terminal.buildScript('__M__').includes('__M__'))
assert.ok(terminal.buildScript('__M__').includes('ZHIWEN_TERMINAL_COMMAND'))

const shell = terminal.findShell()
assert.ok(shell && shell.path, '未找到可用 Bash')

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'zhiwen-terminal-'))
const sub = path.join(tmp, 'sub')
fs.mkdirSync(sub)

function runAndWait(payload, options = {}) {
  return new Promise((resolve, reject) => {
    const events = []
    const id = payload.id
    const timer = setTimeout(() => {
      terminal.killCommand(id)
      reject(new Error(`命令超时：${payload.command}`))
    }, 15000)
    const res = terminal.runCommand(payload, {
      defaultCwd: tmp,
      ...options,
      onEvent: (event) => {
        events.push(event)
        if (event.type === 'exit') {
          clearTimeout(timer)
          resolve({
            res,
            exit: event,
            stdout: events
              .filter((e) => e.type === 'data' && e.stream === 'stdout')
              .map((e) => e.text)
              .join(''),
            stderr: events
              .filter((e) => e.type === 'data' && e.stream === 'stderr')
              .map((e) => e.text)
              .join(''),
            events,
          })
        }
      },
    })
    if (!res.ok) {
      clearTimeout(timer)
      reject(new Error(res.error))
    }
  })
}

/** 轮询等待条件成立（取消命令要等 taskkill 完成并收到 exit 事件，固定 sleep 在慢机器上会偶发失败）。 */
function waitFor(predicate, timeoutMs = 6000, label = '条件') {
  return new Promise((resolve, reject) => {
    const started = Date.now()
    const tick = () => {
      if (predicate()) return resolve()
      if (Date.now() - started > timeoutMs) {
        return reject(new Error(`等待超时：${label}`))
      }
      setTimeout(tick, 40)
    }
    tick()
  })
}

;(async () => {
  // 1. 基本执行 + 默认 cwd
  const one = await runAndWait({ id: 't1', command: 'printf hello' })
  assert.strictEqual(one.res.ok, true)
  assert.ok(Number.isInteger(one.res.pid) && one.res.pid > 0, '启动结果应带 pid')
  assert.strictEqual(one.exit.exitCode, 0)
  assert.strictEqual(one.exit.cancelled, false)
  assert.strictEqual(one.exit.error, '')
  assert.strictEqual(one.stdout, 'hello')
  assert.strictEqual(path.resolve(one.exit.cwd), path.resolve(tmp))
  assert.ok(one.exit.durationMs >= 0)

  // 2. cd 后的工作目录回传
  const two = await runAndWait({ id: 't2', command: 'cd sub && pwd' })
  assert.strictEqual(two.exit.exitCode, 0)
  assert.strictEqual(path.resolve(two.exit.cwd), path.resolve(sub))
  assert.ok(two.stdout.includes('sub'))

  // 3. 失败退出码 + stderr
  const three = await runAndWait({ id: 't3', command: 'echo oops >&2; exit 7' })
  assert.strictEqual(three.exit.exitCode, 7)
  assert.ok(three.stderr.includes('oops') || three.stdout.includes('oops'))
  assert.strictEqual(three.exit.error, '')

  // 4. 显式 cwd + 中文输出（多字节跨 chunk）
  const four = await runAndWait({
    id: 't4',
    command: 'printf "中文输出\\n"',
    cwd: sub,
  })
  assert.strictEqual(four.stdout, '中文输出\n')
  assert.strictEqual(path.resolve(four.exit.cwd), path.resolve(sub))

  // 5. 参数校验
  assert.strictEqual(terminal.runCommand({ id: '', command: 'echo 1' }).ok, false)
  assert.strictEqual(terminal.runCommand({ id: 'bad id!', command: 'echo 1' }).ok, false)
  assert.strictEqual(terminal.runCommand({ id: 't5', command: '   ' }).ok, false)
  const missing = terminal.runCommand(
    { id: 't6', command: 'echo 1', cwd: path.join(tmp, 'nope') },
    { defaultCwd: tmp },
  )
  assert.strictEqual(missing.ok, false)
  assert.ok(missing.error.includes('工作目录不存在'))

  // 6. 输出截断（超过 MAX_OUTPUT_BYTES 后停止转发并提示）
  const big = await runAndWait({
    id: 't7',
    command: "node -e \"process.stdout.write('x'.repeat(1600000))\"",
  })
  assert.strictEqual(big.exit.exitCode, 0)
  assert.ok(big.stdout.length <= terminal.MAX_OUTPUT_BYTES)
  assert.ok(big.events.some((e) => e.stream === 'system'))

  // 7. 取消：杀掉进程树并标记 cancelled
  const started = Date.now()
  const killed = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('取消失败超时')), 15000)
    const res = terminal.runCommand(
      { id: 't8', command: 'sleep 30' },
      {
        defaultCwd: tmp,
        onEvent: (event) => {
          if (event.type === 'exit') {
            clearTimeout(timer)
            resolve({ res, exit: event })
          }
        },
      },
    )
    assert.strictEqual(res.ok, true)
    setTimeout(() => terminal.killCommand('t8'), 350)
  })
  assert.strictEqual(killed.exit.cancelled, true)
  assert.ok(Date.now() - started < 12000)
  assert.strictEqual(terminal.activeCount(), 0)

  // 8. 重复 ID 拒绝
  const first = terminal.runCommand(
    { id: 't9', command: 'sleep 5' },
    { defaultCwd: tmp, onEvent: () => {} },
  )
  assert.strictEqual(first.ok, true)
  const dup = terminal.runCommand(
    { id: 't9', command: 'echo 1' },
    { defaultCwd: tmp, onEvent: () => {} },
  )
  assert.strictEqual(dup.ok, false)
  const cancelDup = terminal.killCommand('t9')
  assert.strictEqual(cancelDup.ok, true)
  await waitFor(() => terminal.activeCount() === 0, 6000, 't9 取消完成')
  terminal.killAll()

  // 9. activeCommands：运行中命令摘要（退出确认/托盘状态用，含会话元信息）；并发多条各自计数
  const c1 = terminal.runCommand(
    {
      id: 'ta',
      command: 'printf tail-marker; sleep 5',
      conversationId: 42,
      conversationTitle: '部署会话',
      tabId: 'tab_x',
      origin: 'assistant',
    },
    { defaultCwd: tmp, onEvent: () => {} },
  )
  const c2 = terminal.runCommand(
    { id: 'tb', command: 'echo 2 && sleep 5' },
    { defaultCwd: tmp, onEvent: () => {} },
  )
  assert.strictEqual(c1.ok, true)
  assert.strictEqual(c2.ok, true)
  assert.strictEqual(terminal.activeCount(), 2)
  assert.deepStrictEqual(terminal.activeIds().sort(), ['ta', 'tb'])
  const active = terminal.activeCommands()
  assert.strictEqual(active.length, 2)
  assert.deepStrictEqual(
    active.map((item) => item.command).sort(),
    ['echo 2 && sleep 5', 'printf tail-marker; sleep 5'],
  )
  const meta = active.find((item) => item.id === 'ta')
  assert.strictEqual(meta.conversationId, 42)
  assert.strictEqual(meta.conversationTitle, '部署会话')
  assert.strictEqual(meta.tabId, 'tab_x')
  assert.strictEqual(meta.origin, 'assistant')
  await waitFor(() => terminal.tailOf('ta').includes('tail-marker'), 4000, '尾部缓冲')
  assert.ok(terminal.tailOf('ta').length <= terminal.MAX_TAIL_BYTES)
  terminal.killAll()
  await waitFor(() => terminal.activeCommands().length === 0, 6000, '并发取消完成')

  fs.rmSync(tmp, { recursive: true, force: true })
  console.log('check_terminal: ok')
})().catch((err) => {
  terminal.killAll()
  try {
    fs.rmSync(tmp, { recursive: true, force: true })
  } catch {
    // 忽略
  }
  console.error(err)
  process.exit(1)
})

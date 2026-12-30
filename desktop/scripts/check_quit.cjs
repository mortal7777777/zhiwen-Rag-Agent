'use strict'

/** 退出确认纯逻辑自检：node scripts/check_quit.cjs */
const assert = require('assert')
const {
  actionForResponse,
  buildQuitPrompt,
  hasRunningWork,
  normalizeCommands,
} = require('../lib/quit-guard.cjs')

assert.strictEqual(hasRunningWork(), false)
assert.strictEqual(hasRunningWork({ busyActive: true }), true)
assert.strictEqual(hasRunningWork({ terminalCount: 1 }), true)
assert.strictEqual(hasRunningWork({ terminalCommands: ['npm run dev'] }), true)
assert.strictEqual(buildQuitPrompt(), null)
assert.strictEqual(buildQuitPrompt({ terminalCommands: [] }), null)

// 仅对话任务在生成
const busy = buildQuitPrompt({ busyActive: true })
assert.ok(busy)
assert.strictEqual(busy.message, '仍有任务或终端程序正在运行')
assert.ok(busy.detail.includes('对话任务正在生成'))
assert.deepStrictEqual(busy.buttons, ['取消', '退出并终止'])
assert.deepStrictEqual(busy.actions, ['cancel', 'quit'])
assert.strictEqual(busy.defaultId, 0)
assert.strictEqual(busy.cancelId, 0)
assert.strictEqual(actionForResponse(busy, 0), 'cancel')
assert.strictEqual(actionForResponse(busy, 1), 'quit')
assert.strictEqual(actionForResponse(busy, 99), 'cancel')

// 终端命令（后台命令/多命令）+ 允许收进托盘
const commands = [
  { id: 't1', command: 'npm run dev' },
  { id: 't2', command: 'python -m http.server\nsecond line' },
  { id: 't3', command: 'vite build --watch' },
  { id: 't4', command: `echo ${'x'.repeat(60)}` },
]
const withTerminal = buildQuitPrompt({
  terminalCommands: commands,
  allowMinimizeToTray: true,
})
assert.ok(withTerminal)
assert.ok(withTerminal.detail.includes('有 4 个终端命令正在运行'))
assert.ok(withTerminal.detail.includes('npm run dev'))
assert.ok(withTerminal.detail.includes('python -m http.server'))
assert.ok(withTerminal.detail.includes(' 等'))
assert.ok(withTerminal.detail.includes('收进托盘'))
assert.deepStrictEqual(withTerminal.buttons, ['取消', '收进托盘继续运行', '退出并终止'])
assert.deepStrictEqual(withTerminal.actions, ['cancel', 'tray', 'quit'])
assert.strictEqual(actionForResponse(withTerminal, 1), 'tray')
assert.strictEqual(actionForResponse(withTerminal, 2), 'quit')

// 同时有对话任务 + 终端；没有命令文本时按数量提示
const both = buildQuitPrompt({
  busyActive: true,
  terminalCommands: [],
  terminalCount: 2,
})
assert.ok(both.detail.includes('对话任务正在生成'))
assert.ok(both.detail.includes('有 2 个终端命令正在运行'))
assert.ok(!both.detail.includes('收进托盘'))

assert.deepStrictEqual(normalizeCommands(['  ', '  echo   hi  ', null, { command: 'a\nb' }]), [
  'echo hi',
  'a',
])
assert.strictEqual(actionForResponse(null, 1), 'cancel')

// 按会话分组的运行中进程（本地终端 + 后端 bash_bg 合并）
const grouped = buildQuitPrompt({
  runningGroups: [
    { conv_id: 1, title: '部署脚本', commands: [{ kind: 'terminal', command: 'npm run dev' }, { kind: 'bash_bg', command: 'pytest -q' }] },
    { conv_id: 2, title: '数据分析', commands: [{ kind: 'terminal', command: 'python train.py' }] },
  ],
  allowMinimizeToTray: true,
})
assert.ok(grouped)
assert.ok(grouped.detail.includes('有 3 个终端/后台进程正在运行'))
assert.ok(grouped.detail.includes('「部署脚本」：npm run dev、[后台] pytest -q'))
assert.ok(grouped.detail.includes('「数据分析」：python train.py'))
assert.ok(grouped.detail.includes('收进托盘'))
assert.deepStrictEqual(grouped.actions, ['cancel', 'tray', 'quit'])
assert.strictEqual(hasRunningWork({ runningGroups: [{ conv_id: 1, title: 'x', commands: [{ command: 'sleep 1' }] }] }), true)
assert.strictEqual(hasRunningWork({ runningGroups: [{ conv_id: 1, title: 'x', commands: [] }] }), false)
const many = buildQuitPrompt({
  runningGroups: Array.from({ length: 7 }, (_, i) => ({
    conv_id: i + 1,
    title: `会话${i + 1}`,
    commands: [{ command: 'sleep 1' }],
  })),
})
assert.ok(many.detail.includes('另有 2 个会话'))

console.log('check_quit: ok')

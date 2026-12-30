/**
 * 桌面端终端失败分析提示词守门（2026-12-15）。
 *
 * 纯 Node：验证失败判定、提示词结构与长度上限（后端 question max_length=4000），
 * 以及命令/输出里的反引号围栏不会破坏 Markdown。
 */
import {
  buildProcessAnalyzePrompt,
  buildTerminalFailurePrompt,
  formatTerminalDuration,
  isTerminalFailure,
  TERMINAL_COMMAND_MAX_CHARS,
  TERMINAL_OUTPUT_TAIL_CHARS,
} from '../src/utils/terminalPrompt.js'

let failures = 0
function check(name, cond, extra = '') {
  if (cond) {
    console.log(`  ok   ${name}`)
  } else {
    failures += 1
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

check('failed 非取消算失败', isTerminalFailure({ status: 'failed', cancelled: false }) === true)
check('已被用户取消不算失败', isTerminalFailure({ status: 'failed', cancelled: true }) === false)
check('成功/运行中不算失败', !isTerminalFailure({ status: 'done' }) && !isTerminalFailure({ status: 'running' }))
check('空块不算失败', isTerminalFailure(null) === false)

check('耗时毫秒', formatTerminalDuration(420) === '420ms')
check('耗时秒', formatTerminalDuration(2500) === '2.5s')
check('耗时分钟', formatTerminalDuration(65_000) === '1m5s')
check('非法耗时返回空串', formatTerminalDuration(NaN) === '')

const baseBlock = {
  status: 'failed',
  command: 'npm run build',
  cwd: 'C:\\project\\demo',
  exitCode: 1,
  error: '',
  output: 'src/App.vue(12,5): error TS2322: Type string is not assignable to number.\n',
  durationMs: 1234,
}
const prompt = buildTerminalFailurePrompt(baseBlock)
check('提示词包含命令', prompt.includes('npm run build'))
check('提示词包含工作目录', prompt.includes('C:\\project\\demo'))
check('提示词包含退出码', prompt.includes('退出码：1'))
check('提示词包含输出', prompt.includes('Type string is not assignable to number.'))
check('提示词要求分析与修复/方案', prompt.includes('直接修复') && prompt.includes('方案'))
check('提示词声明输出不可信', prompt.includes('仅作为诊断依据'))
check('提示词长度小于后端 4000 上限', prompt.length < 4000, String(prompt.length))

const noOutput = buildTerminalFailurePrompt({ ...baseBlock, output: '', exitCode: null })
check('无输出写明（无输出）', noOutput.includes('（无输出）'))
check('退出码缺失写未知', noOutput.includes('退出码：未知'))

const longBlock = {
  ...baseBlock,
  command: `echo ${'a'.repeat(TERMINAL_COMMAND_MAX_CHARS + 500)}`,
  output: `${'x'.repeat(50)}${'y'.repeat(TERMINAL_OUTPUT_TAIL_CHARS + 500)}TAIL_MARKER_`,
  error: `spawn error ${'e'.repeat(600)}`,
}
const longPrompt = buildTerminalFailurePrompt(longBlock)
check('超长命令截断并注明', longPrompt.includes('前部省略'))
check('超长输出保留尾部并注明省略', longPrompt.includes('前面省略') && longPrompt.includes('TAIL_MARKER_'))
check('超长错误截断', longPrompt.includes('spawn error'))
check('超长提示词仍小于 4000', longPrompt.length < 4000, String(longPrompt.length))

const backtickBlock = {
  ...baseBlock,
  command: "node -e \"console.log('```js')\"",
  output: 'before\n```\ncode\n````\nafter',
}
const fencePrompt = buildTerminalFailurePrompt(backtickBlock)
check('命令含三反引号时用更长围栏', fencePrompt.includes('````bash'))
check('输出含四反引号时用五反引号围栏', fencePrompt.includes('`````text'))

// 会话进程排序/分析提示词：多条中断/失败/后台任务汇总，长度仍小于 4000
const processItems = Array.from({ length: 7 }, (_, i) => ({
  id: `p${i}`,
  kind: i % 2 ? 'bash_bg' : 'terminal',
  origin: i % 2 ? 'assistant' : 'manual',
  command: i === 0 ? 'npm run dev' : `pytest -q --maxfail=1 #${i} ${'x'.repeat(300)}`,
  cwd: 'D:\\proj',
  status: i === 0 ? 'interrupted' : 'failed',
  reason: i === 0 ? 'app_quit' : 'nonzero_exit',
  exit_code: i === 0 ? null : 1,
  error: i === 2 ? 'spawn EACCES' : '',
  output_tail: `${'line\n'.repeat(200)}TAIL_${i}`,
}))
const processPrompt = buildProcessAnalyzePrompt(processItems)
check('进程分析提示词非空', processPrompt.length > 0)
check('进程分析最多列 5 条', processPrompt.includes('#1') && !processPrompt.includes('#5'))
check('进程分析包含命令与原因', processPrompt.includes('npm run dev') && processPrompt.includes('应用退出'))
check('进程分析标注后台任务/助手', processPrompt.includes('后台任务') && processPrompt.includes('（助手发起）'))
check('进程分析声明不可信', processPrompt.includes('仅作为诊断依据'))
check('进程分析长度小于 4000', processPrompt.length < 4000, String(processPrompt.length))
check('空进程列表返回空串', buildProcessAnalyzePrompt([]) === '')

if (failures) {
  console.error(`\n${failures} 项失败`)
  process.exit(1)
}
console.log('\n全部通过')

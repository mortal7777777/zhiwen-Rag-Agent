/**
 * useStreamHandlers 的事件序列断言（无浏览器、无后端，Node 直接跑）。
 *
 * 用法：npm run check:stream   （CI 的 frontend job 与 pre-commit 都会跑）
 *
 * 覆盖：session / stream_delta / stream_end / token / tool_start+tool_result /
 *      reasoning_delta / plan+plan_progress / todos /
 *      run_suspended(ops|plan)/done 共 10 类事件的"状态迁移"是否正确——
 *      这正是拆分前埋在 4000 行视图里、无法单测的那部分逻辑。
 */
import { ref } from 'vue'
import { createStreamHandlers } from '../src/composables/useStreamHandlers.js'
import { doneNotifyPayload, suspendedNotifyPayload } from '../src/utils/desktopShell.js'

// onReasoningDelta 内部走 nextTick + querySelectorAll 做思考链自动滚动；Node 下给个空实现
globalThis.document = { querySelectorAll: () => [] }

const failures = []
function check(name, cond, extra = '') {
  if (cond) {
    console.log(`  ok   ${name}`)
  } else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

function makeHarness() {
  const calls = []
  const live = {
    skipNextToken: false,
    streamedLen: 0,
    suspended: null,
  }
  const state = {
    activeId: ref(null),
    currentTitle: ref(''),
    pendingText: ref(''),
    turn: { runId: null, conversationId: null },
    streamMsg: {
      tool_trace: [],
      sources: [],
      plan: [],
      planTotal: 0,
      planDone: 0,
      planCurrent: null,
      content: '',
      _streaming: true,
    },
  }
  const actions = {}
  for (const name of [
    'clearActivity',
    'setActivity',
    'updateActivityText',
    'closeThinkingSegment',
    'dropStreamedRound',
    'flushTypewriter',
    'focusPermissionCard',
    'focusPlanCard',
    'focusQuestionCard',
    'pushSuspendedCards',
    'scrollToBottom',
    'startTypewriter',
    'upsertSession',
    'reloadSessions',
    'onAnswerComplete',
  ]) {
    actions[name] = (...args) => calls.push([name, ...args])
  }
  actions.toolName = (raw) => `工具:${raw}`

  const handlers = createStreamHandlers({
    state,
    actions,
    live: {
      getSkipNextToken: () => live.skipNextToken,
      setSkipNextToken: (v) => {
        live.skipNextToken = v
      },
      getStreamedLen: () => live.streamedLen,
      setStreamedLen: (v) => {
        live.streamedLen = v
      },
      setSuspended: (v) => {
        live.suspended = v
      },
    },
  })
  const called = (name) => calls.some((c) => c[0] === name)
  return { handlers, state, live, calls, called }
}

console.log('useStreamHandlers 事件序列检查')

// 1) session
{
  const h = makeHarness()
  h.handlers.onSession({ conversation_id: 42, title: '新标题' })
  check('onSession 设置 activeId', h.state.activeId.value === 42)
  check('onSession 设置标题', h.state.currentTitle.value === '新标题')
  check('onSession 记录运行归属会话', h.state.turn.conversationId === 42)
  check('onSession 通知会话列表', h.called('upsertSession'))
}

// 1a) 发起流后用户已切到别的会话：session 事件不能把视图拽回发起会话
{
  const h = makeHarness()
  h.state.activeId.value = 8
  h.state.currentTitle.value = '当前会话'
  h.handlers.onSession({ conversation_id: 7, title: '后台会话', run_id: 'r-7' })
  check('后台 onSession 不抢当前 activeId', h.state.activeId.value === 8)
  check('后台 onSession 不覆盖当前标题', h.state.currentTitle.value === '当前会话')
  check('后台 onSession 仍记录 turn 归属与 runId', h.state.turn.conversationId === 7 && h.state.turn.runId === 'r-7')
  check('后台 onSession 仍合并进侧栏列表', h.called('upsertSession'))
}

// 1b) title：按事件里的会话号更新；旧流不能给当前会话改名
{
  const h = makeHarness()
  h.state.activeId.value = 8
  h.state.currentTitle.value = '当前会话'
  h.handlers.onTitle({ conversation_id: 7, title: '旧会话标题' })
  check('title 按会话号更新侧栏', h.calls.some((c) => c[0] === 'upsertSession' && c[1].conversation_id === 7))
  check('title 不覆盖当前会话标题', h.state.currentTitle.value === '当前会话')
  h.handlers.onTitle({ conversation_id: 8, title: '当前会话新标题' })
  check('title 命中当前会话才更新头部', h.state.currentTitle.value === '当前会话新标题')
}

// 1c) 运行状态相位：后端 status / tool_start / 完成时清理
{
  const h = makeHarness()
  h.handlers.onStatus({ phase: 'thinking', text: '正在思考并生成回答…' })
  check(
    'status 设置 thinking 相位',
    h.calls.some((c) => c[0] === 'setActivity' && c[1] === 'thinking'),
  )
  h.handlers.onToolStart({ name: 'knowledge_base_search', arguments: {} })
  check(
    'tool_start 切到 tool 相位并带工具名',
    h.calls.some(
      (c) =>
        c[0] === 'setActivity' &&
        c[1] === 'tool' &&
        String(c[2]).includes('knowledge_base_search'),
    ),
  )
  h.handlers.onPlanProgress({ done: 2, total: 5, current: '核对引用' })
  check(
    'plan_progress 显示当前步骤',
    h.calls.some(
      (c) =>
        c[0] === 'setActivity' &&
        c[1] === 'plan' &&
        String(c[2]).includes('第 2/5 步'),
    ),
  )
  h.handlers.onDone({ sources: [] })
  check('done 清理状态条', h.called('clearActivity'))
}

// 2) 正文增量：pendingText/streamedLen 累加 + 启动打字机
{
  const h = makeHarness()
  h.handlers.onStreamDelta('你好')
  h.handlers.onStreamDelta('世界')
  check('stream_delta 累加正文', h.state.pendingText.value === '你好世界')
  check('stream_delta 累加计数', h.live.streamedLen === 4)
  check('stream_delta 启动打字机', h.called('startTypewriter'))
}

// 3) stream_end{keep:true} 后的全文 token 必须被跳过（只跳一次）
{
  const h = makeHarness()
  h.handlers.onStreamDelta('答案')
  h.handlers.onStreamEnd({ keep: true })
  h.handlers.onToken('答案')
  check('keep=true 后跳过全文 token', h.state.pendingText.value === '答案')
  check('跳过标记已复位', h.live.skipNextToken === false)
  h.handlers.onToken('补充')
  check('后续 token 正常追加', h.state.pendingText.value === '答案补充')
}

// 4) stream_end{keep:false} 撤回工具轮过渡文本
{
  const h = makeHarness()
  h.handlers.onStreamDelta('我将调用工具')
  h.handlers.onStreamEnd({ keep: false })
  check('keep=false 触发挥手', h.called('dropStreamedRound'))
}

// 4b) 工具轮过渡说明：正文撤回，但归档到「过程说明」
{
  const h = makeHarness()
  h.handlers.onStreamDelta('我先查一下资料')
  h.handlers.onStreamEnd({ keep: false, reason: 'tool_round' })
  const seg = h.state.streamMsg.tool_trace.find((t) => t.kind === 'process')
  check('工具轮过渡说明归档', !!seg && seg.text === '我先查一下资料')
  check('工具轮仍撤回正文', h.called('dropStreamedRound'))
}

// 4c) 停止/报错：直接撤回，不归档
{
  const h = makeHarness()
  h.handlers.onStreamDelta('半截回答')
  h.handlers.onStreamEnd({ keep: false, reason: 'stopped' })
  check(
    '停止生成不归档过程说明',
    !h.state.streamMsg.tool_trace.some((t) => t.kind === 'process'),
  )
}

// 5) 工具轨迹：tool_start 建条目、tool_result 回填摘要与来源
{
  const h = makeHarness()
  h.handlers.onToolStart({ name: 'knowledge_base_search', arguments: { query: 'x' } })
  check('tool_start 写入轨迹', h.state.streamMsg.tool_trace.length === 1)
  check(
    'tool_start 更新状态条',
    h.calls.some(
      (c) =>
        c[0] === 'setActivity' &&
        c[1] === 'tool' &&
        c[2] === '工具:knowledge_base_search…',
    ),
  )
  h.handlers.onToolResult({
    name: 'knowledge_base_search',
    summary: '检索到 2 条',
    detail: '详情',
    sources: [{ index: 1 }],
  })
  const entry = h.state.streamMsg.tool_trace[0]
  check('tool_result 回填摘要', entry.summary === '检索到 2 条')
  check('tool_result 回填详情', entry.detail === '详情')
  check('tool_result 追加来源', h.state.streamMsg.sources.length === 1)
  check(
    'tool_result 后状态条连续',
    h.calls.some(
      (c) => c[0] === 'setActivity' && c[1] === 'thinking' && c[2] === '继续思考…',
    ),
  )

  // 旧版子代理事件会把编号数组塞进 sources：必须过滤，不能渲染成空卡片
  h.handlers.onToolResult({ name: 'subagent', summary: 'x', sources: [2, 3] })
  check('tool_result 过滤非来源对象', h.state.streamMsg.sources.length === 1)
}

// 5c) 状态条提示：后端 hint（检索什么/子任务目标）优先于工具名
{
  const h = makeHarness()
  h.handlers.onToolStart({
    id: 'c1',
    name: 'knowledge_base_search',
    arguments: { query: 'RAG 原理' },
    hint: '检索知识库「RAG 原理」',
  })
  check(
    'tool_start 用 hint 更新状态条',
    h.calls.some(
      (c) => c[0] === 'setActivity' && c[1] === 'tool' && c[2] === '检索知识库「RAG 原理」',
    ),
  )
  check(
    'tool_start 轨迹保留 hint',
    h.state.streamMsg.tool_trace[0].hint === '检索知识库「RAG 原理」',
  )

  h.handlers.onToolStart({
    id: 'c2',
    name: 'subagent',
    arguments: { task: '核对引用' },
    hint: '子任务：核对引用',
  })
  check(
    'subagent 占位卡切到 subagent 相位',
    h.calls.some(
      (c) => c[0] === 'setActivity' && c[1] === 'subagent' && c[2] === '子任务：核对引用',
    ),
  )

  // 并行工具：先完成的那个结果回来时，状态条继续显示仍在运行的工具
  const p = makeHarness()
  p.handlers.onToolStart({ id: 'p1', name: 'knowledge_base_search', arguments: {}, hint: '检索知识库「A」' })
  p.handlers.onToolStart({ id: 'p2', name: 'web_search', arguments: {}, hint: '联网搜索「B」' })
  p.handlers.onToolResult({ id: 'p1', name: 'knowledge_base_search', summary: '检索到 2 条' })
  const lastSet = [...p.calls].reverse().find((c) => c[0] === 'setActivity')
  check(
    '并行工具未全部完成时保持运行中工具的提示',
    lastSet && lastSet[1] === 'tool' && lastSet[2] === '联网搜索「B」',
  )
}

// 5a) 交接子会话：handoff_task 结果回来立即刷新侧栏（新会话不该等父轮结束）
{
  const h = makeHarness()
  h.handlers.onToolResult({ name: 'handoff_task', summary: '已交接给子会话 #350' })
  check('handoff_task 结果刷新会话列表', h.called('reloadSessions'))

  const plain = makeHarness()
  plain.handlers.onToolResult({ name: 'knowledge_base_search', summary: '检索' })
  check('普通工具结果不刷新会话列表', !plain.called('reloadSessions'))
}

// 5b) 子代理观测：start/progress/result 落到 tool_start 建好的同一张卡片
{
  const h = makeHarness()
  h.handlers.onToolStart({
    id: 'subtask_c1_0',
    name: 'subagent',
    arguments: { task: '调研 A', mode: 'explore', subtask_id: 'subtask_c1_0' },
  })
  h.handlers.onSubagentStart({
    subtask_id: 'subtask_c1_0',
    mode: 'explore',
    max_rounds: 3,
    model: 'fast',
  })
  const entry = h.state.streamMsg.tool_trace[0]
  check(
    'subagent_start 复用 tool_start 卡片',
    h.state.streamMsg.tool_trace.length === 1 && entry.maxRounds === 3 && entry.model === 'fast',
  )
  h.handlers.onSubagentProgress({ subtask_id: 'subtask_c1_0', phase: 'round', round: 2 })
  h.handlers.onSubagentProgress({
    subtask_id: 'subtask_c1_0',
    phase: 'tool',
    tool: 'grep_search',
    hint: 'grep_search(pattern="x")',
  })
  check(
    'subagent_progress 更新轮次与当前工具',
    entry.rounds === 2 && entry.currentTool === 'grep_search' && entry.currentHint.includes('grep_search'),
  )
  check(
    'subagent_progress 状态条跟随子代理工具',
    h.calls.some(
      (c) => c[0] === 'updateActivityText' && c[1] === '子代理：grep_search(pattern="x")',
    ),
  )
  h.handlers.onSubagentResult({
    subtask_id: 'subtask_c1_0',
    status: 'cancelled',
    tokens: { total_tokens: 12 },
    duration_ms: 50,
  })
  check(
    'subagent_result 写取消终态与 tokens',
    entry.status === 'cancelled' && entry.cancelled === true && entry.tokens.total_tokens === 12,
  )
  h.handlers.onToolResult({ id: 'subtask_c1_0', name: 'subagent', summary: '已取消' })
  check('tool_result 不覆盖取消终态', entry.status === 'cancelled')
}

// 6) 思考链增量按段聚合（展示交给可折叠块，状态条不再重复滚动内容）
{
  const h = makeHarness()
  h.handlers.onReasoningDelta('第一段')
  h.handlers.onReasoningDelta('续写')
  const seg = h.state.streamMsg.tool_trace[0]
  check('reasoning 聚合成 thinking 段', seg.kind === 'thinking' && seg.text === '第一段续写')
  check('thinking 段默认收起且未结束', seg._open === false && seg.done === false)
  check(
    'reasoning_delta 不再重复更新状态条',
    !h.calls.some((c) => c[0] === 'setActivity' || c[0] === 'updateActivityText'),
  )
  // 同一轮思考被聚合窗口/微小正文增量切段后继续到达：相邻合并，不堆两条行
  seg.done = true
  seg.duration = 3
  h.handlers.onReasoningDelta('第二轮思考')
  check(
    '相邻思考增量合并为同一段',
    h.state.streamMsg.tool_trace.length === 1 &&
      seg.text === '第一段续写第二轮思考' &&
      seg.done === false,
  )
  // 中间隔了工具调用才另起一段
  h.state.streamMsg.tool_trace.push({
    name: 'knowledge_base_search',
    arguments: {},
    summary: '',
    status: 'done',
  })
  h.handlers.onReasoningDelta('工具后思考')
  const last = h.state.streamMsg.tool_trace[h.state.streamMsg.tool_trace.length - 1]
  check(
    '工具调用之后另起 thinking 段',
    h.state.streamMsg.tool_trace.length === 3 && last.kind === 'thinking' && last.text === '工具后思考',
  )
}

// 7) 计划 / 任务清单 / 进度
{
  const h = makeHarness()
  h.handlers.onPlan({ steps: ['A', 'B'] })
  h.handlers.onPlanProgress({ done: 1, total: 2, current: 'B' })
  h.handlers.onTodos({ todos: [{ text: 'A', done: true }] })
  check('plan 写入步骤', h.state.streamMsg.plan.length === 2)
  check('plan_progress 写入进度', h.state.streamMsg.planDone === 1 && h.state.streamMsg.planCurrent === 'B')
  check('todos 写入清单', h.state.streamMsg.todos.length === 1)
}

// 8) 挂起（只有敏感操作）：渲染审批卡并记录挂起态
{
  const h = makeHarness()
  h.handlers.onSession({ conversation_id: 7 })
  h.handlers.onSuspended({ conversation_id: 7, ops: [{ call_id: 'c1' }] })
  check('挂起写入组件状态', h.live.suspended && h.live.suspended.conversationId === 7)
  check('挂起提交前标记未提交', h.live.suspended.submitted === false)
  check('挂起渲染审批卡', h.called('pushSuspendedCards'))
  check('无计划时聚焦审批卡', h.called('focusPermissionCard'))
}

// 9) 挂起（带计划）：生成计划确认卡
{
  const h = makeHarness()
  h.handlers.onSuspended({ conversation_id: 7, ops: [], plan: { steps: ['写 X', '跑 Y'], summary: '计划' } })
  const approval = h.state.streamMsg.planApproval
  check('计划卡内容正确', approval && approval.text === '写 X\n跑 Y' && approval.state === 'pending')
  check('标记等待计划决定', h.live.suspended.planPending === true)
  check('聚焦计划卡', h.called('focusPlanCard'))
}

// 9a) 挂起（计划 + 权限包预览）：默认勾选本次计划权限包
{
  const h = makeHarness()
  h.handlers.onSuspended({
    conversation_id: 7,
    ops: [],
    plan: {
      steps: ['写 X'],
      summary: '计划',
      bundle_preview: ['工作区内文件写入 / 编辑 / 删除', '命令：pytest'],
      bundle_description: '本次计划执行段内自动放行',
    },
  })
  const approval = h.state.streamMsg.planApproval
  check(
    '计划卡带权限包预览且默认勾选',
    approval &&
      approval.bundle === true &&
      approval.bundlePreview.length === 2 &&
      approval.bundleDescription.includes('本次计划执行段'),
  )
  const h2 = makeHarness()
  h2.handlers.onSuspended({
    conversation_id: 7,
    ops: [],
    plan: { steps: ['写 X'], summary: '计划' },
  })
  check(
    '无权限包预览时不勾选',
    h2.state.streamMsg.planApproval && h2.state.streamMsg.planApproval.bundle === false,
  )
}

// 9b) 挂起（带提问）：生成问答卡，答案由父组件经 /agent/resume 提交
{
  const h = makeHarness()
  h.handlers.onSuspended({
    conversation_id: 7,
    ops: [],
    questions: [
      {
        call_id: 'q1',
        questions: [{ question: '选哪个方案？', options: [ { label: 'A' }, { label: 'B' } ] }],
      },
    ],
  })
  check('问答卡写入提问', h.state.streamMsg.questionRequest?.requests?.length === 1)
  check('问答卡标记等待回答', h.live.suspended.questionPending === true)
  check('用问答卡时聚焦提问卡', h.called('focusQuestionCard'))
  check('用问答卡时不抢审批卡焦点', !h.called('focusPermissionCard'))
}

// 10) done：收尾（切完整渲染 + 空回答兜底）
{
  const h = makeHarness()
  h.handlers.onDone()
  check('done 结束流式态', h.state.streamMsg._streaming === false)
  check('done 冲刷打字机', h.called('flushTypewriter'))
  check('done 空回答兜底', h.state.streamMsg.content === '（未生成回答内容）')
  check('done 触发下一步建议加载', h.called('onAnswerComplete'))
}

// 10b) done 带 sources：用后端去重结果覆盖增量拼接
{
  const h = makeHarness()
  h.state.streamMsg.sources.push(3, 4) // 模拟子代理事件的编号数组污染
  h.handlers.onDone({ sources: [{ index: 1 }, { index: 2 }] })
  check('done 覆盖来源列表', h.state.streamMsg.sources.length === 2)
  check('done 保留来源对象', h.state.streamMsg.sources[1].index === 2)
}

// 11) 桌面通知载荷：审批/计划可带直接操作按钮，高危/混合/提问只提示点击前往
{
  const singleOp = suspendedNotifyPayload({
    ops: [{ call_id: 'c1', name: 'bash', summary: '执行命令（pytest）', arguments: { command: 'pytest -q' } }],
    convId: 9,
  })
  check('审批通知带 quickActions', singleOp.kind === 'approval' && singleOp.quickActions === true)
  check('审批通知正文含命令摘要', singleOp.body.includes('待确认') && singleOp.body.includes('pytest -q'))

  const multiOp = suspendedNotifyPayload({
    ops: [
      { call_id: 'c1', name: 'write_file', summary: '写入文件 a.txt', arguments: { path: 'a.txt' } },
      { call_id: 'c2', name: 'write_file', summary: '写入文件 b.txt', arguments: { path: 'b.txt' } },
    ],
    convId: 9,
  })
  check('多项审批仅整批快捷决定', multiOp.kind === 'approval' && multiOp.quickActions === true && multiOp.body.includes('2 项操作'))

  const highRisk = suspendedNotifyPayload({
    ops: [{ call_id: 'c1', name: 'bash', summary: '执行命令（rm）', arguments: { command: 'rm -rf build' }, risk: 'high' }],
    convId: 9,
  })
  check('高危审批不给通知快捷按钮', highRisk.quickActions === false && highRisk.body.includes('高危'))

  const mixed = suspendedNotifyPayload({
    ops: [{ call_id: 'c1', name: 'bash', summary: '执行命令（dir）', arguments: { command: 'dir' } }],
    plan: { steps: ['步骤一'], summary: '摘要' },
    convId: 9,
  })
  check('混合挂起不给通知快捷按钮', mixed.quickActions === false && mixed.body.includes('点击前往'))

  const planPayload = suspendedNotifyPayload({
    plan: { steps: ['先读代码', '再改代码'], summary: '重构验证' },
    convId: 9,
  })
  check('计划通知可快捷确认', planPayload.kind === 'plan' && planPayload.quickActions === true && planPayload.body.includes('重构验证'))

  const mixedPlan = suspendedNotifyPayload({
    plan: { steps: ['甲'] },
    questions: [{ question: '选哪个？' }],
    convId: 9,
  })
  check('计划+提问混合不给快捷按钮', mixedPlan.kind === 'plan' && mixedPlan.quickActions === false)

  const questionPayload = suspendedNotifyPayload({
    questions: [{ question: '选哪个方案？' }],
    convId: 9,
  })
  check('提问通知只提示点击前往', questionPayload.kind === 'question' && questionPayload.quickActions === false && questionPayload.body.includes('选哪个方案'))

  const noConv = suspendedNotifyPayload({
    ops: [{ call_id: 'c1', summary: '写入文件', arguments: { path: 'a.txt' } }],
    convId: 0,
  })
  check('无会话 id 不给快捷按钮', noConv.quickActions === false)

  const nestedQuestion = suspendedNotifyPayload({
    questions: [{ call_id: 'q1', questions: [{ question: '嵌套提问文案？' }] }],
    convId: 9,
  })
  check('嵌套提问结构也能取到正文', nestedQuestion.body.includes('嵌套提问文案？'), nestedQuestion.body)

  const donePayload = doneNotifyPayload(12)
  check('完成通知带会话 id 与 done 类型', donePayload.kind === 'done' && donePayload.convId === 12 && donePayload.quickActions === false)
}

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过：SSE 事件→状态 映射符合预期。')

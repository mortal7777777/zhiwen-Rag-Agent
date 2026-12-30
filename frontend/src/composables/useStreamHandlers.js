/**
 * Agent SSE 事件 → 组件状态的映射（从 ChatView.buildStreamHandlers 抽出，2026-10-08）。
 *
 * 为什么抽出来：这块是"协议 → 状态"的纯映射（160 行），却埋在 4000 行的视图里，
 * 既没法单测，也很难看清哪些事件改了哪些状态。抽出后：
 *   - 事件协议的变化只改这一个文件（配合 scripts/check_sse_protocol.py 守门）；
 *   - 可以用 `npm run check:stream` 在 Node 里直接跑事件序列断言（见 scripts/check_stream_handlers.mjs）。
 *
 * 不变式：本模块**不碰网络与 DOM 结构**（唯一的 DOM 访问是思考链自动滚动的
 * querySelectorAll，属于展示细节），所有组件副作用都通过 actions 回调注入。
 *
 * @param {object} deps
 * @param {object} deps.state  只读状态：{ activeId, currentTitle, streamMsg, pendingText }
 *                             （ref / 普通对象，直接改 .value 或对象属性）
 * @param {object} deps.actions 组件副作用回调：
 *   clearActivity, setActivity, updateActivityText, closeThinkingSegment, dropStreamedRound,
 *   flushTypewriter, focusPermissionCard, focusPlanCard, pushSuspendedCards, scrollToBottom,
 *   startTypewriter, toolName, upsertSession, reloadSessions
 * @param {object} deps.live   需要**实时读写**的组件级 let 变量（不能用值捕获，否则会读到旧值）：
 *   { getSkipNextToken, setSkipNextToken, getStreamedLen, setStreamedLen, setSuspended }
 */
import { nextTick } from 'vue'
import { sortSources } from './useChatUtils.js'
import {
  desktopShell,
  doneNotifyPayload,
  suspendedNotifyPayload,
} from '../utils/desktopShell.js'

export function createStreamHandlers({ state, actions, live }) {
  const { activeId, currentTitle, streamMsg, pendingText } = state
  const {
    clearActivity,
    setActivity,
    updateActivityText,
    closeThinkingSegment,
    dropStreamedRound,
    flushTypewriter,
    focusPermissionCard,
    focusPlanCard,
    focusQuestionCard,
    pushSuspendedCards,
    scrollToBottom,
    startTypewriter,
    toolName,
    upsertSession,
    reloadSessions,
    onAnswerComplete,
  } = actions

  function findSubagentTrace(subtaskId) {
    if (!streamMsg || !subtaskId) return null
    const trace = streamMsg.tool_trace || []
    return trace.find((t) => t.id === subtaskId) || null
  }

  /** 子代理事件按 subtask_id 落到轨迹条目；没收到 tool_start 时补建卡片。 */
  function ensureSubagentTrace(data) {
    if (!streamMsg) return null
    let trace = findSubagentTrace(data?.subtask_id)
    if (!trace) {
      trace = {
        id: data?.subtask_id || null,
        name: 'subagent',
        arguments: {
          task: data?.task || '',
          mode: data?.mode || '',
          profile: data?.profile || '',
          subtask_id: data?.subtask_id || null,
        },
        summary: '',
        status: 'running',
        rounds: 0,
        currentTool: '',
      }
      streamMsg.tool_trace.push(trace)
    }
    return trace
  }

  return {
    onSession: (data) => {
      // 发起流时用户可能已经切到别的会话：只更新发起会话自己的标题，
      // 不把当前视图拽回后台会话；conversationId 记在 turn 上供归属判断
      if (activeId.value == null || String(activeId.value) === String(data.conversation_id)) {
        activeId.value = data.conversation_id
        if (data.title) currentTitle.value = data.title
      }
      // 方案 A（2026-11-19）：断连不再自动中止——「停止」按钮要靠 run_id 走
      // /agent/cancel 显式取消；三个流式入口（send/resume/continue）共用本
      // 处理器，turn 由 useSuspension.buildStreamHandlers 注入（Node 单测无 turn）
      if (state.turn) {
        if (data.conversation_id != null) {
          state.turn.conversationId = data.conversation_id
        }
        if (data.run_id) state.turn.runId = data.run_id
      }
      upsertSession(data)
    },
    onTitle: (data) => {
      // 新会话标题是后台生成的，生成完成后推送到前端更新。
      // 必须按事件携带的会话号更新：流式期间切走时，旧流不能给当前会话改名。
      if (!data.title) return
      const cid = data.conversation_id ?? activeId.value
      if (cid != null) upsertSession({ conversation_id: cid, title: data.title })
      if (cid == null || cid === activeId.value) {
        currentTitle.value = data.title
      }
    },
    onReasoningDelta: (text) => {
      // 原始思考链增量（仅展示）：按轮聚合成 thinking 段，由 ToolTraceList
      // 以可折叠块呈现（默认收起、点击展开全文）。状态条不再滚动展示思考
      // 内容——两处同步同一段文字既重复又会在 48 字处截断；相位文案仍由
      // 后端 status 事件驱动。
      if (!text || !streamMsg) return
      const trace = streamMsg.tool_trace
      let seg = trace[trace.length - 1]
      if (seg && seg.kind === 'thinking') {
        // 同一轮思考可能被聚合窗口/微小正文增量切成多次增量：相邻即续写，
        // 避免界面上堆出两条只隔半句话的「深度思考」行
        if (seg.done) seg.done = false
      } else {
        seg = {
          kind: 'thinking',
          text: '',
          done: false,
          duration: 0,
          _open: false,
          _startedAt: Date.now(),
        }
        trace.push(seg)
      }
      seg.text += text
      scrollToBottom()
      nextTick(() => {
        // 仅当用户展开了正在生成的那段时才自动跟随到底部
        const els = document.querySelectorAll('.think-body.live')
        const el = els[els.length - 1]
        if (el) el.scrollTop = el.scrollHeight
      })
    },
    onStatus: (data) => {
      // 动态运行状态：相位由后端给定，文案在相位内轮换
      if (data.text || data.phase) {
        setActivity(data.phase || 'thinking', data.text || '')
        scrollToBottom()
      }
    },
    onHook: (data) => {
      // PreToolUse/PostToolUse 生命周期事件：拦截时给出明显提示
      setActivity(
        'notice',
        data.decision === 'deny'
          ? `Hook 拦截：${data.name}`
          : `Hook 触发：${data.name}`,
      )
      scrollToBottom()
    },
    onPlanProgress: (data) => {
      // 计划按当前进度展示：已完成/进行中/未开始
      streamMsg.planDone = data.done || 0
      streamMsg.planTotal =
        data.total != null ? data.total : streamMsg.plan.length
      streamMsg.planCurrent = data.current || null
      if (data.current) {
        setActivity(
          'plan',
          `第 ${streamMsg.planDone}/${streamMsg.planTotal} 步 · ${data.current}`,
        )
      }
      scrollToBottom()
    },
    onSubagentStart: (data) => {
      const trace = ensureSubagentTrace(data)
      if (!trace) return
      trace.status = 'running'
      trace.rounds = 0
      trace.cancelled = false
      trace.currentTool = ''
      if (data.model) trace.model = data.model
      if (data.max_rounds) trace.maxRounds = data.max_rounds
      if (data.profile) trace.profile = data.profile
      if (data.mode) trace.mode = data.mode
      scrollToBottom()
    },
    onSubagentProgress: (data) => {
      const trace = ensureSubagentTrace(data)
      if (!trace) return
      trace.status = 'running'
      if (data.round) trace.rounds = data.round
      if (data.max_rounds) trace.maxRounds = data.max_rounds
      if (data.phase === 'tool' && data.tool) {
        trace.currentTool = data.tool
        if (data.hint) {
          trace.currentHint = data.hint
          // 状态条跟随子代理正在做的事（并行时以最后上报的为准）
          updateActivityText(`子代理：${data.hint}`, 'subagent')
        }
      }
      scrollToBottom()
    },
    onSubagentResult: (data) => {
      const trace = findSubagentTrace(data?.subtask_id)
      if (!trace) return
      const status = String(data.status || '')
      trace.cancelled = status === 'cancelled' || !!data.cancelled
      trace.status = trace.cancelled
        ? 'cancelled'
        : status === 'error'
          ? 'error'
          : 'done'
      if (data.summary) trace.summary = data.summary
      if (data.duration_ms != null) trace.duration_ms = data.duration_ms
      if (data.rounds) trace.rounds = data.rounds
      if (data.tokens) trace.tokens = data.tokens
      if (data.error) trace.error = data.error
      if (data.findings != null) trace.findingsCount = data.findings
      trace.currentTool = ''
      scrollToBottom()
    },
    onToolStart: (data) => {
      closeThinkingSegment()
      // 后端带一句话提示（检索什么/读哪个文件/子任务目标）：状态条直接显示，
      // 没有提示时回退到工具名
      const hint = data.hint || ''
      const phase = data.name === 'subagent' ? 'subagent' : 'tool'
      setActivity(phase, hint || `${toolName(data.name)}…`)
      streamMsg.tool_trace.push({
        // 后端 tool_start 带 LangChain tool_call id（并行同名工具靠它区分归属）
        id: data.id || null,
        name: data.name,
        arguments: data.arguments,
        hint,
        summary: '',
        status: 'running',
      })
      scrollToBottom()
    },
    onPlan: (data) => {
      streamMsg.plan = data.steps || []
      streamMsg.planTotal = streamMsg.plan.length
      scrollToBottom()
    },
    onTodos: (data) => {
      // TodoWrite 任务清单：规划后随 SSE 推送，可勾选跟踪
      streamMsg.todos = data.todos || []
      scrollToBottom()
    },
    onVision: () => {
      setActivity('vision', '识别图片中…')
    },
    onToolResult: (data) => {
      // 归属优先按 call_id 精确回填（并行子代理各跑一次 bash 时按名字
      // +无 summary 匹配会把第二个结果挂到第一条轨迹上）；无 id 的
      // 旧事件回退按名字兜底
      const trace =
        (data.id &&
          streamMsg.tool_trace.find((t) => t.id && t.id === data.id)) ||
        streamMsg.tool_trace.find((t) => t.name === data.name && !t.summary)
      if (trace) {
        trace.summary = data.summary
        // 完整输出（截断版）：工具卡可展开查看
        if (data.detail) trace.detail = data.detail
        // 被取消/失败的分支保留终态，不被 merge 的 tool_result 覆盖成 done
        trace.status = trace.cancelled
          ? 'cancelled'
          : trace.error
            ? 'error'
            : 'done'
        trace.duration_ms = data.duration_ms ?? null
        // 子代理结果携带产物清单（右侧「子代理/产出」页签用）
        if (Array.isArray(data.artifacts)) trace.artifacts = data.artifacts
      }
      // 并行工具还没跑完时继续显示其中一个的提示；全部完成才回到"思考"
      const running = (streamMsg.tool_trace || []).filter(
        (t) => t.status === 'running' && t.name !== 'subagent',
      )
      if (running.length) {
        const next = running[running.length - 1]
        setActivity('tool', next.hint || `${toolName(next.name)}…`)
      } else {
        setActivity('thinking', '继续思考…')
      }
      if (Array.isArray(data.sources) && data.sources.length) {
        // 只接受来源对象；旧版子代理事件发过编号数组，不能让整数污染列表
        const items = data.sources.filter(
          (src) => src && typeof src === 'object' && !Array.isArray(src),
        )
        if (items.length) {
          streamMsg.sources.push(...items)
          // 卡片顺序跟随 [n] 编号，点击跳转才能定位到正确条目
          streamMsg.sources = sortSources(streamMsg.sources)
        }
      }
      // 会话交接：子会话已在后台建好（start 立即返回），立刻刷新侧栏，
      // 不用等父会话这一轮结束（否则新交接的会话要等很久才出现）
      if (data.name === 'handoff_task') reloadSessions?.()
      scrollToBottom()
    },
    onSuspended: (data) => {
      // 原生挂起（interrupt）：本条流即将结束；渲染整批卡片/计划卡，收齐决定后一次提交
      closeThinkingSegment()
      setActivity('waiting', '等待人工确认…')
      const pending = {
        conversationId: data.conversation_id || activeId.value,
        msg: streamMsg,
        submitted: false,
        planPending: false,
        questionPending: false,
        mcpTrustPending: false,
        // 已提交的问答答案（等其余审批卡凑齐后一并 resume）
        answers: [],
        // 批次戳：客户端轮询 /agent/pending 时据此区分「同一批」与「超时后新挂起的一批」
        batchCreatedAt: Number(data.created_at || 0),
      }
      live.setSuspended(pending)
      pushSuspendedCards(streamMsg, data.ops)
      const questions = data.questions || []
      if (questions.length) {
        pending.questionPending = true
        streamMsg.questionRequest = {
          requests: questions,
          state: 'pending',
          _suspended: true,
        }
      }
      const mcpTrust = data.mcp_trust || []
      if (mcpTrust.length) {
        // C6：首次 MCP 信任配置卡（与 ops 一并收齐决定后一次 resume）
        pending.mcpTrustPending = true
        streamMsg.mcpTrustRequest = {
          requests: mcpTrust,
          decisions: {},
          state: 'pending',
          _suspended: true,
        }
      }
      if (data.plan && (data.plan.steps || []).length) {
        pending.planPending = true
        const preview = Array.isArray(data.plan.bundle_preview) ? data.plan.bundle_preview : []
        streamMsg.planApproval = {
          text: (data.plan.steps || []).map((s) => String(s)).join('\n'),
          steps: (data.plan.steps || []).map((s) => String(s)),
          summary: data.plan.summary || '',
          // Phase 2：计划确认权限包（默认勾选；不改变全局权限模式）
          bundle: preview.length > 0,
          bundlePreview: preview,
          bundleDescription: data.plan.bundle_description || '',
          state: 'pending',
          _suspended: true,
        }
        focusPlanCard()
      } else if (questions.length) {
        focusQuestionCard()
      } else {
        focusPermissionCard()
      }
      scrollToBottom()
      // 桌面端：挂起等待人工确认时提醒（浏览器/Node 环境自动 no-op）；
      // 带会话 id + 类型（点击直达会话并定位等待卡）；单一批次的普通审批/计划
      // 通知还会附带「批准/拒绝」按钮，可在通知上直接决定
      const suspendedConvId = data.conversation_id ?? pending.conversationId ?? activeId.value ?? null
      desktopShell.notify(
        suspendedNotifyPayload({
          ops: data.ops,
          plan: data.plan,
          questions,
          convId: suspendedConvId,
        }),
      )
      desktopShell.attention()
    },
    onStreamDelta: (text) => {
      closeThinkingSegment() // 文本开始输出：本轮思考结束（含工具轮过渡文本）
      pendingText.value += text
      live.setStreamedLen(live.getStreamedLen() + text.length)
      startTypewriter()
    },
    onStreamEnd: (data) => {
      if (data && data.keep) {
        // 正文：已增量显示，后端随后还会发同一段全文 token（供 CLI/评测），
        // 这里标记跳过，避免同一段文字被追加两次
        live.setSkipNextToken(true)
        setActivity('finalizing', '正在整理回答…')
      } else {
        // 工具轮过渡说明：从正文撤回，但归档到工具轨迹的「过程说明」，
        // 避免用户刚看到解释就被吞掉（停止/卡死/报错仍直接撤回）。
        if (data && data.reason === 'tool_round' && streamMsg) {
          const streamed = live.getStreamedLen()
          const pending = pendingText.value || ''
          const fromContent = Math.max(0, streamed - pending.length)
          const contentPart =
            fromContent > 0
              ? (streamMsg.content || '').slice(-fromContent)
              : ''
          const pendingPart = pending.slice(-Math.min(pending.length, streamed))
          const text = (contentPart + pendingPart).trim()
          const trace = streamMsg.tool_trace || []
          const last = trace[trace.length - 1]
          if (text && !(last && last.kind === 'process' && last.text === text)) {
            trace.push({ kind: 'process', text, _open: true })
          }
        }
        if (data && data.reason === 'tool_round') {
          setActivity('thinking', '继续思考…')
        } else {
          clearActivity()
        }
        dropStreamedRound()
      }
    },
    onToken: (token) => {
      if (live.getSkipNextToken()) {
        live.setSkipNextToken(false)
        return
      }
      pendingText.value += token
      startTypewriter()
    },
    onDone: (data) => {
      // done 携带 finalize 去重后的完整来源，作为权威结果覆盖增量拼接：
      // 子代理事件曾把编号数组当来源对象推送，且主/子代理来源可能重复或乱序。
      if (Array.isArray(data?.sources)) {
        streamMsg.sources = sortSources(data.sources)
      }
      // 每轮用量折叠行 + 助手消息 id（历史由消息接口 run 字段带回）；
      // id 用于质量反馈 👍/👎（PUT /messages/{id}/feedback）
      if (data && data.run) {
        streamMsg.run = data.run
        if (data.run.message_id && !streamMsg.id) streamMsg.id = data.run.message_id
      }
      if (streamMsg) streamMsg.error = null
      closeThinkingSegment()
      clearActivity()
      flushTypewriter()
      streamMsg._streaming = false // 流式结束：切换到完整 Markdown 渲染
      nextTick(() => scrollToBottom(true)) // 渲染切换后重新对齐底部，避免跳动
      if (!streamMsg.content) {
        streamMsg.content = '（未生成回答内容）'
      }
      // 回答完成：拉取输入框「下一步建议」（本地即时版已在视图侧渲染）
      onAnswerComplete?.(streamMsg)
      // 桌面端：窗口未聚焦时发系统通知（主进程会按焦点过滤）；点击可回到该会话
      const doneConvId = state.turn?.conversationId ?? activeId.value ?? null
      desktopShell.notify(doneNotifyPayload(doneConvId))
    },
  }
}

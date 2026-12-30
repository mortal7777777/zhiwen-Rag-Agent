/** 一轮对话的发送/停止/重试：把输入状态组装成 /agent/stream 请求。 */
import { ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { cancelAgentRun, streamAgentChat } from '../api'
import {
  enqueue,
  insertAt,
  queueKey,
  rekey,
  removeAt,
} from '../utils/sendQueue.js'
import { nextLocalMsgKey } from './useChatUtils'

export function useChatStream({
  activeId,
  question,
  messages,
  loading,
  setActivity,
  clearActivity,
  turn,
  typewriter,
  attachments,
  prefs,
  templateId,
  kbScope,
  quote,
  projectDir,
  suspension,
  scrollFollow,
  scrollToBottom,
  reloadSessions,
  reloadPrompt,
  onSent,
  clearDraft,
}) {
  function stop() {
    // 方案 A（2026-11-19）：断连不再自动中止——「停止」先显式取消后端运行
    // （cancel 端点置 stop 信号，CLI 同款），再断开本地 SSE；
    // runId 由 session 事件经 createStreamHandlers 捕获到 turn.runId
    // 返回取消请求的 Promise：删除正在生成的会话前可以 await，确保停止信号已发出
    const cancel = turn.runId ? cancelAgentRun(turn.runId).catch(() => {}) : null
    turn.abortController?.abort()
    return cancel
  }

  /** 重新生成最后一条回答（复用其对应的用户问题） */
  function regenerateLast() {
    if (loading.value) return
    // 必须在 pop 之前校验：挂起中最后一条助手消息带着审批/问答卡，
    // 先删再被 send() 拒绝会丢掉决定入口。
    if (suspension.hasSuspendedPending.value) {
      ElMessage.warning(
        suspension.autoRunning.value
          ? '上一轮还在后台执行，请稍候…'
          : '请先处理待确认的操作（批准或拒绝后自动继续）',
      )
      return
    }
    if (attachments.uploadingAttachments.value) {
      ElMessage.warning('附件还在上传，请稍候再重新生成')
      return
    }
    const last = messages.value[messages.value.length - 1]
    if (!last || last.role !== 'assistant') return
    let userMsg = null
    for (let i = messages.value.length - 2; i >= 0; i--) {
      if (messages.value[i].role === 'user') {
        userMsg = messages.value[i]
        break
      }
    }
    if (!userMsg) return
    messages.value.pop()
    question.value = userMsg.content
    send({ skipUserPush: true })
  }

  function ask(suggestion) {
    question.value = suggestion.text
    send()
  }

  /** 生成中允许排队：消息快照（附件对象保留，失败回滚用）。 */
  const queued = ref([])

  function baseEffectiveMode() {
    if (
      prefs.toolMode.value === 'auto' ||
      (prefs.useWebSearch.value && prefs.useKnowledgeBase.value)
    ) {
      return 'auto'
    }
    if (prefs.useWebSearch.value) return 'web'
    if (prefs.useKnowledgeBase.value) return 'knowledge'
    return 'none'
  }

  function buildSnapshot() {
    const hasImages = attachments.attachedImages.value.length > 0
    const hasFiles = attachments.attachedFiles.value.length > 0
    const text =
      question.value.trim() ||
      (hasImages ? '请识别并描述这张图片' : '') ||
      (hasFiles ? '请阅读并分析我上传的文件' : '')
    if (!text) return null
    // 根据开关状态计算后端 tool_mode（快照时定值：排队期间改开关不影响已排队消息）
    let effectiveMode = baseEffectiveMode()
    // 选择限定范围时强制启用知识库工具（否则后端不会构建检索工具）
    if (kbScope.value) {
      effectiveMode = prefs.useWebSearch.value ? 'auto' : 'knowledge'
    }
    const scope = kbScope.value
      ? kbScope.value.type === 'docs'
        ? { type: 'docs', values: [...(kbScope.value.values || [])] }
        : { type: kbScope.value.type, value: kbScope.value.value }
      : null
    return {
      text,
      conversationId: activeId.value ?? null,
      imageDataUrls: attachments.attachedImages.value.map((img) => img.dataUrl),
      attachmentIds: attachments.attachedFiles.value.map((file) => file.id),
      fileMeta: attachments.attachedFiles.value.map((file) => ({
        name: file.name,
        size: file.size,
        chars: file.chars,
      })),
      // 原始附件对象保留：HTTP 失败回滚时原样放回输入区
      imageAttachments: [...attachments.attachedImages.value],
      fileAttachments: [...attachments.attachedFiles.value],
      quotePayload: quote.value
        ? {
            text: quote.value.text,
            context: quote.value.context || '',
            source: quote.value.source || '',
            page: quote.value.page ?? null,
          }
        : null,
      effectiveMode,
      kbScope: scope,
      templateId: templateId.value || null,
      projectDir: projectDir?.value || null,
    }
  }

  function clearComposer() {
    question.value = ''
    // 发送成功：清空该会话草稿（内容已发出）
    clearDraft()
    attachments.clearAttachments()
    quote.value = null
  }

  function buildPayload(snapshot) {
    const payload = {
      question: snapshot.text,
      images: snapshot.imageDataUrls,
      attachment_ids: snapshot.attachmentIds,
      conversation_id: snapshot.conversationId,
      tool_mode: snapshot.effectiveMode,
      template_id: snapshot.templateId,
      // 会话工作区（project_dir）：新会话由后端建会话时持久化，
      // 已有会话等值时后端 no-op、不同值时跟随更新
      project_dir: snapshot.projectDir,
    }
    if (snapshot.kbScope) payload.kb_scope = snapshot.kbScope
    if (snapshot.quotePayload) payload.quote = snapshot.quotePayload
    return payload
  }

  async function send(options = {}) {
    typewriter.flush() // 清理上一轮残留（如异常中断）
    if (attachments.uploadingAttachments.value) {
      ElMessage.warning('附件还在上传，请稍候再发送')
      return
    }
    const snapshot = buildSnapshot()
    if (!snapshot) return
    if (loading.value) {
      // 生成中：排队，等本轮结束且回到本会话后自动发送
      if (options.queueIfBusy) {
        if (suspension.hasSuspendedPending.value) {
          // 以前这里静默 return，用户无法判断消息是否发出
          ElMessage.warning(
            suspension.autoRunning.value
              ? '上一轮还在后台执行，请稍候再发送'
              : '请先处理待确认的操作，处理完成后才能排队发送',
          )
          return
        }
        queued.value = enqueue(queued.value, snapshot, snapshot.text)
        clearComposer()
      }
      return
    }
    if (suspension.hasSuspendedPending.value) {
      ElMessage.warning(
        suspension.autoRunning.value
          ? '上一轮还在后台执行，请稍候…'
          : '请先处理待确认的操作（批准或拒绝后自动继续）',
      )
      return
    }
    clearComposer()
    return runTurn(snapshot, options)
  }

  /**
   * 外部触发发送（终端失败自动分析等）：不改写输入框/草稿与附件，
   * 按当前工作区走同一轮次链路；toolMode 可显式覆盖（失败分析用 auto 以便调工具修复）。
   */
  async function sendText(text, options = {}) {
    typewriter.flush()
    const value = String(text || '').trim()
    if (!value) return false
    if (attachments.uploadingAttachments.value) {
      ElMessage.warning('附件还在上传，请稍候再发送')
      return false
    }
    if (suspension.hasSuspendedPending.value) {
      ElMessage.warning(
        suspension.autoRunning.value
          ? '上一轮还在后台执行，请稍候…'
          : '请先处理待确认的操作（批准或拒绝后自动继续）',
      )
      return false
    }
    if (loading.value) {
      ElMessage.warning('当前会话正在生成，请稍候再试')
      return false
    }
    const modeOverride =
      options.toolMode === 'auto' ||
      options.toolMode === 'knowledge' ||
      options.toolMode === 'web' ||
      options.toolMode === 'none'
        ? options.toolMode
        : baseEffectiveMode()
    const snapshot = {
      text: value,
      conversationId: activeId.value ?? null,
      imageDataUrls: [],
      attachmentIds: [],
      fileMeta: [],
      imageAttachments: [],
      fileAttachments: [],
      quotePayload: null,
      effectiveMode: modeOverride,
      kbScope: null,
      templateId: templateId.value || null,
      projectDir: projectDir?.value || null,
    }
    void Promise.resolve(runTurn(snapshot)).catch(() => {})
    return true
  }

  /** 队列排空入口：只由 ChatView 在「空闲 + 无挂起 + 会话匹配」时调用。 */
  function sendQueued(snapshot) {
    if (loading.value) return
    return runTurn(snapshot)
  }

  function removeQueued(index) {
    const item = queued.value[index] || null
    queued.value = removeAt(queued.value, index)
    return item
  }

  /** 撤销移除：按原下标把条目插回队列（保持各会话 FIFO 顺序） */
  function insertQueued(index, item) {
    if (!item) return
    queued.value = insertAt(queued.value, index, item)
  }

  async function runTurn(snapshot, options = {}) {
    // 本轮发送的文本记入输入历史（空输入框按 ↑ 可调出；持久化在 localStorage）
    try {
      onSent?.(snapshot.text)
    } catch {
      // 历史记录失败不影响发送
    }
    // 捕获本轮所属会话的消息数组：后台跑完/失败时用户可能已切到别的会话，
    // 回滚必须落回发起会话自己的数组，而不是当前正在看的 messages.value
    const runMessages = messages.value
    if (!options.skipUserPush) {
      runMessages.push({
        role: 'user',
        content: snapshot.text,
        images: snapshot.imageDataUrls,
        files: snapshot.fileMeta,
        _localKey: nextLocalMsgKey(),
      })
    }
    runMessages.push({
      role: 'assistant',
      content: '',
      sources: [],
      tool_trace: [],
      permissions: [],
      todos: [],
      plan: [],
      planTotal: 0,
      planDone: 0,
      planCurrent: null,
      _sourcesOpen: false,
      _streaming: true,
      _localKey: nextLocalMsgKey(),
    })
    // 本轮归属的会话：新会话此时为 null，收到 session 事件后由 onSession 更新
    turn.conversationId = snapshot.conversationId
    turn.runId = null
    // 用响应式代理引用消息：typewriter 每帧增量更新 content 时能触发渲染
    turn.streamMsg = runMessages[runMessages.length - 1]
    // 本轮是否已被后端接受（收到 session 事件）：失败时据此决定回滚还是留痕
    turn.sessionReceived = false
    // 失败回滚快照（发送前已清空输入区）
    const rollbackImages = snapshot.imageAttachments
    const rollbackFiles = snapshot.fileAttachments
    typewriter.resetRound()
    loading.value = true
    setActivity('prepare', '正在理解问题…')
    turn.abortController = new AbortController()
    scrollFollow.value = true
    scrollToBottom(true)

    const payload = buildPayload(snapshot)
    try {
      // 包一层 onSession：标记本轮已被后端接受（失败回滚的判据）
      const handlers = suspension.buildStreamHandlers()
      const originOnSession = handlers.onSession
      if (originOnSession) {
        handlers.onSession = (data) => {
          turn.sessionReceived = true
          // 新会话创建后：排队中的 'new' 迁到真实 id（快照已发，改的是队列条目）
          if (snapshot.conversationId == null && data?.conversation_id != null) {
            snapshot.conversationId = data.conversation_id
            turn.conversationId = data.conversation_id
            queued.value = rekey(queued.value, 'new', data.conversation_id)
          }
          originOnSession(data)
        }
      }
      await streamAgentChat(payload, handlers, {
        signal: turn.abortController.signal,
      })
    } catch (error) {
      typewriter.flush()
      if (error.name === 'AbortError' || error.message === 'aborted') {
        // 用户主动停止生成：撤回本轮未完成的正文（与后端"不落半截回答"一致），
        // 早前轮次已确认的正文保留
        typewriter.drop()
        if (turn.streamMsg) {
          turn.streamMsg.content = turn.streamMsg.content || '（已停止生成）'
        }
      } else {
        const detail = error.message || '请求失败，请确认后端服务已启动'
        const sameView =
          queueKey(activeId.value) === queueKey(snapshot.conversationId)
        if (!turn.sessionReceived) {
          // HTTP 层就被拒（409 挂起/中断闸门、400、断网）：本轮没有落库，
          // 回滚刚 push 的消息与输入区快照，避免留下刷新即消失的"幽灵轮次"
          if (
            turn.streamMsg &&
            runMessages[runMessages.length - 1] === turn.streamMsg
          ) {
            const removed = options.skipUserPush ? 1 : 2
            runMessages.splice(runMessages.length - removed, removed)
          }
          turn.streamMsg = null
          if (sameView) {
            question.value = snapshot.text
            attachments.attachedImages.value.push(...rollbackImages)
            attachments.attachedFiles.value.push(...rollbackFiles)
            if (snapshot.quotePayload) quote.value = snapshot.quotePayload
          }
        } else if (turn.streamMsg) {
          // 保留已流出的正文（如有）；失败展示由错误卡片承担（按 code/status 分类）
          turn.streamMsg.error = {
            message: detail,
            code: error.code || '',
            status: Number(error.status) || 0,
            phase: error.phase || '',
          }
        } else {
          // HTTP 层失败（见上）：本轮已回滚，不写失败正文
        }
        ElMessage.error(detail)
        // 结构化错误码驱动恢复（后端 X-Zhiwen-Code；此前靠匹配中文文案，改文案即失效）
        if (
          sameView &&
          (error.code === 'pending_approval' || error.code === 'run_interrupted')
        ) {
          // 后端闸门：该会话还有挂起审批/中断未跑完 → 恢复卡片或提示条
          await suspension.restorePendingApproval(activeId.value)
        }
      }
    } finally {
      turn.abortController = null
      loading.value = false
      clearActivity()
      if (turn.streamMsg) turn.streamMsg._streaming = false
      // 收尾副作用只作用于发起本次运行的会话：后台跑完时不能刷新/滚动当前正看的会话
      const sameView = queueKey(activeId.value) === queueKey(snapshot.conversationId)
      await reloadSessions()
      if (sameView) {
        await reloadPrompt(snapshot.conversationId)
        scrollToBottom()
      }
    }
  }

  return {
    send,
    sendText,
    stop,
    regenerateLast,
    ask,
    queued,
    sendQueued,
    removeQueued,
    insertQueued,
  }
}

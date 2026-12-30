/** 悬浮快捷卡的 resume 请求体构造：纯函数（Node 可测）。 */

/** 审批 / 计划：一次性允许或拒绝整批。 */
export function approvalResumeBody(conversationId, waiting, approve, reason = '') {
  const decisions = (waiting?.ops || []).map((op) => ({
    call_id: op.call_id,
    approve: !!approve,
    reason: reason || '',
    remember_session: false,
    remember_workspace: false,
  }))
  const plan = waiting?.plan
    ? { approved: !!approve, steps: [], reason: reason || '' }
    : null
  return { conversation_id: conversationId, decisions, plan, answers: [] }
}

/**
 * 问题回答：answers 形状与 QuestionCard 一致
 * [{call_id, items: [{index, selected, other, skipped}]}]
 */
export function questionResumeBody(conversationId, answers) {
  return { conversation_id: conversationId, decisions: [], plan: null, answers }
}

/** 由每题的选择态（{selected, other, skipped}）构造 AgentAnswer.items。 */
export function buildAnswerItems(questions, states = {}) {
  return (questions || []).map((question, index) => {
    const state = states[index] || {}
    return {
      index,
      selected: Array.isArray(state.selected) ? [...state.selected] : [],
      other: state.other || '',
      skipped: !!state.skipped,
    }
  })
}

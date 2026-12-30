<template>
  <el-popover
    v-model:visible="visible"
    :disabled="!clickable"
    trigger="click"
    placement="right-start"
    :width="330"
    popper-class="session-status-pop"
  >
    <template #reference>
      <span
        v-if="dot && clickable"
        class="session-status-anchor"
        @click.stop="onDotClick"
      >
        <button
          ref="triggerRef"
          type="button"
          class="session-status-dot-btn"
          :aria-label="dotAriaLabel"
          aria-haspopup="dialog"
          :aria-expanded="visible ? 'true' : 'false'"
          title="查看并处理待确认操作"
          @mouseenter="onDotEnter"
          @mouseleave="onDotLeave"
          @keydown.esc.stop="closeCard"
        >
          <span class="session-status-dot" :class="`st-${dot.key}`" aria-hidden="true"></span>
        </button>
      </span>
      <span
        v-else-if="dot"
        class="session-status-dot"
        :class="`st-${dot.key}`"
        :aria-label="dot.label"
        role="img"
      ></span>
    </template>

    <div
      v-if="clickable"
      class="ss-card"
      tabindex="-1"
      @mouseenter="onCardEnter"
      @mouseleave="onCardLeave"
      @keydown.esc.stop="onCardEscape"
    >
      <div class="ss-head">
        <span class="ss-title">{{ session.title }}</span>
        <span class="ss-tag">{{ dot?.label }}</span>
      </div>

      <div v-if="!waiting" class="ss-empty">
        <span v-if="hydrating">正在读取挂起内容…</span>
        <span v-else>挂起内容已失效，请打开会话查看。</span>
      </div>

      <template v-else>
        <div v-if="(waiting.ops || []).length" class="ss-section">
          <div class="ss-section-title">待确认操作</div>
          <div v-for="(op, i) in waiting.ops" :key="op.call_id || i" class="ss-op">
            <span class="ss-op-name">{{ op.name || '操作' }}</span>
            <span class="ss-op-summary">{{ op.summary }}</span>
            <span v-if="op.risk === 'high'" class="ss-risk">高风险</span>
          </div>
          <div class="ss-actions">
            <el-button size="small" type="primary" :loading="submitting" @click="decide(true)">
              全部允许
            </el-button>
            <el-button size="small" :loading="submitting" @click="decide(false)">
              全部拒绝
            </el-button>
          </div>
        </div>

        <div v-if="waiting.plan" class="ss-section">
          <div class="ss-section-title">执行计划</div>
          <div class="ss-plan-summary">{{ waiting.plan.summary || '模型提交了执行计划' }}</div>
          <ol class="ss-steps">
            <li v-for="(step, i) in waiting.plan.steps || []" :key="i">{{ step }}</li>
          </ol>
          <div class="ss-actions">
            <el-button size="small" type="primary" :loading="submitting" @click="decide(true)">
              确认执行
            </el-button>
            <el-button size="small" :loading="submitting" @click="decide(false)">
              取消计划
            </el-button>
          </div>
        </div>

        <div v-if="(waiting.questions || []).length" class="ss-section">
          <div class="ss-section-title">等待你的回答</div>
          <div
            v-for="(group, gi) in waiting.questions"
            :key="group.call_id || gi"
            class="ss-group"
          >
            <div
              v-for="(q, qi) in group.questions || []"
              :key="qi"
              class="ss-question"
            >
              <div class="ss-q-head">
                <span v-if="q.header" class="ss-q-tag">{{ q.header }}</span>
                <span class="ss-q-text">{{ q.question }}</span>
                <span class="ss-q-mode">{{ q.multi_select ? '可多选' : '单选' }}</span>
              </div>
              <div class="ss-options">
                <button
                  v-for="(opt, oi) in q.options || []"
                  :key="oi"
                  type="button"
                  class="ss-option"
                  :class="{ active: isSelected(gi, qi, opt.label) }"
                  @click="toggleOption(gi, qi, q, opt.label)"
                >
                  {{ opt.label }}
                </button>
                <button
                  type="button"
                  class="ss-option ss-skip"
                  :class="{ active: qState[gi]?.[qi]?.skipped }"
                  @click="toggleSkip(gi, qi)"
                >
                  跳过
                </button>
              </div>
              <el-input
                v-model="qState[gi][qi].other"
                size="small"
                class="ss-other"
                :placeholder="ghostPlaceholder(q)"
                @input="onOtherInput(gi, qi)"
              />
            </div>
          </div>
          <div class="ss-actions">
            <el-button size="small" type="primary" :loading="submitting" @click="submitQuestions">
              提交回答
            </el-button>
          </div>
        </div>

        <div class="ss-foot">也可以打开会话处理；提交后本卡自动关闭。</div>
      </template>
    </div>
  </el-popover>
</template>

<script setup>
/**
 * 侧栏会话状态点 + 非当前会话的挂起快捷卡（审批 / 计划 / 提问）。
 * 提交走 /agent/resume；客户端断流不中止生成（方案 A），状态灯由轮询校准。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'

import { getPendingApproval, resumeAgentChat } from '../../api/agent.js'
import {
  approvalResumeBody,
  buildAnswerItems,
  questionResumeBody,
} from '../../utils/resumePayload.js'

const props = defineProps({
  session: { type: Object, required: true },
  dot: { type: Object, default: null },
  status: { type: Object, default: null },
  active: { type: Boolean, default: false },
})

const emit = defineEmits(['submitted', 'refresh'])

const visible = ref(false)
const triggerRef = ref(null)
const waiting = ref(null)
const hydrating = ref(false)
const submitting = ref(false)
const qState = ref([])

const clickable = computed(
  () => !!props.dot && props.dot.state === 'waiting' && !props.active,
)

const dotAriaLabel = computed(() => {
  if (!props.dot) return ''
  return clickable.value
    ? `${props.dot.label}，查看并处理待确认操作`
    : props.dot.label
})

// 交互：点击/键盘（原生 button 的 Enter/Space 触发 click）走 el-popover 的
// click 触发器；鼠标悬停仍保留 260ms 延时展开，移入卡片不关闭
const HOVER_OPEN_MS = 260
const HOVER_CLOSE_MS = 120
let openTimer = null
let closeTimer = null
let keyboardOpen = false

function clearTimers() {
  if (openTimer) {
    clearTimeout(openTimer)
    openTimer = null
  }
  if (closeTimer) {
    clearTimeout(closeTimer)
    closeTimer = null
  }
}

function onDotEnter() {
  if (!clickable.value) return
  clearTimers()
  openTimer = setTimeout(() => {
    openTimer = null
    visible.value = true
  }, HOVER_OPEN_MS)
}

function scheduleClose() {
  if (openTimer) {
    clearTimeout(openTimer)
    openTimer = null
  }
  if (closeTimer) clearTimeout(closeTimer)
  closeTimer = setTimeout(() => {
    closeTimer = null
    visible.value = false
  }, HOVER_CLOSE_MS)
}

function onDotLeave() {
  scheduleClose()
}

function onCardEnter() {
  clearTimers()
}

function onCardLeave() {
  scheduleClose()
}

function onDotClick(event) {
  // 键盘激活（Enter/Space）的 click detail 为 0，展开后把焦点移进卡片
  keyboardOpen = event.detail === 0
  clearTimers()
}

function closeCard() {
  clearTimers()
  visible.value = false
}

function onCardEscape() {
  closeCard()
  nextTick(() => triggerRef.value?.focus())
}

function focusCardForKeyboard() {
  if (!keyboardOpen) return
  keyboardOpen = false
  const focus = () => {
    const card = document.querySelector('.session-status-pop .ss-card')
    if (card && !card.contains(document.activeElement)) card.focus()
  }
  nextTick(() => {
    focus()
    // 弹层内容可能晚一帧挂载：补一次短延时兜底
    setTimeout(focus, 30)
  })
}

function onWindowKeydown(event) {
  if (event.key === 'Escape' && visible.value) {
    const focusInPop = !!document.querySelector('.session-status-pop')?.contains(document.activeElement)
    closeCard()
    if (focusInPop) nextTick(() => triggerRef.value?.focus())
  }
}

watch(visible, (value) => {
  if (value) {
    hydrateIfNeeded()
    focusCardForKeyboard()
  } else {
    clearTimers()
  }
})

watch(clickable, (value) => {
  if (!value) closeCard()
})

watch(
  () => props.status?.waiting,
  (value) => {
    if (value) waiting.value = value
  },
  { immediate: true },
)

watch(waiting, (value) => {
  qState.value = (value?.questions || []).map((group) =>
    (group.questions || []).map(() => ({
      selected: [],
      other: '',
      skipped: false,
    })),
  )
})

async function hydrateIfNeeded() {
  if (!clickable.value || waiting.value) return
  hydrating.value = true
  try {
    const res = await getPendingApproval(props.session.id)
    if (res?.pending) {
      const ops = res.ops || []
      const plan = res.plan || null
      const questions = res.questions || []
      waiting.value = {
        kind: ops.length ? 'approval' : plan ? 'plan' : questions.length ? 'question' : '',
        created_at: res.created_at,
        ops,
        plan,
        questions,
      }
    } else {
      emit('refresh', props.session.id)
    }
  } catch {
    emit('refresh', props.session.id)
  } finally {
    hydrating.value = false
  }
}

function isSelected(gi, qi, label) {
  return !!qState.value[gi]?.[qi]?.selected?.includes(label)
}

function toggleOption(gi, qi, question, label) {
  const state = qState.value[gi]?.[qi]
  if (!state) return
  if (question.multi_select) {
    state.selected = state.selected.includes(label)
      ? state.selected.filter((item) => item !== label)
      : [...state.selected, label]
  } else {
    state.selected = state.selected[0] === label ? [] : [label]
  }
  state.skipped = false
}

function toggleSkip(gi, qi) {
  const state = qState.value[gi]?.[qi]
  if (!state) return
  state.skipped = !state.skipped
  if (state.skipped) {
    state.selected = []
    state.other = ''
  }
}

function onOtherInput(gi, qi) {
  const state = qState.value[gi]?.[qi]
  if (state && String(state.other || '').trim()) state.skipped = false
}

function ghostPlaceholder(question) {
  const first = question.options?.[0]?.label
  return first ? `也可以自己写，例如：${first}` : '输入你的想法，Enter 前点「提交回答」'
}

async function submitBody(body) {
  if (submitting.value) return
  submitting.value = true
  const controller = new AbortController()
  try {
    await resumeAgentChat(
      body,
      {
        onSession: () => {
          visible.value = false
          emit('submitted', props.session.id)
          // 方案 A：断流不中止生成；状态灯由轮询/本地标记校准
          controller.abort()
        },
        onDone: () => emit('refresh', props.session.id),
        onError: () => emit('refresh', props.session.id),
      },
      { signal: controller.signal },
    )
  } catch (error) {
    if (error?.name === 'AbortError' || error?.message === 'aborted') return
    ElMessage.warning(
      error?.code === 'no_pending'
        ? '该确认已在别处处理'
        : error?.message || '提交失败，请重试',
    )
    emit('refresh', props.session.id)
  } finally {
    submitting.value = false
  }
}

function decide(approve) {
  if (!waiting.value) return
  return submitBody(approvalResumeBody(props.session.id, waiting.value, approve))
}

function submitQuestions() {
  if (!waiting.value) return
  const answers = (waiting.value.questions || []).map((group, gi) => ({
    call_id: group.call_id,
    items: buildAnswerItems(
      group.questions,
      Object.fromEntries((qState.value[gi] || []).map((state, qi) => [qi, state])),
    ),
  }))
  return submitBody(questionResumeBody(props.session.id, answers))
}

onMounted(() => {
  window.addEventListener('keydown', onWindowKeydown)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onWindowKeydown)
  clearTimers()
})
</script>

<style>
/* popper 内容 teleport 到 body，必须用非 scoped 样式（前缀 ss- 防冲突） */
.session-status-pop.el-popover {
  padding: 12px;
}
.ss-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: 60vh;
  overflow-y: auto;
}
.ss-head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ss-title {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--font-sm, 13px);
  font-weight: 600;
  color: var(--text-1);
}
.ss-tag {
  flex: none;
  font-size: var(--font-xs, 12px);
  color: var(--warning-text);
}
.ss-empty,
.ss-foot {
  font-size: var(--font-xs, 12px);
  color: var(--text-3);
}
.ss-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border);
}
.ss-section-title {
  font-size: var(--font-xs, 12px);
  font-weight: 600;
  color: var(--text-2);
}
.ss-op {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: var(--font-xs, 12px);
}
.ss-op-name {
  flex: none;
  color: var(--text-1);
  font-weight: 600;
}
.ss-op-summary {
  flex: 1;
  min-width: 0;
  color: var(--text-2);
  word-break: break-all;
}
.ss-risk {
  flex: none;
  color: var(--danger-text);
}
.ss-actions {
  display: flex;
  gap: 8px;
}
.ss-plan-summary {
  font-size: var(--font-xs, 12px);
  color: var(--text-2);
}
.ss-steps {
  margin: 0;
  padding-left: 18px;
  font-size: var(--font-xs, 12px);
  color: var(--text-2);
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.ss-group {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.ss-question {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ss-q-head {
  display: flex;
  align-items: baseline;
  gap: 6px;
  font-size: var(--font-xs, 12px);
}
.ss-q-tag {
  flex: none;
  padding: 0 5px;
  border-radius: 4px;
  background: var(--primary-soft);
  color: var(--primary-text);
}
.ss-q-text {
  flex: 1;
  min-width: 0;
  color: var(--text-1);
}
.ss-q-mode {
  flex: none;
  color: var(--text-3);
}
.ss-options {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.ss-option {
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--bg-card-2, var(--bg-panel));
  color: var(--text-2);
  font-size: var(--font-xs, 12px);
  cursor: pointer;
}
.ss-option:hover {
  border-color: var(--primary);
  color: var(--primary-text);
}
.ss-option.active {
  border-color: var(--primary);
  background: var(--primary-soft);
  color: var(--primary-text);
}
.ss-skip {
  color: var(--text-3);
}
.ss-other {
  margin-top: 2px;
}

/* 状态点：右侧固定，颜色全部走主题令牌 */
.session-status-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
  margin-left: 6px;
  display: inline-block;
  background: var(--info);
}

/* 可操作状态点外层按钮：放大命中区，支持点击/键盘 Tab */
.session-status-anchor {
  flex: none;
  display: inline-flex;
  align-items: center;
  margin-left: -4px;
}

.session-status-dot-btn {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  margin: -6px 0;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: transparent;
  cursor: pointer;
}

.session-status-dot-btn .session-status-dot {
  margin-left: 0;
}

.session-status-dot-btn:hover {
  background: var(--bg-hover);
}

.session-status-dot-btn:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 1px;
}

.ss-card:focus {
  outline: none;
}

.ss-card:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: 2px;
  border-radius: var(--radius-sm, 6px);
}
.session-status-dot.st-running {
  background: var(--primary);
  animation: session-dot-pulse 1.2s ease-in-out infinite;
}
.session-status-dot.st-waiting-approval {
  background: var(--warning);
}
.session-status-dot.st-waiting-plan {
  background: var(--warning);
  box-shadow: 0 0 0 2px var(--warning-bg);
}
.session-status-dot.st-waiting-question {
  background: var(--accent);
}
.session-status-dot.st-completed {
  background: var(--success);
}
.session-status-dot.st-failed {
  background: var(--danger);
}
.session-status-dot.st-queued {
  background: var(--info);
}
@keyframes session-dot-pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.45;
    transform: scale(0.82);
  }
}
</style>

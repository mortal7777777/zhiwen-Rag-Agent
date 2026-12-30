<template>
  <div class="tool-trace">
    <template v-for="(t, i) in items" :key="i">
      <div
        v-if="t.kind === 'thinking'"
        class="think-block"
        :class="{ open: t._open, live: !t.done }"
      >
        <button
          type="button"
          class="think-head"
          :aria-expanded="t._open ? 'true' : 'false'"
          :title="t._open ? '收起思考过程' : '展开思考过程'"
          @click="t._open = !t._open"
        >
          <span class="think-badge"><el-icon :size="12"><MagicStick /></el-icon></span>
          <span class="think-title">{{ t.done ? '深度思考' : '深度思考中' }}</span>
          <span class="think-meta">{{ thinkMeta(t) }}</span>
          <span v-if="!t.done" class="think-pulse" aria-hidden="true" />
          <el-icon :size="12" class="arrow" :class="{ open: t._open }">
            <ArrowDown />
          </el-icon>
        </button>
        <div v-if="t._open" class="think-body" :class="{ live: !t.done }">{{ t.text }}</div>
      </div>
      <div v-else-if="t.kind === 'process'" class="think-block process">
        <button
          type="button"
          class="think-head"
          :aria-expanded="t._open ? 'true' : 'false'"
          title="展开/收起过程说明"
          @click="t._open = !t._open"
        >
          <span class="think-badge"><el-icon :size="12"><ChatDotRound /></el-icon></span>
          <span class="think-title">过程说明</span>
          <el-icon :size="12" class="arrow" :class="{ open: t._open }">
            <ArrowDown />
          </el-icon>
        </button>
        <div v-if="t._open" class="think-body process-body">{{ t.text }}</div>
      </div>
      <div v-else class="tool-item">
        <div
          class="tool-chip clickable"
          role="button"
          tabindex="0"
          :title="`查看 ${toolName(t.name)} 完整内容`"
          @click="emit('open-detail', t)"
          @keydown.enter.prevent="emit('open-detail', t)"
          @keydown.space.prevent="emit('open-detail', t)"
        >
          <el-icon :size="13"><component :is="toolIcon(t.name)" /></el-icon>
          <span class="tool-name">{{ toolName(t.name) }}</span>
          <span class="tool-summary">
            {{ t.summary || (t.arguments && (t.arguments.query || t.arguments.command)) || '执行中…' }}
          </span>
          <el-icon :size="12" class="tool-open-icon"><ArrowRight /></el-icon>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
/**
 * 工具调用轨迹 + 思考链时间线（从 ChatView 抽出，2026-10-09 物理拆分）。
 *
 * 纯展示：`items` 即 msg.tool_trace，逐项按 `kind === 'thinking'` 分支渲染
 * 思考块 / 工具 chip。思考块默认收起，点击头部展开全文（内部滚动，不截断）；
 * 展开态 `_open` **原地写回**条目对象（拆分前行为；父组件加载历史时会重置为
 * `_open: false`，见 ChatView 的消息归一化）。
 * 工具 chip 不再内联展开：点击 emit `open-detail`，由右侧会话面板渲染完整内容。
 *
 * 契约（勿改）：
 * - `toolIcon` 映射随组件走（原先也只有这里用）；`toolName` 由父组件注入
 *   （与 useStreamHandlers / PermissionCard 同一函数）；
 * - 类名 `.think-body.live` 被 useStreamHandlers 的思考链自动滚动
 *   （querySelectorAll）按 DOM 查询，跨组件边界复用，重命名会静默失效。
 */
import {
  ArrowDown,
  ArrowRight,
  ChatDotRound,
  Collection,
  Connection,
  MagicStick,
  Picture,
  Position,
  Reading,
} from '@element-plus/icons-vue'

defineProps({
  items: { type: Array, required: true },
  toolName: { type: Function, required: true },
})
const emit = defineEmits(['open-detail'])

/** 头部元信息：思考中显示实时字数；结束后再补耗时。 */
function thinkMeta(t) {
  const chars = (t.text || '').length
  if (!t.done) return `${chars} 字`
  return `${Math.max(1, Math.round(t.duration || 0))} 秒 · ${chars} 字`
}

function toolIcon(name) {
  if (name === 'web_search') return Position
  if (name === 'image_to_text') return Picture
  if (name === 'skill_view') return Reading
  if (name && name.startsWith('mcp_')) return Connection
  return Collection
}
</script>

<style scoped>
/* 思考链时间线（原始思考，仅展示；设置页开关控制，默认关闭）。
   整行占位：collapsed 头部是整行可点的卡片头，不与工具 chip 挤同一行。 */
.think-block {
  flex: 0 0 100%;
  width: 100%;
  margin: 2px 0;
}

.think-head {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 5px 8px;
  border: 0;
  border-radius: var(--radius-md);
  background: transparent;
  color: var(--text-2);
  font-size: var(--font-sm);
  line-height: 1.4;
  text-align: left;
  cursor: pointer;
  user-select: none;
}

.think-head:hover,
.think-head:focus-visible,
.think-block.open .think-head {
  background: var(--bg-hover);
  outline: none;
}

.think-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 20px;
  height: 20px;
  border: 1px solid var(--plan-border);
  border-radius: 6px;
  background: var(--plan-bg);
  color: var(--primary-text);
}

.think-title {
  font-weight: 500;
}

.think-meta {
  color: var(--text-3);
  font-size: var(--font-xs);
  font-variant-numeric: tabular-nums;
}

.think-pulse {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--primary);
  animation: think-pulse 1.2s ease-in-out infinite;
}

@keyframes think-pulse {
  0%,
  100% {
    opacity: 0.25;
    transform: scale(0.8);
  }
  50% {
    opacity: 1;
    transform: scale(1);
  }
}

.think-head .arrow {
  margin-left: auto;
  color: var(--text-3);
  transition: transform 0.2s;
}

.think-head .arrow.open {
  transform: rotate(180deg);
}

.think-body {
  margin: 2px 0 8px;
  padding: 10px 14px;
  border: 1px solid var(--plan-border);
  border-radius: var(--radius-md);
  background: var(--plan-bg);
  color: var(--text-2);
  font-size: var(--font-xs);
  line-height: 1.75;
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 420px;
  overflow-y: auto;
}

/* 工具轮过渡说明：从正文撤回后归档到这里，默认展开但限高 */
.process-body {
  max-height: 160px;
  border-color: var(--border);
  background: var(--bg-hover);
}

/* 工具轨迹 */
.tool-trace {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.tool-item {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.tool-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: var(--radius-pill);
  background: var(--bg-card-2);
  border: 1px solid var(--border);
  color: var(--text-2);
  font-size: var(--font-xs);
}

.tool-chip.clickable {
  cursor: pointer;
}

.tool-chip.clickable:hover,
.tool-chip.clickable:focus-visible {
  border-color: var(--primary);
  color: var(--primary-text);
  outline: none;
}

.tool-open-icon {
  color: var(--text-3);
}

.tool-chip .el-icon {
  color: var(--primary-text);
}

.tool-name {
  font-weight: 600;
}

.tool-summary {
  color: var(--text-3);
  max-width: 320px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>

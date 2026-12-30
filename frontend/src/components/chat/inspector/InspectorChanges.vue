<template>
  <div class="inspector-stack">
    <div v-if="!changes.length" class="inspector-empty">
      本会话还没有文件变更（写入 / 编辑 / 删除文件后出现在这里）
    </div>

    <article
      v-for="change in changes"
      :key="change.key"
      class="ichg-card"
      @contextmenu.prevent.stop="openChangeMenu($event, change)"
    >
      <header
        class="ichg-head"
        role="button"
        tabindex="0"
        @click="toggle(change.key)"
        @keydown.enter.prevent="toggle(change.key)"
      >
        <el-tag size="small" effect="plain" :type="tagType(change.action)">
          {{ actionLabel(change.action) }}
        </el-tag>
        <span class="ichg-path" :title="change.path">{{ change.path }}</span>
        <span class="ichg-turn">第 {{ change.turn }} 轮</span>
        <span v-if="change.chars" class="ichg-chars">+{{ change.chars }}</span>
        <el-icon class="itool-chev" :class="{ open: expandedKey === change.key }" :size="12">
          <ArrowDown />
        </el-icon>
      </header>

      <div v-if="expandedKey === change.key" class="ichg-detail">
        <div class="ichg-actions">
          <el-button
            size="small"
            type="danger"
            plain
            :loading="undoingKey === change.key"
            :disabled="!canUndo(change)"
            :title="undoTitle(change)"
            @click.stop="undoChange(change)"
          >
            {{ undoDone.has(change.key) ? '已撤销' : '撤销此改动' }}
          </el-button>
          <el-button
            v-if="desktop"
            size="small"
            plain
            :disabled="!workspace"
            :title="workspace ? `用系统默认编辑器打开 ${change.path}` : '未绑定工作区，无法定位文件'"
            @click.stop="openInEditor(change)"
          >
            在编辑器中打开
          </el-button>
          <span v-else class="ichg-hint">在编辑器中打开仅桌面端可用</span>
          <span v-if="!workspace" class="ichg-hint">未绑定工作区：撤销与打开编辑器不可用</span>
          <span v-else-if="change.undo && !change.undo.undoable" class="ichg-hint">
            {{ change.undo.reason }}
          </span>
        </div>

        <template v-if="change.action === 'edit' && activeDiff">
          <div v-if="activeDiff.skippedPrefix" class="ichg-skip">
            前 {{ activeDiff.skippedPrefix }} 行未变化
          </div>
          <div class="ichg-diff">
            <div
              v-for="(line, i) in numberedDiffLines"
              :key="i"
              :class="['ichg-line', line.type]"
            >
              <span class="ichg-no" aria-hidden="true">{{ line.oldLine }}</span>
              <span class="ichg-no" aria-hidden="true">{{ line.newLine }}</span>
              <span class="ichg-sign" aria-hidden="true">{{ line.sign }}</span>
              <span class="ichg-text">
                <span
                  v-for="(seg, si) in tokens(change, line.text)"
                  :key="si"
                  :class="seg.cls !== 'plain' ? `hl-${seg.cls}` : ''"
                >{{ seg.text }}</span>
              </span>
            </div>
          </div>
          <div v-if="activeDiff.skippedSuffix" class="ichg-skip">
            后 {{ activeDiff.skippedSuffix }} 行未变化
          </div>
          <div v-if="activeDiff.truncated" class="ichg-skip">diff 过长，已截断</div>
        </template>

        <template v-else-if="change.action === 'write'">
          <div v-if="writeLines.length" class="ichg-diff">
            <div v-for="(line, i) in writeLines" :key="i" class="ichg-line add">
              <span class="ichg-no" aria-hidden="true" />
              <span class="ichg-no" aria-hidden="true">{{ i + 1 }}</span>
              <span class="ichg-sign" aria-hidden="true">+</span>
              <span class="ichg-text">
                <span
                  v-for="(seg, si) in tokens(change, line)"
                  :key="si"
                  :class="seg.cls !== 'plain' ? `hl-${seg.cls}` : ''"
                >{{ seg.text }}</span>
              </span>
            </div>
          </div>
          <div v-else class="inspector-empty">轨迹未保留写入内容（可能已被截断）</div>
          <div v-if="writeTruncated" class="ichg-skip">内容过长，已截断</div>
        </template>

        <div v-else class="inspector-empty">该文件已删除，无内容可对比</div>
      </div>
    </article>
  </div>
</template>

<script setup>
/**
 * 变更页签：write/edit/delete 的逐次操作与行级 diff。
 * 2026-12-18：加「撤销此改动」（写回改动前内容，仅工作区内，需确认；无旧内容禁用并说明）、
 * 「在编辑器中打开」（桌面端受控 IPC，浏览器降级提示）与 diff 行语法着色。
 */
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { ArrowDown } from '@element-plus/icons-vue'
import {
  applyUndoTarget,
  buildChangeDiff,
  deriveChangeUndoTargets,
  deriveChanges,
  numberDiffLines,
} from '../../../composables/useInspectorModel'
import {
  deleteWorkspaceFile,
  readWorkspaceFile,
  writeWorkspaceFile,
} from '../../../api'
import { highlightLine, languageFromPath } from '../../../utils/codeHighlight.js'
import { desktopShell } from '../../../utils/desktopShell.js'
import { revealFile, openWorkspaceInEditor } from '../../../composables/useDesktopFiles.js'
import { baseName, copyText, joinDisplayPath, openContextMenu } from '../../../utils/contextMenu.js'

const props = defineProps({
  messages: { type: Array, default: () => [] },
  workspace: { type: String, default: '' },
})
const emit = defineEmits(['undone'])

// 时间顺序的改动 + 逐项撤销目标，展示时最近在前
const changes = computed(() => {
  const chrono = deriveChanges(props.messages)
  const targets = deriveChangeUndoTargets(chrono)
  return chrono
    .map((change, index) => ({ ...change, undo: targets[index] }))
    .reverse()
})
const expandedKey = ref(null)
const undoingKey = ref(null)
const undoDone = ref(new Set())
const desktop = !!desktopShell.available

const active = computed(
  () => changes.value.find((change) => change.key === expandedKey.value) || null,
)
const activeDiff = computed(() =>
  active.value?.action === 'edit'
    ? buildChangeDiff(active.value.oldText, active.value.newText)
    : null,
)
const numberedDiffLines = computed(() =>
  numberDiffLines(activeDiff.value?.lines || [], (activeDiff.value?.skippedPrefix || 0) + 1),
)
const writeLines = computed(() => {
  if (active.value?.action !== 'write') return []
  const lines = String(active.value.content || '').split('\n')
  return lines.slice(0, 80)
})
const writeTruncated = computed(() => {
  if (active.value?.action !== 'write') return false
  return String(active.value.content || '').split('\n').length > 80
})

/** 语法着色缓存（同文件/同行复用，避免每次渲染重算） */
const tokenCache = new Map()
function tokens(change, line) {
  const lang = languageFromPath(change.path)
  const key = `${change.key}:${lang}:${line}`
  if (tokenCache.has(key)) return tokenCache.get(key)
  const result = highlightLine(line, lang)
  if (tokenCache.size > 800) tokenCache.clear()
  tokenCache.set(key, result)
  return result
}

function toggle(key) {
  expandedKey.value = expandedKey.value === key ? null : key
}

function actionLabel(action) {
  return { write: '写入', edit: '编辑', delete: '删除' }[action] || action
}

function tagType(action) {
  if (action === 'delete') return 'danger'
  if (action === 'edit') return 'warning'
  return 'success'
}

function canUndo(change) {
  if (!props.workspace) return false
  if (undoDone.value.has(change.key) || undoingKey.value === change.key) return false
  return Boolean(change.undo?.undoable)
}

function undoTitle(change) {
  if (!props.workspace) return '未绑定工作区，无法定位文件'
  if (undoDone.value.has(change.key)) return '已撤销此改动'
  if (!change.undo?.undoable) return change.undo?.reason || '没有可用的改动前内容'
  if (change.undo.mode === 'reverse-edit') return `反向应用本次编辑，把 ${change.path} 恢复为改动前内容`
  if (change.undo.mode === 'delete') return `改动前 ${change.path} 不存在：撤销将删除该文件`
  return `把 ${change.path} 写回改动前内容`
}

async function undoChange(change) {
  if (!props.workspace) {
    ElMessage.warning('未绑定工作区，无法撤销改动')
    return
  }
  const target = change.undo
  if (!target?.undoable) {
    ElMessage.warning(target?.reason || '没有可用的改动前内容')
    return
  }
  try {
    await ElMessageBox.confirm(
      target.mode === 'delete'
        ? `改动前「${change.path}」不存在。撤销将删除当前工作区内的这个文件，确定继续？`
        : `将把工作区内的「${change.path}」写回本次改动前的内容（覆盖当前文件），确定撤销？`,
      '撤销改动',
      {
        type: 'warning',
        confirmButtonText: '撤销写入',
        cancelButtonText: '取消',
      },
    )
  } catch {
    return
  }
  undoingKey.value = change.key
  try {
    if (target.mode === 'delete') {
      await deleteWorkspaceFile(props.workspace, change.path)
    } else if (target.mode === 'reverse-edit') {
      const file = await readWorkspaceFile(props.workspace, change.path)
      if (!file?.exists) throw new Error('文件不存在，无法撤销编辑')
      const result = applyUndoTarget(file.content, target)
      if (!result.ok) throw new Error(result.error)
      await writeWorkspaceFile(props.workspace, change.path, result.content)
    } else {
      await writeWorkspaceFile(props.workspace, change.path, target.content)
    }
    const next = new Set(undoDone.value)
    next.add(change.key)
    undoDone.value = next
    ElMessage.success(`已撤销：${change.path}`)
    emit('undone', change)
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || error?.message || '撤销失败')
  } finally {
    undoingKey.value = null
  }
}

async function openInEditor(change) {
  if (!desktop) {
    ElMessage.info('在编辑器中打开仅桌面客户端可用')
    return
  }
  if (!props.workspace) {
    ElMessage.warning('未绑定工作区，无法定位文件')
    return
  }
  await openWorkspaceInEditor(props.workspace, change.path)
}

/** 文件变更右键菜单：复制文件名/路径、定位、编辑器打开、撤销 */
function openChangeMenu(event, change) {
  const workspace = String(props.workspace || '').trim()
  const fullPath = joinDisplayPath(workspace, change.path)
  const items = [
    {
      label: '复制文件名',
      action: () => copyText(baseName(change.path) || change.path, '已复制文件名'),
    },
    { label: '复制文件路径', action: () => copyText(fullPath, '已复制路径') },
  ]
  if (desktop) {
    items.push(
      { divider: true },
      {
        label: '在资源管理器中显示',
        disabled: !workspace,
        action: () => revealFile(change.path, workspace),
      },
      {
        label: '在编辑器中打开',
        disabled: !workspace,
        action: () => openInEditor(change),
      },
    )
  }
  if (canUndo(change)) {
    items.push(
      { divider: true },
      { label: '撤销此改动', danger: true, action: () => undoChange(change) },
    )
  }
  openContextMenu(event, items, { title: baseName(change.path) || change.path })
}
</script>

<style scoped>
.ichg-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding-bottom: 4px;
}

.ichg-hint {
  font-size: var(--font-2xs);
  color: var(--text-3);
}
</style>

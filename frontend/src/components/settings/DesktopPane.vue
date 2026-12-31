<template>
  <div class="settings-pane">
    <div class="pane-head">
      <div class="pane-title">应用设置</div>
      <div class="pane-sub">桌面客户端专属：版本与更新 · 启动与窗口 · 快捷键 · 通知 · 本机后端 / 远程连接</div>
    </div>

    <div v-if="!available" class="settings-section">
      <div class="provider-hint">这些设置只在桌面客户端内可用（浏览器访问时不可修改）。</div>
    </div>

    <template v-else>
      <div class="settings-section">
        <div class="settings-label">版本与更新</div>
        <div class="generic-form">
          <div class="generic-row">
            <span class="generic-label">当前版本</span>
            <span class="desktop-value">
              v{{ version }}
              <span v-if="!packaged" class="desktop-tag">开发模式</span>
            </span>
          </div>
          <div class="generic-row">
            <span class="generic-label">更新状态</span>
            <span :class="['desktop-value', 'update-status', 'is-' + update.status]">
              <span class="update-dot" aria-hidden="true"></span>
              {{ updateStatusText }}
            </span>
          </div>
          <div
            v-if="update.status === 'downloading' || update.status === 'downloaded'"
            class="update-progress"
          >
            <el-progress :percentage="update.progress" :stroke-width="6" :show-text="false" />
            <span>{{ update.progress }}%</span>
          </div>
          <div class="generic-row">
            <span class="generic-label">启动时检查更新</span>
            <el-switch
              :model-value="form.autoCheckUpdates"
              @change="(value) => apply({ autoCheckUpdates: value })"
            />
          </div>
        </div>
        <div class="provider-hint">{{ updateHint }}</div>
        <el-space wrap>
          <el-button size="small" :loading="updateBusy" :disabled="updateBusy" @click="checkUpdates">
            检查更新
          </el-button>
          <el-button size="small" @click="openUpdatePage">打开发布页</el-button>
          <el-button
            v-if="update.status === 'downloaded'"
            size="small"
            type="primary"
            @click="installUpdate"
          >
            重启并安装
          </el-button>
        </el-space>
      </div>

      <div class="settings-section">
        <div class="settings-label">启动与窗口</div>
        <div class="generic-form">
          <div class="generic-row">
            <span class="generic-label">开机自动启动</span>
            <el-switch
              :model-value="form.launchAtLogin"
              @change="(value) => apply({ launchAtLogin: value })"
            />
          </div>
          <div class="generic-row">
            <span class="generic-label">关闭窗口时收进托盘</span>
            <el-switch
              :model-value="form.minimizeToTray"
              @change="(value) => apply({ minimizeToTray: value })"
            />
          </div>
        </div>
      </div>

      <div class="settings-section">
        <div class="settings-label">快捷键</div>
        <div class="generic-form">
          <div class="generic-row">
            <span class="generic-label">全局快捷键（唤出 / 隐藏窗口）</span>
            <div class="desktop-inline hotkey-inline">
              <button
                ref="hotkeyCaptureEl"
                type="button"
                class="hotkey-capture"
                :class="{
                  capturing: hotkeyCapturing,
                  empty: !hotkeyDisplayKeys.length,
                  invalid: !!hotkeyError,
                }"
                :aria-label="
                  hotkeyCapturing
                    ? '正在录制全局快捷键，请按下组合键'
                    : '全局快捷键，点击后按下组合键'
                "
                :title="hotkeyDraft ? `已识别：${hotkeyDraft}（点击后可重新按下组合键）` : '点击后按下组合键'"
                @click="onHotkeyClick"
                @focus="onHotkeyFocus"
                @blur="onHotkeyBlur"
                @keydown="onHotkeyKeydown"
                @keyup="onHotkeyKeyup"
              >
                <span v-if="hotkeyDisplayKeys.length" class="shortcut-settings-keys hotkey-keys">
                  <template v-for="(key, idx) in hotkeyDisplayKeys" :key="`${key}-${idx}`">
                    <kbd>{{ key }}</kbd>
                    <span
                      v-if="idx < hotkeyDisplayKeys.length - 1"
                      class="shortcut-settings-plus"
                    >+</span>
                  </template>
                </span>
                <span v-else class="hotkey-placeholder">
                  {{ hotkeyCapturing ? '请按下组合键…' : '点击后按下组合键' }}
                </span>
              </button>
              <el-button size="small" :loading="hotkeySaving" @click="saveHotkey">保存</el-button>
              <el-button
                v-if="hotkeyDraft"
                size="small"
                text
                :disabled="hotkeySaving"
                @click="clearHotkeyDraft"
              >
                清空
              </el-button>
            </div>
          </div>
        </div>
        <div class="provider-hint">
          点击输入框后直接按下键盘组合键即可识别（需包含 Ctrl / Alt / ⌘ 之一，默认 Control+Alt+Z）；
          录制时 Esc 取消、Backspace / Delete 清空，留空保存表示不注册，被其他应用占用时会提示并恢复旧值。
        </div>
        <div
          v-if="hotkeyHint"
          class="hotkey-hint"
          :class="{ 'is-error': !!hotkeyError, 'is-recording': hotkeyCapturing && !hotkeyError }"
          role="status"
          aria-live="polite"
        >
          {{ hotkeyHint }}
        </div>
        <div class="shortcut-settings-grid desktop-shortcut-grid">
          <div
            v-for="group in shortcutGroups"
            :key="group.title"
            class="shortcut-settings-group"
          >
            <div class="shortcut-settings-group-title">{{ group.title }}</div>
            <div
              v-for="row in group.items"
              :key="row.desc"
              class="shortcut-settings-row"
            >
              <span class="shortcut-settings-keys">
                <template v-for="(key, idx) in row.keys" :key="idx">
                  <kbd>{{ key }}</kbd>
                  <span v-if="idx < row.keys.length - 1" class="shortcut-settings-plus">+</span>
                </template>
              </span>
              <span class="shortcut-settings-desc">{{ row.desc }}</span>
            </div>
          </div>
        </div>
        <div class="settings-tip">
          以上为对话页固定键位（按当前平台{{ shortcutPlatformLabel }}显示）。在对话页输入框外按
          <kbd>?</kbd> 或输入 <code>/help</code> 可随时唤出斜杠命令与快捷键速查卡。
        </div>
      </div>

      <div class="settings-section">
        <div class="settings-label">通知</div>
        <div class="generic-form">
          <div class="generic-row">
            <span class="generic-label">系统通知（回答完成 / 待确认）</span>
            <el-switch
              :model-value="form.notifications"
              @change="(value) => apply({ notifications: value })"
            />
          </div>
        </div>
        <div class="provider-hint">
          窗口未聚焦时发送系统通知：回答完成、待审批 / 计划确认 / 提问。点击通知会打开对应会话并定位待确认卡片；
          单一批次的普通审批与计划确认通知还带有「批准 / 拒绝」按钮，可直接在通知上完成决定
          （高危操作与混合批次只提示点击前往界面处理）。
        </div>
      </div>

      <div class="settings-section">
        <div class="settings-label">本机后端</div>
        <div class="generic-form">
          <div class="generic-row">
            <span class="generic-label">当前模式</span>
            <span class="desktop-value">
              {{ form.mode === 'remote' ? '远程服务器' : '本机后端' }}
              <span class="desktop-tag">{{ form.mode === 'remote' ? '连接远程后端' : '本机 / 自动复用' }}</span>
            </span>
          </div>
          <div v-if="form.mode !== 'remote'" class="generic-row">
            <span class="generic-label">项目根目录</span>
            <div class="desktop-inline wide">
              <el-input
                v-model="projectRootDraft"
                size="small"
                placeholder="例如 D:\work\rag_knowledge_base"
                spellcheck="false"
              />
              <el-button size="small" @click="saveProjectRoot">保存</el-button>
            </div>
          </div>
        </div>
        <div class="provider-hint">
          <template v-if="form.mode === 'remote'">
            远程服务器模式：主界面连接远程后端，本机项目根目录不生效；可在下方「连接设置」切换回本机模式或修改服务器地址。
          </template>
          <template v-else>
            打包版启动本机后端需要知道知问仓库位置（含 backend 目录）；开发模式自动使用仓库目录。
            <template v-if="effectiveRoot">当前生效：{{ effectiveRoot }}</template>
          </template>
        </div>
      </div>

      <div class="settings-section">
        <div class="settings-label">维护</div>
        <el-space wrap>
          <el-button size="small" @click="openConnectionSettings">连接设置…</el-button>
          <el-button size="small" @click="openLogs">打开日志目录</el-button>
        </el-space>
        <div class="provider-hint">
          连接设置可切换本机/远程后端与访问令牌；卸载请使用系统「应用与功能」里的知问条目。
        </div>
      </div>

      <div class="settings-save-row">
        <SettingsDefaultsButton :busy="resettingDefaults" @click="resetDefaults" />
      </div>
    </template>
  </div>
</template>

<script setup>
/**
 * 设置页 · 应用设置（仅桌面客户端生效）。
 * 配置由主进程持有（userData/config.json），经 window.zhiwenShell 读写；
 * 浏览器环境下显示提示，不引入任何 Electron 依赖。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import {
  SHORTCUT_GROUPS,
  detectShortcutPlatform,
  formatShortcutKeys,
  hotkeyFromKeyEvent,
  parseAccelerator,
} from '../../utils/shortcuts.js'

const shell = typeof window !== 'undefined' ? window.zhiwenShell : null
const available = !!(shell && typeof shell.getDesktopConfig === 'function')
const shortcutPlatform = detectShortcutPlatform()
const shortcutPlatformLabel =
  shortcutPlatform === 'mac' ? '（macOS）' : shortcutPlatform === 'win' ? '（Windows）' : ''

const version = ref('')
const packaged = ref(false)
const effectiveRoot = ref('')
const hotkeyDraft = ref('')
const hotkeyCaptureEl = ref(null)
const hotkeyCapturing = ref(false)
const hotkeyPendingKeys = ref([])
const hotkeyError = ref('')
const hotkeySaving = ref(false)
const projectRootDraft = ref('')
const checking = ref(false)
const form = reactive({
  mode: 'local',
  launchAtLogin: false,
  notifications: true,
  minimizeToTray: true,
  autoCheckUpdates: true,
  globalHotkey: '',
  projectRoot: '',
})

const shortcutGroups = computed(() =>
  SHORTCUT_GROUPS.map((group) => ({
    title: group.title,
    items: group.items.map((row) => ({
      desc: row.desc,
      keys: formatShortcutKeys(row.keys, shortcutPlatform),
    })),
  }))
)

const hotkeyDirty = computed(
  () => (hotkeyDraft.value || '').trim() !== (form.globalHotkey || '').trim()
)

// 录制中优先展示当前按住的修饰键；否则展示已识别的草稿组合键。
const hotkeyDisplayKeys = computed(() => {
  const tokens = hotkeyPendingKeys.value.length
    ? hotkeyPendingKeys.value
    : parseAccelerator(hotkeyDraft.value)
  return formatShortcutKeys(tokens, shortcutPlatform)
})

const hotkeyHint = computed(() => {
  if (hotkeyError.value) return hotkeyError.value
  if (hotkeyCapturing.value) {
    return hotkeyPendingKeys.value.length
      ? '继续按下主键完成录制（Esc 取消，Backspace 清空）'
      : '录制中：直接按下组合键（Esc 取消，Backspace 清空）'
  }
  if (hotkeyDirty.value) return '已识别新组合键，点击「保存」后生效'
  return ''
})

function resetHotkeyCapture() {
  hotkeyCapturing.value = false
  hotkeyPendingKeys.value = []
  hotkeyError.value = ''
}

function onHotkeyClick() {
  hotkeyError.value = ''
  hotkeyCapturing.value = true
  hotkeyCaptureEl.value?.focus()
}

function onHotkeyFocus() {
  hotkeyError.value = ''
  hotkeyCapturing.value = true
}

function onHotkeyBlur() {
  resetHotkeyCapture()
}

function onHotkeyKeydown(event) {
  const result = hotkeyFromKeyEvent(event, { platform: shortcutPlatform })
  if (result.type === 'ignore') return
  if (result.type === 'pending') {
    event.preventDefault()
    event.stopPropagation()
    hotkeyCapturing.value = true
    hotkeyPendingKeys.value = result.keys
    hotkeyError.value = ''
    return
  }
  if (result.type === 'commit') {
    event.preventDefault()
    event.stopPropagation()
    hotkeyDraft.value = result.accelerator
    hotkeyPendingKeys.value = []
    hotkeyError.value = ''
    hotkeyCapturing.value = false
    return
  }
  if (result.type === 'clear') {
    event.preventDefault()
    event.stopPropagation()
    hotkeyDraft.value = ''
    hotkeyPendingKeys.value = []
    hotkeyError.value = ''
    hotkeyCapturing.value = false
    return
  }
  if (result.type === 'cancel') {
    event.preventDefault()
    event.stopPropagation()
    hotkeyDraft.value = form.globalHotkey || ''
    resetHotkeyCapture()
    hotkeyCaptureEl.value?.blur()
    return
  }
  event.preventDefault()
  event.stopPropagation()
  hotkeyPendingKeys.value = []
  hotkeyError.value = result.reason || '不支持的按键组合'
}

function onHotkeyKeyup(event) {
  if (!hotkeyCapturing.value) return
  const result = hotkeyFromKeyEvent(event, { platform: shortcutPlatform })
  if (result.type === 'pending') {
    hotkeyPendingKeys.value = result.keys
  } else if (!result.keys || !result.keys.length) {
    hotkeyPendingKeys.value = []
  }
}

function clearHotkeyDraft() {
  hotkeyDraft.value = ''
  hotkeyError.value = ''
  hotkeyPendingKeys.value = []
}
const update = reactive({
  status: 'idle',
  currentVersion: '',
  version: '',
  progress: 0,
  message: '',
  checkedAt: 0,
})

const updateStatusText = computed(() => {
  switch (update.status) {
    case 'checking':
      return update.message || '正在检查…'
    case 'up-to-date':
      return `已是最新版本（v${update.currentVersion || version.value || '—'}）`
    case 'available':
      return update.message || `发现新版本${update.version ? ' v' + update.version : ''}`
    case 'downloading':
      return `正在下载${update.version ? ' v' + update.version : ''} · ${update.progress}%`
    case 'downloaded':
      return `v${update.version || ''} 已下载，重启后安装`
    case 'error':
      return update.message || '检查失败'
    default:
      return '尚未检查'
  }
})

const updateHint = computed(() => {
  if (!packaged.value) {
    return '开发模式不会执行真实更新；打包版会从 GitHub Releases 检查并后台下载，失败时查询发布页兜底。'
  }
  if (update.status === 'error') {
    return '自动更新失败时会查询 GitHub Releases 作为兜底；也可以直接打开发布页下载安装包。'
  }
  return '打包版从 GitHub Releases 检查新版本并后台下载；发现更新会提示下载进度，退出后自动安装。'
})

const updateBusy = computed(
  () =>
    checking.value ||
    update.status === 'checking' ||
    update.status === 'downloading'
)

function syncUpdateState(state) {
  if (!state || typeof state !== 'object') return
  if (state.status) update.status = String(state.status)
  if ('currentVersion' in state) update.currentVersion = state.currentVersion || ''
  if ('version' in state) update.version = state.version || ''
  if ('progress' in state) update.progress = Number(state.progress) || 0
  if ('message' in state) update.message = state.message || ''
  if ('checkedAt' in state) update.checkedAt = Number(state.checkedAt) || 0
}

async function load() {
  if (!available) return
  try {
    const res = await shell.getDesktopConfig()
    version.value = res?.version || ''
    packaged.value = !!res?.packaged
    effectiveRoot.value = res?.effectiveProjectRoot || ''
    Object.assign(form, res?.config || {})
    hotkeyDraft.value = form.globalHotkey || ''
    projectRootDraft.value = form.projectRoot || ''
    resetHotkeyCapture()
    const state = await shell.getUpdateState?.()
    if (state) syncUpdateState(state)
  } catch {
    ElMessage.error('读取桌面设置失败')
  }
}

async function apply(patch, { silent = false } = {}) {
  if (!available) return { ok: false, error: '仅桌面客户端可用' }
  try {
    const res = await shell.saveDesktopConfig(patch)
    if (!res || !res.ok) {
      const error = (res && res.error) || '保存失败'
      if (!silent) ElMessage.error(error)
      // 保存失败（如热键被占用）：主进程已恢复旧配置，仅把本次提交的字段回退到当前生效值
      if (patch && 'globalHotkey' in patch) hotkeyDraft.value = form.globalHotkey || ''
      if (patch && 'projectRoot' in patch) projectRootDraft.value = form.projectRoot || ''
      return { ok: false, error }
    }
    Object.assign(form, res.config || {})
    hotkeyDraft.value = form.globalHotkey || ''
    projectRootDraft.value = form.projectRoot || ''
    return { ok: true, error: '' }
  } catch {
    if (!silent) ElMessage.error('保存失败')
    return { ok: false, error: '保存失败' }
  }
}

async function saveHotkey() {
  if (!available || hotkeySaving.value) return
  hotkeySaving.value = true
  hotkeyError.value = ''
  try {
    const res = await apply({ globalHotkey: hotkeyDraft.value.trim() }, { silent: true })
    if (res.ok) {
      resetHotkeyCapture()
      ElMessage.success(hotkeyDraft.value ? '快捷键已保存' : '已取消全局快捷键')
    } else {
      hotkeyError.value = res.error || '保存失败'
      ElMessage.error(hotkeyError.value)
    }
  } finally {
    hotkeySaving.value = false
  }
}

async function saveProjectRoot() {
  const res = await apply({ projectRoot: projectRootDraft.value })
  if (res.ok) ElMessage.success('项目根目录已保存')
}

const resettingDefaults = ref(false)
async function resetDefaults() {
  if (!available || resettingDefaults.value) return
  try {
    await ElMessageBox.confirm(
      '将恢复应用设置为默认值：关闭开机自启、关闭窗口收进托盘、开启自动检查更新与通知、全局快捷键恢复默认、清空项目根目录覆盖。连接方式与访问令牌不受影响。确定继续吗？',
      '使用默认值',
      { type: 'warning', confirmButtonText: '恢复默认', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  resettingDefaults.value = true
  try {
    const res = await shell.resetDesktopConfig?.()
    if (!res || !res.ok) {
      ElMessage.error(res?.error || '恢复默认失败')
      return
    }
    Object.assign(form, res.config || {})
    hotkeyDraft.value = form.globalHotkey || ''
    projectRootDraft.value = form.projectRoot || ''
    resetHotkeyCapture()
    ElMessage.success('已恢复默认应用设置')
  } catch {
    ElMessage.error('恢复默认失败')
  } finally {
    resettingDefaults.value = false
  }
}

async function checkUpdates() {
  if (!available || checking.value) return
  checking.value = true
  try {
    const state = await shell.checkForUpdates?.()
    if (state) syncUpdateState(state)
  } catch {
    ElMessage.error('检查更新失败')
  } finally {
    checking.value = false
  }
}

function openUpdatePage() {
  shell?.openUpdatePage?.()
}

async function installUpdate() {
  try {
    const res = await shell?.installUpdate?.()
    if (res && res.ok === false) ElMessage.error(res.error || '无法安装更新')
  } catch {
    ElMessage.error('无法安装更新')
  }
}

function openConnectionSettings() {
  shell?.openConnectionSettings?.()
}

function openLogs() {
  shell?.openLogs?.()
}

let stopUpdateState = null
onMounted(async () => {
  await load()
  stopUpdateState = shell?.onUpdateState?.((state) => syncUpdateState(state)) || null
})
onBeforeUnmount(() => {
  if (stopUpdateState) stopUpdateState()
  stopUpdateState = null
})
</script>

<style scoped>
.desktop-value {
  color: var(--text-1);
  font-size: var(--font-sm);
}

.desktop-tag {
  margin-left: 8px;
  padding: 1px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  color: var(--text-3);
  font-size: var(--font-2xs);
}

.desktop-inline {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 260px;
}

.desktop-inline.wide {
  min-width: 420px;
}

.hotkey-inline {
  flex-wrap: wrap;
  align-items: center;
}

.hotkey-capture {
  display: inline-flex;
  align-items: center;
  flex: 1;
  min-width: 180px;
  min-height: 28px;
  padding: 2px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-xs);
  background: var(--bg-card-2);
  color: var(--text-1);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.hotkey-capture:hover {
  border-color: var(--primary);
}

.hotkey-capture:focus-visible,
.hotkey-capture.capturing {
  outline: none;
  border-color: var(--primary);
  box-shadow: 0 0 0 2px color-mix(in srgb, var(--primary) 24%, transparent);
}

.hotkey-capture.invalid {
  border-color: var(--danger);
}

.hotkey-capture.empty.capturing {
  border-style: dashed;
}

.hotkey-keys {
  flex-wrap: wrap;
}

.hotkey-placeholder {
  font-size: var(--font-xs);
  color: var(--text-3);
}

.hotkey-capture.capturing .hotkey-placeholder {
  color: var(--primary-text);
}

.hotkey-hint {
  margin-top: 6px;
  font-size: var(--font-xs);
  line-height: 1.6;
  color: var(--text-3);
}

.hotkey-hint.is-recording {
  color: var(--primary-text);
}

.hotkey-hint.is-error {
  color: var(--danger-text);
}

.desktop-shortcut-grid {
  margin-top: 14px;
}

.update-status {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.update-dot {
  width: 7px;
  height: 7px;
  flex-shrink: 0;
  border-radius: 50%;
  background: var(--text-3);
}

.update-status.is-checking .update-dot {
  background: var(--primary);
  animation: update-pulse 1.2s var(--ease-in-out) infinite;
}

.update-status.is-up-to-date .update-dot,
.update-status.is-downloaded .update-dot {
  background: var(--success);
}

.update-status.is-available .update-dot,
.update-status.is-downloading .update-dot {
  background: var(--warning);
}

.update-status.is-error .update-dot {
  background: var(--danger);
}

.update-progress {
  display: flex;
  align-items: center;
  gap: 10px;
  max-width: 380px;
  margin: 2px 0 6px;
}

.update-progress :deep(.el-progress) {
  flex: 1;
}

.update-progress span {
  flex-shrink: 0;
  font-size: var(--font-2xs);
  font-variant-numeric: tabular-nums;
  color: var(--text-3);
}

@keyframes update-pulse {
  0%,
  100% {
    opacity: 1;
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--primary) 40%, transparent);
  }
  50% {
    opacity: 0.65;
    box-shadow: 0 0 0 4px transparent;
  }
}
</style>

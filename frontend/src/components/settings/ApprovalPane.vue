<template>
  <div class="settings-pane">
    <div v-if="!embedded" class="pane-head">
      <div class="pane-title">审批与安全</div>
      <div class="pane-sub">敏感操作确认 · 命令白名单 · 沙箱与超时</div>
    </div>

    <div class="settings-section" data-subtab="approval">
      <div class="settings-label">人工确认</div>
      <div class="provider-hint">
        敏感操作（写文件 / 编辑 / 删除 / 执行命令）默认逐项弹卡请求批准；
        白名单命令与「本会话记住」过的命令自动放行。
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">严格档（工作区信任 + 文件隔离）</span>
          <el-switch v-model="toolsForm.permission_strict_mode" size="small" />
        </div>
      </div>
      <div class="provider-hint timeout-hint">
        默认关闭 = 日常档（类 Claude Code）：不要求工作区信任；只读文件工具可访问工作区外普通路径
        （密钥/凭据与 data_dir、meta_dir 等控制面仍硬拒绝）；工作区外普通文件可直接写入/编辑/删除
        （修改 Windows 系统目录仍弹一次确认，不自动记住）；
        auto 下只读系统诊断命令（systeminfo、wevtutil 查询、sc query、reg query、PowerShell 只读 cmdlet 等）
        可自动放行。开启 = 严格档：保留工作区信任门与文件工具隔离，工作区外路径一律拒绝。
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">权限模式</span>
          <el-select v-model="toolsForm.tool_permission_mode" size="small" class="generic-select">
            <el-option label="每次确认（manual）" value="manual" />
            <el-option label="自动（auto，推荐）" value="auto" />
            <el-option label="只读模式（readonly，硬只读）" value="readonly" />
            <el-option label="Bypass（高级，跳过确认）" value="bypass" />
          </el-select>
        </div>
        <div class="generic-row">
          <span class="generic-label">确认超时（秒）</span>
          <el-input-number
            v-model="toolsForm.permission_timeout"
            :min="0"
            :max="3600"
            :step="30"
            size="small"
          />
        </div>
        <div class="provider-hint timeout-hint">
          0 = 无限等待（交互式 TUI 推荐）；超时后服务端会自动拒绝该批操作并继续执行，
          客户端审批卡会提示「已超时自动处理」。
        </div>
        <div class="generic-row">
          <span class="generic-label">命令白名单</span>
          <TagListInput
            v-model="toolsForm.command_allowlist"
            :suggestions="ALLOWLIST_SUGGESTIONS"
            placeholder="回车添加一条命令"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">允许网页剪藏访问内网</span>
          <el-switch v-model="toolsForm.webclip_allow_private" size="small" />
        </div>
        <div class="provider-hint timeout-hint">
          默认关闭：知识库「导入网页」（服务端抓取 URL）与联网抓取会拒绝回环地址、
          链路本地/云元数据地址与内网私有地址；开启后只放开内网私有地址（RFC1918 / IPv6 ULA），
          回环与云元数据地址始终拒绝。本开关属于控制面设置，智能体不可修改；
          「粘贴网页」导入不发起服务端抓取，不受此限。
        </div>
        <div class="generic-row">
          <span class="generic-label">权限分类器（auto 辅助，默认开启）</span>
          <el-switch v-model="toolsForm.permission_classifier_enabled" size="small" />
        </div>
        <div class="provider-hint timeout-hint">
          默认开启。auto 模式下由分类器接管原本要请求确认的日常操作（日常档：受保护路径、
          对外副作用、系统目录/用户级持久化落点、未信任只读 MCP、其余 host 命令；严格档仅
          其余 host 命令），输出 allow / ask / deny。输入只含用户请求摘要、最近用户消息、
          项目记忆 AGENTS.md 节选、工具名与参数摘要（不含网页正文/工具输出/MCP 返回/密钥）；
          不可推翻硬边界、deny/ask 规则、高危命令、只读/计划模式与交互式 MCP；无结论/超时按
          询问处理；连续 3 次或累计 20 次未放行会让该会话暂停 auto 回退手动确认（批准被拦动作
          或切回 auto 恢复）。分类器模型在「模型 → 任务模型 → 权限分类器」设置，留空跟随主对话
          模型；分类器请求会发送给当前对话供应商（内容已外发）。
        </div>
      </div>
      <div class="provider-hint">
        权限模式说明：<b>每次确认（manual）</b>敏感操作逐项弹卡；<b>自动（auto，推荐）</b>
        日常档自动放行工作区内文件读写/删除（工作区外写入与删除弹一次确认）、只读命令与已记住的规则；
        严格档下需已信任工作区且文件锁定工作区；未知命令、高危操作仍需确认；
        <b>只读模式（readonly）</b>只允许只读/检索/计划流程类工具，
        写文件、执行命令、数据写入直接拒绝（不进审批卡）；<b>Bypass（高级）</b>跳过普通
        敏感操作确认——host 模式下等价于本机用户权限（可读写任意文件、访问任意服务），
        首次启用需强警告确认，高危命令（T3）与控制面/密钥路径仍不可绕过。
        审批卡「记住」仅有「本会话 / 本工作区（默认 30 天）」两种作用域，不再提供全局永久允许；
        旧命令白名单仍兼容读取，可在「设置 → 工具与审批 → 高级选项」查看与迁移（不合法/过宽条目会被跳过）。
      </div>
    </div>

    <div class="settings-section" data-subtab="approval">
      <div class="settings-label">命令执行环境</div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">执行超时（秒）</span>
          <el-input-number v-model="toolsForm.command_timeout" :min="5" :max="300" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">命令执行环境</span>
          <el-select v-model="toolsForm.command_sandbox" size="small" class="generic-select">
            <el-option label="本机子进程（默认）" value="subprocess" />
            <el-option label="Docker 沙箱" value="docker" />
          </el-select>
        </div>
        <div class="generic-row">
          <span class="generic-label">沙箱镜像</span>
          <el-input
            v-model="toolsForm.sandbox_image"
            placeholder="python:3.11-slim"
            size="small"
            class="generic-select"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">沙箱内工作目录只读</span>
          <el-switch v-model="toolsForm.sandbox_workspace_readonly" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">沙箱内命令免确认</span>
          <el-switch v-model="toolsForm.sandbox_auto_allow" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">Docker 容器模式</span>
          <el-select v-model="toolsForm.sandbox_container_mode" size="small" class="generic-select">
            <el-option label="单次容器（每次命令 docker run --rm）" value="ephemeral" />
            <el-option label="持久容器（按工作目录复用）" value="persistent" />
          </el-select>
        </div>
        <div class="generic-row">
          <span class="generic-label">持久容器空闲回收（分钟）</span>
          <el-input-number
            v-model="toolsForm.sandbox_container_idle_minutes"
            :min="0"
            :max="1440"
            size="small"
          />
          <span class="generic-hint">0 = 不自动回收（后端退出时清理）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">Docker 沙箱网络</span>
          <el-select v-model="toolsForm.sandbox_network" size="small" class="generic-select">
            <el-option label="无网络（--network=none，默认）" value="none" />
            <el-option label="出网代理（协作式，非硬边界）" value="proxy" />
          </el-select>
        </div>
        <div class="generic-row">
          <span class="generic-label">沙箱出网代理地址</span>
          <el-input
            v-model="toolsForm.sandbox_egress_proxy"
            placeholder="http://host.docker.internal:7890"
            size="small"
            class="generic-select"
          />
        </div>
      </div>
      <div class="provider-hint">
        “Docker 沙箱”把 bash 放进容器执行（仅覆盖 bash / command_tool，不覆盖文件工具、MCP、
        hooks 与后台任务；bash_background 在 docker 下直接报错）；“工作目录只读”开启后项目以只读挂载，
        写入发生在沙箱内存盘 /scratch。“沙箱内命令免确认”只在 --network=none 的 Docker 环境下生效：
        普通命令直接执行，高危命令（磁盘/系统目录/远程脚本等）仍会弹卡。
        “持久容器”按工作目录复用同一容器（命令间保留已装依赖与 /tmp，空闲超时自动回收，超时命令会终止容器）；
        “出网代理”改用 bridge 网络并注入 HTTP(S)_PROXY/ALL_PROXY 环境变量（协作式代理，进程可绕过，
        不是硬网络边界），开启后 auto 模式不再对 Docker 命令无条件放行。Docker 不可用或容器创建失败时
        直接返回错误，不会降级到本机执行。
      </div>
    </div>

    <div class="settings-section" data-subtab="approval">
      <div class="settings-label-row">
        <div class="settings-label">工具生命周期 Hooks</div>
        <span class="provider-flex"></span>
        <el-button size="small" :loading="hooksLoading" @click="loadHooks(false)">刷新</el-button>
        <el-button size="small" @click="addHook">添加 Hook</el-button>
        <el-button
          size="small"
          type="primary"
          plain
          :loading="hooksSaving"
          @click="persistHooks"
        >
          保存 Hooks
        </el-button>
      </div>
      <div class="provider-hint">
        在工具执行前后调用本机脚本：PreToolUse 返回 deny 可阻止执行，PostToolUse 的
        additional_context 会回填给模型。脚本从 stdin 读取
        {hook_event_name, tool_name, tool_input}，stdout 返回
        {decision: approve|deny|ignore, reason, additional_context}。
      </div>
      <div v-if="!hooks.length" class="provider-empty">
        还没有 Hook。适合做操作审计、敏感路径拦截或给工具结果补充上下文。
      </div>
      <div v-for="(h, i) in hooks" :key="i" class="hook-row">
        <el-input v-model="h.name" size="small" placeholder="名称（可选）" class="hook-name" />
        <el-input
          v-model="h.command"
          size="small"
          placeholder="命令，如 python D:\hooks\audit.py"
          class="hook-command"
        />
        <el-checkbox-group v-model="h.events" class="hook-events">
          <el-checkbox value="pre_tool_use">PreToolUse</el-checkbox>
          <el-checkbox value="post_tool_use">PostToolUse</el-checkbox>
        </el-checkbox-group>
        <el-input-number
          v-model="h.timeout"
          :min="1"
          :max="60"
          size="small"
          class="hook-timeout"
        />
        <el-button link type="danger" size="small" @click="hooks.splice(i, 1)">
          删除
        </el-button>
      </div>
      <div v-if="hooks.length" class="provider-hint">
        超时 1–60 秒；未勾选事件的 Hook 不会触发；命令为空的行保存时自动忽略，保存后立即生效。
      </div>
    </div>

    <div v-if="!embedded" class="settings-save-row">
      <el-button type="primary" :loading="toolsSaving" @click="saveToolsSettings">
        保存审批设置
      </el-button>
    </div>
  </div>
</template>

<script setup>
/**
 * 设置页 · 审批与安全面板（从 App.vue 抽出，2026-10-09 设置页拆分）。
 * 表单域与保存逻辑来自 useSettingsForm（App.vue provide，四页共用）。
 * ALLOWLIST_SUGGESTIONS 是展示数据，随面板走。
 * 工具生命周期 Hooks 走独立接口（app_meta 配置，不参与 toolsForm 表单键集合）。
 */
import { inject, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { listHooks, saveHooks } from '../../api'
import TagListInput from '../TagListInput.vue'

/** embedded=true：作为「工具与审批」页的子页签渲染时隐藏自带头部与保存按钮 */
defineProps({ embedded: { type: Boolean, default: false } })

const { toolsForm, toolsSaving, saveToolsSettings } = inject('settingsForm')

// 命令白名单的常用建议（点击即添加；回车也可自填任意命令）
// python/node/npm 等解释器命令永远不能靠白名单自动放行，不再作为建议
const ALLOWLIST_SUGGESTIONS = [
  'pytest',
  'git status',
  'git diff',
  'git log',
  'ls',
  'cat',
  'head',
  'tail',
  'grep',
  'wc',
  'tree',
]

// ---------------- 工具生命周期 Hooks ----------------

const hooks = ref([])
const hooksLoading = ref(false)
const hooksSaving = ref(false)

function normalizeHook(h) {
  const events = Array.isArray(h?.events)
    ? h.events.filter((e) => e === 'pre_tool_use' || e === 'post_tool_use')
    : []
  return {
    name: String(h?.name || ''),
    command: String(h?.command || ''),
    // 空事件 = 不触发；保持原样，避免保存时静默改成 PreToolUse
    events: events,
    timeout: Number(h?.timeout) || 15,
  }
}

async function loadHooks(notifyError = true) {
  hooksLoading.value = true
  try {
    const data = await listHooks()
    hooks.value = (data.hooks || []).map(normalizeHook)
  } catch (error) {
    if (notifyError) {
      ElMessage.error(error.response?.data?.detail || '读取 Hooks 失败')
    }
  } finally {
    hooksLoading.value = false
  }
}

function addHook() {
  hooks.value.push({ name: '', command: '', events: ['pre_tool_use'], timeout: 15 })
}

async function persistHooks() {
  const payload = hooks.value
    .filter((h) => String(h.command || '').trim())
    .map((h) => ({
      name: String(h.name || '').trim(),
      command: String(h.command || '').trim(),
      events: h.events || [],
      timeout: Number(h.timeout) || 15,
    }))
  hooksSaving.value = true
  try {
    const result = await saveHooks(payload)
    hooks.value = (result.hooks || []).map(normalizeHook)
    ElMessage.success(`已保存 ${hooks.value.length} 个 Hook，立即生效`)
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '保存 Hooks 失败')
  } finally {
    hooksSaving.value = false
  }
}

onMounted(() => loadHooks(false))
</script>

<style scoped>
.hook-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 0;
  border-bottom: 1px dashed var(--border);
}

.hook-name {
  width: 150px;
}

.hook-command {
  flex: 1 1 260px;
  min-width: 220px;
}

.hook-events {
  display: flex;
  gap: 2px;
}

.hook-timeout {
  width: 90px;
}
</style>

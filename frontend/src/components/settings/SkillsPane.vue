<template>
  <div class="settings-pane">
    <div class="pane-head">
      <div class="pane-title">技能</div>
      <div class="pane-sub">浏览本机 Skills，选择本助手要使用的能力</div>
    </div>

    <div
      v-if="agentPendingCount > 0"
      class="agent-banner"
      @click="switchSourceFilter('agent')"
    >
      <el-icon :size="14"><MagicStick /></el-icon>
      Agent 新建了 {{ agentPendingCount }} 个自创技能待启用，点击查看
    </div>

    <div class="skill-master">
      <div class="skill-master-text">
        <div class="skill-master-title">启用技能工具</div>
        <div class="skill-master-desc">
          Agent 会看到下方已启用技能的全量索引，并按名称用 skill_view 加载完整步骤
        </div>
      </div>
      <el-switch v-model="skillsEnabled" @change="saveSkillsEnabled" />
    </div>

    <SettingsSubnav
      v-model="activeSkillsTab"
      :tabs="skillTabs"
      storage-key="rag_skills_settings_tab"
      label="技能设置分组"
    />

    <div class="settings-section" v-show="activeSkillsTab === 'params'" data-subtab="params">
      <div class="settings-label">索引与加载参数</div>
      <el-form label-width="190px" size="small" class="skill-advanced-form">
          <el-form-item label="索引字符预算">
            <el-input-number
              v-model="toolsForm.skills_index_max_chars"
              :min="2000"
              :max="100000"
              :step="1000"
            />
            <span class="skill-advanced-hint">超出后按类目降 names-only，名称不隐藏</span>
          </el-form-item>
          <el-form-item label="全文返回上限（字符）">
            <el-input-number
              v-model="toolsForm.skills_full_view_max_chars"
              :min="4000"
              :max="200000"
              :step="1000"
            />
            <span class="skill-advanced-hint">超过此大小的技能返回章节目录</span>
          </el-form-item>
          <el-form-item label="重复查看去重">
            <el-switch v-model="toolsForm.skills_view_dedup" />
          </el-form-item>
          <el-form-item label="记录技能用量">
            <el-switch v-model="toolsForm.skills_usage_tracking" />
          </el-form-item>
          <el-form-item label="自创技能归档阈值（天）">
            <el-input-number
              v-model="toolsForm.skills_curator_stale_days"
              :min="7"
              :max="3650"
            />
          </el-form-item>
          <el-form-item label="技能命令沙箱">
            <el-switch v-model="toolsForm.skill_sandbox_enabled" />
            <span class="skill-advanced-hint">开启后可在技能页预览并执行 SKILL.md 中的命令，仍受命令白名单与超时限制</span>
          </el-form-item>
          <el-form-item>
            <el-button
              type="primary"
              size="small"
              :loading="toolsSaving"
              @click="saveToolsSettings"
            >
              保存参数
            </el-button>
            <SettingsDefaultsButton :busy="resettingDefaults" @click="resetSkillsDefaults" />
          </el-form-item>
        </el-form>
    </div>

    <div class="settings-section" v-show="activeSkillsTab === 'library'" data-subtab="library">
    <div class="skill-filter-row">
      <el-input
        v-model="skillQuery"
        placeholder="搜索技能（写作 / PDF / 调试 / 研究…）"
        clearable
        class="skill-search"
        @input="onSkillSearch"
      >
        <template #prefix>
          <el-icon><Search /></el-icon>
        </template>
      </el-input>
      <el-select
        v-model="skillGroupFilter"
        class="skill-group-select"
        placeholder="按功能筛选"
      >
        <el-option label="全部功能" value="all" />
        <el-option
          v-for="(label, key) in groupOptions"
          :key="key"
          :label="label"
          :value="key"
        />
      </el-select>
    </div>
    <div class="skill-source-filter">
      <span
        v-for="f in sourceFilters"
        :key="f.value"
        :class="['source-chip', { active: skillSourceFilter === f.value }]"
        @click="switchSourceFilter(f.value)"
      >
        {{ f.label }}
      </span>
    </div>

    <div class="skill-summary">
      <el-tag size="small" effect="plain" type="success">
        已启用 {{ enabledCount }}
      </el-tag>
      <span class="skill-summary-text">
        共 {{ skills.length + hiddenSkills.length }} 个可用技能
      </span>
    </div>

    <div v-if="skillsLoading" class="skills-loading" aria-label="加载技能列表">
      <el-skeleton :rows="5" animated />
    </div>
    <div v-else-if="!filteredSkills.length" class="skills-empty">没有匹配的技能</div>
    <div v-else class="skill-list">
      <div v-for="s in filteredSkills" :key="s.name" class="skill-item">
        <div class="skill-icon">
          <el-icon :size="16"><component :is="skillIcon(s)" /></el-icon>
        </div>
        <div class="skill-main">
          <div class="skill-head">
            <span class="skill-name">{{ s.name }}</span>
            <el-tag size="small" :type="sourceTagType(s.source)">{{ sourceLabel(s.source) }}</el-tag>
            <el-tag
              v-if="s.shared && isAgentSkill(s)"
              size="small"
              type="success"
              effect="plain"
            >
              已共享
            </el-tag>
            <span v-if="s.created_at" class="skill-date">{{ s.created_at }}</span>
            <el-tag v-if="s.group && s.group !== 'other'" size="small" type="info" effect="plain">
              {{ groupLabel(s.group) }}
            </el-tag>
          </div>
          <div class="skill-desc">{{ s.description }}</div>
        </div>
        <div class="skill-ops">
          <el-switch v-model="s.enabled" size="small" @change="persistSkills" />
          <el-button link size="small" @click="openSkillCommands(s)">命令</el-button>
          <template v-if="isAgentSkill(s)">
            <el-button link type="primary" size="small" @click="viewAgentSkill(s)">
              查看
            </el-button>
            <el-button link size="small" @click="shareAgentSkill(s)">
              {{ s.shared ? '取消共享' : '共享' }}
            </el-button>
            <el-button link type="danger" size="small" @click="deleteAgentSkill(s)">
              删除
            </el-button>
          </template>
          <el-tooltip :show-after="1000" content="从本助手移除（不影响其他 Agent 的文件）" placement="top" :hide-after="800">
            <el-button link type="info" size="small" class="skill-remove" @click="hideSkill(s)">
              <el-icon :size="13"><Hide /></el-icon>
            </el-button>
          </el-tooltip>
        </div>
      </div>
    </div>

    <div class="skill-footer">
      <el-button link type="primary" size="small" @click="handleResetSkills">
        恢复默认精选手集
      </el-button>
      <el-button link size="small" @click="refreshSkills">
        重新扫描本机技能
      </el-button>
    </div>
    </div>

    <div class="settings-section" v-show="activeSkillsTab === 'hidden'" data-subtab="hidden">
      <div v-if="!hiddenSkills.length" class="skills-empty">没有已移除的技能</div>
      <template v-else>
        <div class="hidden-head">
          <span class="settings-label">已从本助手移除</span>
          <span class="hidden-hint">只影响本助手，不会修改其他 Agent 的技能文件</span>
        </div>
        <div class="skill-list">
          <div v-for="s in hiddenSkills" :key="s.name" class="skill-item muted">
            <div class="skill-icon">
              <el-icon :size="16"><component :is="skillIcon(s)" /></el-icon>
            </div>
            <div class="skill-main">
              <div class="skill-head">
                <span class="skill-name">{{ s.name }}</span>
                <el-tag size="small" :type="sourceTagType(s.source)">{{ sourceLabel(s.source) }}</el-tag>
              </div>
              <div class="skill-desc">{{ s.description }}</div>
            </div>
            <div class="skill-ops">
              <el-button size="small" @click="restoreSkill(s)">恢复</el-button>
            </div>
          </div>
        </div>
      </template>
    </div>

    <!-- 自创技能内容预览：append-to-body 已传送至 body，不受面板 v-show 影响 -->
    <el-dialog v-model="agentPreviewVisible" title="自创技能内容" width="720px" append-to-body>
      <pre class="agent-preview">{{ agentPreviewContent }}</pre>
      <template #footer>
        <el-button size="small" @click="agentPreviewVisible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 技能命令预览 / 沙箱执行 -->
    <el-dialog
      v-model="skillCommandsVisible"
      :title="`技能命令 · ${skillCommandsName}`"
      width="640px"
      append-to-body
    >
      <div class="skill-command-hint">
        从 SKILL.md 代码块提取（最多 8 条）。运行需开启「工具 → 技能沙箱」且命令在白名单内；
        命令在临时目录执行，有超时限制。
      </div>
      <div v-if="skillCommandsLoading" class="skills-loading">读取中…</div>
      <div v-else-if="!skillCommands.length" class="skills-empty">
        该技能没有可提取的命令
      </div>
      <div v-else class="skill-command-list">
        <div v-for="(cmd, i) in skillCommands" :key="i" class="skill-command-item">
          <pre class="skill-command-code">{{ cmd }}</pre>
          <el-tooltip
            :disabled="sandboxEnabled"
            content="先在「工具 → 技能沙箱」开启"
            placement="top"
          >
            <span>
              <el-button
                size="small"
                :disabled="!sandboxEnabled"
                :loading="runningCommand === cmd"
                @click="runSkillCmd(cmd)"
              >
                运行
              </el-button>
            </span>
          </el-tooltip>
        </div>
      </div>
      <pre v-if="commandOutput" class="skill-command-output">{{ commandOutput }}</pre>
      <template #footer>
        <el-button size="small" @click="skillCommandsVisible = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
/**
 * 设置页 · 技能面板（从 App.vue 抽出，2026-10-09 设置页拆分）。
 * 全部状态与操作来自 useSkillsAdmin（App.vue provide）；
 * 自创技能预览对话框随本面板走（append-to-body 已传送，不受 v-show 影响）。
 */
import { computed, inject, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { Hide, MagicStick, Search, Setting } from '@element-plus/icons-vue'
import { getSkillCommands, runSkillCommand } from '../../api'
import SettingsSubnav from './SettingsSubnav.vue'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import { SKILLS_PAGE_KEYS } from '../../utils/settingsPageKeys.js'

const { toolsForm, toolsSaving, saveToolsSettings, resetToDefaults } = inject('settingsForm')
const resettingDefaults = ref(false)
async function resetSkillsDefaults() {
  if (resettingDefaults.value) return
  resettingDefaults.value = true
  try {
    const ok = await resetToDefaults(SKILLS_PAGE_KEYS, {
      message:
        '将清除「技能」页保存过的覆盖项（技能工具总开关、索引与加载参数、命令沙箱开关），恢复默认值（环境变量/.env 配置不受影响）。技能启用/隐藏选择请用技能库里的「恢复默认精选手集」。确定继续吗？',
      successText: '已恢复技能参数默认值',
    })
    if (ok) {
      skillsEnabled.value = true
      await refreshSkills()
    }
  } finally {
    resettingDefaults.value = false
  }
}

const {
  skills,
  hiddenSkills,
  skillsEnabled,
  skillQuery,
  skillSourceFilter,
  skillGroupFilter,
  skillsLoading,
  groupOptions,
  sourceFilters,
  enabledCount,
  filteredSkills,
  agentPreviewVisible,
  agentPreviewContent,
  agentPendingCount,
  // 回归修复（2026-11-19）：模板里 @change="persistSkills" / @click="refreshSkills"
  // 一直在用，但此前漏解构 → 技能开关与「刷新」按钮静默失效（渲染告警被淹没）
  persistSkills,
  refreshSkills,
  skillIcon,
  sourceLabel,
  sourceTagType,
  groupLabel,
  isAgentSkill,
  saveSkillsEnabled,
  onSkillSearch,
  switchSourceFilter,
  shareAgentSkill,
  deleteAgentSkill,
  viewAgentSkill,
  hideSkill,
  restoreSkill,
  handleResetSkills,
} = inject('settingsSkills')

/** 当前技能设置分组（记忆上次选择由 SettingsSubnav 负责） */
const activeSkillsTab = ref('library')

// ---------------- 技能命令（预览 / 沙箱执行） ----------------

const skillCommandsVisible = ref(false)
const skillCommandsName = ref('')
const skillCommands = ref([])
const skillCommandsLoading = ref(false)
const runningCommand = ref('')
const commandOutput = ref('')

const sandboxEnabled = computed(() => !!toolsForm.value?.skill_sandbox_enabled)

async function openSkillCommands(skill) {
  skillCommandsVisible.value = true
  skillCommandsName.value = skill.name
  skillCommands.value = []
  commandOutput.value = ''
  skillCommandsLoading.value = true
  try {
    const data = await getSkillCommands(skill.name)
    skillCommands.value = data.commands || []
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取技能命令失败')
  } finally {
    skillCommandsLoading.value = false
  }
}

async function runSkillCmd(command) {
  try {
    await ElMessageBox.confirm(
      `将在临时目录执行以下命令：\n${command}`,
      '运行技能命令',
      { type: 'warning', confirmButtonText: '运行', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  runningCommand.value = command
  commandOutput.value = ''
  try {
    const result = await runSkillCommand(skillCommandsName.value, command)
    if (result.ok) {
      commandOutput.value = `退出码 ${result.exit_code ?? 0}\n${result.output || '（无输出）'}`
      ElMessage.success('命令执行完成')
    } else {
      commandOutput.value = `未执行：${result.error || '未知错误'}`
      ElMessage.warning(result.error || '命令未执行')
    }
  } catch (error) {
    commandOutput.value = `执行失败：${error.response?.data?.detail || error.message}`
    ElMessage.error(error.response?.data?.detail || '命令执行失败')
  } finally {
    runningCommand.value = ''
  }
}

const skillTabs = computed(() => [
  {
    key: 'library',
    label: '技能库',
    icon: MagicStick,
    badge: enabledCount.value || '',
  },
  { key: 'params', label: '索引与加载', icon: Setting, badge: '' },
  {
    key: 'hidden',
    label: '已移除',
    icon: Hide,
    badge: hiddenSkills.value.length || '',
  },
])
</script>

<style scoped>
.skill-advanced-form :deep(.el-form-item) {
  margin-bottom: 10px;
}
.skill-advanced-hint {
  margin-left: 10px;
  color: var(--el-text-color-secondary);
  font-size: var(--font-xs);
}

.skill-command-hint {
  margin-bottom: 10px;
  color: var(--text-3);
  font-size: var(--font-xs);
  line-height: 1.6;
}

.skill-command-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.skill-command-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.skill-command-code {
  flex: 1;
  margin: 0;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--bg-hover, rgba(128, 128, 128, 0.08));
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-all;
}

.skill-command-output {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: var(--bg-hover, rgba(128, 128, 128, 0.08));
  font-family: var(--font-mono);
  font-size: var(--font-xs);
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 220px;
  overflow: auto;
}
</style>

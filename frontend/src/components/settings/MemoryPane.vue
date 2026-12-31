<template>
  <div class="settings-pane">
    <div class="pane-head">
      <div class="pane-title">认知与学习</div>
      <div class="pane-sub">认知库索引 · 学习记录与动作 · 技能消化 · 上下文窗口与检查点</div>
    </div>

    <SettingsSubnav
      v-model="activeTab"
      :tabs="memoryTabs"
      storage-key="rag_memory_settings_tab"
      label="认知与学习设置分组"
    />

    <!-- 学习与改进 -->
    <div v-show="activeTab === 'learn'" class="settings-section" data-subtab="learn">
      <div class="section-head">
        <span class="settings-label">学习开关</span>
        <span class="section-actions">
          <el-button size="small" :loading="loadingLearning" @click="loadLearning">刷新</el-button>
        </span>
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">认知库总开关</span>
          <el-switch v-model="toolsForm.cognition_enabled" size="small" />
          <span class="generic-hint">关闭后不注入认知索引、memory_read 返回说明，文件保留</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">学习写入总开关</span>
          <el-switch v-model="toolsForm.learning_enabled" size="small" />
          <span class="generic-hint">反馈/复盘/工具提议（跟随当前对话主模型，不单独配置模型）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">系统兜底复盘</span>
          <el-switch v-model="toolsForm.learning_review_enabled" size="small" />
          <span class="generic-hint">任务结束与会话空闲时按台账自动复盘</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">任务结束触发复盘</span>
          <el-switch v-model="toolsForm.learning_review_on_task_end" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">会话空闲触发复盘</span>
          <el-switch v-model="toolsForm.learning_review_on_session_idle" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">空闲分钟数</span>
          <el-input-number
            v-model="toolsForm.learning_review_idle_minutes"
            :min="5"
            :max="1440"
            size="small"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">最少新增消息</span>
          <el-input-number
            v-model="toolsForm.learning_review_min_new_messages"
            :min="1"
            :max="50"
            size="small"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">每日复盘上限</span>
          <el-input-number
            v-model="toolsForm.learning_review_max_per_day"
            :min="0"
            :max="500"
            size="small"
          />
          <span class="generic-hint">0=不限；只统计系统复盘，手动回顾不占上限</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">手动复盘冷却（分钟）</span>
          <el-input-number
            v-model="toolsForm.learning_manual_cooldown_minutes"
            :min="0"
            :max="1440"
            size="small"
          />
          <span class="generic-hint">0=不限；两次手动回顾的最短间隔</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">自动落盘/生效</span>
          <el-switch v-model="toolsForm.learning_auto_save_memory" size="small" />
          <span class="generic-hint">仍受晋升闸门约束（单次成功→经验/待确认；≥2 独立成功或正向反馈/显式确认才 active；外部原则默认待确认）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">技能自动启用</span>
          <el-switch v-model="toolsForm.learning_auto_enable_skills" size="small" />
          <span class="generic-hint">默认关闭；开启后仅正向反馈来源的新技能自动启用（仍过内容防护，含 URL/指令性文本转待确认；模型主动写入仍为草稿）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">笔记自动落盘</span>
          <el-switch v-model="toolsForm.learning_auto_save_knowledge" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">复核周期（天）</span>
          <el-input-number v-model="toolsForm.learning_review_days" :min="0" :max="3650" size="small" />
          <span class="generic-hint">事实/经验/方法到期标 stale；0=不自动</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">偏好复核周期（天）</span>
          <el-input-number
            v-model="toolsForm.learning_preference_review_days"
            :min="0"
            :max="3650"
            size="small"
          />
        </div>
        <div class="generic-row">
          <span class="generic-label">记录保留（天）</span>
          <el-input-number v-model="toolsForm.learning_retention_days" :min="0" :max="3650" size="small" />
          <span class="generic-hint">清理过期学习记录/动作/实践事件；可撤销动作保留</span>
        </div>
      </div>

      <div class="section-head">
        <span class="settings-label">学习记录与可撤销动作</span>
        <span class="section-actions">
          <el-input-number v-model="reviewConversationId" :min="1" size="small" placeholder="会话 ID" />
          <el-button size="small" :loading="reviewing" @click="runManualReview">立即回顾当前会话</el-button>
        </span>
      </div>
      <div v-if="learningOverview" class="memory-path">
        今日复盘 {{ learningOverview.review_count_today }} 次 · 待回答 {{ learningOverview.asked_count }} ·
        待处理 {{ learningOverview.pending_count }} · 运行中 {{ learningOverview.running_count }} ·
        待确认动作 {{ learningOverview.proposed_actions }}
        <template v-if="learningOverview.breaker?.paused_until">
          · 熔断暂停至 {{ learningOverview.breaker.paused_until }}
        </template>
      </div>
      <div class="section-head">
        <span class="settings-label">待确认动作（技能消化等，按来源/标题）</span>
        <span class="section-actions">
          <el-button
            size="small"
            :disabled="!selectedActionIds.length"
            :loading="bulkActionBusy"
            @click="bulkAction(true)"
          >应用所选</el-button>
          <el-button
            size="small"
            :disabled="!selectedActionIds.length"
            :loading="bulkActionBusy"
            @click="bulkAction(false)"
          >拒绝所选</el-button>
          <el-button size="small" :loading="loadingActions" @click="loadActions">刷新</el-button>
        </span>
      </div>
      <div v-if="!learningActions.length" class="settings-tip">暂无待确认动作。</div>
      <el-checkbox-group v-else v-model="selectedActionIds" class="learning-action-list">
        <div v-for="act in learningActions" :key="act.id" class="learning-action-row">
          <el-checkbox :value="act.id" />
          <span class="learning-action-type">{{ act.action_type }}</span>
          <el-tag size="small" effect="plain">{{ act.scope || 'global' }}</el-tag>
          <span class="learning-record-summary">{{ act.title || `#${act.id}` }}</span>
          <span class="memory-path">
            来源 {{ act.source_digest || '—' }} · 置信度
            {{ Number(act.confidence || 0).toFixed(2) }} · {{ formatDigestTime(act.created_at) }}
          </span>
        </div>
      </el-checkbox-group>
      <div v-if="!learningRecords.length" class="settings-tip">暂无学习记录。</div>
      <div v-for="rec in learningRecords" :key="rec.id" class="learning-record">
        <div class="learning-record-head">
          <el-tag size="small" effect="light">{{ rec.trigger }}</el-tag>
          <el-tag size="small" effect="light" type="info">{{ rec.status }}</el-tag>
          <span class="learning-record-id">#{{ rec.id }}</span>
          <span v-if="rec.summary" class="learning-record-summary">{{ rec.summary }}</span>
        </div>
        <div v-if="rec.last_error" class="settings-tip">错误：{{ rec.last_error }}</div>
        <div v-if="rec.question" class="settings-tip">
          追问：{{ rec.question }}
          <el-input v-model="answerDrafts[rec.id]" size="small" placeholder="仅用于学习记录，不进入对话上下文" />
          <el-button size="small" @click="submitAnswer(rec)">提交回答</el-button>
          <el-button size="small" @click="dismissRecord(rec)">跳过</el-button>
        </div>
        <div v-for="act in rec.actions || []" :key="act.id" class="learning-action-row">
          <span class="learning-action-type">{{ act.action_type }}</span>
          <el-tag size="small" effect="plain">{{ act.status }}</el-tag>
          <span v-if="act.target_id" class="memory-path">{{ act.target_id }}</span>
          <el-button v-if="act.status === 'proposed'" size="small" @click="applyAction(act)">应用</el-button>
          <el-button v-if="act.status === 'applied'" size="small" @click="revertAction(act)">撤销</el-button>
        </div>
        <div v-if="['pending', 'running', 'failed'].includes(rec.status)" class="section-actions">
          <el-button v-if="rec.status === 'failed'" size="small" @click="retryRecord(rec)">重试</el-button>
          <el-button size="small" @click="dismissRecord(rec)">忽略</el-button>
        </div>
      </div>

      <div class="section-head">
        <span class="settings-label">认识能力周报（只读，不自动改配置）</span>
        <el-button size="small" :loading="loadingReport" @click="loadReport">查看近 7 天</el-button>
      </div>
      <div v-if="report" class="settings-tip">
        运行 {{ report.runs }} 次 · 工具轮次均值 {{ report.tool_rounds?.avg_per_run }} ·
        失败率 {{ report.tool_rounds?.failure_rate }} · 返工率 {{ report.rework?.rework_rate }} ·
        主动读取率 {{ report.proactive_read?.read_rate }} · 注入→应用 {{ report.conversion?.inject_to_apply }} ·
        外部→已验证 {{ report.external_to_verified?.rate }} · stale 误用 {{ report.stale_misuse }}
        <ul v-if="(report.suggestions || []).length" class="learning-report-list">
          <li v-for="(s, i) in report.suggestions" :key="i">{{ s }}</li>
        </ul>
      </div>
    </div>

    <!-- 认知库 -->
    <div v-show="activeTab === 'cognition'" class="settings-section" data-subtab="cognition">
      <div class="section-head">
        <span class="settings-label">索引预算与语义兜底</span>
        <span class="section-actions">
          <el-button size="small" :loading="loadingCognition" @click="loadCognition">刷新</el-button>
          <el-button size="small" @click="rebuildIndex">重建索引</el-button>
        </span>
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">索引注入预算（字符）</span>
          <el-input-number
            v-model="toolsForm.cognition_index_max_chars"
            :min="2000"
            :max="30000"
            :step="500"
            size="small"
          />
          <span class="generic-hint">根索引 + 当前项目 + 用户 + 方法论合计；超出按优先级降级（默认 18000）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">语义兜底（默认关）</span>
          <el-switch v-model="toolsForm.cognition_semantic_fallback" size="small" />
          <span class="generic-hint">仅 memory_read 关键词 0 命中时启用（不用于每轮注入）</span>
        </div>
      </div>
      <div v-if="cognitionOverview" class="memory-path">
        节点 {{ cognitionOverview.total }} · active {{ cognitionOverview.by_status?.active || 0 }} ·
        stale {{ cognitionOverview.stale }} · 原则 {{ cognitionOverview.principles }} ·
        digest {{ cognitionOverview.digests?.total ?? 0 }} ·
        索引 {{ cognitionOverview.index?.root_chars }} + {{ cognitionOverview.index?.methods_chars }} /
        {{ cognitionOverview.index?.budget }} 字符
        <template v-if="cognitionOverview.index?.truncated">（已截断）</template>
      </div>
      <div v-if="(cognitionOverview?.errors || []).length" class="settings-tip">
        解析告警：{{ cognitionOverview.errors.map((e) => e.error || e).join('；') }}
      </div>
      <div class="section-head">
        <span class="settings-label">索引预览（只读）</span>
        <el-button size="small" @click="loadIndexPreview">刷新预览</el-button>
      </div>
      <div v-if="indexPreview" class="memory-path">
        根/项目 {{ indexPreview.root_chars }} 字符 · 方法论 {{ indexPreview.methods_chars }} 字符 ·
        预算 {{ indexPreview.budget }} · 版本 {{ indexPreview.version }}
        <template v-if="indexPreview.truncated">（已降级/截断）</template>
      </div>
      <el-input
        v-if="indexPreview"
        :model-value="indexPreview.root_text + '\n\n---\n\n' + indexPreview.methods_text"
        type="textarea"
        :rows="10"
        readonly
        class="memory-textarea"
      />
      <div class="section-head">
        <span class="settings-label">节点</span>
        <el-select v-model="nodeStatusFilter" size="small" placeholder="状态" @change="loadNodes">
          <el-option label="全部状态" value="" />
          <el-option label="active" value="active" />
          <el-option label="stale" value="stale" />
          <el-option label="archived" value="archived" />
          <el-option label="superseded" value="superseded" />
        </el-select>
      </div>
      <div v-for="node in nodes" :key="node.id" class="learning-record">
        <div class="learning-record-head">
          <el-tag size="small" effect="light">{{ node.type }}</el-tag>
          <el-tag size="small" effect="plain">{{ node.status }}</el-tag>
          <span class="learning-record-id">{{ node.id }}</span>
          <span class="learning-record-summary">{{ node.title }}</span>
          <span class="memory-path">{{ node.scope }} · {{ node.provenance }}</span>
        </div>
        <div class="settings-tip">{{ node.summary }}</div>
        <div class="section-actions">
          <el-button size="small" @click="openNode(node.id)">详情</el-button>
          <el-button v-if="node.status === 'stale'" size="small" @click="confirmNode(node)">确认复核</el-button>
        </div>
      </div>
      <div v-if="nodeDetail" class="learning-record">
        <div class="learning-record-head">
          <span class="learning-record-id">#{{ nodeDetail.id }}</span>
          <span class="learning-record-summary">{{ nodeDetail.title }}</span>
          <el-button size="small" @click="nodeDetail = null">关闭</el-button>
        </div>
        <div class="settings-tip">{{ nodeDetail.file }} · {{ nodeDetail.scope }} · {{ nodeDetail.status }}</div>
        <el-input v-model="nodeDetail.content" type="textarea" :rows="6" class="memory-textarea" />
        <div class="section-actions">
          <el-button size="small" type="primary" @click="saveNodeDetail">保存修改</el-button>
        </div>
      </div>
    </div>

    <!-- 技能方法 -->
    <div v-show="activeTab === 'methods'" class="settings-section" data-subtab="methods">
      <div class="section-head">
        <span class="settings-label">技能消化（主模型，后台）</span>
        <span class="section-actions">
          <el-button size="small" :loading="loadingDigests" @click="loadDigests()">刷新</el-button>
          <el-button
            size="small"
            :disabled="digestRunning || digestTriggering"
            :loading="digestTriggering && digestPendingMode === 'changed'"
            @click="runDigest('changed')"
          >
            增量消化（启用技能）
          </el-button>
          <el-button
            size="small"
            :disabled="digestRunning || digestTriggering"
            :loading="digestTriggering && digestPendingMode === 'all'"
            @click="runDigest('all')"
          >
            全量消化
          </el-button>
        </span>
      </div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">自动增量消化（默认关）</span>
          <el-switch v-model="toolsForm.learning_skill_digest_enabled" size="small" />
          <span class="generic-hint">开启后后台仅对启用且变更的技能增量消化；手动按钮不受此开关限制</span>
        </div>
      </div>

      <!-- 当前/最近一次消化任务：运行中自动轮询进度，结束后保留结果 -->
      <div v-if="digestRun" class="digest-job-card" :class="`is-${digestRunState}`">
        <div class="digest-job-head">
          <span class="digest-job-title">{{ digestModeLabel(digestRun.mode) }}</span>
          <el-tag size="small" effect="light" :type="digestRunTagType">{{ digestRunStateLabel }}</el-tag>
          <span class="digest-job-time">{{ digestRunElapsedText }}</span>
        </div>
        <el-progress
          v-if="Number(digestRun.total || 0) > 0"
          :percentage="digestRunPercent"
          :status="digestRunProgressStatus"
          :stroke-width="10"
        />
        <div class="digest-job-meta">
          <span>进度 {{ digestRun.done || 0 }} / {{ digestRun.total || 0 }}</span>
          <span v-if="digestRun.current" class="digest-job-current">当前：{{ digestRun.current }}</span>
          <span>写入 {{ digestRun.written || 0 }}</span>
          <span>跳过未变 {{ digestRun.skipped_unchanged || 0 }}</span>
          <span :class="{ 'digest-meta-bad': Number(digestRun.failed || 0) > 0 }">失败 {{ digestRun.failed || 0 }}</span>
          <span v-if="digestRun.new_principles">新建原则 {{ digestRun.new_principles }}</span>
          <span v-if="digestRun.new_principles_proposed">待确认原则 {{ digestRun.new_principles_proposed }}</span>
          <span v-if="digestRun.attached">挂接 {{ digestRun.attached }}</span>
          <span v-if="digestRun.archived">归档 {{ digestRun.archived }}</span>
        </div>
        <div class="digest-job-meta">
          <span v-if="digestRun.started_at">开始 {{ formatDigestTime(digestRun.started_at) }}</span>
          <span v-if="digestRun.finished_at">结束 {{ formatDigestTime(digestRun.finished_at) }}</span>
          <span v-if="digestRun.dry_run">预演（未写入）</span>
        </div>
        <div v-if="digestRun.error" class="digest-job-error">{{ digestRun.error }}</div>
      </div>

      <!-- 摘要健康：覆盖率、哈希过期、失败/归档提示 -->
      <div v-if="digests" class="digest-health" :class="`is-${digestHealth.level}`">
        <div class="digest-health-head">
          <span class="digest-health-title">摘要健康</span>
          <el-tag size="small" effect="plain" :type="digestHealth.tagType">{{ digestHealth.label }}</el-tag>
        </div>
        <div class="digest-health-grid">
          <span>有效摘要 <strong>{{ digestHealth.active }}</strong> / 总数 {{ digestHealth.total }}</span>
          <span>哈希匹配 <strong>{{ digestHealth.matched }}</strong></span>
          <span :class="{ 'digest-meta-bad': digestHealth.outdated > 0 }">
            需重新消化 <strong>{{ digestHealth.outdated }}</strong>
          </span>
          <span>已归档 <strong>{{ digestHealth.archived }}</strong></span>
          <span
            v-if="digestHealth.enabledTotal"
            :class="{ 'digest-meta-bad': digestHealth.missing > 0 }"
          >
            启用技能覆盖 <strong>{{ digestHealth.covered }} / {{ digestHealth.enabledTotal }}</strong>
          </span>
        </div>
        <div v-if="digestHealth.notes.length" class="digest-health-notes">
          <div v-for="(note, idx) in digestHealth.notes" :key="idx">· {{ note }}</div>
        </div>
      </div>

      <div v-if="digestFailedItems.length || (digestReport?.errors || []).length" class="digest-failures">
        <div class="digest-failures-title">
          最近一次失败 / 错误（{{ digestFailedItems.length + (digestReport?.errors?.length || 0) }}）
        </div>
        <div
          v-for="item in digestFailedItems"
          :key="`${item.origin || 'x'}-${item.name || 'x'}`"
          class="digest-failure-row"
        >
          <span class="digest-failure-name">{{ item.name }}</span>
          <span class="digest-failure-err">{{ item.error || '失败' }}</span>
        </div>
        <div v-for="(err, idx) in digestReport?.errors || []" :key="`err-${idx}`" class="digest-failure-row">
          · {{ err }}
        </div>
      </div>

      <div v-if="digestReport" class="settings-tip digest-last-tip">
        最近一次：{{ digestModeLabel(digestReport.mode) }}，{{ formatDigestTime(digestReport.started_at) }}
        <template v-if="digestReport.finished_at"> → {{ formatDigestTime(digestReport.finished_at) }}</template>
        ，候选 {{ digestReport.candidates || 0 }}，写入 {{ digestReport.written || 0 }}，跳过未变
        {{ digestReport.skipped_unchanged || 0 }}，低置信 {{ digestReport.skipped_low_confidence || 0 }}，失败
        {{ digestReport.failed || 0 }}，新建原则 {{ digestReport.new_principles || 0 }}（待确认
        {{ digestReport.new_principles_proposed || 0 }}），挂接 {{ digestReport.attached || 0 }}，归档
        {{ digestReport.archived || 0 }}
      </div>
      <div v-if="digests" class="memory-path">
        共 {{ digests.total }} 条 digest · 运行中 {{ digestRunning ? '是' : '否' }}
      </div>
      <div v-for="item in digests?.items || []" :key="item.id" class="learning-record">
        <div class="learning-record-head">
          <el-tag size="small" effect="light">{{ item.origin }}</el-tag>
          <el-tag size="small" effect="plain" type="info">{{ item.provenance }}</el-tag>
          <el-tag v-if="item.status === 'archived'" size="small" effect="plain" type="warning">已归档</el-tag>
          <span class="learning-record-id">{{ item.skill_name }}</span>
          <span v-if="item.status === 'active' && !item.hash_matches" class="memory-path">需重新消化</span>
          <span v-if="item.principle_id" class="memory-path">原则 {{ item.principle_id }}</span>
        </div>
        <div class="settings-tip">{{ item.summary }}</div>
      </div>
    </div>

    <!-- 上下文窗口 / 项目记忆 / 检查点 -->
    <div v-show="activeTab === 'context'" class="settings-section" data-subtab="context">
      <div class="settings-label">上下文窗口</div>
      <div class="generic-form">
        <div class="generic-row">
          <span class="generic-label">历史窗口条数上限</span>
          <el-input-number v-model="toolsForm.history_max_messages" :min="8" :max="500" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">历史 token 预算兜底</span>
          <el-input-number v-model="toolsForm.history_max_tokens" :min="1000" :max="600000" :step="500" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">Auto-compact at（% 历史预算）</span>
          <el-input-number v-model="toolsForm.auto_compact_at_pct" :min="50" :max="100" :step="5" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">模型窗口预留（tokens）</span>
          <el-input-number v-model="toolsForm.context_window_reserve" :min="4000" :max="500000" :step="4000" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">项目记忆注入上限（字符）</span>
          <el-input-number v-model="toolsForm.project_memory_max_chars" :min="500" :max="20000" :step="100" size="small" />
          <span class="generic-hint">AGENTS.md 人工区单独注入（不计入认知索引预算）</span>
        </div>
        <div class="generic-row">
          <span class="generic-label">每会话保留快照数</span>
          <el-input-number v-model="toolsForm.checkpoint_keep_per_thread" :min="5" :max="200" size="small" />
        </div>
        <div class="generic-row">
          <span class="generic-label">长任务轨迹摘要</span>
          <el-switch v-model="toolsForm.trajectory_compress_enabled" size="small" />
        </div>
      </div>
    </div>

    <div class="settings-save-row">
      <el-button type="primary" :loading="toolsSaving" @click="saveToolsSettings">
        保存认知与学习设置
      </el-button>
      <SettingsDefaultsButton :busy="resettingDefaults" @click="resetMemoryDefaults" />
    </div>
  </div>
</template>

<script setup>
/**
 * 设置页 · 认知与学习面板（原 MemoryPane 重构，2026-12-25 V2）。
 * 表单域与保存来自 useSettingsForm；学习记录/认知库/技能消化走 /api/learning/* 与 /api/cognition/*。
 */
import { computed, inject, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import {
  ChatDotRound,
  Collection,
  Promotion,
  SetUp,
} from '@element-plus/icons-vue'
import {
  applyLearningAction,
  bulkApplyLearningActions,
  bulkRejectLearningActions,
  confirmCognitionNode,
  dismissLearningRecord,
  answerLearningRecord,
  getCognitionIndex,
  getCognitionNode,
  getCognitionOverview,
  getLearningOverview,
  getLearningReport,
  listCognitionNodes,
  listLearningActions,
  listLearningRecords,
  listSkillDigests,
  rebuildCognitionIndex,
  retryLearningRecord,
  revertLearningAction,
  triggerManualReview,
  triggerSkillDigest,
  updateCognitionNode,
} from '../../api'
import SettingsSubnav from './SettingsSubnav.vue'
import SettingsDefaultsButton from './SettingsDefaultsButton.vue'
import { MEMORY_PAGE_KEYS } from '../../utils/settingsPageKeys.js'

const { toolsForm, toolsSaving, saveToolsSettings, resetToDefaults } = inject('settingsForm')
const resettingDefaults = ref(false)
async function resetMemoryDefaults() {
  if (resettingDefaults.value) return
  resettingDefaults.value = true
  try {
    await resetToDefaults(MEMORY_PAGE_KEYS, {
      message:
        '将清除「认知与学习」与上下文窗口保存过的覆盖项（学习/复盘开关、认知索引预算、历史窗口与摘要上限等），恢复默认值（环境变量/.env 配置不受影响）。已产生的学习记录与认知库内容不受影响。确定继续吗？',
      successText: '已恢复认知与学习默认值',
    })
  } finally {
    resettingDefaults.value = false
  }
}

const activeTab = ref('learn')

const memoryTabs = computed(() => [
  { key: 'learn', label: '学习与改进', icon: Promotion },
  { key: 'cognition', label: '认知库', icon: Collection },
  { key: 'methods', label: '技能方法', icon: SetUp },
  { key: 'context', label: '上下文窗口', icon: ChatDotRound },
])

const learningOverview = ref(null)
const learningRecords = ref([])
const learningActions = ref([])
const selectedActionIds = ref([])
const loadingLearning = ref(false)
const loadingActions = ref(false)
const bulkActionBusy = ref(false)
const reviewing = ref(false)
const reviewConversationId = ref(null)
const answerDrafts = reactive({})
const report = ref(null)
const loadingReport = ref(false)

const cognitionOverview = ref(null)
const indexPreview = ref(null)
const nodes = ref([])
const nodeStatusFilter = ref('')
const nodeDetail = ref(null)
const loadingCognition = ref(false)

const digests = ref(null)
const digestReport = ref(null)
const digestJob = ref(null)
const digestServerHealth = ref(null)
const digestNow = ref(Date.now())
const loadingDigests = ref(false)
const digestTriggering = ref(false)
const digestPendingMode = ref('')
let digestPollTimer = null
let digestPollBusy = false
let digestAlive = true

function formatDigestTime(value) {
  if (!value) return '—'
  return String(value).replace('T', ' ').slice(0, 19)
}

function parseDigestTime(value) {
  if (!value) return null
  const ts = new Date(String(value)).getTime()
  return Number.isFinite(ts) ? ts : null
}

function formatDigestDuration(ms) {
  const total = Math.max(0, Math.round(Number(ms || 0) / 1000))
  if (total < 60) return `${total} 秒`
  const mins = Math.floor(total / 60)
  const secs = total % 60
  if (mins < 60) return `${mins} 分 ${secs} 秒`
  return `${Math.floor(mins / 60)} 小时 ${mins % 60} 分`
}

function digestModeLabel(mode) {
  if (mode === 'all') return '全量消化'
  if (mode === 'one') return '单技能消化'
  return '增量消化'
}

const digestRunning = computed(() => {
  const status = String(digestJob.value?.status || '')
  return status === 'starting' || status === 'running' || !!digests.value?.running
})

const digestRun = computed(() => {
  const job = digestJob.value
  if (job) return job
  const report = digestReport.value
  if (!report) return null
  return {
    mode: report.mode,
    started_at: report.started_at,
    finished_at: report.finished_at,
    total: report.candidates || 0,
    done: report.candidates || 0,
    processed: report.processed || 0,
    written: report.written || 0,
    skipped_unchanged: report.skipped_unchanged || 0,
    skipped_low_confidence: report.skipped_low_confidence || 0,
    failed: report.failed || 0,
    new_principles: report.new_principles || 0,
    new_principles_proposed: report.new_principles_proposed || 0,
    attached: report.attached || 0,
    archived: report.archived || 0,
    dry_run: !!report.dry_run,
    errors: report.errors || [],
    status: 'done',
  }
})

const digestRunState = computed(() => {
  const run = digestRun.value
  if (!run) return 'idle'
  const status = String(run.status || '')
  if (status === 'starting' || status === 'running') return 'running'
  if (status === 'failed') return 'failed'
  if (Number(run.failed || 0) > 0 || (run.errors || []).length) return 'warning'
  return 'ok'
})

const digestRunStateLabel = computed(
  () =>
    ({
      running: '运行中',
      failed: '失败',
      warning: '部分失败',
      ok: '已完成',
      idle: '空闲',
    })[digestRunState.value] || '处理中',
)

const digestRunTagType = computed(
  () =>
    ({
      running: 'primary',
      failed: 'danger',
      warning: 'warning',
      ok: 'success',
      idle: 'info',
    })[digestRunState.value] || 'info',
)

const digestRunElapsedText = computed(() => {
  const run = digestRun.value
  if (!run) return ''
  const started = parseDigestTime(run.started_at)
  if (started == null) return ''
  const finished = parseDigestTime(run.finished_at)
  const end = finished != null ? finished : digestRunning.value ? digestNow.value : started
  const text = formatDigestDuration(end - started)
  return finished != null ? `用时 ${text}` : `已运行 ${text}`
})

const digestRunPercent = computed(() => {
  const run = digestRun.value
  if (!run) return 0
  const total = Number(run.total || 0)
  if (total <= 0) return digestRunState.value === 'ok' ? 100 : 0
  const done = Number(run.done || 0)
  return Math.max(0, Math.min(100, Math.round((done / total) * 100)))
})

const digestRunProgressStatus = computed(() => {
  if (digestRunState.value === 'failed') return 'exception'
  if (digestRunState.value === 'ok') return 'success'
  return undefined
})

const digestHealth = computed(() => {
  const items = Array.isArray(digests.value?.items) ? digests.value.items : []
  const server = digestServerHealth.value || digests.value?.health || {}
  const active = Number(server.active ?? items.filter((i) => i.status === 'active').length)
  const archived = Number(server.archived ?? items.filter((i) => i.status === 'archived').length)
  const total = Number(server.total ?? digests.value?.total ?? items.length)
  const matched = Number(
    server.matched ?? items.filter((i) => i.status === 'active' && i.hash_matches).length,
  )
  const outdated = Number(
    server.outdated ?? items.filter((i) => i.status === 'active' && !i.hash_matches).length,
  )
  const enabledTotal = Number(server.enabled_total ?? 0)
  const covered = Number(server.enabled_covered ?? 0)
  const missing = Number(server.enabled_missing ?? Math.max(0, enabledTotal - covered))
  const notes = []
  const run = digestRun.value
  if (digestRunning.value) {
    notes.push('任务正在后台运行，进度与健康状态会自动刷新')
    return {
      active, archived, total, matched, outdated, enabledTotal, covered, missing, notes,
      level: 'running', label: '消化进行中', tagType: 'primary',
    }
  }
  const lastFailed = Number(run?.failed || 0)
  if (lastFailed > 0) notes.push(`最近一次有 ${lastFailed} 个技能消化失败`)
  if ((run?.errors || []).length) notes.push(`最近一次有 ${run.errors.length} 条任务错误`)
  if (outdated > 0) notes.push(`${outdated} 条摘要与当前技能内容不一致，可运行增量消化更新`)
  if (missing > 0) notes.push(`${missing} 个已启用技能尚无有效摘要，可运行增量消化`)
  if (archived > 0) notes.push(`${archived} 条摘要已归档（对应技能已从扫描中移除）`)
  if (lastFailed > 0 || (run?.errors || []).length || outdated > 0 || missing > 0) {
    return {
      active, archived, total, matched, outdated, enabledTotal, covered, missing, notes,
      level: 'warning', label: '需要处理', tagType: 'warning',
    }
  }
  if (!total) {
    return {
      active, archived, total, matched, outdated, enabledTotal, covered, missing, notes,
      level: 'empty', label: '暂无摘要', tagType: 'info',
    }
  }
  return {
    active, archived, total, matched, outdated, enabledTotal, covered, missing, notes,
    level: 'ok', label: '健康', tagType: 'success',
  }
})

const digestFailedItems = computed(() => {
  const items = Array.isArray(digestReport.value?.items) ? digestReport.value.items : []
  return items.filter((item) => item?.status === 'failed').slice(0, 12)
})

function applyDigestData(data) {
  digests.value = data
  digestReport.value = data?.report || null
  digestJob.value = data?.job || null
  digestServerHealth.value = data?.health || null
  digestNow.value = Date.now()
}

function clearDigestPoll() {
  if (digestPollTimer) {
    clearTimeout(digestPollTimer)
    digestPollTimer = null
  }
}

function scheduleDigestPoll() {
  clearDigestPoll()
  if (!digestAlive || activeTab.value !== 'methods') return
  digestPollTimer = setTimeout(() => {
    digestPollTimer = null
    pollDigests()
  }, 1500)
}

async function pollDigests() {
  if (!digestAlive || activeTab.value !== 'methods') return
  if (digestPollBusy) {
    scheduleDigestPoll()
    return
  }
  digestPollBusy = true
  try {
    const data = await listSkillDigests()
    if (digestAlive) applyDigestData(data)
  } catch {
    // 轮询失败静默；仍保持运行中的任务继续尝试
  } finally {
    digestPollBusy = false
  }
  digestNow.value = Date.now()
  if (digestAlive && digestRunning.value && activeTab.value === 'methods') {
    scheduleDigestPoll()
  } else {
    clearDigestPoll()
  }
}

async function loadLearning() {
  loadingLearning.value = true
  try {
    const [overview, list, actions] = await Promise.all([
      getLearningOverview(),
      listLearningRecords({ limit: 20 }),
      listLearningActions({ status: 'proposed', trigger: 'digest', limit: 100 }),
    ])
    learningOverview.value = overview
    learningRecords.value = list.items || []
    learningActions.value = actions.items || []
    const validIds = new Set(learningActions.value.map((a) => a.id))
    selectedActionIds.value = selectedActionIds.value.filter((id) => validIds.has(id))
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '加载学习记录失败')
  } finally {
    loadingLearning.value = false
  }
}

async function loadActions() {
  loadingActions.value = true
  try {
    const data = await listLearningActions({ status: 'proposed', trigger: 'digest', limit: 100 })
    learningActions.value = data.items || []
    const validIds = new Set(learningActions.value.map((a) => a.id))
    selectedActionIds.value = selectedActionIds.value.filter((id) => validIds.has(id))
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '加载待确认动作失败')
  } finally {
    loadingActions.value = false
  }
}

async function bulkAction(apply) {
  const ids = [...selectedActionIds.value]
  if (!ids.length) {
    ElMessage.warning('请先选择动作')
    return
  }
  bulkActionBusy.value = true
  try {
    const res = apply ? await bulkApplyLearningActions(ids) : await bulkRejectLearningActions(ids)
    const okCount = apply ? res.applied || 0 : res.rejected || 0
    const failed = res.failed || 0
    if (failed) {
      const firstError = (res.results || []).find((r) => !r.ok)?.error || ''
      ElMessage.warning(
        `成功 ${okCount} 条，失败 ${failed} 条${firstError ? '：' + firstError : ''}`,
      )
    } else {
      ElMessage.success(apply ? `已应用 ${okCount} 条` : `已拒绝 ${okCount} 条`)
    }
    selectedActionIds.value = []
    await loadLearning()
    if (activeTab.value === 'cognition') await loadCognition()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '批量操作失败')
  } finally {
    bulkActionBusy.value = false
  }
}

async function loadReport() {
  loadingReport.value = true
  try {
    report.value = await getLearningReport(7)
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取报告失败')
  } finally {
    loadingReport.value = false
  }
}

async function runManualReview() {
  const cid = Number(reviewConversationId.value)
  if (!cid) {
    ElMessage.warning('请先填写会话 ID')
    return
  }
  reviewing.value = true
  try {
    const res = await triggerManualReview(cid)
    if (res.noop) {
      ElMessage.info('没有新的可复盘消息')
    } else {
      ElMessage.success(`已创建复盘记录 #${res.record?.id}`)
    }
    await loadLearning()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '触发复盘失败')
  } finally {
    reviewing.value = false
  }
}

async function submitAnswer(rec) {
  const answer = String(answerDrafts[rec.id] || '').trim()
  if (!answer) {
    ElMessage.warning('请填写回答')
    return
  }
  try {
    await answerLearningRecord(rec.id, answer)
    delete answerDrafts[rec.id]
    await loadLearning()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '提交失败')
  }
}

async function dismissRecord(rec) {
  try {
    await dismissLearningRecord(rec.id)
    await loadLearning()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '操作失败')
  }
}

async function retryRecord(rec) {
  try {
    await retryLearningRecord(rec.id)
    await loadLearning()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '重试失败')
  }
}

async function applyAction(act) {
  try {
    await applyLearningAction(act.id)
    ElMessage.success('已应用')
    await loadLearning()
    if (activeTab.value === 'cognition') await loadCognition()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '应用失败')
  }
}

async function revertAction(act) {
  try {
    await revertLearningAction(act.id)
    ElMessage.success('已撤销')
    await loadLearning()
    if (activeTab.value === 'cognition') await loadCognition()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '撤销失败（可能已被手动修改）')
  }
}

async function loadNodes() {
  try {
    const data = await listCognitionNodes({
      status: nodeStatusFilter.value || undefined,
      limit: 100,
    })
    nodes.value = data.items || []
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '加载节点失败')
  }
}

async function loadCognition() {
  loadingCognition.value = true
  try {
    cognitionOverview.value = await getCognitionOverview()
    await loadNodes()
    await loadIndexPreview()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '加载认知库失败')
  } finally {
    loadingCognition.value = false
  }
}

async function loadIndexPreview() {
  try {
    indexPreview.value = await getCognitionIndex()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取索引预览失败')
  }
}

async function rebuildIndex() {
  try {
    await rebuildCognitionIndex()
    ElMessage.success('索引已重建')
    await loadCognition()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '重建失败')
  }
}

async function openNode(id) {
  try {
    nodeDetail.value = await getCognitionNode(id)
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取节点失败')
  }
}

async function saveNodeDetail() {
  if (!nodeDetail.value) return
  try {
    const res = await updateCognitionNode(nodeDetail.value.id, {
      title: nodeDetail.value.title,
      content: nodeDetail.value.content,
      context: nodeDetail.value.context,
      not_applicable: nodeDetail.value.not_applicable,
      scope: nodeDetail.value.scope,
      scope_note: nodeDetail.value.scope_note,
      version: nodeDetail.value.version,
    })
    ElMessage.success('已保存')
    nodeDetail.value = { ...nodeDetail.value, ...res.node, version: res.version }
    await loadCognition()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '保存失败（可能已被修改，请刷新）')
  }
}

async function confirmNode(node) {
  try {
    await confirmCognitionNode(node.id, { validated_in_current_scope: false })
    ElMessage.success('已确认复核')
    await loadCognition()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '确认失败')
  }
}

async function loadDigests(options = {}) {
  const silent = !!options?.silent
  if (!silent) loadingDigests.value = true
  try {
    const data = await listSkillDigests()
    applyDigestData(data)
    if (digestRunning.value && activeTab.value === 'methods') scheduleDigestPoll()
    else clearDigestPoll()
  } catch (error) {
    if (!silent) ElMessage.error(error.response?.data?.detail || '加载消化列表失败')
    else if (digestRunning.value && activeTab.value === 'methods') scheduleDigestPoll()
  } finally {
    if (!silent) loadingDigests.value = false
  }
}

async function runDigest(mode) {
  if (digestRunning.value || digestTriggering.value) return
  digestTriggering.value = true
  digestPendingMode.value = mode
  try {
    const res = await triggerSkillDigest({ mode })
    if (res?.job) {
      digestJob.value = { total: 0, done: 0, current: '', ...res.job }
    }
    digestNow.value = Date.now()
    ElMessage.success(mode === 'all' ? '已开始全量消化（后台运行）' : '已开始增量消化（后台运行）')
    // 不立刻拉列表：后台线程可能尚未拿到锁，避免旧任务结果覆盖 starting 状态；
    // 直接进入轮询，1.5s 后拿到真实进度。
    scheduleDigestPoll()
  } catch (error) {
    if (error.response?.status === 409) {
      ElMessage.warning('已有消化任务在运行，已刷新进度')
      await loadDigests({ silent: true })
    } else {
      ElMessage.error(error.response?.data?.detail || '触发消化失败')
    }
  } finally {
    digestTriggering.value = false
    digestPendingMode.value = ''
  }
}

watch(activeTab, (tab) => {
  if (tab === 'cognition' && !cognitionOverview.value) loadCognition()
  if (tab === 'methods') {
    loadDigests()
    if (digestRunning.value) scheduleDigestPoll()
  } else {
    clearDigestPoll()
  }
})

onMounted(() => {
  loadLearning()
})

onBeforeUnmount(() => {
  digestAlive = false
  clearDigestPoll()
})
</script>

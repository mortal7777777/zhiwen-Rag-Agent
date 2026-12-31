/**
 * 设置页 · 工具 / 审批 / 检索 / 记忆四页共用的表单域（从 App.vue 抽出，2026-10-09）。
 *
 * 为什么单独成模块：四个面板共用同一个 toolsForm，且只有**单一提交函数**
 * （saveToolsSettings）——这是设置页最大的耦合点，集中在这里、由 App.vue
 * 创建唯一实例 provide('settingsForm')，面板经 inject 读写（变量名与拆分前一致，
 * 模板可逐字搬迁）。`reload` 为注入的完整刷新回调：保存成功后与服务端归一化
 * 对齐（拆分前是 saveToolsSettings 里直接调用 loadSettings）。
 */
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { executeTool, resetSettings, saveSettings, switchToolPermissionMode } from '../api'

export function useSettingsForm(reload) {
  const toolsForm = ref({
    advanced_tools_enabled: false,
    agent_subagents_enabled: true,
    handoff_enabled: true,
    handoff_max_children: 3,
    handoff_max_active_root: 8,
    plan_mode_allowed: true,
    agent_subagent_max_rounds: 2,
    agent_subagent_max_llm_calls: 24,
    verify_command: '',
    verify_auto_detect: true,
    verify_max_retries: 1,
    tool_workspace: '',
    command_allowlist: '',
    command_timeout: 60,
    command_sandbox: 'subprocess',
    sandbox_image: 'python:3.11-slim',
    sandbox_workspace_readonly: false,
    sandbox_auto_allow: false,
    sandbox_container_mode: 'ephemeral',
    sandbox_network: 'none',
    sandbox_egress_proxy: '',
    sandbox_container_idle_minutes: 30,
    webclip_allow_private: false,
    tool_permission_mode: 'manual',
    permission_timeout: 0,
    permission_strict_mode: false,
    permission_classifier_enabled: true,
    permission_classifier_model: '',
    skill_sandbox_enabled: false,
    skills_full_view_max_chars: 24000,
    skills_view_dedup: true,
    skills_usage_tracking: true,
    skills_curator_stale_days: 90,
    reasoning_summary_enabled: false,
    trajectory_compress_enabled: false,
    mcp_enabled: true,
    mcp_output_max_chars: 2500,
    // 预算与稳定性（工具调用上限 0=不限制，默认）
    agent_max_iterations: 0,
    agent_task_max_iterations: 0,
    agent_max_failures: 3,
    agent_task_max_failures: 6,
    agent_max_dispatch_rounds: 3,
    agent_llm_stall_timeout_s: 150,
    task_mode_detect: true,
    // 检索次数预算（knowledge_base_search + web_search，按 run 计）
    agent_search_max_calls: 16,
    agent_task_search_max_calls: 24,
    // 检索
    kb_chat_min_score: 0.2,
    agent_kb_min_score: 0.15,
    crag_fallback_enabled: true,
    crag_min_score: 0.45,
    vision_max_images: 6,
    // 上下文与记忆 / 检查点
    history_max_messages: 400,
    history_max_tokens: 128000,
    auto_compact_at_pct: 90,
    context_window_reserve: 64000,
    history_budget_general: 400000,
    history_budget_knowledge: 400000,
    history_budget_coding: 400000,
    history_budget_writing: 400000,
    history_budget_translate: 64000,
    summary_max_chars: 800,
    summary_max_chars_general: 800,
    summary_max_chars_knowledge: 1000,
    summary_max_chars_coding: 1500,
    summary_max_chars_writing: 1500,
    summary_max_chars_translate: 800,
    project_memory_max_chars: 2600,
    // 认知库与学习闭环 V2（2026-12-25 / P2-12，18 键）
    cognition_enabled: true,
    cognition_index_max_chars: 18000,
    cognition_semantic_fallback: false,
    learning_enabled: true,
    learning_review_enabled: true,
    learning_review_on_task_end: true,
    learning_review_on_session_idle: true,
    learning_review_idle_minutes: 30,
    learning_review_min_new_messages: 2,
    learning_review_max_per_day: 10,
    learning_manual_cooldown_minutes: 5,
    learning_auto_save_memory: true,
    learning_auto_enable_skills: false,
    learning_auto_save_knowledge: false,
    learning_review_days: 180,
    learning_preference_review_days: 365,
    learning_retention_days: 180,
    learning_skill_digest_enabled: false,
    checkpoint_keep_per_thread: 20,
    // 存储保留（天，0=不清理）
    retention_traces_days: 30,
    retention_ocr_cache_days: 30,
    retention_agent_runs_days: 90,
    retention_conversations_days: 0,
    // 成本护栏
    cost_budget_monthly_cny: 0,
    cost_warn_ratio: 0.8,
    cost_guard_action: 'warn',
  })
  const toolsSaving = ref(false)

  // 未保存态（dirty）：共享表单的工具/审批/检索/记忆/技能/维护面板共用同一份草稿，
  // savedBaseline = 最近一次成功加载或保存的服务端快照，用来判断「有没有没保存的修改」。
  const savedBaseline = ref(null)

  function cloneForm(form) {
    return JSON.parse(JSON.stringify(form || {}))
  }

  // 逐字段记录实际改动的键：用于准确判断哪个设置页签有未保存修改，
  // 避免把共享表单里的任何改动都标到所有页签上。
  const dirtyKeys = computed(() => {
    if (!savedBaseline.value) return []
    const current = toolsForm.value
    const baseline = savedBaseline.value
    const keys = new Set([...Object.keys(current), ...Object.keys(baseline)])
    return [...keys].filter(
      (key) => JSON.stringify(current[key]) !== JSON.stringify(baseline[key]),
    )
  })

  const toolsDirty = computed(() => dirtyKeys.value.length > 0)

  /** 放弃未保存修改：表单恢复为最近一次成功加载/保存的基线 */
  function resetToolsForm() {
    if (!savedBaseline.value) return
    toolsForm.value = cloneForm(savedBaseline.value)
  }

  /** 丢弃指定字段的本地草稿（恢复默认值前调用，避免 applyEditable 保留 dirty 旧值） */
  function discardToolsKeys(keys) {
    if (!savedBaseline.value) return
    const form = toolsForm.value
    const baseline = savedBaseline.value
    for (const key of keys || []) {
      if (key in form && key in baseline) form[key] = baseline[key]
    }
  }

  /**
   * 「使用默认值」：二次确认 → 清除本页在 DB 里保存过的覆盖项（回退内置/env 默认）
   * → 刷新整份设置快照。只影响传入 keys；未保存的其它页草稿仍由 applyEditable 保留。
   */
  async function resetToDefaults(keys, options = {}) {
    const uniqueKeys = [...new Set((keys || []).filter(Boolean))]
    if (!uniqueKeys.length) return false
    try {
      await ElMessageBox.confirm(
        options.message ||
          '将清除本页在设置页保存过的覆盖项，恢复默认值（环境变量/.env 配置不受影响）。确定继续吗？',
        options.title || '使用默认值',
        {
          type: 'warning',
          confirmButtonText: '恢复默认',
          cancelButtonText: '取消',
        },
      )
    } catch {
      return false
    }
    try {
      await resetSettings({ keys: uniqueKeys })
      discardToolsKeys(uniqueKeys)
      await reload()
      ElMessage.success(options.successText || '已恢复默认值')
      return true
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '恢复默认值失败')
      return false
    }
  }

  /** 把后端 editable 快照映射进表单（原先内联在 loadSettings 里）。 */
  function applyEditable(editable) {
    // 注意：本函数块会被 scripts/check_settings_form.mjs 用正则解析键集合，
    // 不要把其它带 `key:` 字面量的对象写进函数体。
    const serverSnapshot = {
      advanced_tools_enabled: editable.advanced_tools_enabled !== false,
      agent_subagents_enabled: editable.agent_subagents_enabled !== false,
      plan_mode_allowed: editable.plan_mode_allowed !== false,
      agent_subagent_max_rounds: editable.agent_subagent_max_rounds ?? 2,
      agent_subagent_max_llm_calls: editable.agent_subagent_max_llm_calls ?? 24,
      verify_command: editable.verify_command || '',
      verify_auto_detect: editable.verify_auto_detect !== false,
      verify_max_retries: editable.verify_max_retries ?? 1,
      tool_workspace: editable.tool_workspace || '',
      command_allowlist: editable.command_allowlist || '',
      command_timeout: editable.command_timeout ?? 60,
      command_sandbox: editable.command_sandbox || 'subprocess',
      sandbox_image: editable.sandbox_image || 'python:3.11-slim',
      sandbox_workspace_readonly: editable.sandbox_workspace_readonly === true,
      sandbox_auto_allow: editable.sandbox_auto_allow === true,
      sandbox_container_mode: editable.sandbox_container_mode || 'ephemeral',
      sandbox_network: editable.sandbox_network || 'none',
      sandbox_egress_proxy: editable.sandbox_egress_proxy || '',
      sandbox_container_idle_minutes: editable.sandbox_container_idle_minutes ?? 30,
      webclip_allow_private: editable.webclip_allow_private === true,
      tool_permission_mode: editable.tool_permission_mode || 'manual',
      permission_timeout: editable.permission_timeout ?? 0,
      permission_strict_mode: editable.permission_strict_mode === true,
      permission_classifier_enabled: editable.permission_classifier_enabled !== false,
      permission_classifier_model: editable.permission_classifier_model || '',
      skill_sandbox_enabled: editable.skill_sandbox_enabled === true,
      skills_full_view_max_chars: editable.skills_full_view_max_chars ?? 24000,
      skills_view_dedup: editable.skills_view_dedup !== false,
      skills_usage_tracking: editable.skills_usage_tracking !== false,
      skills_curator_stale_days: editable.skills_curator_stale_days ?? 90,
      reasoning_summary_enabled: editable.reasoning_summary_enabled !== false,
      // 默认关闭：后端缺省/未返回时按 false 处理
      trajectory_compress_enabled: editable.trajectory_compress_enabled === true,
      mcp_enabled: editable.mcp_enabled !== false,
      mcp_output_max_chars: editable.mcp_output_max_chars ?? 2500,
      handoff_enabled: editable.handoff_enabled !== false,
      handoff_max_children: editable.handoff_max_children ?? 3,
      handoff_max_active_root: editable.handoff_max_active_root ?? 8,
      agent_max_iterations: editable.agent_max_iterations ?? 0,
      agent_task_max_iterations: editable.agent_task_max_iterations ?? 0,
      agent_max_failures: editable.agent_max_failures ?? 3,
      agent_task_max_failures: editable.agent_task_max_failures ?? 6,
      agent_max_dispatch_rounds: editable.agent_max_dispatch_rounds ?? 3,
      agent_llm_stall_timeout_s: editable.agent_llm_stall_timeout_s ?? 150,
      task_mode_detect: editable.task_mode_detect !== false,
      agent_search_max_calls: editable.agent_search_max_calls ?? 16,
      agent_task_search_max_calls: editable.agent_task_search_max_calls ?? 24,
      kb_chat_min_score: editable.kb_chat_min_score ?? 0.2,
      agent_kb_min_score: editable.agent_kb_min_score ?? 0.15,
      crag_fallback_enabled: editable.crag_fallback_enabled !== false,
      crag_min_score: editable.crag_min_score ?? 0.45,
      vision_max_images: editable.vision_max_images ?? 6,
      history_max_messages: editable.history_max_messages ?? 400,
      history_max_tokens: editable.history_max_tokens ?? 128000,
      auto_compact_at_pct: editable.auto_compact_at_pct ?? 90,
      context_window_reserve: editable.context_window_reserve ?? 64000,
      history_budget_general: editable.history_budget_general ?? 400000,
      history_budget_knowledge: editable.history_budget_knowledge ?? 400000,
      history_budget_coding: editable.history_budget_coding ?? 400000,
      history_budget_writing: editable.history_budget_writing ?? 400000,
      history_budget_translate: editable.history_budget_translate ?? 64000,
      summary_max_chars: editable.summary_max_chars ?? 800,
      summary_max_chars_general: editable.summary_max_chars_general ?? 800,
      summary_max_chars_knowledge: editable.summary_max_chars_knowledge ?? 1000,
      summary_max_chars_coding: editable.summary_max_chars_coding ?? 1500,
      summary_max_chars_writing: editable.summary_max_chars_writing ?? 1500,
      summary_max_chars_translate: editable.summary_max_chars_translate ?? 800,
      project_memory_max_chars: editable.project_memory_max_chars ?? 2600,
      cognition_enabled: editable.cognition_enabled !== false,
      cognition_index_max_chars: editable.cognition_index_max_chars ?? 18000,
      cognition_semantic_fallback: editable.cognition_semantic_fallback === true,
      learning_enabled: editable.learning_enabled !== false,
      learning_review_enabled: editable.learning_review_enabled !== false,
      learning_review_on_task_end: editable.learning_review_on_task_end !== false,
      learning_review_on_session_idle: editable.learning_review_on_session_idle !== false,
      learning_review_idle_minutes: editable.learning_review_idle_minutes ?? 30,
      learning_review_min_new_messages: editable.learning_review_min_new_messages ?? 2,
      learning_review_max_per_day: editable.learning_review_max_per_day ?? 10,
      learning_manual_cooldown_minutes: editable.learning_manual_cooldown_minutes ?? 5,
      learning_auto_save_memory: editable.learning_auto_save_memory !== false,
      learning_auto_enable_skills: editable.learning_auto_enable_skills === true,
      learning_auto_save_knowledge: editable.learning_auto_save_knowledge === true,
      learning_review_days: editable.learning_review_days ?? 180,
      learning_preference_review_days: editable.learning_preference_review_days ?? 365,
      learning_retention_days: editable.learning_retention_days ?? 180,
      learning_skill_digest_enabled: editable.learning_skill_digest_enabled === true,
      checkpoint_keep_per_thread: editable.checkpoint_keep_per_thread ?? 20,
      retention_traces_days: editable.retention_traces_days ?? 30,
      retention_ocr_cache_days: editable.retention_ocr_cache_days ?? 30,
      retention_agent_runs_days: editable.retention_agent_runs_days ?? 90,
      retention_conversations_days: editable.retention_conversations_days ?? 0,
      cost_budget_monthly_cny: editable.cost_budget_monthly_cny ?? 0,
      cost_warn_ratio: editable.cost_warn_ratio ?? 0.8,
      cost_guard_action: editable.cost_guard_action || 'warn',
    }
    // 保留用户尚未保存的本地修改（例如在模型面板保存时顺带 reload 了整份设置），
    // 基线始终对齐服务端快照，因此这些被保留的差异仍会被标记为未保存。
    const next = { ...serverSnapshot }
    const previous = toolsForm.value
    const previousBaseline = savedBaseline.value
    if (previousBaseline) {
      for (const key of Object.keys(serverSnapshot)) {
        if (
          JSON.stringify(previous[key]) !== JSON.stringify(previousBaseline[key])
        ) {
          next[key] = previous[key]
        }
      }
    }
    savedBaseline.value = cloneForm(serverSnapshot)
    toolsForm.value = next
  }

  async function saveToolsSettings() {
    const formNow = toolsForm.value
    const modeRaw = String(formNow.tool_permission_mode || 'manual').toLowerCase()
    const isBypass = modeRaw === 'bypass' || modeRaw === 'allow'
    const baselineRaw = String(
      (savedBaseline.value && savedBaseline.value.tool_permission_mode) || 'manual',
    ).toLowerCase()
    const baselineMode = baselineRaw === 'allow' ? 'bypass' : baselineRaw
    // C4：host 模式下切到 bypass 必须强警告确认（先经快捷切换端点带确认写入）
    if (isBypass && formNow.command_sandbox !== 'docker' && baselineMode !== 'bypass') {
      try {
        await ElMessageBox.confirm(
          'Bypass（高级）在 host 模式下等价于本机用户权限：可读写任意文件、访问任意服务，不只是跳过确认。确定启用吗？',
          '启用 Bypass 模式',
          { confirmButtonText: '仍要启用', cancelButtonText: '取消', type: 'warning' },
        )
      } catch {
        formNow.tool_permission_mode = baselineMode === 'bypass' ? 'bypass' : baselineMode || 'manual'
        return
      }
      try {
        await switchToolPermissionMode('bypass', { confirm_bypass: true })
      } catch (error) {
        ElMessage.error(error.response?.data?.detail || '切换权限模式失败')
        return
      }
    }
    toolsSaving.value = true
    try {
      const f = toolsForm.value
      await saveSettings({
        advanced_tools_enabled: f.advanced_tools_enabled,
        agent_subagents_enabled: f.agent_subagents_enabled,
        plan_mode_allowed: f.plan_mode_allowed,
        agent_subagent_max_rounds: f.agent_subagent_max_rounds,
        agent_subagent_max_llm_calls: f.agent_subagent_max_llm_calls,
        verify_command: f.verify_command,
        verify_auto_detect: f.verify_auto_detect,
        verify_max_retries: f.verify_max_retries,
        tool_workspace: f.tool_workspace,
        command_allowlist: f.command_allowlist,
        command_timeout: f.command_timeout,
        command_sandbox: f.command_sandbox,
        sandbox_image: f.sandbox_image,
        sandbox_workspace_readonly: f.sandbox_workspace_readonly,
        sandbox_auto_allow: f.sandbox_auto_allow,
        sandbox_container_mode: f.sandbox_container_mode,
        sandbox_network: f.sandbox_network,
        sandbox_egress_proxy: f.sandbox_egress_proxy,
        sandbox_container_idle_minutes: f.sandbox_container_idle_minutes,
        webclip_allow_private: f.webclip_allow_private,
        tool_permission_mode: f.tool_permission_mode,
        permission_timeout: f.permission_timeout,
        permission_strict_mode: f.permission_strict_mode,
        permission_classifier_enabled: f.permission_classifier_enabled,
        permission_classifier_model: f.permission_classifier_model,
        skill_sandbox_enabled: f.skill_sandbox_enabled,
        skills_full_view_max_chars: f.skills_full_view_max_chars,
        skills_view_dedup: f.skills_view_dedup,
        skills_usage_tracking: f.skills_usage_tracking,
        skills_curator_stale_days: f.skills_curator_stale_days,
        reasoning_summary_enabled: f.reasoning_summary_enabled,
        trajectory_compress_enabled: f.trajectory_compress_enabled,
        mcp_enabled: f.mcp_enabled,
        mcp_output_max_chars: f.mcp_output_max_chars,
        handoff_enabled: f.handoff_enabled,
        handoff_max_children: f.handoff_max_children,
        handoff_max_active_root: f.handoff_max_active_root,
        agent_max_iterations: f.agent_max_iterations,
        agent_task_max_iterations: f.agent_task_max_iterations,
        agent_max_failures: f.agent_max_failures,
        agent_task_max_failures: f.agent_task_max_failures,
        agent_max_dispatch_rounds: f.agent_max_dispatch_rounds,
        agent_llm_stall_timeout_s: f.agent_llm_stall_timeout_s,
        task_mode_detect: f.task_mode_detect,
        agent_search_max_calls: f.agent_search_max_calls,
        agent_task_search_max_calls: f.agent_task_search_max_calls,
        kb_chat_min_score: f.kb_chat_min_score,
        agent_kb_min_score: f.agent_kb_min_score,
        crag_fallback_enabled: f.crag_fallback_enabled,
        crag_min_score: f.crag_min_score,
        vision_max_images: f.vision_max_images,
        history_max_messages: f.history_max_messages,
        history_max_tokens: f.history_max_tokens,
        auto_compact_at_pct: f.auto_compact_at_pct,
        context_window_reserve: f.context_window_reserve,
        history_budget_general: f.history_budget_general,
        history_budget_knowledge: f.history_budget_knowledge,
        history_budget_coding: f.history_budget_coding,
        history_budget_writing: f.history_budget_writing,
        history_budget_translate: f.history_budget_translate,
        summary_max_chars: f.summary_max_chars,
        summary_max_chars_general: f.summary_max_chars_general,
        summary_max_chars_knowledge: f.summary_max_chars_knowledge,
        summary_max_chars_coding: f.summary_max_chars_coding,
        summary_max_chars_writing: f.summary_max_chars_writing,
        summary_max_chars_translate: f.summary_max_chars_translate,
        project_memory_max_chars: f.project_memory_max_chars,
        cognition_enabled: f.cognition_enabled,
        cognition_index_max_chars: f.cognition_index_max_chars,
        cognition_semantic_fallback: f.cognition_semantic_fallback,
        learning_enabled: f.learning_enabled,
        learning_review_enabled: f.learning_review_enabled,
        learning_review_on_task_end: f.learning_review_on_task_end,
        learning_review_on_session_idle: f.learning_review_on_session_idle,
        learning_review_idle_minutes: f.learning_review_idle_minutes,
        learning_review_min_new_messages: f.learning_review_min_new_messages,
        learning_review_max_per_day: f.learning_review_max_per_day,
        learning_manual_cooldown_minutes: f.learning_manual_cooldown_minutes,
        learning_auto_save_memory: f.learning_auto_save_memory,
        learning_auto_enable_skills: f.learning_auto_enable_skills,
        learning_auto_save_knowledge: f.learning_auto_save_knowledge,
        learning_review_days: f.learning_review_days,
        learning_preference_review_days: f.learning_preference_review_days,
        learning_retention_days: f.learning_retention_days,
        learning_skill_digest_enabled: f.learning_skill_digest_enabled,
        checkpoint_keep_per_thread: f.checkpoint_keep_per_thread,
        retention_traces_days: f.retention_traces_days,
        retention_ocr_cache_days: f.retention_ocr_cache_days,
        retention_agent_runs_days: f.retention_agent_runs_days,
        retention_conversations_days: f.retention_conversations_days,
        cost_budget_monthly_cny: f.cost_budget_monthly_cny,
        cost_warn_ratio: f.cost_warn_ratio,
        cost_guard_action: f.cost_guard_action,
      })
      // 保存成功即对齐基线：即使随后的 reload 失败也不再误报未保存（reload 成功会再按服务端归一化值刷新）
      savedBaseline.value = cloneForm(toolsForm.value)
      await reload()
      ElMessage.success('设置已保存并生效')
    } catch (error) {
      ElMessage.error(error.response?.data?.detail || '保存失败')
    } finally {
      toolsSaving.value = false
    }
  }

  /** 设置页「测试」按钮：命令（必须命中白名单）或列出工作目录。 */
  async function testTool(type) {
    try {
      if (type === 'command') {
        const { value } = await ElMessageBox.prompt(
          '输入要测试的命令（必须命中白名单）',
          '测试执行',
          {
            inputValue: 'dir',
            confirmButtonText: '执行',
            cancelButtonText: '取消',
            inputPlaceholder: '例如：dir / python -V',
          },
        )
        const result = await executeTool({ type: 'command', command: value })
        ElMessageBox.alert(
          result.error || result.output || '（无输出）',
          `执行结果（exit=${result.exit_code ?? '-'}）`,
          { confirmButtonText: '知道了' },
        )
      } else {
        const result = await executeTool({ type: 'file', operation: 'list', path: '.' })
        const names = (result.entries || []).map((e) => e.name).join('\n') || '（空目录）'
        ElMessageBox.alert(
          result.error || `工作目录：${result.workspace || '-'}\n\n${names}`,
          '文件工具测试',
          { confirmButtonText: '知道了' },
        )
      }
    } catch (error) {
      if (error === 'cancel' || error === 'close') return
      ElMessage.error(error.response?.data?.detail || '测试失败')
    }
  }

  return {
    toolsForm,
    toolsSaving,
    toolsDirty,
    dirtyKeys,
    saveToolsSettings,
    resetToolsForm,
    resetToDefaults,
    testTool,
    applyEditable,
  }
}

<template>
  <div class="chat-page">
    <!-- 左侧：会话列表（可折叠）。
         单列布局（Claude/Hermes）下传送进侧栏插槽，与导航同列。 -->
    <Teleport to="#nav-session-slot" :disabled="!singleColumn">
      <SessionList
        :collapsed="!singleColumn && sessionCollapsed"
        :sessions="sessions"
        :active-id="activeId"
        :loading="loading"
        :active-running="isViewingRun"
        :group-by-workspace="groupSessionsByWorkspace"
        :search-results="sessionSearchResults"
        :search-loading="sessionSearchLoading"
        :statuses="sessionStatuses"
        :last-seen="sessionLastSeen"
        :active-waiting-kind="activeWaitingKind"
        :archived-sessions="archivedSessions"
        :archived-loading="archivedLoading"
        @new-chat="startNewChat"
        @new-chat-in-workspace="startNewChatInWorkspace"
        @switch="handleSwitchSession"
        @rename="handleRename"
        @rename-workspace="promptRenameWorkspace"
        @trust-workspace="trustWorkspaceDirect"
        @untrust-workspace="untrustWorkspaceWithConfirm"
        @move-session="onMoveSessionToWorkspace"
        @delete="handleDelete"
        @pin="handlePin"
        @archive="handleArchive"
        @unarchive="handleUnarchive"
        @batch="handleBatch"
        @load-archived="loadArchivedSessions"
        @search="onSessionSearch"
        @resumed="handleSessionResumed"
        @update:collapsed="sessionCollapsed = $event"
      />
    </Teleport>

    <ResizeHandle
      v-if="!singleColumn"
      var-name="--session-width"
      :min="184"
      :max="380"
      store-key="rag_session_width"
      label="拖动调整会话列表宽度"
    />

    <!-- 右侧：对话主区 -->
    <main class="chat-main">
      <header class="chat-header">
        <div class="header-left">
          <!-- 侧栏只有一个开关，放在标题左边：
               悬浮（收起）态 → 点击固定住侧栏；固定态 → 点击收起为悬浮 -->
          <el-tooltip :show-after="1000"
            v-if="canToggleSidebar"
            :content="sidebarFloating ? '固定侧栏' : '收起侧栏'"
            placement="bottom"
            :hide-after="800"
          >
            <button
              type="button"
              class="header-toggle"
              :class="{ floating: sidebarFloating }"
              :aria-label="sidebarFloating ? '固定侧栏' : '收起侧栏'"
              @click="toggleSidebarPinned"
            >
              <el-icon :size="16">
                <Expand v-if="sidebarFloating" />
                <Fold v-else />
              </el-icon>
            </button>
          </el-tooltip>
          <span
            class="chat-title"
            role="heading"
            aria-level="1"
            :title="workspaceTitle"
          >{{ currentTitle }}</span>
          <el-tooltip
            v-if="activeSession?.forked_from_conversation_id"
            :show-after="800"
            :content="forkSourceTooltip"
            placement="bottom"
            :hide-after="600"
          >
            <span class="fork-chip">
              <el-icon :size="12"><Share /></el-icon>
              分支
            </span>
          </el-tooltip>
        </div>
        <div class="header-actions">
          <el-tooltip
            v-if="terminalEnabled"
            :show-after="1000"
            :content="terminalTooltip"
            placement="bottom"
            :hide-after="800"
          >
            <button
              type="button"
              :class="['header-icon-btn', { active: terminalState.open }]"
              :aria-label="terminalTooltip"
              @click="toggleTerminalPanel"
            >
              <el-icon :size="16"><Monitor /></el-icon>
              <span
                v-if="terminalRunningCount"
                class="terminal-header-dot"
                aria-hidden="true"
              ></span>
            </button>
          </el-tooltip>
          <el-tooltip
            v-if="activeId || messages.length"
            :show-after="1000"
            content="会话面板"
            placement="bottom"
            :hide-after="800"
          >
            <button
              type="button"
              :class="['header-icon-btn', { active: inspectorOpen }]"
              aria-label="会话面板"
              @click="toggleInspector"
            >
              <el-icon :size="16"><DataBoard /></el-icon>
            </button>
          </el-tooltip>
          <!-- 模型弹层：供应商 + 思考强度合并（对后续消息生效；管理入口跳设置页模型面板） -->
          <el-dropdown
            trigger="click"
            :disabled="loading || quickBusy || thinkingBusy"
            @command="onModelMenuCommand"
          >
            <button
              type="button"
              :class="['model-switch-chip', { busy: quickBusy || thinkingBusy }]"
              :disabled="loading || quickBusy || thinkingBusy"
              title="模型与思考强度（对后续消息生效）"
            >
              <span class="model-switch-name">{{ quickActiveName || '未配置供应商' }}</span>
              <span v-if="quickModel" class="model-switch-model">{{ quickModel }}</span>
              <span class="model-switch-thinking">
                <el-icon :size="12"><MagicStick /></el-icon>思考 {{ quickThinkingLabel }}
              </span>
            </button>
            <template #dropdown>
              <el-dropdown-menu class="model-menu">
                <el-dropdown-item disabled class="model-menu-section">供应商</el-dropdown-item>
                <el-dropdown-item
                  v-for="p in quickProviders"
                  :key="p.id"
                  :command="{ type: 'provider', value: p.id }"
                  :disabled="p.id === quickActiveId"
                >
                  {{ p.name }} · {{ p.model || '未设模型' }}
                </el-dropdown-item>
                <el-dropdown-item v-if="!quickProviders.length" disabled>
                  暂无可用供应商
                </el-dropdown-item>
                <el-dropdown-item divided :command="{ type: 'manage' }">
                  管理供应商…
                </el-dropdown-item>
                <el-dropdown-item disabled class="model-menu-section" divided>思考强度</el-dropdown-item>
                <el-dropdown-item
                  :command="{ type: 'thinking', value: 'off' }"
                  :disabled="!quickActiveId || !quickThinkingEnabled"
                >
                  关闭思考
                </el-dropdown-item>
                <el-dropdown-item
                  v-for="opt in thinkingOptions"
                  :key="opt.value"
                  :command="{ type: 'thinking', value: opt.value }"
                  :disabled="!quickActiveId || (quickThinkingEnabled && quickThinkingEffort === opt.value)"
                >
                  {{ opt.label }}
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-dropdown trigger="click" @command="onMoreMenuCommand">
            <button
              type="button"
              class="header-icon-btn header-more-btn"
              aria-label="更多"
              title="更多"
            >
              <el-icon :size="16"><MoreFilled /></el-icon>
            </button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item
                  :disabled="!activeId"
                  :command="{ type: 'context' }"
                >
                  <el-icon><Histogram /></el-icon>上下文占用
                </el-dropdown-item>
                <el-dropdown-item
                  :disabled="!activeId"
                  :command="{ type: 'timeline' }"
                >
                  <el-icon><Clock /></el-icon>会话快照
                </el-dropdown-item>
                <el-dropdown-item divided :command="{ type: 'workspace' }">
                  <el-icon><FolderOpened /></el-icon>工作区：{{ currentWorkspaceName }}
                </el-dropdown-item>
                <el-dropdown-item divided :command="{ type: 'templates' }">
                  <el-icon><Operation /></el-icon>提示词模板
                </el-dropdown-item>
                <el-dropdown-item :command="{ type: 'memories' }">
                  <el-icon><Memo /></el-icon>认知与学习
                </el-dropdown-item>
                <el-dropdown-item :command="{ type: 'runs' }">
                  <el-icon><DataAnalysis /></el-icon>运行记录
                </el-dropdown-item>
                <el-dropdown-item :command="{ type: 'export' }">
                  <el-icon><Download /></el-icon>导出对话
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </header>

      <div class="chat-body">
      <div class="chat-column" :class="{ 'is-welcome': showWelcome }">
      <!-- 会话内查找（Ctrl+F）：命中高亮 + 上一个/下一个 + Esc 关闭 -->
      <div v-if="findOpen" class="find-bar" role="search" aria-label="会话内查找">
        <el-icon :size="14" class="find-icon"><Search /></el-icon>
        <input
          ref="findInputRef"
          v-model="findQuery"
          type="text"
          class="find-input"
          placeholder="在当前对话中查找…（Enter 下一个，Shift+Enter 上一个，Esc 关闭）"
          spellcheck="false"
          autocomplete="off"
          @keydown="onFindKeydown"
        />
        <span class="find-count" aria-live="polite">{{ findCounter }}</span>
        <button
          type="button"
          class="find-btn"
          title="上一个匹配（Shift+Enter）"
          aria-label="上一个匹配"
          :disabled="!findTotal"
          @click="findPrev"
        >
          ↑
        </button>
        <button
          type="button"
          class="find-btn"
          title="下一个匹配（Enter）"
          aria-label="下一个匹配"
          :disabled="!findTotal"
          @click="findNext"
        >
          ↓
        </button>
        <button
          type="button"
          class="find-btn find-close"
          title="关闭查找（Esc）"
          aria-label="关闭查找"
          @click="closeFindAndFocus"
        >
          ×
        </button>
      </div>
      <div
        ref="messagesRef"
        class="messages"
        role="log"
        aria-label="对话消息"
        aria-live="off"
        @click="handleMessageClick"
        @scroll="onMessagesScroll"
      >
        <!-- 欢迎页：四种样式共享结构，差异由 html[data-home] 与文案控制 -->
        <div v-if="showWelcome" class="welcome">
          <div class="welcome-inner">
            <div class="welcome-eyebrow">
              <span class="welcome-eyebrow-dot" aria-hidden="true"></span>
              {{ welcomeEyebrow }}
            </div>
            <div class="welcome-mark">
              <span class="welcome-glyph">问</span>
            </div>
            <div class="welcome-heading">
              <h1 class="welcome-title">{{ welcomeGreeting }}</h1>
              <p class="welcome-sub">{{ welcomeSubtitle }}</p>
            </div>
            <!-- 首次上手引导：未完成引导且尚未配置供应商/没有会话时显示 -->
            <OnboardingCard
              :loaded="onboardingLoaded"
              :has-provider="quickProviders.length > 0"
              :session-count="(sessions || []).length"
              :kb-ready="kbReady"
              @provider-saved="handleOnboardingProviderSaved"
              @ask="askOnboardingSample"
              @open-settings="handleOnboardingOpenSettings"
            />
            <div v-if="suggestions.length" class="suggestions" :data-count="suggestions.length">
              <button
                v-for="(s, i) in suggestions"
                :key="s.text"
                type="button"
                class="suggestion"
                :style="{ '--suggestion-index': i }"
                @click="ask(s)"
              >
                <span class="suggestion-icon">
                  <el-icon :size="16"><component :is="s.icon" /></el-icon>
                </span>
                <span class="suggestion-body">
                  <span class="suggestion-text">{{ s.text }}</span>
                  <span class="suggestion-desc">{{ s.desc }}</span>
                </span>
                <span class="suggestion-arrow" aria-hidden="true">
                  <el-icon :size="14"><ArrowRight /></el-icon>
                </span>
              </button>
            </div>
            <!-- 工作台样式：把导航入口也铺在首屏，减少一次侧栏寻找 -->
            <div v-if="homeStyle === 'studio'" class="quick-actions">
              <button
                v-for="action in quickActions"
                :key="action.to"
                type="button"
                class="quick-action"
                @click="router.push(action.to)"
              >
                <span class="quick-action-icon">
                  <el-icon :size="16"><component :is="action.icon" /></el-icon>
                </span>
                <span class="quick-action-body">
                  <span class="quick-action-label">{{ action.label }}</span>
                  <span class="quick-action-desc">{{ action.desc }}</span>
                </span>
              </button>
            </div>
            <!-- 能力标签：点击跳到对应功能页 / 设置标签 -->
            <div class="capability-chips">
              <button v-if="kbEnabled" type="button" class="capability-chip" title="打开知识库管理" @click="openCapability('kb')">
                <el-icon :size="13"><Collection /></el-icon>知识库检索
              </button>
              <button type="button" class="capability-chip" title="打开检索与联网设置" @click="openCapability('web')">
                <el-icon :size="13"><Position /></el-icon>联网搜索
              </button>
              <button type="button" class="capability-chip" title="打开模型与视觉设置" @click="openCapability('vision')">
                <el-icon :size="13"><Picture /></el-icon>图片理解
              </button>
              <button type="button" class="capability-chip" title="打开工具与集成设置" @click="openCapability('tools')">
                <el-icon :size="13"><Operation /></el-icon>工具执行
              </button>
              <button type="button" class="capability-chip" title="打开上下文与记忆设置" @click="openCapability('memory')">
                <el-icon :size="13"><Clock /></el-icon>多轮记忆
              </button>
            </div>
          </div>
        </div>

        <!-- 消息列表：key 用数据库 id / 本地 _localKey——rewind 会从中间 splice，
             数组下标作 key 会让 Vue 复用错组件（MarkdownContent 内部状态串台） -->
        <div
          v-for="(msg, index) in messages"
          :key="msg._localKey || msg.id || index"
          :class="['msg', msg.role]"
          :data-msg-index="index"
        >
          <div :class="['avatar', msg.role]">
            <el-icon :size="17">
              <User v-if="msg.role === 'user'" />
              <MagicStick v-else />
            </el-icon>
          </div>

          <div class="msg-body">
            <div v-if="msg.role === 'user'" class="user-msg-group">
              <div class="user-bubble">
                <div v-if="msg.images && msg.images.length" class="user-images">
                  <img
                    v-for="(img, i) in msg.images"
                    :key="i"
                    :src="img"
                    class="user-img"
                    alt="上传图片"
                    title="点击查看大图"
                    @click="openImagePreview(img)"
                  />
                </div>
                <div v-if="msg.files && msg.files.length" class="user-files">
                  <span
                    v-for="(file, i) in msg.files"
                    :key="i"
                    class="user-file-chip"
                  >
                    <el-icon :size="12"><Document /></el-icon>
                    {{ file.name }}
                  </span>
                </div>
                <span v-if="msg.content">{{ msg.content }}</span>
              </div>
              <!-- 消息级操作：回退重编 / 从此消息创建分支会话 -->
              <div v-if="msg.id && !loading" class="user-rewind">
                <el-tooltip :show-after="1000" content="回退到此消息（删除其后对话并重新编辑）" placement="top" :hide-after="800">
                  <button type="button" class="rewind-btn" @click="rewindTo(msg)">
                    <el-icon :size="12"><RefreshLeft /></el-icon>
                    回退
                  </button>
                </el-tooltip>
                <el-tooltip :show-after="1000" content="从此消息创建分支会话（复制此消息及之前的对话）" placement="top" :hide-after="800">
                  <button type="button" class="rewind-btn" @click="forkFrom(msg)">
                    <el-icon :size="12"><Share /></el-icon>
                    分支
                  </button>
                </el-tooltip>
              </div>
            </div>

            <template v-else>
              <TodoPanel
                v-if="(msg.plan && msg.plan.length) || (msg.todos && msg.todos.length)"
                :plan="msg.plan"
                :todos="msg.todos"
                :plan-done="msg.planDone"
                :plan-total="msg.planTotal"
                :show-running="isViewingRun && !!currentTool"
                clickable
                @open-panel="openPlanPanel"
              />

              <!-- 计划审批卡：模型进入计划模式后提交的结构化计划 -->
              <PlanApprovalCard
                v-if="msg.planApproval && msg.planApproval.state !== 'cancelled'"
                :approval="msg.planApproval"
                :loading="isViewingRun"
                @confirm="confirmPlan(msg)"
                @cancel="cancelPlan(msg)"
                @keydown="onPlanCardKeydown(msg, $event)"
              />
              <!-- 向用户提问卡：模型调用 ask_user_question 后渲染 -->
              <QuestionCard
                v-if="msg.questionRequest && msg.questionRequest.state !== 'cancelled'"
                :request="msg.questionRequest"
                :loading="isViewingRun"
                @submit="(answers) => submitQuestions(msg, answers)"
              />
              <!-- MCP 只读信任配置卡：首次调用某 MCP 服务器时渲染一次（C6） -->
              <McpTrustCard
                v-if="msg.mcpTrustRequest && msg.mcpTrustRequest.state !== 'cancelled'"
                :request="msg.mcpTrustRequest"
                :loading="isViewingRun"
                @decide="(serverId, approve) => decideMcpTrust(msg, serverId, approve)"
              />
              <!-- 中断未跑完：给「继续执行 / 丢弃这一轮」入口（刷新/切换会话恢复用） -->
              <div v-if="msg._unfinishedBar" class="suspension-bar interrupted-bar">
                <span class="suspension-text">上一轮执行被中断（后台退出或异常），可以继续跑完</span>
                <span class="suspension-actions">
                  <el-button size="small" type="primary" :disabled="loading" @click="continueInterrupted(msg)">
                    继续执行
                  </el-button>
                  <el-button size="small" :disabled="loading" @click="abandonInterrupted(msg)">
                    丢弃这一轮
                  </el-button>
                </span>
              </div>

              <!-- 工具调用轨迹先于最终回答：回答应落在整段执行过程的最下方 -->
              <ToolTraceList
                v-if="msg.tool_trace && msg.tool_trace.length"
                :items="msg.tool_trace"
                :tool-name="toolName"
                @open-detail="openInspectorDetail"
              />

              <!-- 人工确认（HITL）：等待用户批准/拒绝敏感操作 -->
              <PermissionCard
                v-if="msg.permissions && msg.permissions.length"
                :permissions="msg.permissions"
                :loading="isViewingRun"
                :tool-name="toolName"
                @decide="decidePermission"
                @stop="stopSuspended"
                @approve-all="approveAllSuspended"
              />

              <div v-if="msg.content && !msgError(msg)" class="assistant-content">
                <MarkdownContent
                :content="msg.content"
                :plain="!!msg._streaming"
                :base-dir="currentWorkspace"
                :sources="msg.sources || []"
                @open-source="openSourceDoc"
              />
                <div class="msg-actions">
                  <el-tooltip :show-after="1000"
                    v-if="index === messages.length - 1"
                    content="重新生成"
                    placement="top"
                   :hide-after="800">
                    <button
                      type="button"
                      class="copy-btn"
                      aria-label="重新生成回答"
                      @click="regenerateLast"
                    >
                      <el-icon :size="14"><RefreshRight /></el-icon>
                    </button>
                  </el-tooltip>
                  <el-tooltip :show-after="1000" content="复制回答" placement="top" :hide-after="800">
                    <button
                      type="button"
                      class="copy-btn"
                      aria-label="复制回答"
                      @click="copyText(msg.content)"
                    >
                      <el-icon :size="14"><CopyDocument /></el-icon>
                    </button>
                  </el-tooltip>
                  <el-tooltip
                    v-if="msg.id && !msg._streaming"
                    :show-after="1000"
                    content="存为笔记（可选入库或仅存盘）"
                    placement="top"
                    :hide-after="800"
                  >
                    <button
                      type="button"
                      class="copy-btn save-note-btn"
                      aria-label="存为笔记"
                      :disabled="!!msg._noteSaving"
                      @click="handleSaveNote(msg)"
                    >
                      <el-icon :size="14"><Notebook /></el-icon>
                    </button>
                  </el-tooltip>
                  <el-tooltip
                    v-if="msg.id && !msg._streaming"
                    :show-after="800"
                    :content="msg.feedback?.rating === 1 ? '有帮助（点击撤销）' : '回答有帮助（👍）'"
                    placement="top"
                    :hide-after="600"
                  >
                    <button
                      type="button"
                      class="copy-btn feedback-btn up"
                      :class="{ active: msg.feedback?.rating === 1 }"
                      :aria-label="msg.feedback?.rating === 1 ? '已标记有帮助，点击撤销' : '标记回答有帮助'"
                      :aria-pressed="msg.feedback?.rating === 1 ? 'true' : 'false'"
                      @click="submitFeedback(msg, 1)"
                    >
                      👍
                    </button>
                  </el-tooltip>
                  <el-tooltip
                    v-if="msg.id && !msg._streaming"
                    :show-after="800"
                    :content="msg.feedback?.rating === -1 ? `已反馈待改进${msg.feedback.reason ? `：${msg.feedback.reason}` : ''}（点击修改/撤销）` : '回答待改进（👎，可填原因）'"
                    placement="top"
                    :hide-after="600"
                  >
                    <button
                      type="button"
                      class="copy-btn feedback-btn down"
                      :class="{ active: msg.feedback?.rating === -1 }"
                      :aria-label="msg.feedback?.rating === -1 ? '已标记待改进，点击修改或撤销' : '标记回答待改进'"
                      :aria-pressed="msg.feedback?.rating === -1 ? 'true' : 'false'"
                      @click="submitFeedback(msg, -1)"
                    >
                      👎
                    </button>
                  </el-tooltip>
                </div>
                <div v-if="msg.learning" class="msg-learning">
                  <span class="memory-path">学习：{{ msg.learning.status }}</span>
                  <span v-if="msg.learning.summary" class="memory-path"> · {{ msg.learning.summary }}</span>
                  <span v-else-if="msg.learning.status === 'asked' && msg.learning.question" class="memory-path">
                    · 追问：{{ msg.learning.question }}
                  </span>
                  <div v-if="msg.learning.status === 'asked'" class="learning-answer-row">
                    <el-input
                      v-model="msg._learningAnswer"
                      size="small"
                      placeholder="仅用于学习记录，不会告诉助手"
                    />
                    <el-button size="small" @click="submitLearningAnswer(msg)">提交</el-button>
                    <el-button size="small" @click="skipLearningRecord(msg)">跳过</el-button>
                  </div>
                  <div v-for="act in msg.learning.actions || []" :key="act.id" class="learning-action-row">
                    <span>{{ act.action_type }}</span>
                    <el-tag size="small" effect="plain">{{ act.status }}</el-tag>
                    <el-button v-if="act.status === 'applied'" size="small" @click="revertLearningUi(act, msg)">
                      撤销
                    </el-button>
                  </div>
                  <el-button v-if="msg.learning.status === 'failed'" size="small" @click="retryLearningUi(msg)">
                    重试
                  </el-button>
                </div>
              </div>
              <div
                v-else-if="isViewingRun && index === messages.length - 1"
                class="assistant-content"
              >
                <span
                  v-if="activityLabel"
                  class="status-chip"
                  role="status"
                  aria-live="polite"
                >
                  <span class="status-spinner"></span>
                  {{ activityLabel }}
                  <span v-if="statusElapsed >= 3" class="status-time">· {{ statusElapsed }}s</span>
                </span>
                <span v-else class="dots"><i /><i /><i /></span>
              </div>
              <!-- 每轮用量/耗时折叠行（用时 · 调用次数 · 入/出 tokens · 缓存命中率） -->
              <UsageFold
                v-if="msg.run && !msgError(msg)"
                :run="msg.run"
                class="msg-usage"
              />
              <!-- 本次自动操作记录：自动放行/人工批准/被拒 + 可回滚文件操作（权限模型 v2） -->
              <AutoOperationsPanel
                v-if="msg.run && msg.run.id && !msgError(msg)"
                :run-id="msg.run.id"
                class="msg-ops"
              />
              <!-- 失败卡片：分类原因 + 一键动作（重试/切换供应商/检查网络/设置/日志） -->
              <ErrorCard
                v-if="msgError(msg)"
                :info="msgError(msg)"
                @action="(action) => onErrorAction(msg, action)"
              />
            </template>

            <!-- 引用来源 -->
            <SourceList
              v-if="msg.sources && msg.sources.length"
              v-model:open="msg._sourcesOpen"
              :sources="msg.sources"
              @open-doc="openSourceDoc"
            />
          </div>
        </div>

        <!-- 正文已开始后的唯一活动行（空正文阶段由消息内 chip 承担，两者不同时出现） -->
        <div
          v-if="isViewingRun && streamCharCount > 0"
          class="run-activity"
          role="status"
          aria-live="polite"
        >
          <span class="status-spinner"></span>
          <span class="run-activity-text">{{ activityLabel || '处理中…' }}</span>
          <span class="run-activity-time">{{ statusElapsed }}s</span>
        </div>
      </div>

      <!-- 读屏播报：只在回答完成/失败时提示，不逐字播报流式内容 -->
      <div class="sr-only" role="status" aria-live="polite">{{ srAnnouncement }}</div>

      <!-- 输入区（composer：textarea 在上、控制行在下） -->
      <div
        class="input-area"
        :class="{ 'drag-over': dragOver }"
        @dragover.prevent="onDragOver"
        @dragleave.prevent="onDragLeave"
        @drop.prevent="onDrop"
      >
        <!-- 上滑查看历史时浮现：一键回到底部继续跟随生成；引用跳转后旁边出现「返回」 -->
        <div v-if="showJumpToLatest" class="jump-latest-group">
          <button
            v-if="citeBackTop !== null"
            type="button"
            class="jump-latest jump-back"
            title="返回引用跳转前的位置"
            @click="jumpBackFromCitation"
          >
            <el-icon :size="13"><Back /></el-icon>
            返回
          </button>
          <button
            type="button"
            class="jump-latest"
            @click="jumpToLatest"
          >
            <el-icon :size="13"><Bottom /></el-icon>
            回到最新
          </button>
        </div>

        <!-- 输入区高度拖拽线（与侧栏调宽线同款：一条细线，hover 才亮） -->
        <div
          class="composer-resizer"
          :class="{ dragging: composerDragging }"
          role="separator"
          aria-orientation="horizontal"
          aria-label="拖动调整输入区高度"
          title="拖动调整输入区高度（双击恢复自动增高）"
          @pointerdown.prevent="startComposerResize"
          @dblclick="resetComposerHeight"
        />

        <!-- 已附加图片预览 -->
        <div v-if="attachedImages.length" class="image-preview-row">
          <div
            v-for="img in attachedImages"
            :key="img.id"
            class="image-preview-item"
          >
            <button
              type="button"
              class="image-preview-open"
              aria-label="查看图片大图"
              title="点击查看大图"
              @click="openImagePreview(img.dataUrl)"
            >
              <img :src="img.dataUrl" class="image-preview-img" alt="待发送图片" />
            </button>
            <button
              type="button"
              class="image-preview-remove"
              aria-label="移除图片"
              title="移除图片"
              @click="removeImage(img.id)"
            >
              <el-icon :size="12"><Close /></el-icon>
            </button>
          </div>
        </div>

        <!-- 已附加文档预览（文件名 + 大小 + 提取字符数） -->
        <div v-if="attachedFiles.length" class="file-preview-row">
          <div
            v-for="file in attachedFiles"
            :key="file.id"
            :class="['file-chip', { warn: file.warning }]"
            :title="file.warning || file.name"
          >
            <el-icon :size="14"><Document /></el-icon>
            <span class="file-chip-name">{{ file.name }}</span>
            <span class="file-chip-meta">
              {{ formatFileSize(file.size) }}
              <template v-if="file.chars"> · {{ formatCount(file.chars) }} 字符</template>
            </span>
            <button
              type="button"
              class="file-chip-remove"
              aria-label="移除文档"
              title="移除文档"
              @click="removeAttachment(file)"
            >
              <el-icon :size="12"><Close /></el-icon>
            </button>
          </div>
        </div>

        <!-- 查看器划选的引用原文：随本轮问题一起发送 -->
        <div v-if="quote" class="quote-chip">
          <el-icon :size="13"><Document /></el-icon>
          <span class="quote-chip-text">{{ quotePreview }}</span>
          <span class="quote-chip-source">
            {{ quote.source ? quote.source.split('/').pop() : '选中内容' }}
            <template v-if="quote.page"> · p{{ quote.page }}</template>
          </span>
          <button
            type="button"
            class="quote-chip-close"
            aria-label="移除引用"
            title="移除引用"
            @click="quote = null"
          >
            <el-icon :size="12"><Close /></el-icon>
          </button>
        </div>

        <!-- 下一步建议：Claude Code 式 ghost 文本（输入框内，Tab 采纳；不再显示提示标签） -->

        <!-- 后台会话正在生成：当前视图不显示停止按钮，避免误停别的会话 -->
        <div
          v-if="backgroundRun"
          class="background-run-bar"
          role="status"
          aria-live="polite"
        >
          <span class="status-spinner"></span>
          <span class="background-run-text">
            {{ backgroundRun.id != null ? `「${backgroundRun.title}」正在后台生成…` : '另一会话正在后台生成…' }}
          </span>
          <button
            v-if="backgroundRun.id != null"
            type="button"
            class="background-run-open"
            @click="openBackgroundRun"
          >
            查看
          </button>
        </div>

        <!-- 会话进程待处理通知（退出/崩溃中断、失败、后台任务结束）：让 AI 分析 / 忽略 -->
        <div
          v-if="processPending.length"
          class="process-pending-bar"
          role="status"
          aria-live="polite"
        >
          <span class="process-pending-dot" aria-hidden="true"></span>
          <span class="process-pending-text">{{ processPendingSummary }}</span>
          <button
            type="button"
            class="background-run-open"
            :disabled="processPendingBusy"
            @click="analyzePendingProcesses"
          >
            {{ processPendingBusy ? '处理中…' : '让 AI 分析' }}
          </button>
          <button
            type="button"
            class="process-pending-dismiss"
            :disabled="processPendingBusy"
            @click="dismissPendingProcesses"
          >
            忽略
          </button>
        </div>

        <!-- 生成中排队的消息（仅当前会话）：可编辑放回输入框 / 移除 / 撤销，本轮结束后自动发送 -->
        <div v-if="activeQueuedCount || removedQueued" class="queue-bar">
          <span v-if="activeQueuedCount" class="queue-count">排队 {{ activeQueuedCount }}</span>
          <div
            v-for="entry in activeQueuedEntries"
            :key="`${entry.item.queuedAt}-${entry.index}`"
            class="queue-chip"
          >
            <span class="queue-chip-text" :title="entry.item.text">{{ entry.item.text }}</span>
            <button
              type="button"
              class="queue-chip-edit"
              :aria-label="`编辑排队消息：${entry.item.text}`"
              title="编辑（放回输入框）"
              @click="editQueued(entry)"
            >
              编辑
            </button>
            <button
              type="button"
              class="queue-chip-x"
              :aria-label="`移除排队消息：${entry.item.text}`"
              title="移除"
              @click="handleRemoveQueued(entry)"
            >
              ×
            </button>
          </div>
          <button
            v-if="activeQueuedCount"
            type="button"
            class="queue-clear"
            @click="clearAllQueued"
          >
            全部取消
          </button>
          <span
            v-if="removedQueued && removedQueued.key === activeQueueKey"
            class="queue-undo"
            role="status"
          >
            已移除
            <button type="button" class="queue-undo-btn" @click="undoRemoveQueued">
              撤销
            </button>
          </span>
        </div>

        <div class="input-box">
          <!-- 斜杠命令候选（与 CLI 同款命令） -->
          <div v-if="slash.open" class="mention-pop slash-pop" role="listbox" aria-label="斜杠命令">
            <div class="mention-head">命令（↑↓ 选择，Enter 填入 / 执行）</div>
            <div v-if="!slashItems.length" class="mention-empty">没有匹配的命令</div>
            <button
              v-for="(item, i) in slashItems"
              :key="item.name"
              type="button"
              :class="['mention-item', { active: i === slash.index }]"
              @mousedown.prevent="pickSlash(item)"
              @mouseenter="slash.index = i"
            >
              <span class="mention-name">
                {{ item.name }}<span class="slash-usage">{{ item.usage }}</span>
              </span>
              <span class="mention-path">{{ item.desc }}</span>
            </button>
          </div>
          <!-- 输入框 @ 引用的知识库文档候选 -->
          <div
            v-if="mention.open && mentionAvailable"
            class="mention-pop"
            role="listbox"
            aria-label="引用知识库文档或工作区文件"
          >
            <div class="mention-head">
              @ 引用（↑↓ 选择，Enter 确认）· 知识库文档会加入范围，工作区文件插入路径引用
            </div>
            <template v-if="kbEnabled">
              <div class="mention-group-head">知识库文档</div>
              <div v-if="mention.loading" class="mention-empty">加载文档列表…</div>
              <div v-else-if="!mentionDocItems.length" class="mention-empty">没有匹配的文档</div>
              <button
                v-for="(item, i) in mentionDocItems"
                :key="`doc:${item.path}`"
                type="button"
                :class="['mention-item', { active: mention.index === i }]"
                @mousedown.prevent="pickMention(item)"
                @mouseenter="mention.index = i"
              >
                <span class="mention-name">{{ item.name }}</span>
                <span class="mention-path">{{ item.path }}</span>
              </button>
            </template>
            <template v-if="workspaceFilesEnabled">
              <div class="mention-group-head">
                工作区文件
                <span class="mention-group-hint">插入 @路径，模型可用 read_file 读取</span>
              </div>
              <div v-if="mentionFilesLoading" class="mention-empty">加载工作区文件…</div>
              <div v-else-if="!mentionFileItems.length" class="mention-empty">没有匹配的工作区文件</div>
              <button
                v-for="(item, i) in mentionFileItems"
                :key="`file:${item.path}`"
                type="button"
                :class="['mention-item', { active: mention.index === mentionDocOffset + i }]"
                @mousedown.prevent="pickWorkspaceMention(item)"
                @mouseenter="mention.index = mentionDocOffset + i"
              >
                <span class="mention-name">{{ item.name }}</span>
                <span class="mention-path">{{ item.path }}</span>
              </button>
            </template>
          </div>
          <el-input
            ref="questionInput"
            v-model="question"
            type="textarea"
            :rows="1"
            resize="none"
            :placeholder="ghostVisible ? '' : '今天想聊点什么？'"
            @keydown="onComposerKeydown"
            @input="onComposerInput"
            @blur="closeMention"
            @paste="onPaste"
          />
          <!-- ghost 建议：叠在空输入框的文本起点上方，打字即消失 -->
          <div v-if="ghostVisible" class="ghost-suggestion" aria-hidden="true">
            <span class="ghost-suggestion-text">{{ ghostSuggestion }}</span>
          </div>
          <div class="composer-bar">
            <div class="composer-chips">
              <!-- 敏感操作确认模式快捷切换（对后续消息生效） -->
              <el-dropdown
                trigger="click"
                :disabled="loading || modeBusy"
                @command="onPermissionModeSwitch"
              >
                <!-- 自定义悬浮提示放在触发器包裹层内：el-tooltip 不能直接嵌在
                     el-dropdown 默认插槽里（ElOnlyChild 认不出组件根，点击打不开菜单） -->
                <span class="mode-chip-wrap">
                  <button
                    type="button"
                    :class="[
                      'composer-chip',
                      'mode-chip',
                      {
                        on: !['manual', 'ask'].includes(quickPermissionMode),
                        warn: ['bypass', 'allow'].includes(quickPermissionMode),
                      },
                    ]"
                    :disabled="loading || modeBusy"
                    :aria-label="`权限模式：${quickPermissionLabel} · ${quickPermissionEnvLabel}。${permissionChipTooltip}`"
                    aria-describedby="mode-chip-tip"
                  >
                    <el-icon :size="13"><Lock /></el-icon>{{ quickPermissionLabel }} · {{ quickPermissionEnvLabel }}
                  </button>
                  <span id="mode-chip-tip" class="mode-chip-tip" role="tooltip">
                    {{ permissionChipTooltip }}
                  </span>
                </span>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item command="manual">每次确认（manual）</el-dropdown-item>
                    <el-dropdown-item command="auto">自动（推荐）</el-dropdown-item>
                    <el-dropdown-item command="readonly">只读模式（硬只读）</el-dropdown-item>
                    <el-dropdown-item command="bypass" divided>Bypass（高级，host 强警告）</el-dropdown-item>
                    <el-dropdown-item command="__manage__" divided>管理审批规则…</el-dropdown-item>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
              <!-- 文档范围：只在知识库功能开启时显示 -->
              <el-tooltip :show-after="1000"
                v-if="useKnowledgeBase && kbEnabled"
                content="限定知识库检索范围（单文档 / 整本书）"
                placement="top"
               :hide-after="800">
                <button
                  type="button"
                  :class="['composer-chip', 'composer-scope', { on: !!kbScope }]"
                  :disabled="loading || hasSuspendedPending"
                  @click="openScopeDialog"
                >
                  <el-icon :size="13"><Document /></el-icon>
                  {{ kbScope ? `范围：${kbScope.label}` : '范围：全部' }}
                  <span
                    v-if="kbScope"
                    class="scope-clear"
                    title="清除范围"
                    @click.stop="clearScope"
                  >×</span>
                </button>
              </el-tooltip>
              <!-- 项目分支：与文档范围并排显示，点击列出本地分支并切换 -->
              <el-dropdown
                v-if="workspaceBranchText"
                trigger="click"
                max-height="320px"
                popper-class="branch-dropdown-menu"
                :disabled="branchChipDisabled"
                @visible-change="onBranchDropdownVisible"
                @command="onSelectBranch"
              >
                <span class="branch-chip-wrap">
                  <button
                    type="button"
                    :class="['composer-chip', 'composer-branch', { on: !!workspaceBranchText }]"
                    :disabled="branchChipDisabled"
                    :title="branchChipTitle"
                  >
                    <el-icon :size="13"><Share /></el-icon>
                    <span class="branch-chip-name">{{ workspaceBranchText }}</span>
                    <span
                      v-if="workspaceInfo?.dirty?.total"
                      class="branch-dirty-dot"
                      aria-hidden="true"
                    >●</span>
                    <el-icon v-if="!branchChipDisabled" class="branch-caret" :size="11">
                      <ArrowDown />
                    </el-icon>
                  </button>
                </span>
                <template #dropdown>
                  <el-dropdown-menu>
                    <el-dropdown-item disabled class="branch-menu-title">
                      切换分支 · {{ currentWorkspaceName || '当前工作区' }}
                    </el-dropdown-item>
                    <el-dropdown-item v-if="branchesLoading" disabled>
                      读取分支列表…
                    </el-dropdown-item>
                    <el-dropdown-item v-else-if="branchesError" disabled>
                      {{ branchesError }}
                    </el-dropdown-item>
                    <el-dropdown-item v-else-if="!branches.length" disabled>
                      没有本地分支
                    </el-dropdown-item>
                    <template v-else>
                      <el-dropdown-item
                        v-for="item in branches"
                        :key="item.name"
                        :command="item.name"
                        :disabled="item.current || !!branchSwitching"
                      >
                        <span class="branch-item">
                          <span class="branch-item-name" :title="item.name">{{ item.name }}</span>
                          <span v-if="item.current" class="branch-item-tag">当前</span>
                          <span v-else-if="branchSwitching === item.name" class="branch-item-tag">
                            切换中…
                          </span>
                        </span>
                      </el-dropdown-item>
                    </template>
                  </el-dropdown-menu>
                </template>
              </el-dropdown>
              <!-- 多文档对比快捷入口（C2）：范围里选了 ≥2 篇文档时出现 -->
              <el-tooltip
                v-if="canCompareScope"
                :show-after="600"
                content="填充多文档对比提示词（当前范围已选多篇文档，发送前可补充关注维度）"
                placement="top"
                :hide-after="600"
              >
                <button
                  type="button"
                  class="composer-chip composer-compare"
                  :disabled="loading || hasSuspendedPending"
                  @click="fillComparePrompt"
                >
                  <el-icon :size="13"><DataAnalysis /></el-icon>
                  对比这些文档
                </button>
              </el-tooltip>
            </div>
            <div class="composer-right">
              <!-- 迷你上下文占用环：颜色随占用变化，hover 简洁占用，点击打开右侧上下文面板 -->
              <ContextMeter
                v-if="activeId != null && contextStats"
                :stats="contextStats"
                :compacting="compacting"
                @open="openContextPanel"
              />
              <!-- 其余输入选项收进符号菜单（向上弹出） -->
              <el-popover
                placement="top-end"
                :width="300"
                trigger="click"
                popper-class="composer-more-pop"
              >
                <template #reference>
                  <button
                    type="button"
                    class="attach-btn composer-more-btn"
                    aria-label="更多输入选项"
                    title="更多输入选项（自动 / 联网 / 知识库 / 模板）"
                  >
                    <el-icon :size="17"><MoreFilled /></el-icon>
                  </button>
                </template>
                <div class="composer-more">
                  <div class="composer-more-row">
                    <span class="composer-more-label">
                      <el-icon :size="13"><MagicStick /></el-icon>自动模式
                    </span>
                    <el-switch
                      :model-value="toolMode === 'auto'"
                      :disabled="loading"
                      size="small"
                      @update:model-value="setAutoMode"
                    />
                  </div>
                  <div class="composer-more-row">
                    <span class="composer-more-label">
                      <el-icon :size="13"><Position /></el-icon>联网搜索
                    </span>
                    <el-switch
                      v-model="useWebSearch"
                      :disabled="loading || toolMode === 'auto'"
                      size="small"
                    />
                  </div>
                  <div v-if="kbEnabled" class="composer-more-row">
                    <span class="composer-more-label">
                      <el-icon :size="13"><Collection /></el-icon>知识库
                    </span>
                    <el-switch
                      v-model="useKnowledgeBase"
                      :disabled="loading || toolMode === 'auto'"
                      size="small"
                    />
                  </div>
                  <div class="composer-more-row">
                    <span class="composer-more-label">
                      <el-icon :size="13"><Memo /></el-icon>模板
                    </span>
                    <el-select
                      v-model="templateId"
                      size="small"
                      class="composer-more-select"
                      placeholder="模板"
                      :disabled="loading || hasSuspendedPending"
                    >
                      <el-option label="默认模板" :value="0" />
                      <el-option
                        v-for="t in availableTemplates"
                        :key="t.id"
                        :label="t.name"
                        :value="t.id"
                      />
                    </el-select>
                  </div>
                  <div v-if="activeId && promptLockTag" class="composer-more-row">
                    <span class="composer-more-label">
                      <el-icon :size="13"><Lock /></el-icon>提示词
                    </span>
                    <el-tag
                      :type="promptLockTag.type"
                      size="small"
                      class="composer-prompt-tag"
                      :title="
                        promptLockTag.upgradable
                          ? '有新提示词版本可应用（会断一次前缀缓存）'
                          : '本会话锁定的提示词版本'
                      "
                      @click="openSessionPrompt"
                    >
                      {{ promptLockTag.text }}
                      <span v-if="promptLockTag.upgradable" class="prompt-dot" />
                    </el-tag>
                  </div>
                  <div class="composer-more-tip">
                    输入 / 查看命令 · Enter 发送 · Shift+Enter 换行
                  </div>
                </div>
              </el-popover>
              <el-tooltip :show-after="1000"
                content="上传图片或文档（支持 Ctrl+V 粘贴、拖拽）"
                placement="top"
               :hide-after="800">
                <button
                  type="button"
                  class="attach-btn"
                  aria-label="上传图片或文档"
                  @click="attachInputRef.click()"
                >
                  <el-icon :size="17"><Picture /></el-icon>
                </button>
              </el-tooltip>
              <input
                ref="attachInputRef"
                type="file"
                accept="image/*,.pdf,.doc,.docx,.xlsx,.csv,.epub,.txt,.md,.json,.py,.js,.ts,.vue,.html,.css,.xml,.yaml,.yml,.log,.sql,.sh,.ps1,.bat"
                multiple
                class="hidden-file-input"
                @change="onAttachFiles"
              />
              <span
                v-if="activeQueuedCount"
                class="queue-send-badge"
                role="status"
              >
                已排队 {{ activeQueuedCount }} 条
              </span>
              <el-button
                v-if="isViewingRun"
                circle
                class="send-btn stop-btn"
                aria-label="停止生成"
                title="停止当前会话生成"
                @click="stop"
              >
                <el-icon :size="16"><VideoPause /></el-icon>
              </el-button>
              <el-button
                v-else
                type="primary"
                circle
                class="send-btn"
                :aria-label="activeQueuedCount ? `发送（已排队 ${activeQueuedCount} 条）` : '发送'"
                :title="activeQueuedCount ? `发送（已排队 ${activeQueuedCount} 条）` : '发送'"
                :disabled="
                  hasSuspendedPending ||
                  uploadingAttachments ||
                  (!question.trim() && !attachedImages.length && !attachedFiles.length)
                "
                @click="sendOrCommand"
              >
                <el-icon :size="16"><Promotion /></el-icon>
              </el-button>
            </div>
          </div>
        </div>
        <div class="input-foot">
          <kbd>Enter</kbd> 发送 · <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行 ·
          <kbd>/</kbd> 命令 · <kbd>@</kbd> 引用文档 · <kbd>↑</kbd> 历史 ·
          <kbd>Ctrl</kbd> + <kbd>K</kbd> 快速切换 · <kbd>Ctrl</kbd> + <kbd>F</kbd> 查找 ·
          <button
            type="button"
            class="input-foot-help"
            title="打开命令与快捷键"
            @click="slashHelpVisible = true"
          >
            <kbd>?</kbd> 快捷键
          </button>
        </div>
      </div>
      </div>

      <!-- 桌面端本地终端：右侧停靠（多标签，可拖宽；收起/切标签后后台命令继续运行） -->
      <ResizeHandle
        v-if="terminalEnabled && terminalState.open"
        var-name="--terminal-width"
        :min="280"
        :max="720"
        store-key="rag_terminal_width"
        target="next"
        invert
        label="拖动调整终端宽度"
      />
      <TerminalPanel v-if="terminalEnabled" />

      <!-- 右侧会话面板（仿 Claude 桌面端）：拖拽条放在面板左侧，贴着聊天区 -->
      <ResizeHandle
        v-if="inspectorVisible"
        var-name="--inspector-width"
        :min="220"
        :max="480"
        store-key="rag_inspector_width"
        target="next"
        invert
        label="拖动调整会话面板宽度"
      />
      <WorkspacePanel
        v-if="inspectorVisible"
        ref="workspacePanelRef"
        :session="activeSession"
        :workspace="currentWorkspace"
        :workspace-name="currentWorkspaceName"
        :workspace-trusted="currentWorkspaceTrusted"
        :workspace-trust-known="currentWorkspaceTrustKnown"
        :workspace-trust-required="workspaceNamesState.strictMode"
        :template-name="panelTemplateName"
        :prompt-tag="promptLockTag"
        :message-count="messages.length"
        :messages="messages"
        :active-id="activeId"
        :loading="loading"
        :plan="panelTask.plan"
        :todos="panelTask.todos"
        :plan-done="panelTask.planDone"
        :plan-total="panelTask.planTotal"
        :running="isViewingRun"
        :run-id="isViewingRun ? turn.runId || '' : ''"
        :stats="contextStats"
        :context-loading="panelContextLoading"
        :context-error="panelContextError"
        :compacting="compacting"
        :auto-compact-saving="autoCompactSaving"
        :context-window-saving="contextWindowSaving"
        :git-info="workspaceInfo"
        :git-loading="workspaceInfoLoading"
        :git-error="workspaceInfoError"
        :detail="inspectorDetail"
        @change-workspace="openWorkspaceDialog"
        @rename-workspace="promptRenameWorkspace"
        @trust-workspace="trustWorkspaceDirect"
        @untrust-workspace="untrustWorkspaceWithConfirm"
        @refresh-context="refreshPanelContext"
        @compact="handleCompact"
        @auto-compact="handleAutoCompactChange"
        @context-window="handleContextWindowChange"
        @open-detail="openInspectorDetail"
        @close-detail="closeInspectorDetail"
        @changes-undone="loadWorkspaceInfo(currentWorkspace, { force: true })"
      />
      </div>
    </main>

    <!-- 模板管理对话框 -->
    <el-dialog v-model="templateManagerVisible" title="提示词模板管理" width="760px">
      <div class="tpl-list">
        <div v-for="t in templates" :key="t.id" class="tpl-item">
          <div class="tpl-info">
            <div class="tpl-name-row">
              <span class="tpl-name">{{ t.name }}</span>
              <el-tag v-if="t.is_system" size="small" type="info">内置</el-tag>
              <el-tag v-else size="small" type="success">自定义</el-tag>
              <el-tag v-if="t.archived" size="small" type="warning">已归档</el-tag>
              <el-tag v-if="t.latest_version_no" size="small" effect="plain">
                v{{ t.latest_version_no }}
              </el-tag>
              <el-tag
                v-if="t.conversation_count"
                size="small"
                type="warning"
                effect="plain"
              >
                {{ t.conversation_count }} 个会话使用
              </el-tag>
            </div>
            <div class="tpl-desc">{{ t.description || '暂无描述' }}</div>
          </div>
          <div class="tpl-actions">
            <el-button size="small" text @click="openTemplateVersions(t)">版本</el-button>
            <el-button size="small" text @click="handleCloneTemplate(t)">克隆</el-button>
            <el-button v-if="!t.is_system" size="small" text @click="handleArchiveTemplate(t)">
              {{ t.archived ? '恢复' : '归档' }}
            </el-button>
            <el-button size="small" :disabled="t.archived" @click="openTemplateEdit(t)">编辑</el-button>
            <el-button
              v-if="!t.is_system && !t.conversation_count"
              size="small"
              type="danger"
              @click="handleDeleteTemplate(t)"
            >
              删除
            </el-button>
          </div>
        </div>
      </div>
      <div class="tpl-footer">
        <el-button type="primary" plain class="tpl-create" @click="openTemplateEdit(null)">
          新建模板
        </el-button>
        <el-button plain @click="openPromptFragments">系统片段</el-button>
        <el-button plain @click="auditPromptHealth">体检</el-button>
        <el-button plain @click="openDefaultTemplate">默认模板</el-button>
      </div>

      <el-dialog
        v-model="templateEditVisible"
        :title="templateForm.id ? '编辑模板' : '新建模板'"
        width="640px"
        append-to-body
      >
        <el-form :model="templateForm" label-width="60px">
          <el-form-item label="名称">
            <el-input v-model="templateForm.name" placeholder="模板名称" />
          </el-form-item>
          <el-form-item label="分类">
            <el-select v-model="templateForm.category">
              <el-option label="通用" value="general" />
              <el-option label="知识库" value="knowledge" />
              <el-option label="编程" value="coding" />
              <el-option label="写作" value="writing" />
              <el-option label="翻译" value="translate" />
            </el-select>
          </el-form-item>
          <el-form-item label="描述">
            <el-input v-model="templateForm.description" placeholder="一句话说明用途" />
          </el-form-item>
          <el-form-item label="内容">
            <el-input
              v-model="templateForm.content"
              type="textarea"
              :rows="12"
              placeholder="提示词内容"
            />
          </el-form-item>
          <el-form-item label="版本说明">
            <el-input
              v-model="templateForm.versionNote"
              placeholder="本次改动说明（可选，写入版本历史）"
            />
          </el-form-item>
        </el-form>
        <template #footer>
          <el-button text @click="normalizeTemplateBreaks">合并换行</el-button>
          <el-button text @click="openTemplatePreview">预览</el-button>
          <el-button @click="templateEditVisible = false">取消</el-button>
          <el-button type="primary" @click="saveTemplate">保存</el-button>
        </template>
      </el-dialog>
    </el-dialog>

    <el-dialog
      v-model="defaultTemplateVisible"
      title="默认助手（内置，只读）"
      width="760px"
      append-to-body
    >
      <div v-if="defaultTemplate" class="default-template-meta">
        {{ defaultTemplate.name }} · v{{ defaultTemplate.latest_version_no ?? '?' }}
        · {{ defaultTemplate.content.length }} 字
        <span v-if="defaultTemplate.description"> · {{ defaultTemplate.description }}</span>
      </div>
      <pre class="default-template-content">{{ defaultTemplate?.content }}</pre>
      <template #footer>
        <el-button @click="defaultTemplateVisible = false">关闭</el-button>
      </template>
    </el-dialog>

    <PromptVersionsDialog
      v-model="templateVersionsVisible"
      kind="template"
      :target-id="templateVersionTarget.id"
      :title="`版本历史 · ${templateVersionTarget.title}`"
      :readonly="templateVersionTarget.readonly"
      @changed="onPromptArtifactsChanged"
    />
    <PromptFragmentsPanel
      v-model="promptFragmentsVisible"
      @changed="onPromptArtifactsChanged"
    />
    <PromptPreviewDialog
      v-model="templatePreviewVisible"
      :request="templatePreviewRequest"
      :title="`模板预览 · ${templateForm.name || '未命名'}`"
    />
    <SessionPromptPanel
      v-model="sessionPromptVisible"
      :conversation-id="activeId"
      @applied="onSessionPromptApplied"
    />

    <!-- 会话快照时间线（原生检查点）：可回滚消息与任务清单到任意最近快照 -->
    <el-drawer v-model="timelineVisible" title="会话快照" size="440px">
      <AsyncErrorBar
        v-if="timelineError"
        :message="timelineError"
        :loading="timelineLoading"
        @retry="openTimeline"
      />
      <div v-else-if="timelineLoading" class="timeline-hint timeline-skeleton">
        <el-skeleton :rows="4" animated />
      </div>
      <div v-else-if="!timelineItems.length" class="timeline-hint">
        暂无快照（每轮收尾后按「高级参数 → 每会话保留快照数」裁剪保留最近若干条）
      </div>
      <div v-else class="timeline-list">
        <div v-for="(cp, i) in timelineItems" :key="cp.checkpoint_id" class="timeline-item">
          <div class="timeline-head">
            <span class="timeline-time">{{ formatCheckpointTime(cp.created_at) }}</span>
            <el-tag v-if="i === 0" size="small" type="success">最新</el-tag>
            <el-button size="small" text type="primary" @click="rollbackTo(cp)">
              回滚到此
            </el-button>
          </div>
          <div class="timeline-meta">
            消息 {{ cp.messages }} · 计划 {{ (cp.plan || []).length }} 步（完成
            {{ cp.plan_done_count || 0 }}） · 来源 {{ cp.sources_count || 0 }}
          </div>
          <div v-if="cp.plan && cp.plan.length" class="timeline-plan">
            {{ cp.plan.slice(0, 3).join('；') }}{{ cp.plan.length > 3 ? ' …' : '' }}
          </div>
        </div>
      </div>
    </el-drawer>

    <!-- 知识库范围选择：单文档 / 整本书 / 按分类与标签缩小 -->
    <el-dialog
      v-model="scopeDialogVisible"
      title="限定知识库范围"
      width="560px"
      append-to-body
    >
      <el-input
        v-model="scopeQuery"
        placeholder="搜索文档或书名"
        clearable
        class="scope-search"
      />
      <div class="scope-filters">
        <el-select
          v-model="scopeCategory"
          clearable
          placeholder="按分类缩小"
          size="small"
          class="scope-filter-select"
          @change="clearScopeDocDraft"
        >
          <el-option
            v-for="c in scopeCategories"
            :key="c.value"
            :label="`${c.value}（${c.count}）`"
            :value="c.value"
          />
        </el-select>
        <el-select
          v-model="scopeTags"
          multiple
          collapse-tags
          clearable
          filterable
          placeholder="按标签缩小（需全部命中）"
          size="small"
          class="scope-filter-select"
          @change="clearScopeDocDraft"
        >
          <el-option
            v-for="t in scopeTagOptions"
            :key="t.value"
            :label="`${t.value}（${t.count}）`"
            :value="t.value"
          />
        </el-select>
        <el-button
          v-if="scopeCategory || scopeTags.length"
          size="small"
          link
          @click="clearScopeFilters"
        >
          清除
        </el-button>
      </div>
      <div class="scope-filter-hint">
        <template v-if="scopeCategory || scopeTags.length">
          {{ scopeFilterLabel }}；不勾选具体文档时按整组作为本轮范围。
        </template>
        <template v-else>勾选文档/书名；也可用分类、标签快速缩小后整组选择。</template>
      </div>
      <div class="scope-list">
        <el-checkbox-group v-model="scopeDraft" class="scope-group">
          <el-checkbox
            v-for="opt in filteredScopeOptions"
            :key="opt.key"
            :value="opt.key"
            class="scope-option"
          >
            <span class="scope-option-label">{{ opt.label }}</span>
            <span class="scope-option-meta">{{ opt.meta }}</span>
          </el-checkbox>
        </el-checkbox-group>
        <div v-if="!filteredScopeOptions.length" class="scope-empty">
          没有匹配的文档
        </div>
      </div>
      <template #footer>
        <el-button text @click="clearDraft">清空</el-button>
        <el-button @click="scopeDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="applyScope">应用</el-button>
      </template>
    </el-dialog>

    <!-- 工作区选择：会话归组 + 文件/命令工具工作根 -->
    <el-dialog
      v-model="workspaceDialogVisible"
      title="选择工作区"
      width="560px"
      append-to-body
    >
      <div class="workspace-dialog">
        <div v-if="workspaceOptions.length" class="workspace-quick">
          <button
            v-for="opt in workspaceOptions"
            :key="opt.path"
            type="button"
            :class="['workspace-option', { active: workspaceDraft === opt.path }]"
            @click="workspaceDraft = opt.path"
            @contextmenu.prevent="openWorkspaceOptionMenu($event, opt)"
          >
            <el-icon :size="13"><FolderOpened /></el-icon>
            <span class="workspace-option-name">{{ opt.name }}</span>
            <span class="workspace-option-path">{{ opt.path }}</span>
          </button>
          <button
            type="button"
            :class="['workspace-option', { active: !workspaceDraft }]"
            @click="workspaceDraft = ''"
          >
            <el-icon :size="13"><FolderOpened /></el-icon>
            <span class="workspace-option-name">默认工作区</span>
            <span class="workspace-option-path">不绑定工作目录</span>
          </button>
        </div>
        <div class="workspace-dialog-label">会话工作区目录</div>
        <DirPicker v-model="workspaceDraft" placeholder="留空 = 默认工作区" />
        <div class="workspace-dialog-tip">
          本会话的文件与命令工具以此目录为工作根，会话列表也按工作区分组；
          若设置页配置了「全局工作区根目录」，工具实际以全局目录为准。
        </div>
      </div>
      <template #footer>
        <el-button @click="workspaceDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="workspaceSaving" @click="confirmWorkspace">
          确定
        </el-button>
      </template>
    </el-dialog>

    <!-- 存为笔记确认：先选择入库/仅存盘与位置，再落盘 -->
    <el-dialog
      v-model="noteDialog.visible"
      title="存为笔记"
      width="560px"
      append-to-body
      :close-on-click-modal="false"
      :close-on-press-escape="!noteDialog.saving"
      :show-close="!noteDialog.saving"
    >
      <div class="note-dialog">
        <div class="note-field">
          <div class="workspace-dialog-label">标题</div>
          <el-input
            v-model="noteDialog.title"
            maxlength="120"
            clearable
            placeholder="笔记标题（留空将用回答首行）"
            :disabled="noteDialog.saving"
          />
        </div>
        <div class="note-field">
          <div class="workspace-dialog-label">保存方式</div>
          <div class="note-choice-list" role="radiogroup" aria-label="保存方式">
            <button
              type="button"
              class="note-choice"
              :class="{ active: noteDialog.storage === 'knowledge' }"
              role="radio"
              :aria-checked="noteDialog.storage === 'knowledge' ? 'true' : 'false'"
              :disabled="noteDialog.saving"
              @click="noteDialog.storage = 'knowledge'"
            >
              <el-icon :size="15"><Collection /></el-icon>
              <span class="note-choice-body">
                <span class="note-choice-title">入库（加入知识库）</span>
                <span class="note-choice-desc">保存到知识库数据目录并后台索引，可在「知识库」中查看与检索</span>
              </span>
            </button>
            <button
              type="button"
              class="note-choice"
              :class="{ active: noteDialog.storage === 'disk' }"
              role="radio"
              :aria-checked="noteDialog.storage === 'disk' ? 'true' : 'false'"
              :disabled="noteDialog.saving"
              @click="noteDialog.storage = 'disk'"
            >
              <el-icon :size="15"><FolderOpened /></el-icon>
              <span class="note-choice-body">
                <span class="note-choice-title">仅存盘（不入库）</span>
                <span class="note-choice-desc">只保存 Markdown 文件到指定位置，不加入知识库索引</span>
              </span>
            </button>
          </div>
        </div>
        <div class="note-field">
          <div class="workspace-dialog-label">保存位置</div>
          <template v-if="noteDialog.storage === 'knowledge'">
            <div class="note-path-box">
              <el-icon :size="14"><Collection /></el-icon>
              <span class="note-path-text">
                {{ noteDialog.dataDir || (noteDialog.optionsLoading ? '正在读取知识库数据目录…' : noteDialog.optionsError ? `读取目录失败：${noteDialog.optionsError}` : '知识库数据目录（由后端设置决定）') }}
              </span>
            </div>
            <div class="workspace-dialog-tip">
              文件名：笔记-&lt;标题&gt;-&lt;时间&gt;.md；保存后自动触发后台增量入库。
            </div>
          </template>
          <template v-else>
            <div
              v-if="noteDialog.workspace"
              class="note-choice-list"
              role="radiogroup"
              aria-label="存盘位置"
            >
              <button
                type="button"
                class="note-choice"
                :class="{ active: noteDialog.diskTarget === 'workspace' }"
                role="radio"
                :aria-checked="noteDialog.diskTarget === 'workspace' ? 'true' : 'false'"
                :disabled="noteDialog.saving"
                @click="noteDialog.diskTarget = 'workspace'"
              >
                <el-icon :size="15"><FolderOpened /></el-icon>
                <span class="note-choice-body">
                  <span class="note-choice-title">当前工作区</span>
                  <span class="note-choice-desc note-path-text">{{ noteWorkspaceTarget }}</span>
                </span>
              </button>
              <button
                type="button"
                class="note-choice"
                :class="{ active: noteDialog.diskTarget === 'directory' }"
                role="radio"
                :aria-checked="noteDialog.diskTarget === 'directory' ? 'true' : 'false'"
                :disabled="noteDialog.saving"
                @click="noteDialog.diskTarget = 'directory'"
              >
                <el-icon :size="15"><FolderOpened /></el-icon>
                <span class="note-choice-body">
                  <span class="note-choice-title">自选目录</span>
                  <span class="note-choice-desc">直接保存到下方目录根下，不创建子目录</span>
                </span>
              </button>
            </div>
            <template v-if="!noteDialog.workspace || noteDialog.diskTarget === 'directory'">
              <DirPicker
                v-model="noteDialog.directory"
                placeholder="选择保存目录（必选）"
              />
              <div class="workspace-dialog-tip">
                仅存盘不会加入知识库索引；文件直接保存在所选目录。
              </div>
            </template>
          </template>
        </div>
      </div>
      <template #footer>
        <el-button :disabled="noteDialog.saving" @click="noteDialog.visible = false">取消</el-button>
        <el-button
          type="primary"
          :loading="noteDialog.saving"
          :disabled="!canConfirmSaveNote"
          @click="confirmSaveNote"
        >
          确认保存
        </el-button>
      </template>
    </el-dialog>

    <!-- 斜杠命令帮助（/help 或输入框外按 ?）：与 CLI 同款命令的网页版说明 + 快捷键速查 -->
    <el-dialog v-model="slashHelpVisible" title="命令与快捷键" width="640px" append-to-body>
      <div class="slash-help">
        <div v-for="item in SLASH_COMMANDS" :key="item.name" class="slash-help-row">
          <code class="slash-help-name">{{ item.name }}{{ item.usage }}</code>
          <span class="slash-help-desc">{{ item.desc }}</span>
        </div>
        <div class="slash-help-tip">
          输入 / 弹出命令面板，↑↓ 选择、Enter 填入或执行；带参数的命令按提示补全后回车。
        </div>
        <div class="shortcut-help">
          <div class="shortcut-help-title">快捷键</div>
          <div
            v-for="group in shortcutHelpGroups"
            :key="group.title"
            class="shortcut-group"
          >
            <div class="shortcut-group-title">{{ group.title }}</div>
            <div v-for="row in group.items" :key="row.desc" class="shortcut-row">
              <span class="shortcut-keys">
                <kbd v-for="k in row.keys" :key="k">{{ k }}</kbd>
              </span>
              <span class="shortcut-desc">{{ row.desc }}</span>
            </div>
          </div>
        </div>
      </div>
    </el-dialog>

    <!-- Ctrl/⌘+K 快速切换：会话搜索 + 操作 + 斜杠命令 + 设置页签 + 供应商 -->
    <CommandPalette
      v-model="paletteOpen"
      :sessions="sessions"
      :providers="quickProviders"
      :permission-mode="quickPermissionMode"
      @select="onPaletteSelect"
    />

    <!-- 图片大图预览：待发送缩略图与已发送图片均可点击查看 -->
    <el-image-viewer
      v-if="imagePreviewUrl"
      :url-list="[imagePreviewUrl]"
      hide-on-click-modal
      teleported
      @close="imagePreviewUrl = ''"
    />

    <!-- 引用「查看原文」文档查看器：由 App.vue 统一挂载（跨路由唯一实例） -->
  </div>
</template>

<script setup>
import { computed, inject, nextTick, onActivated, onBeforeUnmount, onDeactivated, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { pickGreeting } from '../utils/greetings.js'
import { SLASH_COMMANDS, runSlashCommand, slashMatches } from '../composables/useSlashCommands.js'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import {
  ArrowDown,
  ArrowRight,
  Back,
  Bottom,
  Clock,
  Collection,
  CopyDocument,
  DataAnalysis,
  DataBoard,
  Document,
  Expand,
  Fold,
  FolderOpened,
  Histogram,
  List,
  Lock,
  MagicStick,
  Memo,
  Monitor,
  MoreFilled,
  Notebook,
  Operation,
  Picture,
  Position,
  Promotion,
  RefreshLeft,
  RefreshRight,
  Search,
  Share,
  User,
  VideoPause,
  WarningFilled,
  Close,
  Download,
} from '@element-plus/icons-vue'
import MarkdownContent from '../components/MarkdownContent.vue'
import AsyncErrorBar from '../components/AsyncErrorBar.vue'
import DirPicker from '../components/DirPicker.vue'
import WorkspacePanel from '../components/chat/WorkspacePanel.vue'
import PermissionCard from '../components/chat/PermissionCard.vue'
import PlanApprovalCard from '../components/chat/PlanApprovalCard.vue'
import QuestionCard from '../components/chat/QuestionCard.vue'
import McpTrustCard from '../components/chat/McpTrustCard.vue'
import ToolTraceList from '../components/chat/ToolTraceList.vue'
import AutoOperationsPanel from '../components/runs/AutoOperationsPanel.vue'
import SourceList from '../components/chat/SourceList.vue'
import TodoPanel from '../components/chat/TodoPanel.vue'
import SessionList from '../components/chat/SessionList.vue'
import OnboardingCard from '../components/chat/OnboardingCard.vue'
import ContextMeter from '../components/chat/ContextMeter.vue'
import CommandPalette from '../components/chat/CommandPalette.vue'
import ErrorCard from '../components/chat/ErrorCard.vue'
import UsageFold from '../components/chat/UsageFold.vue'
import ResizeHandle from '../components/ResizeHandle.vue'
import TerminalPanel from '../components/TerminalPanel.vue'
import PromptFragmentsPanel from '../components/prompt/PromptFragmentsPanel.vue'
import PromptPreviewDialog from '../components/prompt/PromptPreviewDialog.vue'
import PromptVersionsDialog from '../components/prompt/PromptVersionsDialog.vue'
import SessionPromptPanel from '../components/prompt/SessionPromptPanel.vue'

import { useAttachments } from '../composables/useAttachments'
import { useChatContext } from '../composables/useChatContext'
import { useChatPreferences } from '../composables/useChatPreferences'
import { useChatScroll } from '../composables/useChatScroll'
import { useChatSessions } from '../composables/useChatSessions'
import { useChatStream } from '../composables/useChatStream'
import { useSessionStatus } from '../composables/useSessionStatus.js'
import { countWaitingSessions } from '../utils/sessionStatus.js'
import { queueKey, peekFor, dropConversation, take as takeQueued } from '../utils/sendQueue.js'
import { useChatTurn } from '../composables/useChatTurn'
import { useChatViewer } from '../composables/useChatViewer'
import { useWorkspaceInfo } from '../composables/useWorkspaceInfo'
import {
  isWorkspaceTrusted,
  loadWorkspaceNames,
  renameWorkspace,
  trustWorkspaceAndRefresh,
  untrustWorkspaceAndRefresh,
  workspaceDefaultName,
  workspaceNameFor,
  workspaceNamesState,
  workspaceTrustedState,
} from '../composables/useWorkspaceNames.js'
import { openContextMenu } from '../utils/contextMenu.js'
import { openDirectoryInExplorer } from '../composables/useDesktopFiles.js'
import {
  closePanel as closeTerminalPanel,
  dropTerminalSession,
  ensureTerminalInfo,
  initTerminal,
  setTerminalAnalysisHandler,
  setTerminalContext,
  stopConversationCommands,
  terminalFailurePrompt,
  terminalRunningCount,
  terminalRunningCountFor,
  terminalState,
  terminalSupported,
  togglePanel as toggleTerminalPanel,
} from '../composables/useTerminal'
import { buildProcessAnalyzePrompt } from '../utils/terminalPrompt.js'
import { useKbScope } from '../composables/useKbScope'
import { chatSeed, consumeChatSeed } from '../composables/useChatSeed'
import { usePromptAdmin } from '../composables/usePromptAdmin'
import { useQuickSwitch } from '../composables/useQuickSwitch'
import { useSuggestions } from '../composables/useSuggestions'
import { useSuspension } from '../composables/useSuspension'
import { useToolStatus } from '../composables/useToolStatus'
import { useFindInSession } from '../composables/useFindInSession'
import {
  capabilityEnabled,
  capabilityInstalled,
  capabilityState,
} from '../composables/useCapabilities'
import { answerLearningRecord, deliverSessionProcess, dismissLearningRecord, dismissSessionProcess, getLearningRecord, getNextSuggestions, getNoteOptions, interruptSessionProcesses, listSessionProcesses, listWorkspaceFiles, retryLearningRecord, revertLearningAction, saveAnswerNote, searchConversations, setMessageFeedback, updateConversation, exportConversation } from '../api'
import { saveBlob } from '../utils/download'
import { isFailed, toolName } from '../composables/useChatUtils'
import { classifyError, extractFailureDetail } from '../utils/errorCard.js'
import { buildLocalNextSuggestions } from '../utils/nextSuggestions'
import {
  detectShortcutPlatform,
  formatShortcutKeys,
  isEditableTarget,
  nextPermissionMode,
  SHORTCUT_GROUPS,
} from '../utils/shortcuts.js'
import { loadHistory, rememberSent, saveHistory, stepHistory } from '../utils/inputHistory.js'
import { formatMatchCounter } from '../utils/findInSession.js'
import { desktopShell } from '../utils/desktopShell.js'

// keep-alive 按组件名匹配，显式声明
defineOptions({ name: 'ChatView' })

const question = ref('')
const loading = ref(false)
const messages = ref([])
const messagesRef = ref(null)
const questionInput = ref(null)
// 读屏完成播报文本（流式过程中保持为空，只在整轮结束时更新）
const srAnnouncement = ref('')

/** 失败消息 → 错误卡片分类数据；成功消息返回 null */
function msgError(msg) {
  if (!msg || msg.role !== 'assistant') return null
  if (msg.error) return classifyError(msg.error)
  if (isFailed(msg.content)) {
    return classifyError({ message: extractFailureDetail(msg.content) })
  }
  return null
}

/** 错误卡片一键动作（重试复用重新生成；设置按分类跳对应页签） */
function onErrorAction(msg, action) {
  const id = action?.id
  if (id === 'retry') {
    const last = messages.value[messages.value.length - 1]
    if (msg === last) regenerateLast()
    else ElMessage.info('只能重试最后一条回答；请先删除或回退其后的消息')
    return
  }
  if (id === 'switch_provider') {
    openSettingsTab?.('models')
    return
  }
  if (id === 'open_settings') {
    openSettingsTab?.(action?.target || 'models')
    return
  }
  if (id === 'check_network') {
    ElMessageBox.alert(
      '请依次检查：① 本机网络是否可用；② 系统代理 / Clash 等是否在运行（本地后端需绕过代理直连）；③ 供应商 base_url 是否可访问（可在「设置 → 模型」点「测试连接」）。',
      '检查网络/代理',
      { confirmButtonText: '知道了' },
    ).catch(() => {})
    return
  }
  if (id === 'view_logs') {
    if (desktopShell.openLogs?.()) return
    ElMessage.info('日志位于 backend/logs/app.log（桌面端可在「设置 → 应用设置」打开日志目录）')
  }
}
const templateId = ref(0)
const sessionCollapsed = ref(false)

// 单列布局：导航与会话列表同列（App 提供 appearance 实例）
const appearance = inject('settingsAppearance', null)
// 知识库扩展是否启用：关闭时不展示 KB 开关 / 范围选择 / 入口（后端同样硬门控）
const kbEnabled = computed(() => capabilityEnabled('knowledge_base'))
// 跨组件打开设置指定标签（App.vue 提供；斜杠命令 /memory /mcp /skills 用）
const openSettingsTab = inject('openSettingsTab', null)

/** 欢迎页能力标签：跳到对应功能页或设置标签 */
function openCapability(key) {
  if (key === 'kb') {
    if (kbEnabled.value) router.push('/knowledge')
    else openSettingsTab?.('extensions')
  } else if (key === 'web') {
    openSettingsTab?.('search')
  } else if (key === 'vision') {
    openSettingsTab?.('models')
  } else if (key === 'tools') {
    openSettingsTab?.('tools')
  } else if (key === 'memory') {
    openSettingsTab?.('memory')
  }
}
// 全局文档查看器（App.vue 唯一实例；引用跳转/来源卡片都走它）
const docViewerApi = inject('docViewerApi', null)

/** 自动模式开关（符号菜单里的 el-switch） */
function setAutoMode(value) {
  toolMode.value = value ? 'auto' : 'manual'
}
// 侧栏固定/悬浮：悬浮态下点标题左侧的图标即可固定回来
const sidebarFloating = computed(() => !!appearance?.sidebarCollapsed?.value)
const canToggleSidebar = computed(() => !!appearance && appearance.layoutMode.value !== 'topbar')

function toggleSidebarPinned() {
  if (!appearance?.sidebarCollapsed) return
  appearance.sidebarCollapsed.value = !appearance.sidebarCollapsed.value
  // 从悬浮态固定回来时，把导航列重置为展开宽度内的默认值（不覆盖用户拖过的宽度）
  document.documentElement.dataset.sidebarPeek = '0'
}

const singleColumn = computed(
  () =>
    !!appearance &&
    (['claude', 'hermes'].includes(appearance.layoutMode.value) ||
      !!appearance.mergedSidebar?.value),
)
// 会话列表按工作区分组（外观设置，默认开）
const groupSessionsByWorkspace = computed(
  () => !!appearance?.groupSessionsByWorkspace?.value,
)

// ---------------- 会话搜索（后端：标题 / 工作区 / 消息正文） ----------------
const sessionSearchResults = ref([])
const sessionSearchLoading = ref(false)
let sessionSearchSeq = 0

async function onSessionSearch(query) {
  const seq = ++sessionSearchSeq
  const text = String(query || '').trim()
  if (!text) {
    sessionSearchResults.value = []
    sessionSearchLoading.value = false
    return
  }
  sessionSearchLoading.value = true
  try {
    const items = await searchConversations(text)
    if (seq !== sessionSearchSeq) return
    sessionSearchResults.value = Array.isArray(items) ? items : []
  } catch {
    if (seq === sessionSearchSeq) sessionSearchResults.value = []
  } finally {
    if (seq === sessionSearchSeq) sessionSearchLoading.value = false
  }
}

/** 搜索结果可能不在当前列表快照里：先并入列表再切，避免工作区/标题显示为空。 */
function handleSwitchSession(session) {
  if (!session) return
  // 单列/合并布局的会话列表 Teleport 到全局侧栏，在知识库等页面也可见：
  // 点会话（含当前已选中的会话）时必须先回对话页，否则只是切了隐藏的 ChatView。
  ensureChatPage()
  if (!sessions.value.some((s) => s.id === session.id)) {
    sessions.value = [session, ...sessions.value]
  }
  return switchSession(session)
}
// 会话草稿：每个会话（含新对话 key='new'）独立保留输入框内容；
// 落 localStorage，刷新/重开浏览器后恢复（存取失败静默忽略）
const activeId = ref(null)
const DRAFTS_KEY = 'rag_chat_drafts'
const LAST_CONV_KEY = 'rag_last_conversation'

// 输入历史：空输入框按 ↑ 调出上一条发送过的内容（最多 50 条，本地持久化）
const inputHistory = ref(loadHistory())
const historyCursor = ref(-1)
const historyDraft = ref('')

function recordSent(text) {
  inputHistory.value = rememberSent(inputHistory.value, text)
  saveHistory(inputHistory.value)
  historyCursor.value = -1
  historyDraft.value = ''
}

function readDrafts() {
  try {
    const parsed = JSON.parse(localStorage.getItem(DRAFTS_KEY) || 'null')
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const drafts = {}
    for (const [key, value] of Object.entries(parsed)) {
      if (typeof value === 'string' && value) drafts[key] = value
    }
    return drafts
  } catch {
    return {}
  }
}

const drafts = ref(readDrafts())
let draftsSaveTimer = null

function persistDraftsNow() {
  if (draftsSaveTimer) {
    clearTimeout(draftsSaveTimer)
    draftsSaveTimer = null
  }
  try {
    localStorage.setItem(DRAFTS_KEY, JSON.stringify(drafts.value))
  } catch {
    // ignore
  }
}

function scheduleDraftsPersist() {
  if (draftsSaveTimer) clearTimeout(draftsSaveTimer)
  draftsSaveTimer = setTimeout(persistDraftsNow, 300)
}

// 输入即写入当前会话草稿（原来只在切会话时保存，刷新会丢当前输入）
watch(question, (value) => {
  drafts.value[activeId.value ?? 'new'] = value
})
watch(drafts, scheduleDraftsPersist, { deep: true })

// 记住当前会话：刷新/重开浏览器后回到原对话
watch(activeId, (value) => {
  try {
    if (value == null) localStorage.removeItem(LAST_CONV_KEY)
    else localStorage.setItem(LAST_CONV_KEY, String(value))
  } catch {
    // ignore
  }
})

/** 恢复上次所在的会话（列表已加载后调用；深链 ?conv= 优先） */
function restoreLastConversation() {
  if (activeId.value != null) return
  let saved = 0
  try {
    saved = Number(localStorage.getItem(LAST_CONV_KEY)) || 0
  } catch {
    return
  }
  if (!saved) return
  const found = (sessions.value || []).find((s) => Number(s.id) === saved)
  if (found) switchSession(found)
}
// 会话消息内存缓存：LRU（最近访问优先，上限 5 个会话）。Map 保序，切换时
// 保存当前内存态（含生成中的消息）；超限淘汰最久未访问的（下次切回重新拉取）。
const MESSAGE_CACHE_LIMIT = 5
const sessionMessagesCache = new Map()
// 检索范围按会话缓存：避免上一个会话的范围泄漏到下一个会话
const scopeCache = {}

/** 导出当前会话为 Markdown（消息 + 来源；不含工具轨迹）。 */
async function exportCurrentConversation() {
  if (!activeId.value) {
    ElMessage.info('当前没有可导出的会话')
    return
  }
  try {
    const response = await exportConversation(activeId.value, 'md')
    saveBlob(response.data, `conversation-${activeId.value}.md`)
    ElMessage.success('已导出当前会话（Markdown）')
  } catch {
    ElMessage.error('导出失败')
  }
}
const currentTitle = ref('新对话')

// ---------------- 工作区（会话 project_dir） ----------------
// 已有会话读写会话字段；新对话（尚未落库）先暂存在本地，首轮发送时随请求带给后端
const pendingWorkspace = ref(null)
const workspaceDialogVisible = ref(false)
const workspaceDraft = ref('')
const workspaceSaving = ref(false)

/** 工作区显示名：用户设置的正式名称 → 目录 basename → 默认工作区 */
function workspaceDisplayName(path) {
  return workspaceNameFor(path)
}

/** 重命名工作区正式名称（留空恢复文件夹名） */
async function promptRenameWorkspace(path) {
  const raw = String(path || '').trim()
  if (!raw) return
  const entry = workspaceNamesState.items.find((item) => item.path === raw)
  const currentCustom = entry?.custom ? entry.name : ''
  let value
  try {
    const res = await ElMessageBox.prompt('输入工作区正式名称（留空恢复文件夹名）', '重命名工作区', {
      inputValue: currentCustom,
      inputPlaceholder: workspaceDefaultName(raw),
      confirmButtonText: '保存',
      cancelButtonText: '取消',
      inputValidator: (v) => {
        const text = String(v || '').trim()
        return !text || text.length <= 80 || '名称不能超过 80 个字符'
      },
    })
    value = res?.value ?? ''
  } catch {
    return
  }
  try {
    await renameWorkspace(raw, value)
    ElMessage.success(value.trim() ? '已更新工作区名称' : '已恢复文件夹名称')
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || error.message || '重命名工作区失败')
  }
}

/** 提问用户是否信任一个工作区；返回 false 表示用户关闭弹窗、取消绑定。 */
async function askWorkspaceTrust(path) {
  const raw = String(path || '').trim()
  if (!raw) return true
  if (!workspaceNamesState.loaded) await loadWorkspaceNames()
  if (isWorkspaceTrusted(raw)) return true
  try {
    await ElMessageBox.confirm(
      `目录：${raw}\n\n信任后，Agent 可在该工作区自动读写文件、执行已放行命令，并可在会话面板查看 Git 分支与撤销改动；不信任仍可绑定，但写文件与命令需逐次人工确认，Git 信息与撤销改动不可用。`,
      '是否信任此工作区？',
      {
        confirmButtonText: '信任此工作区',
        cancelButtonText: '仅绑定（不信任）',
        distinguishCancelAndClose: true,
        type: 'warning',
      },
    )
  } catch (reason) {
    // cancel = 仅绑定（不信任）；close（X / Esc）= 取消本次绑定
    return reason === 'cancel'
  }
  try {
    await trustWorkspaceAndRefresh(raw)
    ElMessage.success('已信任该工作区，Agent 可在其中读写文件与执行已放行命令')
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || error.message || '信任工作区失败')
  }
  return true
}

/** 直接信任工作区（会话面板按钮 / 右键菜单）。 */
async function trustWorkspaceDirect(path) {
  const raw = String(path || '').trim()
  if (!raw) return
  try {
    await trustWorkspaceAndRefresh(raw)
    ElMessage.success('已信任该工作区')
    if (raw === String(currentWorkspace.value || '').trim()) {
      await loadWorkspaceInfo(raw, { force: true })
    }
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || error.message || '信任工作区失败')
  }
}

/** 撤销工作区信任（需确认；撤销后回到只读/逐次确认）。 */
async function untrustWorkspaceWithConfirm(path) {
  const raw = String(path || '').trim()
  if (!raw) return
  try {
    await ElMessageBox.confirm(
      `撤销对「${workspaceDisplayName(raw)}」的信任？\n撤销后 Agent 在该工作区的写文件与命令需要逐次人工确认，Git 信息与撤销改动也不可用。`,
      '撤销工作区信任',
      { confirmButtonText: '撤销信任', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await untrustWorkspaceAndRefresh(raw)
    ElMessage.success('已撤销工作区信任')
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || error.message || '撤销工作区信任失败')
  }
}

/** 工作区选择框中的右键菜单：改名 / 信任 / 复制 / 打开目录 */
function openWorkspaceOptionMenu(event, opt) {
  if (!opt?.path) return
  const trustState = workspaceTrustedState(opt.path)
  const trustItems = []
  if (!workspaceNamesState.strictMode) {
    // 日常档不要求信任，菜单不显示信任/撤销信任
  } else if (trustState.known && !trustState.trusted) {
    trustItems.push({ label: '信任此工作区', action: () => trustWorkspaceDirect(opt.path) })
  } else if (trustState.known && trustState.trusted && !trustState.isDefault) {
    trustItems.push({ label: '撤销工作区信任…', action: () => untrustWorkspaceWithConfirm(opt.path) })
  }
  openContextMenu(
    event,
    [
      { label: '重命名工作区…', action: () => promptRenameWorkspace(opt.path) },
      { label: '复制工作区名称', action: () => copyText(opt.name) },
      { label: '复制工作区路径', action: () => copyText(opt.path) },
      ...(trustItems.length ? [{ divider: true }, ...trustItems] : []),
      { divider: true },
      { label: '在资源管理器中打开', action: () => openDirectoryInExplorer(opt.path) },
    ],
    { title: opt.name },
  )
}

/** 拖拽/菜单移动会话到工作区（空路径 = 默认工作区） */
async function onMoveSessionToWorkspace(session, path) {
  if (!session || session.id == null) return
  const target = String(path || '').trim()
  const current = String(session.project_dir || '').trim()
  if (target === current) return
  if (target) {
    const proceed = await askWorkspaceTrust(target)
    if (!proceed) return
  }
  try {
    const updated = await updateConversation(session.id, { project_dir: target })
    session.project_dir = updated?.project_dir ?? (target || null)
    if (activeSession.value?.id === session.id) {
      activeSession.value.project_dir = updated?.project_dir ?? (target || null)
    }
    ElMessage.success(
      target ? `已移动到工作区「${workspaceDisplayName(target)}」` : '已移出工作区（默认工作区）',
    )
    await loadSessions({ silent: true })
    await loadWorkspaceNames()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '移动会话失败')
  }
}

// ---------------- 右侧会话面板（可收起） ----------------
const INSPECTOR_KEY = 'rag_inspector_open'

function readInspectorOpen() {
  try {
    return localStorage.getItem(INSPECTOR_KEY) !== '0'
  } catch {
    return true
  }
}

const inspectorOpen = ref(readInspectorOpen())
// 中等宽度下终端侧栏打开时临时让出会话面板（不修改用户持久化的开关偏好）
const inspectorSuspended = ref(false)
const inspectorVisible = computed(
  () =>
    inspectorOpen.value &&
    !inspectorSuspended.value &&
    (activeId.value != null || messages.value.length > 0),
)
// 工具详情：保存原始 tool_trace 条目引用（流式期间详情要跟着更新），切会话即清空
const inspectorDetail = ref(null)
const workspacePanelRef = ref(null)

function openInspectorDetail(entry) {
  if (!entry) return
  inspectorDetail.value = entry
  inspectorOpen.value = true
}

function closeInspectorDetail() {
  inspectorDetail.value = null
}

/** 聊天里的计划/任务清单 → 打开面板的计划分区 */
function openPlanPanel() {
  inspectorDetail.value = null
  inspectorOpen.value = true
  nextTick(() => workspacePanelRef.value?.openSection('plan'))
}

/** 迷你上下文环 / /context / 命令面板 → 打开右侧会话面板的上下文分区并滚到可见 */
function openContextPanel() {
  if (activeId.value == null) {
    ElMessage.info('先打开一个已有会话')
    return
  }
  inspectorDetail.value = null
  inspectorOpen.value = true
  if (typeof window !== 'undefined' && window.innerWidth < 1024) {
    sessionCollapsed.value = true
  }
  if (
    terminalEnabled &&
    terminalState.open &&
    typeof window !== 'undefined' &&
    window.innerWidth < 1500
  ) {
    closeTerminalPanel()
  }
  nextTick(() => {
    workspacePanelRef.value?.openSection('context', { scroll: true })
  })
}

watch(activeId, () => {
  inspectorDetail.value = null
})
// 面板里的任务区：取最后一条 assistant 消息的 todos/plan（流式期间实时更新）
const panelTask = computed(() => {
  const last = [...messages.value].reverse().find((m) => m.role === 'assistant')
  return {
    plan: last?.plan || [],
    todos: last?.todos || [],
    planDone: last?.planDone ?? null,
    planTotal: last?.planTotal ?? null,
  }
})

watch(inspectorOpen, (value) => {
  try {
    localStorage.setItem(INSPECTOR_KEY, value ? '1' : '0')
  } catch {
    // ignore
  }
})

function toggleInspector() {
  inspectorOpen.value = !inspectorOpen.value
  if (!inspectorOpen.value) inspectorDetail.value = null
  // 窄屏面板是右侧浮层：打开时收起会话抽屉，避免两个浮层叠在一起
  if (inspectorOpen.value && typeof window !== 'undefined' && window.innerWidth < 1024) {
    sessionCollapsed.value = true
  }
  // 中等宽度下右侧同时放终端与会话面板会挤压对话区：打开会话面板时收起终端侧栏
  if (
    inspectorOpen.value &&
    terminalEnabled &&
    terminalState.open &&
    typeof window !== 'undefined' &&
    window.innerWidth < 1500
  ) {
    closeTerminalPanel()
  }
}

const INSPECTOR_WIDTH_KEY = 'rag_inspector_width'
const INSPECTOR_WIDTH_MIN = 220
const INSPECTOR_WIDTH_MAX = 480

/** 恢复拖动保存的面板宽度（ResizeHandle 只负责写 localStorage）。 */
function restoreInspectorWidth() {
  try {
    const px = parseInt(localStorage.getItem(INSPECTOR_WIDTH_KEY) || '', 10)
    if (!Number.isFinite(px)) return
    const clamped = Math.min(INSPECTOR_WIDTH_MAX, Math.max(INSPECTOR_WIDTH_MIN, px))
    document.documentElement.style.setProperty('--inspector-width', `${clamped}px`)
  } catch {
    // ignore
  }
}

// ---------------- 会话内查找（Ctrl+F：高亮 + 上一个/下一个 + Esc 关闭） ----------------
const {
  open: findOpen,
  query: findQuery,
  total: findTotal,
  activeIndex: findActiveIndex,
  openFind,
  closeFind,
  next: findNext,
  prev: findPrev,
} = useFindInSession({ messages, messagesRef, activeId })
const findInputRef = ref(null)
const findCounter = computed(() => formatMatchCounter(findActiveIndex.value, findTotal.value))

function openFindBar() {
  openFind()
  nextTick(() => {
    const input = findInputRef.value
    if (!input) return
    input.focus()
    input.select?.()
  })
}

function closeFindAndFocus() {
  closeFind()
  nextTick(() => composerTextarea()?.focus())
}

function onFindKeydown(event) {
  if (event.isComposing) return
  if (event.key === 'Enter') {
    event.preventDefault()
    if (event.shiftKey) findPrev()
    else findNext()
  } else if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    closeFindAndFocus()
  }
}

// ---------------- Ctrl/⌘+K 快速切换面板 ----------------
const paletteOpen = ref(false)

function onPaletteSelect(item) {
  if (!item) return
  if (item.kind === 'session') {
    handleSwitchSession(item.session)
    return
  }
  if (item.kind === 'settings') {
    if (openSettingsTab) openSettingsTab(item.key)
    else ElMessage.info('请在设置中查看')
    return
  }
  if (item.kind === 'provider') {
    onQuickSwitch(item.providerId)
    return
  }
  if (item.kind === 'command') {
    const command = SLASH_COMMANDS.find((c) => c.name === item.command)
    if (command && !command.usage) {
      runSlashCommand(command.name, slashCtx)
    } else {
      question.value = `${item.command} `
      nextTick(() => composerTextarea()?.focus())
    }
    return
  }
  if (item.kind === 'action') runPaletteAction(item.action)
}

function runPaletteAction(action) {
  if (action === 'new-chat') {
    startNewChat()
    nextTick(() => questionInput.value?.focus())
  } else if (action === 'find') {
    openFindBar()
  } else if (action === 'context') {
    openContextPanel()
  } else if (action === 'compact') {
    if (activeId.value) handleCompact()
    else ElMessage.info('先打开一个已有会话')
  } else if (action === 'timeline') {
    if (activeId.value) openTimeline()
    else ElMessage.info('先打开一个已有会话')
  } else if (action === 'cycle-permission') {
    if (loading.value) return
    onPermissionModeSwitch(nextPermissionMode(quickPermissionMode.value))
  } else if (action === 'toggle-inspector') {
    toggleInspector()
  } else if (action === 'help') {
    slashHelpVisible.value = true
  }
}

/** 是否有可见的 Element Plus 弹层（对话框/抽屉/消息框/下拉/选择器/气泡）。 */
function hasOpenOverlay() {
  if (typeof document === 'undefined') return false
  const selectors = [
    '.el-overlay',
    '.el-image-viewer__wrapper',
    '.el-message-box',
    '.el-popper.el-popover',
    '.el-popper.el-select__popper',
    '.el-popper.el-dropdown__popper',
  ]
  for (const selector of selectors) {
    for (const el of document.querySelectorAll(selector)) {
      const style = window.getComputedStyle(el)
      if (style.display === 'none' || style.visibility === 'hidden') continue
      return true
    }
  }
  return false
}

function onGlobalKeydown(event) {
  // keep-alive 下其他页仍持有监听：只在对话页响应
  if (route.path !== '/' && route.name !== 'chat') return
  const key = String(event.key || '')
  const lower = key.toLowerCase()
  const mod = event.ctrlKey || event.metaKey
  const editable = isEditableTarget(event.target)

  // Esc 统一语义：先关查找/面板；有弹层交给弹层自己关；审批/计划/问题卡内保持现有行为；
  // 当前会话生成中则停止生成（走与停止按钮相同的 stop()）。
  if (key === 'Escape' && !mod && !event.altKey) {
    if (event.defaultPrevented) return
    if (findOpen.value) {
      event.preventDefault()
      closeFindAndFocus()
      return
    }
    if (paletteOpen.value) {
      event.preventDefault()
      paletteOpen.value = false
      return
    }
    if (hasOpenOverlay()) return
    const targetEl = event.target instanceof Element ? event.target : null
    if (targetEl?.closest?.('.question-card, .permission-box, .plan-approval-box')) return
    if (isViewingRun.value) {
      event.preventDefault()
      stop()
    }
    return
  }

  if (event.defaultPrevented) return

  if (mod && !event.altKey) {
    if (lower === 'n' && !event.shiftKey) {
      if (hasOpenOverlay()) return
      event.preventDefault()
      startNewChat()
      nextTick(() => questionInput.value?.focus())
      return
    }
    if (lower === 'k' && !event.shiftKey) {
      if (hasOpenOverlay()) return
      event.preventDefault()
      paletteOpen.value = true
      return
    }
    if (lower === 'f' && !event.shiftKey) {
      if (hasOpenOverlay()) return
      event.preventDefault()
      openFindBar()
      return
    }
    if (lower === 'b' && event.shiftKey) {
      if (hasOpenOverlay()) return
      event.preventDefault()
      toggleInspector()
    }
    return
  }

  // 输入框外 Shift+Tab：manual → readonly → auto → bypass → manual（生成中禁用）
  if (key === 'Tab' && event.shiftKey && !event.altKey && !editable) {
    if (hasOpenOverlay()) return
    if (loading.value || modeBusy.value) return
    event.preventDefault()
    onPermissionModeSwitch(nextPermissionMode(quickPermissionMode.value))
    return
  }

  // 输入框外按 ?：打开命令与快捷键速查卡
  if (key === '?' && !event.altKey && !event.ctrlKey && !event.metaKey && !editable) {
    if (hasOpenOverlay()) return
    event.preventDefault()
    slashHelpVisible.value = true
  }
}

const { scrollFollow, onMessagesScroll, scrollToBottom } = useChatScroll({
  messagesRef,
})

// 上滑离开底部时浮现「回到最新」
const showJumpToLatest = computed(
  () => !scrollFollow.value && messages.value.length > 0,
)

function jumpToLatest() {
  scrollFollow.value = true
  citeBackTop.value = null
  scrollToBottom(true)
}

// 本轮已输出字数（流式消息正文长度）
const streamCharCount = computed(() => {
  const last = messages.value[messages.value.length - 1]
  return last?.role === 'assistant' ? String(last.content || '').length : 0
})
const {
  currentTool,
  statusElapsed,
  activityLabel,
  setActivity,
  updateActivityText,
  clearActivity,
} = useToolStatus()
const prefs = useChatPreferences({ templateId, sessionCollapsed })
const promptAdmin = usePromptAdmin({
  activeId,
  currentTitle,
  loading,
  templateId,
})
const attachments = useAttachments()
const { suggestions, loadSuggestions } = useSuggestions()
const quick = useQuickSwitch()
const route = useRoute()
const router = useRouter()

/** 会话列表挂在全局侧栏（单列/合并布局）时，在非对话页操作会话先回到对话路由。 */
function ensureChatPage() {
  if (route.path === '/' || route.name === 'chat') return
  router.push('/').catch(() => {})
}

// ---------------- 首次上手引导（「3 步开始」卡片） ----------------
const sessionsLoaded = ref(false)
// 等会话列表与供应商列表都加载完再判断是否显示引导，避免首帧闪出卡片
const onboardingLoaded = computed(() => sessionsLoaded.value && quick.quickLoaded.value)
const capabilitiesState = capabilityState()
const kbReady = computed(
  () =>
    !!capabilitiesState.loaded &&
    capabilityEnabled('knowledge_base') &&
    capabilityInstalled('knowledge_base'),
)

async function handleOnboardingProviderSaved() {
  await loadQuickProviders()
}

function askOnboardingSample(text) {
  const prompt = String(text || '').trim()
  if (!prompt) return
  question.value = prompt
  send({ queueIfBusy: true })
}

function handleOnboardingOpenSettings(key) {
  if (openSettingsTab) openSettingsTab(key)
  else ElMessage.info('请在设置中查看')
}
const {
  kbScope,
  scopeDocs,
  scopeDialogVisible,
  scopeQuery,
  scopeDraft,
  scopeCategory,
  scopeTags,
  scopeCategories,
  scopeTagOptions,
  scopeFilterLabel,
  filteredScopeOptions,
  openScopeDialog,
  ensureScopeDocs,
  addDocPaths,
  clearDraft,
  clearScopeFilters,
  clearScopeDocDraft,
  applyScope,
  clearScope,
} = useKbScope()
// 知识库扩展被关闭后清掉本轮范围，避免把旧 scope 带入核心模式请求
watch(kbEnabled, (enabled) => {
  if (!enabled) clearScope()
})
// 查看器划选的原文（随本轮发送，发送后清空）
const quote = ref(null)
const quotePreview = computed(() => {
  const text = String(quote.value?.text || '').replace(/\s+/g, ' ').trim()
  return text.length > 120 ? `${text.slice(0, 120)}…` : text
})

// ---------------- 输入框 @ 引用知识库文档 ----------------
const mention = reactive({
  open: false,
  loading: false,
  query: '',
  index: 0,
})

// ---------------- 输入框斜杠命令（与 CLI 同款） ----------------
const slash = reactive({ open: false, index: 0 })
const slashHelpVisible = ref(false)
const shortcutPlatform = detectShortcutPlatform()
const shortcutHelpGroups = computed(() =>
  SHORTCUT_GROUPS.map((group) => ({
    title: group.title,
    items: group.items.map((row) => ({
      desc: row.desc,
      keys: formatShortcutKeys(row.keys, shortcutPlatform),
    })),
  }))
)
const slashItems = computed(() => slashMatches(question.value))

function closeSlash() {
  slash.open = false
  slash.index = 0
}

function updateSlashMenu() {
  const items = slashMatches(question.value)
  slash.open = items.length > 0
  if (!slash.open) {
    slash.index = 0
  } else if (slash.index >= items.length) {
    slash.index = 0
  }
}

function pickSlash(item) {
  if (!item) return
  if (!item.usage) {
    executeSlashCommand(item.name)
    return
  }
  slash.open = false
  question.value = `${item.name} `
  nextTick(() => {
    const box = composerTextarea()
    box?.focus()
    box?.setSelectionRange(question.value.length, question.value.length)
  })
}

function executeSlashCommand(text) {
  const handled = runSlashCommand(text, slashCtx)
  if (handled) {
    question.value = ''
    closeSlash()
  }
  return handled
}

/** 发送入口：斜杠命令走命令执行，其余照常发送。 */
function sendOrCommand() {
  const text = question.value.trim()
  if (text.startsWith('/')) {
    executeSlashCommand(text)
    return
  }
  send({ queueIfBusy: true })
}

// ---------------- 输入区高度（拖拽调整实际高度 + 自动增高） ----------------
// v2：对话中的最小高度由旧版两行(56px)改为单行；旧键 rag_composer_h 不再读取
const COMPOSER_H_KEY = 'rag_composer_h_v2'
const COMPOSER_LEGACY_H_KEY = 'rag_composer_h'
const COMPOSER_MIN_H = 24
// 首屏欢迎态保留两行高度；第一轮发送后下移到底部并收成单行（见 showWelcome）
const COMPOSER_WELCOME_MIN_H = 56
// null = 自动增高（随文字，最高 60vh）；数值 = 用户拖拽后的固定高度
const composerHeight = ref(null)
const composerDragging = ref(false)
try {
  localStorage.removeItem(COMPOSER_LEGACY_H_KEY)
  const saved = Number(localStorage.getItem(COMPOSER_H_KEY))
  if (Number.isFinite(saved) && saved >= COMPOSER_MIN_H) {
    composerHeight.value = saved
  }
} catch {
  // 存储不可用：保持自动增高
}

function clampComposerHeight(height) {
  const ceiling = Math.max(
    COMPOSER_MIN_H + 20,
    Math.round(window.innerHeight * 0.7) - 80,
  )
  return Math.min(ceiling, Math.max(COMPOSER_MIN_H, Math.round(height)))
}

/**
 * 输入框高度：手动模式用固定值；自动模式按内容 scrollHeight 增高到上限。
 * 首屏欢迎态最小两行，进入对话后最小一行（单行高度，随输入自动增高）。
 *
 * 不用 el-input 的 autosize：它在窄宽度/首帧布局未完成时会把空输入框量成
 * maxRows 行（30 行），表现为输入框莫名很高还带内部滚动条。
 */
function applyComposerHeight() {
  const box = composerTextarea()
  if (!box) return
  if (composerHeight.value !== null) {
    box.style.height = `${composerHeight.value}px`
    return
  }
  // 量高需要临时 'auto'；保留 scrollTop，避免长草稿里输入时跳回顶部
  const scrollTop = box.scrollTop
  box.style.height = 'auto'
  const minH = showWelcome.value ? COMPOSER_WELCOME_MIN_H : COMPOSER_MIN_H
  const ceiling = Math.min(Math.round(window.innerHeight * 0.6), 420)
  const next = Math.min(ceiling, Math.max(minH, box.scrollHeight))
  box.style.height = `${next}px`
  box.scrollTop = scrollTop
}

function startComposerResize(event) {
  const box = composerTextarea()
  if (!box) return
  const startY = event.clientY
  // 以当前实际渲染高度为基准（自动增高时也符合直觉）
  const startH = box.getBoundingClientRect().height
  composerDragging.value = true
  document.body.classList.add('is-resizing-y')
  const onMove = (e) => {
    composerHeight.value = clampComposerHeight(startH + (startY - e.clientY))
    applyComposerHeight()
  }
  const onUp = () => {
    composerDragging.value = false
    document.body.classList.remove('is-resizing-y')
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    try {
      localStorage.setItem(COMPOSER_H_KEY, String(composerHeight.value))
    } catch {
      // 存储不可用只影响下次默认高度
    }
  }
  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
}

function resetComposerHeight() {
  composerHeight.value = null
  try {
    localStorage.removeItem(COMPOSER_H_KEY)
  } catch {
    // ignore
  }
  nextTick(applyComposerHeight)
}

// 输入/草稿恢复/快捷键填入都可能改变内容：统一重新量高
watch(question, () => nextTick(applyComposerHeight))
watch(composerHeight, () => nextTick(applyComposerHeight))
onMounted(() => {
  nextTick(applyComposerHeight)
  window.addEventListener('resize', applyComposerHeight)
})
onBeforeUnmount(() => window.removeEventListener('resize', applyComposerHeight))

// 引用跳转前的滚动位置：用于「返回」按钮回到点击引用时的位置
const citeBackTop = ref(null)

function jumpBackFromCitation() {
  const el = messagesRef.value
  if (el && citeBackTop.value !== null) {
    el.scrollTo({ top: citeBackTop.value, behavior: 'smooth' })
  }
  citeBackTop.value = null
}

function composerTextarea() {
  return questionInput.value?.$el?.querySelector?.('textarea') || null
}

function closeMentionOnly() {
  mention.open = false
  mention.loading = false
  mention.query = ''
  mention.index = 0
}

function closeMention() {
  closeMentionOnly()
  closeSlash()
}

const mentionDocItems = computed(() => {
  const q = mention.query.trim().toLowerCase()
  const seen = new Set()
  const out = []
  if (!kbEnabled.value) return out
  for (const doc of scopeDocs.value) {
    const path = doc?.relative_path
    if (!path || seen.has(path)) continue
    const name = doc.name || path.split(/[\\/]/).pop() || path
    if (
      q &&
      !name.toLowerCase().includes(q) &&
      !path.toLowerCase().includes(q)
    ) {
      continue
    }
    seen.add(path)
    out.push({ path, name })
    if (out.length >= 8) break
  }
  return out
})

// 工作区文件候选（@ 分组）：按工作区路径缓存，最多 200 条
const mentionFiles = ref([])
const mentionFilesLoadedKey = ref('')
const mentionFilesLoading = ref(false)
let mentionFilesPromise = null
const workspaceFilesEnabled = computed(() => !!String(currentWorkspace.value || '').trim())

async function ensureWorkspaceMentionFiles() {
  const ws = String(currentWorkspace.value || '').trim()
  if (!ws) return []
  if (mentionFilesLoadedKey.value === ws) return mentionFiles.value
  if (mentionFilesPromise && mentionFilesPromise.ws === ws) return mentionFilesPromise.promise
  mentionFilesLoading.value = true
  const promise = listWorkspaceFiles(ws, 200)
    .then((res) => {
      if (String(currentWorkspace.value || '').trim() !== ws) return []
      mentionFiles.value = Array.isArray(res?.files) ? res.files : []
      mentionFilesLoadedKey.value = ws
      return mentionFiles.value
    })
    .catch(() => {
      // 工作区不可读/未启动后端：只展示空候选，不影响知识库引用
      if (String(currentWorkspace.value || '').trim() === ws) mentionFiles.value = []
      return []
    })
    .finally(() => {
      if (mentionFilesPromise && mentionFilesPromise.promise === promise) {
        mentionFilesPromise = null
        mentionFilesLoading.value = false
      }
    })
  mentionFilesPromise = { ws, promise }
  return promise
}

const mentionFileItems = computed(() => {
  if (!workspaceFilesEnabled.value) return []
  const q = mention.query.trim().toLowerCase()
  const out = []
  for (const file of mentionFiles.value) {
    const path = file?.path || ''
    if (!path) continue
    const name = file.name || path.split('/').pop() || path
    if (q && !name.toLowerCase().includes(q) && !path.toLowerCase().includes(q)) continue
    out.push({ path, name, size: file.size || 0 })
    if (out.length >= 8) break
  }
  return out
})

const mentionDocOffset = computed(() => (kbEnabled.value ? mentionDocItems.value.length : 0))
const mentionItems = computed(() => [
  ...mentionDocItems.value.map((item) => ({ ...item, kind: 'doc' })),
  ...mentionFileItems.value.map((item) => ({ ...item, kind: 'file' })),
])
const mentionAvailable = computed(() => kbEnabled.value || workspaceFilesEnabled.value)

async function onComposerInput() {
  if (question.value.trim()) ghostDismissed.value = true
  // 用户手动输入：退出历史回翻（保持正在编辑的文本为草稿）
  if (historyCursor.value !== -1) {
    historyCursor.value = -1
    historyDraft.value = ''
  }
  updateSlashMenu()
  if (slash.open) {
    closeMentionOnly()
    return
  }
  if (!mentionAvailable.value) {
    closeMentionOnly()
    return
  }
  const el = composerTextarea()
  if (!el) {
    closeMention()
    return
  }
  const cursor = el.selectionStart ?? question.value.length
  const before = question.value.slice(0, cursor)
  // 光标前最后一个 @ 起的裸词（中文通常不加空格，因此不要求 @ 前有空白）
  const match = before.match(/@([^\s@]*)$/)
  if (!match) {
    closeMention()
    return
  }
  mention.open = true
  mention.query = match[1]
  mention.index = 0
  const tasks = []
  if (kbEnabled.value && !scopeDocs.value.length) {
    mention.loading = true
    tasks.push(
      ensureScopeDocs().finally(() => {
        if (mention.open) mention.loading = false
      }),
    )
  }
  if (workspaceFilesEnabled.value && mentionFilesLoadedKey.value !== String(currentWorkspace.value || '').trim()) {
    tasks.push(ensureWorkspaceMentionFiles())
  }
  if (tasks.length) await Promise.all(tasks)
}

/** 选中工作区文件：删除 @query 并把 `@相对路径 ` 插入输入框（模型可用 read_file 读取） */
function pickWorkspaceMention(item) {
  if (!item?.path) return
  const el = composerTextarea()
  const text = question.value
  const cursor = el?.selectionStart ?? text.length
  const match = text.slice(0, cursor).match(/@([^\s@]*)$/)
  const at = match ? cursor - match[1].length - 1 : -1
  const insert = `@${item.path} `
  if (at >= 0) {
    question.value = text.slice(0, at) + insert + text.slice(cursor)
  } else {
    question.value = `${text}${text.endsWith(' ') || !text ? '' : ' '}${insert}`
  }
  closeMention()
  nextTick(() => {
    const box = composerTextarea()
    box?.focus()
    const pos = at >= 0 ? Math.min(at + insert.length, question.value.length) : question.value.length
    box?.setSelectionRange(pos, pos)
    applyComposerHeight()
  })
}

function pickMention(item) {
  if (!item) return
  if (item.kind === 'file') {
    pickWorkspaceMention(item)
    return
  }
  const el = composerTextarea()
  const text = question.value
  // 以当前光标重新定位 @ 词，避免期间移动光标导致拼接错位
  const cursor = el?.selectionStart ?? text.length
  const match = text.slice(0, cursor).match(/@([^\s@]*)$/)
  const at = match ? cursor - match[1].length - 1 : -1
  if (at >= 0) {
    question.value = text.slice(0, at) + text.slice(cursor)
  }
  addDocPaths([{ relative_path: item.path, name: item.name }])
  closeMention()
  nextTick(() => {
    const box = composerTextarea()
    box?.focus()
    const pos = at >= 0 ? Math.min(at, question.value.length) : question.value.length
    box?.setSelectionRange(pos, pos)
  })
}

function isPlainEnter(event) {
  return (
    event.key === 'Enter' &&
    !event.shiftKey &&
    !event.ctrlKey &&
    !event.metaKey &&
    !event.altKey &&
    !event.isComposing
  )
}

function onComposerKeydown(event) {
  // 斜杠命令面板：↑↓ 选择，Enter/Tab 填入或执行，Esc 关闭
  if (slash.open) {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      const len = slashItems.value.length
      if (len) {
        slash.index =
          (slash.index + (event.key === 'ArrowDown' ? 1 : -1) + len) % len
      }
      return
    }
    if (event.key === 'Escape') {
      event.preventDefault()
      closeSlash()
      return
    }
    if (isPlainEnter(event) || event.key === 'Tab') {
      event.preventDefault()
      const items = slashItems.value
      if (items.length) pickSlash(items[slash.index] || items[0])
      return
    }
  }
  // ghost 建议：Tab 采纳 / Esc 忽略；打字走 input 事件自动消失
  if (event.key === 'Tab' && ghostVisible.value) {
    event.preventDefault()
    acceptGhostSuggestion()
    return
  }
  if (event.key === 'Escape' && ghostVisible.value) {
    event.preventDefault()
    ghostDismissed.value = true
    return
  }
  // Claude Code 同款：空输入框 Enter = 采纳并直接发送
  if (isPlainEnter(event) && ghostVisible.value) {
    event.preventDefault()
    question.value = ghostSuggestion.value
    ghostDismissed.value = true
    sendOrCommand()
    return
  }
  if (mention.open) {
    if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
      closeMention()
      return
    }
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      const len = mentionItems.value.length
      if (len) {
        mention.index =
          (mention.index + (event.key === 'ArrowDown' ? 1 : -1) + len) % len
      }
      return
    }
    if (event.key === 'Escape') {
      event.preventDefault()
      closeMention()
      return
    }
    if (isPlainEnter(event)) {
      event.preventDefault()
      if (mentionItems.value.length) {
        pickMention(mentionItems.value[mention.index] || mentionItems.value[0])
      } else {
        closeMention()
        sendOrCommand()
      }
      return
    }
  }
  // 空输入框按 ↑ 调出上一条发送过的内容；↑/↓ 在历史中前后翻，↓ 回到草稿
  if (
    (event.key === 'ArrowUp' || event.key === 'ArrowDown') &&
    !event.shiftKey &&
    !event.altKey &&
    !event.ctrlKey &&
    !event.metaKey &&
    !event.isComposing
  ) {
    const browsing = historyCursor.value >= 0
    if (event.key === 'ArrowUp' && (question.value === '' || browsing)) {
      if (inputHistory.value.length) {
        event.preventDefault()
        if (!browsing) historyDraft.value = question.value
        const step = stepHistory(
          inputHistory.value,
          historyCursor.value,
          'older',
          historyDraft.value,
        )
        if (step.cursor >= 0) {
          historyCursor.value = step.cursor
          question.value = step.text
          nextTick(() => {
            const box = composerTextarea()
            box?.setSelectionRange?.(question.value.length, question.value.length)
          })
        }
      }
      return
    }
    if (event.key === 'ArrowDown' && browsing) {
      event.preventDefault()
      const step = stepHistory(
        inputHistory.value,
        historyCursor.value,
        'newer',
        historyDraft.value,
      )
      historyCursor.value = step.cursor
      question.value = step.text
      if (step.cursor < 0) historyDraft.value = ''
      nextTick(() => {
        const box = composerTextarea()
        box?.setSelectionRange?.(question.value.length, question.value.length)
      })
      return
    }
  }
  if (isPlainEnter(event)) {
    event.preventDefault()
    sendOrCommand()
  }
}

const { openSourceDoc, handleMessageClick } = useChatViewer({
  messages,
  // 点击正文 [n] 引用跳转前记下当前位置：输入区旁「返回」按钮据此回跳
  beforeJump: () => {
    const el = messagesRef.value
    if (el) citeBackTop.value = el.scrollTop
  },
  openViewer: (path, locator) => docViewerApi?.open?.(path, locator),
})
const {
  turn,
  typewriter,
  closeThinkingSegment,
} = useChatTurn({ scrollToBottom: scrollIfViewingRun })

// 当前视图是否就是正在生成的会话：后台会话继续跑，但不抢占当前会话的
// 活动条 / 停止按钮 / 占位气泡；切回发起会话时自动重新接管
const isViewingRun = computed(() => {
  if (!loading.value) return false
  const owner = turn.conversationId
  if (owner == null) return activeId.value == null
  return String(owner) === String(activeId.value)
})

/** 首屏（空对话）：输入框跟在欢迎内容下方居中；第一轮发送后下移到底部停靠 */
const showWelcome = computed(() => !messages.value.length && !isViewingRun.value)
watch(showWelcome, () => nextTick(applyComposerHeight))

/** 流式期间的滚动只作用于发起会话：后台输出不应拖动正在看的别的会话 */
function scrollIfViewingRun() {
  if (loading.value) {
    const owner = turn.conversationId
    const viewing =
      owner == null ? activeId.value == null : String(owner) === String(activeId.value)
    if (!viewing) return
  }
  scrollToBottom()
}

// 范围跟随会话：离开时保存、进入时恢复（与草稿/消息缓存同口径）
function scopeKey() {
  return activeId.value ?? 'new'
}

function saveScopeForSession() {
  scopeCache[scopeKey()] = kbScope.value
}

function restoreScopeForSession() {
  kbScope.value = scopeCache[scopeKey()] || null
}

function dropScopeForSession(id) {
  delete scopeCache[id]
}

// 会话域：hooks 里的 suspension 在运行时才被调用（setup 期间不触发）
const {
  sessions,
  archivedSessions,
  archivedLoading,
  loadSessions,
  loadArchivedSessions,
  handleArchive,
  handleUnarchive,
  handleBatch,
  startNewChat: startNewChatCore,
  switchSession,
  handleRename,
  handlePin,
  handleDelete,
  upsertSession,
  rewindTo,
  forkFrom,
  reloadMessages,
  restoreDraft,
} = useChatSessions({
  messages,
  loading,
  question,
  questionInput,
  activeId,
  currentTitle,
  sessionCollapsed,
  sessionMessagesCache,
  messageCacheLimit: MESSAGE_CACHE_LIMIT,
  drafts,
  scrollToBottom,
  hooks: {
    // 生成中删除会话：确认框写明会同时停止，删除前先 await 取消请求
    isRunningSession: (id) =>
      loading.value &&
      turn.conversationId != null &&
      String(turn.conversationId) === String(id),
    stopRunningSession: async (id) => {
      if (
        loading.value &&
        turn.conversationId != null &&
        String(turn.conversationId) === String(id)
      ) {
        await stop()
      }
    },
    countRunningProcesses: async (id) => {
      const local = terminalRunningCountFor(id)
      try {
        const res = await listSessionProcesses({
          conv_id: id,
          status: 'running',
          limit: 50,
        })
        const backend = Array.isArray(res?.items) ? res.items.length : 0
        return Math.max(local, backend)
      } catch {
        return local
      }
    },
    stopSessionProcesses: async (id) => {
      stopConversationCommands(id)
      try {
        await interruptSessionProcesses({ conv_id: id, reason: 'app_quit' })
      } catch {
        // 后端不可达时至少已停止本地终端
      }
    },
    onLeave: () => {
      saveScopeForSession()
      suspension.reset()
    },
    onEnter: (id) => {
      promptAdmin.loadConversationPrompt(id)
      restoreScopeForSession()
    },
    onRestorePending: (id) => suspension.restorePendingApproval(id),
    onNewChat: () => {
      promptAdmin.clearConversationPrompt()
      restoreScopeForSession()
      pendingWorkspace.value = null
      rotateGreeting()
    },
    setTemplateFromSession: (value) => promptAdmin.setTemplateFromSession(value),
    onSessionDeleted: (id) => {
      dropScopeForSession(id)
      forgetSessionArtifacts(id)
      dropTerminalSession(id)
    },
  },
})

/** 新建对话（含全局侧栏按钮）：在其他页面触发时先回对话页。 */
function startNewChat() {
  ensureChatPage()
  return startNewChatCore()
}

// 欢迎页问候语：按时间段轮换，避免连续两次相同（localStorage 记住上一条）
const welcomeGreeting = ref('')
function rotateGreeting() {
  try {
    const last = localStorage.getItem('rag_last_greeting') || ''
    welcomeGreeting.value = pickGreeting(new Date(), last)
    localStorage.setItem('rag_last_greeting', welcomeGreeting.value)
  } catch {
    welcomeGreeting.value = '有什么可以帮你？'
  }
}
rotateGreeting()

// 主页样式（App.vue 提供的外观实例）：四种样式共用同一套 DOM，文案与排布由 CSS 切换
const homeStyle = appearance?.homeStyle || ref('classic')
const HOME_COPY = {
  classic: {
    eyebrow: '知问 · 个人知识助手',
    subtitle: '知识库、联网与工具，一条链路上的回答',
  },
  minimal: {
    eyebrow: '快速开始',
    subtitle: '选一条开始，或直接输入你的问题',
  },
  hero: {
    eyebrow: 'ZHIWEN · KNOWLEDGE ASSISTANT',
    subtitle: '把你的文档、笔记与网页，变成可以对话的知识',
  },
  studio: {
    eyebrow: '工作台',
    subtitle: '检索、执行、记录，从一屏开始今天的工作',
  },
}
// 知识库扩展关闭时，欢迎文案不再默认宣称“知识库”，让核心模式读起来自洽
const HOME_COPY_CORE = {
  classic: {
    eyebrow: '知问 · 个人智能助手',
    subtitle: '对话、联网与工具，一条轻量链路上的回答',
  },
  minimal: HOME_COPY.minimal,
  hero: {
    eyebrow: 'ZHIWEN · LIGHT AGENT',
    subtitle: '轻量核心随时可用，需要时在「设置 → 扩展」安装知识库与 OCR',
  },
  studio: {
    eyebrow: '工作台',
    subtitle: '对话、执行、记录，从一屏开始今天的工作',
  },
}
const activeHomeCopy = computed(() => {
  const copy = kbEnabled.value ? HOME_COPY : HOME_COPY_CORE
  return copy[homeStyle.value] || copy.classic
})
const welcomeEyebrow = computed(() => activeHomeCopy.value.eyebrow)
const welcomeSubtitle = computed(() => activeHomeCopy.value.subtitle)
const quickActions = computed(() => [
  ...(kbEnabled.value
    ? [{ to: '/knowledge', label: '知识库', desc: '文档、索引与健康', icon: Collection }]
    : []),
  { to: '/runs', label: '运行记录', desc: '用量、轨迹与回放', icon: DataAnalysis },
  { to: '/prompts', label: '提示词工作台', desc: '模板、片段与版本', icon: List },
])

// ---------------- 工作区：当前值 / 候选列表 / 赋值 ----------------
const activeSession = computed(
  () => sessions.value.find((s) => s.id === activeId.value) || null,
)

/** 当前会话的 fork 来源（源会话已被删除时为 null，但会话本身仍标记为分支） */
const activeForkSource = computed(() => {
  const origin = activeSession.value?.forked_from_conversation_id
  return origin ? sessions.value.find((s) => s.id === origin) || null : null
})
const forkSourceTooltip = computed(() =>
  activeForkSource.value
    ? `分支自「${activeForkSource.value.title}」`
    : '分支会话（来源会话已删除或不可见）',
)
const currentWorkspace = computed(() =>
  activeId.value != null
    ? activeSession.value?.project_dir || ''
    : pendingWorkspace.value || '',
)
const currentWorkspaceName = computed(() => workspaceDisplayName(currentWorkspace.value))
const currentWorkspaceTrust = computed(() => workspaceTrustedState(currentWorkspace.value))
const currentWorkspaceTrustKnown = computed(() => currentWorkspaceTrust.value.known)
const currentWorkspaceTrusted = computed(() => currentWorkspaceTrust.value.trusted)

// 工作区切换后失效 @ 候选的工作区文件缓存（下一次 @ 重新拉取）
watch(currentWorkspace, (ws) => {
  if (String(ws || '').trim() !== mentionFilesLoadedKey.value) {
    mentionFiles.value = []
    mentionFilesLoadedKey.value = ''
  }
})

// 会话面板「项目分支」与输入区分支切换：工作区 Git 信息（分支/脏状态/最近提交）
// 未信任工作区后端接口会 403（只读接口同样要求已登记/受信任），因此先信任再请求。
// 输入区分支 chip 始终可见，故不再依赖右侧面板是否展开。
const workspaceInfoEnabled = computed(
  () =>
    currentWorkspaceTrustKnown.value &&
    currentWorkspaceTrusted.value,
)
const {
  workspaceInfo,
  workspaceInfoLoading,
  workspaceInfoError,
  branches,
  branchesLoading,
  branchesError,
  branchSwitching,
  loadWorkspaceInfo,
  loadBranches,
  switchBranch,
} = useWorkspaceInfo({
  workspace: currentWorkspace,
  running: isViewingRun,
  enabled: workspaceInfoEnabled,
})
const workspaceBranchText = computed(() => {
  const info = workspaceInfo.value
  if (!info?.is_git) return ''
  if (info.branch) return info.branch
  if (info.detached) return info.commit ? `detached @ ${info.commit}` : 'detached'
  return 'HEAD'
})
const branchChipDisabled = computed(
  () =>
    loading.value ||
    hasSuspendedPending.value ||
    !workspaceBranchText.value ||
    Boolean(branchSwitching.value),
)
const branchChipTitle = computed(() => {
  const name = workspaceBranchText.value
  if (!name) return ''
  const dirty = Number(workspaceInfo.value?.dirty?.total || 0)
  const state = dirty ? ` · ${dirty} 处未提交改动` : ' · 工作区干净'
  return `项目分支：${name}${state}（点击切换分支）`
})
function onBranchDropdownVisible(visible) {
  if (visible) void loadBranches()
}
async function onSelectBranch(branch) {
  const name = String(branch || '').trim()
  if (!name || name === workspaceInfo.value?.branch) return
  try {
    const result = await switchBranch(name)
    if (result?.changed === false) {
      ElMessage.info(`当前已在分支 ${result.branch || name}`)
    } else {
      ElMessage.success(`已切换到分支 ${result?.branch || name}`)
    }
  } catch (error) {
    ElMessage.error(
      error?.response?.data?.detail || error?.message || '切换分支失败',
    )
  }
}
const workspaceTitle = computed(() =>
  currentWorkspace.value
    ? `工作区：${currentWorkspace.value}（在「更多」菜单或会话面板中切换）`
    : '默认工作区（未绑定工作目录；在「更多」菜单或会话面板中切换）',
)

/** 工作区头的「+」：新建对话并绑定该工作区（首轮发送把 project_dir 带给后端）。 */
function startNewChatInWorkspace(path) {
  startNewChat()
  pendingWorkspace.value = String(path || '').trim() || null
  nextTick(() => questionInput.value?.focus())
  if (pendingWorkspace.value) {
    ElMessage.success(
      `新对话已绑定工作区 ${workspaceDisplayName(pendingWorkspace.value)}（工具将在此目录下工作）`,
    )
  }
}
const workspaceOptions = computed(() => {
  const seen = new Map()
  for (const s of sessions.value) {
    const path = s.project_dir
    if (!path || seen.has(path)) continue
    seen.set(path, { path, name: workspaceDisplayName(path) })
  }
  for (const item of workspaceNamesState.items) {
    if (!item?.path || seen.has(item.path)) continue
    seen.set(item.path, { path: item.path, name: workspaceDisplayName(item.path) })
  }
  return [...seen.values()]
})

function openWorkspaceDialog() {
  workspaceDraft.value = currentWorkspace.value
  workspaceDialogVisible.value = true
}

/** 顶栏「模型」弹层：供应商 / 思考强度 / 管理入口统一分发 */
function onModelMenuCommand(cmd) {
  if (!cmd || typeof cmd !== 'object') return
  if (cmd.type === 'manage') {
    onQuickSwitch('__manage__')
  } else if (cmd.type === 'provider') {
    onQuickSwitch(cmd.value)
  } else if (cmd.type === 'thinking') {
    onThinkingSwitch(cmd.value)
  }
}

/** 顶栏「更多」菜单：上下文 / 快照 / 工作区 / 模板 / 记忆 / 运行记录 / 导出 */
function onMoreMenuCommand(cmd) {
  if (!cmd || typeof cmd !== 'object') return
  if (cmd.type === 'context') {
    openContextPanel()
  } else if (cmd.type === 'timeline') {
    if (activeId.value) openTimeline()
  } else if (cmd.type === 'workspace') {
    openWorkspaceDialog()
  } else if (cmd.type === 'templates') {
    openTemplateManager()
  } else if (cmd.type === 'memories') {
    openSettingsTab?.('memory')
  } else if (cmd.type === 'runs') {
    router.push('/runs')
  } else if (cmd.type === 'export') {
    exportCurrentConversation()
  }
}

async function confirmWorkspace() {
  if (workspaceSaving.value) return
  const value = (workspaceDraft.value || '').trim()
  const previous = String(currentWorkspace.value || '').trim()
  if (value && value !== previous) {
    const proceed = await askWorkspaceTrust(value)
    if (!proceed) return
  }
  if (activeId.value == null) {
    pendingWorkspace.value = value || null
    workspaceDialogVisible.value = false
    ElMessage.success(value ? '新对话将归入该工作区' : '新对话使用默认工作区')
    return
  }
  workspaceSaving.value = true
  try {
    // "" = 清除（后端把空串归一化为 null）；null 会被当作"不修改"
    const updated = await updateConversation(activeId.value, { project_dir: value })
    if (activeSession.value) activeSession.value.project_dir = updated.project_dir
    workspaceDialogVisible.value = false
    ElMessage.success(
      updated.project_dir
        ? `已归入工作区 ${workspaceDisplayName(updated.project_dir)}`
        : '已切换到默认工作区',
    )
    await loadSessions()
    await loadWorkspaceNames()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '设置工作区失败')
  } finally {
    workspaceSaving.value = false
  }
}

// 新会话首轮：SSE session 事件只带 id/title，立即刷新列表拿到 project_dir，
// 让会话马上落入正确的工作区组（发送收尾的 reloadSessions 再兜底一次）
watch(activeId, (id, prev) => {
  if (id != null && prev == null) loadSessions()
})

// 交接子会话在后台线程跑（没有前端 SSE）：侧栏状态只能靠轮询保持新鲜。
// 仅在存在活跃交接时开表，全部结束即停；切走页面/标签隐藏时跳过。
const HANDOFF_ACTIVE_STATUSES = new Set(['queued', 'running', 'waiting_approval'])
const chatViewActive = ref(true)
let handoffPollTimer = null
const hasActiveHandoff = computed(() =>
  sessions.value.some(
    (s) => s.handoff_kind === 'task' && HANDOFF_ACTIVE_STATUSES.has(s.handoff_status),
  ),
)
function stopHandoffPoll() {
  if (handoffPollTimer) {
    window.clearInterval(handoffPollTimer)
    handoffPollTimer = null
  }
}
watch(hasActiveHandoff, (active) => {
  if (!active) {
    stopHandoffPoll()
    return
  }
  if (handoffPollTimer) return
  handoffPollTimer = window.setInterval(() => {
    if (!chatViewActive.value) return
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    loadSessions({ silent: true })
  }, 8000)
})

// ---------------- 输入框「下一步建议」 ----------------

const nextSuggestions = ref([])
const nextSuggestionsLoading = ref(false)
const ghostDismissed = ref(false)
let nextSuggestionsReq = 0

const ghostSuggestion = computed(() => nextSuggestions.value[0] || '')
// Claude Code 式：只在空输入框、不在生成中、无 @ 候选时显示
const ghostVisible = computed(
  () =>
    !loading.value &&
    !ghostDismissed.value &&
    !question.value.trim() &&
    !mention.open &&
    Boolean(ghostSuggestion.value),
)

/** 回答完成后：先用本地启发式即时展示，再异步换成小模型生成的 3 条。 */
async function loadNextSuggestions() {
  const convId = activeId.value
  if (!convId) return
  ghostDismissed.value = false
  const lastAssistant = [...messages.value]
    .reverse()
    .find((m) => m && m.role === 'assistant')
  const local = buildLocalNextSuggestions(lastAssistant)
  if (local.length) nextSuggestions.value = local
  const req = ++nextSuggestionsReq
  nextSuggestionsLoading.value = true
  try {
    const items = await getNextSuggestions(convId)
    // 请求期间切了会话/开始了新一轮：旧响应不能落到新界面
    if (req !== nextSuggestionsReq || activeId.value !== convId) return
    if (Array.isArray(items) && items.length) {
      nextSuggestions.value = items.slice(0, 3)
    }
  } catch {
    // 小模型失败/关闭：保留本地建议
  } finally {
    if (req === nextSuggestionsReq) nextSuggestionsLoading.value = false
  }
}

/** Tab / 点击「Tab 采纳」：把 ghost 建议填入输入框并聚焦（不自动发送）。 */
function acceptGhostSuggestion() {
  const text = ghostSuggestion.value
  if (!text) return
  ghostDismissed.value = true
  question.value = text
  nextTick(() => questionInput.value?.focus())
}

// 开始新一轮 / 切会话：清空旧建议，避免误导
watch(loading, (value) => {
  if (value && (turn.conversationId == null || String(turn.conversationId) === String(activeId.value))) {
    nextSuggestions.value = []
    ghostDismissed.value = true
    nextSuggestionsReq += 1
    nextSuggestionsLoading.value = false
  }
})
watch(activeId, () => {
  nextSuggestions.value = []
  ghostDismissed.value = true
  nextSuggestionsReq += 1
  nextSuggestionsLoading.value = false
})

const suspension = useSuspension({
  activeId,
  currentTitle,
  loading,
  setActivity,
  updateActivityText,
  clearActivity,
  messages,
  questionInput,
  turn,
  typewriter,
  closeThinkingSegment,
  scrollToBottom: scrollIfViewingRun,
  upsertSession,
  reloadSessions: loadSessions,
  reloadPrompt: (id) => promptAdmin.loadConversationPrompt(id),
  reloadMessages,
  // 后台会话完成时不能给当前看的会话加载下一步建议
  onAnswerComplete: () => {
    if (isViewingRun.value) loadNextSuggestions()
  },
})

const {
  autoRunning,
  hasSuspendedPending,
  decidePermission,
  approveAllSuspended,
  applyNotificationDecision,
  confirmPlan,
  cancelPlan,
  onPlanCardKeydown,
  submitQuestions,
  decideMcpTrust,
  stopSuspended,
  restorePendingApproval,
  continueInterrupted,
  abandonInterrupted,
} = suspension

const {
  send,
  sendText,
  stop,
  regenerateLast,
  ask,
  queued,
  sendQueued,
  removeQueued,
  insertQueued,
} = useChatStream({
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
  projectDir: currentWorkspace,
  suspension,
  scrollFollow,
  scrollToBottom,
  reloadSessions: loadSessions,
  reloadPrompt: (id) => promptAdmin.loadConversationPrompt(id),
  onSent: recordSent,
  clearDraft: () => {
    drafts.value[activeId.value ?? 'new'] = ''
  },
})

// ---------------- 桌面端本地终端（右侧停靠多标签面板 + 失败自动分析） ----------------
const terminalEnabled = terminalSupported()
if (terminalEnabled) {
  initTerminal()
  void ensureTerminalInfo()
}
const terminalTooltip = computed(() => {
  if (!terminalRunningCount.value) return '本地终端'
  return `本地终端（${terminalRunningCount.value} 个命令运行中）`
})
// 右侧终端与右侧会话面板在中等宽度下互斥（>=1500 可同时打开）
watch(
  () => terminalState.open,
  (open) => {
    inspectorSuspended.value = !!(
      open &&
      typeof window !== 'undefined' &&
      window.innerWidth < 1500
    )
  },
  { immediate: true },
)
watch(
  [activeId, currentWorkspace, () => activeSession.value?.title || ''],
  ([id, workspace, title]) => {
    setTerminalContext({
      conversationId: id ?? null,
      workspace: workspace || '',
      title: title || '',
    })
  },
  { immediate: true },
)
setTerminalAnalysisHandler(handleTerminalFailure)

// ---------------- 会话进程待处理通知（中断/失败/后台任务完成） ----------------
const processPending = ref([])
const processPendingBusy = ref(false)
let processPendingSeq = 0

async function refreshProcessPending() {
  const convId = activeId.value
  const seq = ++processPendingSeq
  if (convId == null) {
    processPending.value = []
    return
  }
  try {
    const res = await listSessionProcesses({ conv_id: convId, pending: 1, limit: 20 })
    if (seq !== processPendingSeq || activeId.value !== convId) return
    processPending.value = Array.isArray(res?.items) ? res.items : []
  } catch {
    if (seq === processPendingSeq && activeId.value === convId) processPending.value = []
  }
}

const processPendingSummary = computed(() => {
  const items = processPending.value
  if (!items.length) return ''
  const interrupted = items.filter((item) => item.status === 'interrupted').length
  const failed = items.filter((item) => item.status === 'failed').length
  const other = items.length - interrupted - failed
  const parts = []
  if (interrupted) parts.push(`上次有 ${interrupted} 个进程被中断`)
  if (failed) parts.push(`${failed} 个进程执行失败`)
  if (other) parts.push(`${other} 个任务已结束`)
  return parts.join('，')
})

watch(activeId, () => {
  void refreshProcessPending()
})
watch(loading, (value) => {
  if (!value) void refreshProcessPending()
})

async function analyzePendingProcesses() {
  if (!processPending.value.length || processPendingBusy.value) return
  if (loading.value) {
    ElMessage.warning('当前会话正在生成，请等待本轮结束后再分析')
    return
  }
  if (suspension.hasSuspendedPending.value) {
    ElMessage.warning('当前有待确认的操作，请先处理后让 AI 分析')
    return
  }
  if (attachments.uploadingAttachments.value) return
  const items = [...processPending.value]
  processPendingBusy.value = true
  try {
    const ok = await sendText(buildProcessAnalyzePrompt(items), { toolMode: 'auto' })
    if (ok) {
      processPending.value = []
      await Promise.allSettled(items.map((item) => deliverSessionProcess(item.id)))
    }
  } catch {
    ElMessage.error('发送失败，请稍后重试')
  } finally {
    processPendingBusy.value = false
  }
}

async function dismissPendingProcesses() {
  if (!processPending.value.length || processPendingBusy.value) return
  const items = [...processPending.value]
  processPendingBusy.value = true
  try {
    await Promise.allSettled(items.map((item) => dismissSessionProcess(item.id)))
    processPending.value = []
  } finally {
    processPendingBusy.value = false
  }
}

/**
 * 终端命令失败后的 AI 分析：
 * - auto=true（助手代码块触发的命令失败）仅在同一会话且空闲时自动发送；
 * - 手动点击「让 AI 分析」发送到当前会话，不改写输入框草稿；
 * - 强制 tool_mode=auto，让模型可调用受控工具直接修复（仍走原有审批）。
 */
async function handleTerminalFailure(block, { auto = false } = {}) {
  if (!block || block.status !== 'failed') return false
  const currentId = activeId.value ?? null
  const originId = block.conversationId ?? null
  if (auto) {
    if (String(originId ?? '') !== String(currentId ?? '')) return false
    if (loading.value) return false
  } else if (loading.value) {
    ElMessage.warning('当前会话正在生成，请等待本轮结束后再分析')
    return false
  }
  if (suspension.hasSuspendedPending.value) return false
  if (attachments.uploadingAttachments.value) return false
  try {
    return await sendText(terminalFailurePrompt(block), { toolMode: 'auto' })
  } catch {
    return false
  }
}

// 后台运行提示条：当前视图不是发起会话时显示，让用户知道另一个会话还在生成
const backgroundRun = computed(() => {
  if (!loading.value || isViewingRun.value) return null
  const id = turn.conversationId
  if (id == null) return { id: null, title: '' }
  const found = sessions.value.find((s) => String(s.id) === String(id))
  return { id, title: found?.title || '新会话' }
})

function openBackgroundRun() {
  const run = backgroundRun.value
  if (!run || run.id == null) return
  const found = sessions.value.find((s) => String(s.id) === String(run.id))
  handleSwitchSession(found || { id: run.id, title: run.title || '新会话', message_count: 0 })
}

// ---------------- 当前会话的排队条：编辑 / 移除 / 撤销 ----------------
const activeQueueKey = computed(() => queueKey(activeId.value))
// 队列是全聊天共享的（各会话按 key 各自 FIFO）：输入区只显示当前会话的条目及原始下标
const activeQueuedEntries = computed(() =>
  queued.value
    .map((item, index) => ({ item, index }))
    .filter(({ item }) => item.key === activeQueueKey.value),
)
const activeQueuedCount = computed(() => activeQueuedEntries.value.length)

// 刚移除的条目短时保留撤销（6 秒）；切换会话即清掉
const removedQueued = ref(null)
let removedQueuedTimer = null
function clearRemovedQueued() {
  if (removedQueuedTimer) {
    window.clearTimeout(removedQueuedTimer)
    removedQueuedTimer = null
  }
  removedQueued.value = null
}
function handleRemoveQueued(entry) {
  const item = removeQueued(entry.index)
  if (!item) return
  clearRemovedQueued()
  removedQueued.value = { item, index: entry.index, key: item.key }
  removedQueuedTimer = window.setTimeout(() => {
    removedQueued.value = null
    removedQueuedTimer = null
  }, 6000)
}
function undoRemoveQueued() {
  if (!removedQueued.value) return
  insertQueued(removedQueued.value.index, removedQueued.value.item)
  clearRemovedQueued()
}
/** 编辑排队消息：从队列取出并放回输入区（文本/引用/附件），再手动发送 */
function editQueued(entry) {
  const snapshot = entry.item?.snapshot
  if (!snapshot) return
  removeQueued(entry.index)
  clearRemovedQueued()
  question.value = snapshot.text || ''
  if (snapshot.quotePayload) quote.value = { ...snapshot.quotePayload }
  const imageIds = new Set(attachments.attachedImages.value.map((img) => img.id))
  for (const img of snapshot.imageAttachments || []) {
    if (img && !imageIds.has(img.id)) attachments.attachedImages.value.push(img)
  }
  const fileIds = new Set(attachments.attachedFiles.value.map((f) => f.id))
  for (const file of snapshot.fileAttachments || []) {
    if (file && !fileIds.has(file.id)) attachments.attachedFiles.value.push(file)
  }
  nextTick(() => composerTextarea()?.focus())
}
/** 全部取消：只取消当前会话的排队项 */
function clearAllQueued() {
  for (const entry of [...activeQueuedEntries.value].reverse()) {
    removeQueued(entry.index)
  }
  clearRemovedQueued()
}

// ---------------- 会话状态灯（批量轮询）与发送队列排空 ----------------
const sessionStatus = useSessionStatus()
const {
  statuses: sessionStatuses,
  lastSeen: sessionLastSeen,
  start: startSessionStatus,
  stop: stopSessionStatus,
  pollNow: pollSessionStatus,
  markSeen: markSessionSeen,
  markLocal: markSessionLocal,
  forget: forgetSessionStatus,
} = sessionStatus

/** 当前会话正在等什么：审批 > 计划 > 提问（决定状态灯与悬浮卡）。 */
const activeWaitingKind = computed(() => {
  if (!hasSuspendedPending.value || autoRunning.value) return ''
  for (let i = messages.value.length - 1; i >= 0; i -= 1) {
    const msg = messages.value[i]
    if ((msg.permissions || []).some((p) => p._suspended && p.status === 'pending')) {
      return 'approval'
    }
    if (msg.planApproval?._suspended && msg.planApproval.state === 'pending') {
      return 'plan'
    }
    if (msg.questionRequest?._suspended && msg.questionRequest.state === 'pending') {
      return 'question'
    }
    if (msg.mcpTrustRequest?._suspended && msg.mcpTrustRequest.state === 'pending') {
      return 'approval'
    }
  }
  return ''
})

/** 悬浮卡替非当前会话提交了决定：本地先标 running，并淘汰过期的消息缓存。 */
function handleSessionResumed(convId) {
  const id = Number(convId)
  if (!Number.isFinite(id)) return
  markSessionLocal(id, 'running')
  sessionMessagesCache.delete(id)
  pollSessionStatus([id])
}

function forgetSessionArtifacts(id) {
  const key = Number(id)
  if (!Number.isFinite(key)) return
  forgetSessionStatus(key)
  queued.value = dropConversation(queued.value, key)
  sessionMessagesCache.delete(key)
}

// 打开会话即视为已读；切回/切走时刷新一次状态。
watch(activeId, (id) => {
  clearRemovedQueued()
  historyCursor.value = -1
  historyDraft.value = ''
  if (id != null) {
    markSessionSeen(id)
    pollSessionStatus([id])
  }
})

// 等待输入的会话数 → 桌面端托盘提示（「N 个会话等待输入」）
const waitingSessionCount = computed(() =>
  countWaitingSessions(sessions.value, sessionStatuses.value, {
    activeId: activeId.value,
    activeRunning: loading.value,
    activeWaitingKind: activeWaitingKind.value,
    lastSeen: sessionLastSeen.value,
  }),
)
watch(
  waitingSessionCount,
  (count) => {
    desktopShell.setWaiting(count)
  },
  { immediate: true },
)

// 正在看的会话本轮结束 → 已读 + 向读屏播报完成（切走时旧会话跑完则保持未读）
watch(loading, (value, old) => {
  if (value) {
    srAnnouncement.value = ''
    return
  }
  if (old && activeId.value != null) {
    const owner = turn.conversationId
    if (owner == null || String(owner) === String(activeId.value)) {
      markSessionSeen(activeId.value)
      const last = messages.value[messages.value.length - 1]
      if (last && last.role === 'assistant') {
        srAnnouncement.value = msgError(last)
          ? '回答生成失败'
          : last.content
            ? '回答已完成'
            : '生成已停止'
      }
    }
  }
})

// 队列排空：空闲、无挂起、且队头属于当前会话；切走时排队等待，切回自动发。
watch([loading, activeId, hasSuspendedPending, queued], () => {
  if (loading.value || hasSuspendedPending.value) return
  const head = peekFor(queued.value, queueKey(activeId.value))
  if (!head) return
  queued.value = takeQueued(queued.value, head)
  sendQueued(head.snapshot)
})

const {
  contextStats,
  panelContextLoading,
  panelContextError,
  compacting,
  autoCompactSaving,
  contextWindowSaving,
  loadContextStats,
  timelineVisible,
  timelineLoading,
  timelineError,
  timelineItems,
  openTimeline,
  formatCheckpointTime,
  rollbackTo,
  handleCompact,
  handleAutoCompactChange,
  handleContextWindowChange,
} = useChatContext({
  activeId,
  loading,
  reloadMessages,
  scrollToBottom,
})

// 上下文统计（常驻占用条 + 右侧面板共用）：切换会话、一轮跑完、手动压缩后刷新；
// 不额外轮询（/agent/context 单次开销不小，只在上述时机取数）。
function refreshPanelContext() {
  loadContextStats(activeId.value)
  loadWorkspaceInfo(currentWorkspace.value, { force: true })
}

watch([inspectorVisible, activeId], ([, id]) => {
  if (id == null) {
    // 新建对话：清掉旧会话的统计，避免残留到常驻占用条/面板
    loadContextStats(null)
    return
  }
  loadContextStats(id)
})

watch(loading, (value, prev) => {
  if (
    prev &&
    !value &&
    activeId.value != null &&
    (turn.conversationId == null || String(turn.conversationId) === String(activeId.value))
  ) {
    loadContextStats(activeId.value)
  }
})

const {
  attachedImages,
  attachedFiles,
  attachInputRef,
  uploadingAttachments,
  dragOver,
  onAttachFiles,
  onDragOver,
  onDragLeave,
  onDrop,
  onPaste,
  removeAttachment,
  removeImage,
} = attachments

// 图片大图预览（待发送缩略图 / 已发送图片点击查看）
const imagePreviewUrl = ref('')
function openImagePreview(url) {
  if (url) imagePreviewUrl.value = url
}

const {
  quickProviders,
  quickActiveId,
  quickModel,
  quickBusy,
  quickActiveName,
  quickPermissionMode,
  quickPermissionLabel,
  quickPermissionEnvLabel,
  permissionChipTooltip,
  quickThinkingEnabled,
  quickThinkingEffort,
  quickThinkingLabel,
  thinkingOptions,
  modeBusy,
  thinkingBusy,
  loadQuickProviders,
  onQuickSwitch,
  onPermissionModeSwitch,
  onThinkingSwitch,
} = quick

const {
  templates,
  availableTemplates,
  templateManagerVisible,
  templateEditVisible,
  templateForm,
  promptFragmentsVisible,
  templateVersionsVisible,
  templateVersionTarget,
  templatePreviewVisible,
  templatePreviewRequest,
  defaultTemplateVisible,
  defaultTemplate,
  sessionPromptVisible,
  promptLockTag,
  loadTemplates,
  openTemplateManager,
  loadConversationPrompt,
  openSessionPrompt,
  openTemplateVersions,
  openPromptFragments,
  openDefaultTemplate,
  handleCloneTemplate,
  handleArchiveTemplate,
  onPromptArtifactsChanged,
  onSessionPromptApplied,
  openTemplateEdit,
  openTemplatePreview,
  normalizeTemplateBreaks,
  auditPromptHealth,
  saveTemplate,
  handleDeleteTemplate,
} = promptAdmin

// 右侧面板显示用的模板名
const panelTemplateName = computed(() => {
  if (!templateId.value) return '默认模板'
  const found = (templates.value || []).find((t) => t.id === templateId.value)
  return found?.name || '自定义模板'
})

const { toolMode, useWebSearch, useKnowledgeBase, loadPrefs } = prefs

// 斜杠命令的动作/状态集合（useSlashCommands.run 的 ctx）
const slashCtx = {
  info: (msg) =>
    ElMessage({ message: msg, type: 'info', duration: 4500, showClose: true }),
  warn: (msg) => ElMessage.warning(msg),
  showHelp: () => {
    slashHelpVisible.value = true
  },
  startNewChat: () => startNewChat(),
  exportCurrent: () => exportCurrentConversation(),
  openTimeline: () => {
    if (activeId.value) openTimeline()
    else ElMessage.info('先打开一个已有消息的会话')
  },
  compact: () => handleCompact(),
  openPlanPanel: () => openPlanPanel(),
  openContext: () => openContextPanel(),
  openSettings: (key) => {
    if (openSettingsTab) openSettingsTab(key)
    else ElMessage.info('请在设置中查看')
  },
  go: (path) => router.push(path),
  providers: () => quickProviders.value,
  switchProvider: (id) => onQuickSwitch(id),
  state: () => ({
    activeId: activeId.value,
    toolMode: toolMode.value,
    web: useWebSearch.value,
    kb: useKnowledgeBase.value,
    scope: kbScope.value?.label || '',
    provider: quickActiveName.value,
    model: quickModel.value,
  }),
  setTools: (mode) => {
    if (mode === 'auto') {
      toolMode.value = 'auto'
      return true
    }
    const presets = {
      knowledge: { web: false, kb: true },
      web: { web: true, kb: false },
      none: { web: false, kb: false },
    }
    const preset = presets[mode]
    if (!preset) return false
    if (mode === 'knowledge' && !kbEnabled.value) {
      ElMessage.warning('知识库扩展未启用，请在设置 → 扩展中启用')
      return false
    }
    toolMode.value = 'manual'
    useWebSearch.value = preset.web
    useKnowledgeBase.value = preset.kb
    return true
  },
  expandSessions: () => {
    sessionCollapsed.value = false
    ElMessage.info('在左侧会话列表选择要恢复的会话')
  },
  clearComposer: () => {
    question.value = ''
    jumpToLatest()
  },
}

// ---------------- 回答动作（C2）：存为笔记 / 质量反馈 / 多文档对比 ----------------

/** 为回答找笔记标题：优先取紧邻的上一条用户提问，其次回答首行。 */
function noteTitleFor(msg) {
  const idx = messages.value.findIndex(
    (m) => m === msg || (msg?.id && m?.id === msg.id),
  )
  for (let i = idx - 1; i >= 0; i -= 1) {
    const item = messages.value[i]
    if (item?.role === 'user' && String(item.content || '').trim()) {
      return String(item.content).replace(/\s+/g, ' ').trim().slice(0, 80)
    }
  }
  const first = String(msg?.content || '').replace(/[#>*`\-\n]/g, ' ').replace(/\s+/g, ' ').trim()
  return first.slice(0, 40) || '回答笔记'
}

function noteSources(msg) {
  return (msg?.sources || []).map((src) => ({
    index: src?.index,
    type: src?.type,
    source: src?.source,
    title: src?.title,
    page: src?.page,
    pages: src?.pages,
    content: src?.content,
    highlight: src?.highlight,
    relative_path: src?.relative_path,
    url: src?.url,
  }))
}

/** 把回答（+引用来源）存成 Markdown 笔记：先经确认弹窗选择入库/仅存盘与位置。 */
const NOTE_DISK_DIR_KEY = 'rag_note_disk_dir'

const noteDialog = reactive({
  visible: false,
  msg: null,
  title: '',
  storage: 'knowledge',
  diskTarget: 'workspace',
  workspace: '',
  directory: '',
  dataDir: '',
  optionsLoading: false,
  optionsError: '',
  saving: false,
})
let noteOptionsSeq = 0

function readSavedNoteDir() {
  try {
    return String(localStorage.getItem(NOTE_DISK_DIR_KEY) || '').trim()
  } catch {
    return ''
  }
}

function rememberNoteDir(dir) {
  try {
    const value = String(dir || '').trim()
    if (value) localStorage.setItem(NOTE_DISK_DIR_KEY, value)
  } catch {
    // 存取失败静默忽略
  }
}

function joinDisplayPath(base, ...parts) {
  const root = String(base || '').replace(/[\\/]+$/, '')
  if (!root) return ''
  const sep = root.includes('\\') ? '\\' : '/'
  return `${root}${sep}${parts.join(sep)}${sep}`
}

const noteWorkspaceTarget = computed(() =>
  joinDisplayPath(noteDialog.workspace, 'zhiwen-notes'),
)

const canConfirmSaveNote = computed(() => {
  if (!noteDialog.msg?.content || noteDialog.saving) return false
  if (noteDialog.storage === 'knowledge') return true
  if (noteDialog.workspace && noteDialog.diskTarget === 'workspace') return true
  return !!String(noteDialog.directory || '').trim()
})

async function loadNoteOptions() {
  const seq = ++noteOptionsSeq
  noteDialog.optionsLoading = true
  noteDialog.optionsError = ''
  try {
    const res = await getNoteOptions()
    if (seq !== noteOptionsSeq) return
    noteDialog.dataDir = String(res?.data_dir || '')
  } catch (error) {
    if (seq !== noteOptionsSeq) return
    noteDialog.dataDir = ''
    noteDialog.optionsError = error?.response?.data?.detail || '读取失败'
  } finally {
    if (seq === noteOptionsSeq) noteDialog.optionsLoading = false
  }
}

function handleSaveNote(msg) {
  if (!msg?.content || msg._noteSaving) return
  const workspace = String(currentWorkspace.value || '').trim()
  noteDialog.msg = msg
  noteDialog.title = noteTitleFor(msg)
  noteDialog.workspace = workspace
  noteDialog.storage = workspace ? 'disk' : 'knowledge'
  noteDialog.diskTarget = 'workspace'
  noteDialog.directory = readSavedNoteDir()
  noteDialog.dataDir = ''
  noteDialog.optionsLoading = false
  noteDialog.optionsError = ''
  noteDialog.saving = false
  noteDialog.visible = true
  loadNoteOptions()
}

async function confirmSaveNote() {
  const msg = noteDialog.msg
  if (!msg?.content || !canConfirmSaveNote.value) return
  const storage = noteDialog.storage === 'disk' ? 'disk' : 'knowledge'
  const payload = {
    title: String(noteDialog.title || '').trim(),
    content: msg.content,
    sources: noteSources(msg),
    storage,
    conversation_id: activeId.value || null,
  }
  if (storage === 'disk') {
    if (noteDialog.workspace && noteDialog.diskTarget === 'workspace') {
      payload.workspace = noteDialog.workspace
    } else {
      const directory = String(noteDialog.directory || '').trim()
      if (!directory) return
      payload.directory = directory
      rememberNoteDir(directory)
    }
  }
  noteDialog.saving = true
  msg._noteSaving = true
  try {
    const result = await saveAnswerNote(payload)
    const indexed = storage === 'knowledge' && result.indexed
    const where = result.path || result.relative_path || ''
    const modeLabel = storage === 'knowledge' ? '已入库' : '仅存盘，未入库'
    ElMessage({
      type: 'success',
      message: `已存为笔记（${modeLabel}）：${where}${indexed ? '，后台索引中' : ''}`,
      duration: 5000,
      showClose: true,
    })
    noteDialog.visible = false
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '存为笔记失败')
  } finally {
    noteDialog.saving = false
    msg._noteSaving = false
  }
}

/** 回答质量反馈：👍/👎；👎 可填简短原因；再次点击同一评价撤销。 */
async function submitFeedback(msg, rating) {
  if (!msg?.id || msg._feedbackBusy) return
  const current = Number(msg.feedback?.rating) || 0
  const next = current === rating ? 0 : rating
  let reason = ''
  if (next === -1) {
    try {
      const res = await ElMessageBox.prompt(
        '可选：简短说明哪里不满意（如：引用不对、回答不完整、与文档不符）',
        '反馈待改进',
        {
          confirmButtonText: '提交反馈',
          cancelButtonText: '取消',
          inputPlaceholder: '简短原因（可留空）',
          inputValue: current === -1 ? msg.feedback?.reason || '' : '',
          inputValidator: () => true,
        },
      )
      reason = String(res.value || '').trim().slice(0, 500)
    } catch {
      return
    }
  }
  msg._feedbackBusy = true
  try {
    const result = await setMessageFeedback(msg.id, { rating: next, reason })
    const fb = result?.feedback
    msg.feedback =
      fb && Number(fb.rating)
        ? {
            rating: Number(fb.rating),
            reason: fb.reason || '',
            run_id: fb.run_id ?? msg.run?.id ?? null,
          }
        : null
    msg.learning = result?.learning || msg.learning || null
    if (msg.learning && ['pending', 'running'].includes(msg.learning.status)) {
      pollLearning(msg)
    }
    if (next === 0) ElMessage.info('已撤销反馈')
    else if (next === 1) ElMessage.success('感谢反馈：有帮助')
    else ElMessage.success('已记录反馈，将用于改进回答质量')
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '提交反馈失败')
  } finally {
    msg._feedbackBusy = false
  }
}

function learningActionSummary(record) {
  return {
    record_id: record.id || record.record_id,
    id: record.id || record.record_id,
    status: record.status,
    trigger: record.trigger,
    question: record.question || '',
    answer: record.answer || '',
    summary: record.summary || '',
    epoch: record.epoch || 1,
    actions: (record.actions || []).map((a) => ({
      id: a.id,
      action_type: a.action_type,
      status: a.status,
      target_id: a.target_id,
      reason: a.reason,
      error: a.error,
    })),
  }
}

async function refreshLearning(msg) {
  const id = msg?.learning?.record_id || msg?.learning?.id
  if (!id) return
  try {
    const rec = await getLearningRecord(id)
    msg.learning = learningActionSummary(rec)
  } catch {
    // 轮询失败保持上次状态
  }
}

async function pollLearning(msg) {
  if (!msg || msg._learningPolling) return
  msg._learningPolling = true
  try {
    for (let i = 0; i < 30; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 2000))
      await refreshLearning(msg)
      const status = msg.learning?.status
      if (!['pending', 'running'].includes(status)) break
    }
  } finally {
    msg._learningPolling = false
  }
}

async function submitLearningAnswer(msg) {
  const id = msg?.learning?.record_id || msg?.learning?.id
  const answer = String(msg?._learningAnswer || '').trim()
  if (!id || !answer) return
  try {
    const rec = await answerLearningRecord(id, answer)
    msg._learningAnswer = ''
    msg.learning = learningActionSummary(rec)
    pollLearning(msg)
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '提交失败')
  }
}

async function skipLearningRecord(msg) {
  const id = msg?.learning?.record_id || msg?.learning?.id
  if (!id) return
  try {
    const rec = await dismissLearningRecord(id)
    msg.learning = learningActionSummary(rec)
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '操作失败')
  }
}

async function retryLearningUi(msg) {
  const id = msg?.learning?.record_id || msg?.learning?.id
  if (!id) return
  try {
    const rec = await retryLearningRecord(id)
    msg.learning = learningActionSummary(rec)
    pollLearning(msg)
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '重试失败')
  }
}

async function revertLearningUi(act, msg) {
  try {
    await revertLearningAction(act.id)
    ElMessage.success('已撤销该动作')
    await refreshLearning(msg)
  } catch (error) {
    ElMessage.error(error?.response?.data?.detail || '撤销失败')
  }
}

/** 多文档对比快捷入口：范围里多选（≥2 篇）时显示。 */
const canCompareScope = computed(() => {
  const scope = kbScope.value
  return scope?.type === 'docs' && Array.isArray(scope.values) && scope.values.length >= 2
})

function fillComparePrompt() {
  const values = kbScope.value?.values || []
  const names = values
    .map((path) => String(path || '').split(/[\\/]/).pop() || '')
    .map((name) => name.replace(/\.[^.]+$/, ''))
    .filter(Boolean)
    .slice(0, 8)
  if (names.length < 2) return
  const list = names.map((name, index) => `${index + 1}. ${name}`).join('\n')
  question.value =
    `请对比以下文档的异同（按主题、核心观点、关键差异与适用场景分点说明，并尽量标注引用编号）：\n${list}\n\n我关注的对比维度：`
  nextTick(() => questionInput.value?.focus())
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制')
  } catch {
    ElMessage.warning('复制失败，请手动选择复制')
  }
}

/** 知识库页「问此文档」跳转：?scope_doc=... / ?scope_book=... */
function applyScopeFromRoute() {
  const query = route.query
  if (query.scope_doc) {
    const path = String(query.scope_doc)
    kbScope.value = {
      type: 'doc',
      value: path,
      label: String(query.scope_label || path.split('/').pop()),
    }
  } else if (query.scope_book) {
    const title = String(query.scope_book)
    kbScope.value = { type: 'book', value: title, label: title }
  } else {
    return
  }
  router.replace({ path: route.path, query: {} })
}

/** 等挂起卡渲染后滚动定位并聚焦（通知点击 / 深链跳回等待处）。 */
function focusPendingCards(kind = '', { attempts = 10, interval = 240 } = {}) {
  if (kind === 'done') {
    nextTick(() => scrollToBottom(true))
    return
  }
  const selectors =
    kind === 'question'
      ? ['.question-card[data-question-state="pending"]']
      : kind === 'plan'
        ? ['.plan-approval-box[data-plan-state="pending"]']
        : [
            '.permission-card.pending',
            '.question-card[data-question-state="pending"]',
            '.plan-approval-box[data-plan-state="pending"]',
          ]
  const attempt = (left) => {
    const root = messagesRef.value
    let target = null
    if (root) {
      for (const selector of selectors) {
        const el = root.querySelector(selector)
        if (el) {
          target = el
          break
        }
      }
    }
    if (!target) {
      if (left > 0) setTimeout(() => attempt(left - 1), interval)
      else if (kind === 'done') scrollToBottom(true)
      return
    }
    target.scrollIntoView({ block: 'center', behavior: 'smooth' })
    if (target.classList.contains('permission-card')) {
      target.querySelector('.permission-opts')?.focus?.()
    } else {
      target.focus?.()
    }
    target.classList.add('attention-flash')
    window.setTimeout(() => target.classList.remove('attention-flash'), 1800)
  }
  nextTick(() => attempt(attempts))
}

/** 按会话 id 切换会话并在加载后定位等待卡（会话可能不在列表快照里，先刷新一次列表）。 */
async function openConversationById(convId, kind = '') {
  const id = Number(convId)
  if (!Number.isFinite(id) || id <= 0) return
  let found = (sessions.value || []).find((s) => Number(s.id) === id)
  if (!found) {
    await loadSessions({ silent: true })
    found = (sessions.value || []).find((s) => Number(s.id) === id)
  }
  if (!found) found = { id, title: `会话 #${id}`, message_count: 0 }
  await handleSwitchSession(found)
  focusPendingCards(kind)
}

/** 桌面端通知点击：主进程经 IPC 发来 {convId, kind}，切到该会话并聚焦等待卡。 */
async function handleDesktopOpenConversation(payload) {
  const convId = Number(payload?.convId)
  if (!Number.isFinite(convId) || convId <= 0) return
  if (route.path !== '/' && route.name !== 'chat') {
    try {
      await router.push('/')
    } catch {
      // 路由跳转失败仍尝试切会话
    }
  }
  await openConversationById(convId, String(payload?.kind || ''))
}

/**
 * 桌面端通知按钮（批准/拒绝、确认执行/拒绝）：切到目标会话后走与界面相同的
 * 审批/计划确认流程；后台无法自动处理时回报主进程弹回窗口定位待确认卡。
 */
async function handleDesktopNotificationAction(payload) {
  const convId = Number(payload?.convId)
  const action = String(payload?.action || '')
  const kind = String(payload?.kind || 'approval')
  if (!Number.isFinite(convId) || convId <= 0 || !action) return
  let ok = false
  try {
    if (route.path !== '/' && route.name !== 'chat') {
      try {
        await router.push('/')
      } catch {
        // 路由跳转失败仍尝试处理
      }
    }
    await openConversationById(convId, kind)
    ok = await applyNotificationDecision(convId, action)
  } catch {
    // 切会话或决策失败：保持 ok=false，下方回报主进程弹回窗口
  }
  if (!ok) {
    desktopShell.notificationActionFallback({ convId, kind, action })
  }
}

/** 桌面深链：?conv=<id> 直接打开对应会话（会话列表可能仍在加载，短暂等待） */
async function applyConvFromRoute() {
  const convId = Number(route.query.conv)
  if (!Number.isFinite(convId) || convId <= 0) return
  const focusKind = String(route.query.kind || '')
  router.replace({ path: route.path, query: {} })
  for (let i = 0; i < 20; i += 1) {
    const found = (sessions.value || []).find((s) => Number(s.id) === convId)
    if (found) {
      await switchSession(found)
      focusPendingCards(focusKind)
      return
    }
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
}

/** 知识库页划选后通过模块 store 带到对话页 */
function applyChatSeed() {
  const seed = consumeChatSeed()
  if (!seed) return
  if (seed.quote) quote.value = seed.quote
  if (seed.scope) kbScope.value = seed.scope
  // 不覆盖用户已有的草稿：只在本轮输入为空时预填快捷问题
  if (seed.question && !question.value.trim()) question.value = seed.question
  nextTick(() => questionInput.value?.focus())
}

// 已在对话页时也要能收到查看器划选的 seed（不是每次都会触发 onActivated）
watch(() => chatSeed.nonce, () => applyChatSeed())

/** 桌面深链 ?conv=<id> 是否存在（存在时优先于「上次会话」恢复） */
function hasConvDeepLink() {
  const convId = Number(route.query.conv)
  return Number.isFinite(convId) && convId > 0
}

let stopDesktopOpenConversation = null
let stopDesktopNotificationAction = null

onMounted(async () => {
  loadPrefs()
  await loadSessions()
  await loadWorkspaceNames()
  sessionsLoaded.value = true
  // 深链 ?conv= 优先；否则恢复上次所在的会话（刷新后回到原对话）
  if (!hasConvDeepLink()) restoreLastConversation()
  // 未恢复任何会话时，把「新对话」的草稿放回输入框
  if (activeId.value == null) restoreDraft()
  loadTemplates()
  loadSuggestions()
  await loadQuickProviders()
  applyScopeFromRoute()
  applyConvFromRoute()
  applyChatSeed()
  restoreInspectorWidth()
  startSessionStatus(() => (sessions.value || []).map((s) => s.id))
  window.addEventListener('keydown', onGlobalKeydown)
  // 桌面端通知点击 → 切换会话并定位等待卡（浏览器环境 no-op）
  stopDesktopOpenConversation = desktopShell.onOpenConversation((payload) => {
    void handleDesktopOpenConversation(payload)
  })
  stopDesktopNotificationAction = desktopShell.onNotificationAction((payload) => {
    void handleDesktopNotificationAction(payload)
  })
  // 刷新/关页时把防抖中的草稿立即落盘
  window.addEventListener('beforeunload', persistDraftsNow)
  // 窄屏（<1024）默认收起会话栏（抽屉模式，见样式媒体查询）
  if (window.innerWidth < 1024) sessionCollapsed.value = true
})

// keep-alive 回到本页时刷新供应商列表（设置页可能改过启用/名称）
onActivated(() => {
  chatViewActive.value = true
  loadQuickProviders()
  if (activeId.value != null) loadContextStats(activeId.value)
  applyScopeFromRoute()
  applyConvFromRoute()
  applyChatSeed()
  pollSessionStatus()
})

onDeactivated(() => {
  chatViewActive.value = false
})

onBeforeUnmount(() => {
  clearRemovedQueued()
  stopHandoffPoll()
  stopSessionStatus()
  persistDraftsNow()
  stopDesktopOpenConversation?.()
  stopDesktopOpenConversation = null
  stopDesktopNotificationAction?.()
  stopDesktopNotificationAction = null
  window.removeEventListener('beforeunload', persistDraftsNow)
  typewriter.dispose() // 停掉打字机定时器，避免回调打到已卸载组件上
  window.removeEventListener('keydown', onGlobalKeydown)
})
</script>

<style scoped src="../styles/chat-view.css"></style>

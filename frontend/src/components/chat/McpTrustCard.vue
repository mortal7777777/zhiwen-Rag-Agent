<template>
  <div
    v-if="request && request.state !== 'cancelled'"
    class="mcp-trust-box"
  >
    <div
      v-for="item in request.requests || []"
      :key="item.server_id"
      class="mcp-trust-card"
      :class="{ decided: hasDecision(item.server_id) }"
    >
      <div class="mcp-trust-head">
        <el-icon :size="14"><Connection /></el-icon>
        <span class="mcp-trust-title">首次使用 MCP 服务器 · 信任只读工具</span>
        <span class="mcp-trust-server">{{ item.server_name || item.server_id }}</span>
      </div>
      <div class="mcp-trust-body">
        <div class="mcp-trust-desc">
          该服务器的以下<strong>只读</strong>工具在信任后自动放行；交互/执行类工具（点击、输入、上传、执行脚本、修改数据等）<strong>永远需要人工确认</strong>，不会列入信任范围。可随时在设置页撤销信任。
        </div>
        <div class="mcp-trust-tools">
          <code v-for="tool in item.tools || []" :key="tool" class="mcp-trust-tool">
            {{ tool }}
          </code>
        </div>
      </div>
      <div class="mcp-trust-actions">
        <template v-if="!hasDecision(item.server_id)">
          <el-button
            size="small"
            type="primary"
            :disabled="loading"
            @click="emit('decide', item.server_id, true)"
          >
            信任只读工具
          </el-button>
          <el-button
            size="small"
            :disabled="loading"
            @click="emit('decide', item.server_id, false)"
          >
            不信任（始终询问）
          </el-button>
        </template>
        <span v-else class="mcp-trust-result">
          <template v-if="request.decisions?.[item.server_id]">
            已选择：信任该服务器的只读工具
          </template>
          <template v-else>
            已选择：不信任（之后每次调用仍会询问，不再重复弹出本配置卡）
          </template>
        </span>
      </div>
    </div>
  </div>
</template>

<script setup>
/**
 * MCP 只读信任配置卡（权限模型 v2 · Phase 0 §5.5 / C6）。
 *
 * 首次调用某 MCP 服务器时由挂起载荷（run_suspended.mcp_trust）渲染一次：
 * 用户确认后把该服务器的只读工具写入 app_meta.mcp_trust；交互/写类工具永远 ask。
 * 决定写回 request.decisions（与父组件共享同一份对象），全部决定后由
 * useSuspension.maybeSubmitSuspension 一并提交 /agent/resume。
 */
import { Connection } from '@element-plus/icons-vue'

const props = defineProps({
  request: { type: Object, required: true },
  loading: { type: Boolean, default: false },
})
const emit = defineEmits(['decide'])

function hasDecision(serverId) {
  const decisions = props.request?.decisions || {}
  return Object.prototype.hasOwnProperty.call(decisions, serverId)
}
</script>

<style scoped>
.mcp-trust-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 8px;
}

.mcp-trust-card {
  border-radius: var(--radius-md);
  border: 1px solid var(--warning);
  background: var(--bg-card-2);
  overflow: hidden;
}

.mcp-trust-card.decided {
  border-color: var(--border);
  opacity: 0.9;
}

.mcp-trust-head {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border);
  background: var(--bg-panel);
  font-size: var(--font-sm);
  font-weight: 600;
  color: var(--text-1);
}

.mcp-trust-title {
  flex: 1;
  min-width: 0;
}

.mcp-trust-server {
  flex: none;
  max-width: 45%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--font-xs);
  font-weight: 500;
  color: var(--text-3);
}

.mcp-trust-body {
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.mcp-trust-desc {
  font-size: var(--font-xs);
  line-height: 1.6;
  color: var(--text-2);
}

.mcp-trust-tools {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.mcp-trust-tool {
  padding: 2px 6px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--bg-soft, transparent);
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
  color: var(--text-1);
}

.mcp-trust-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-top: 1px solid var(--border);
}

.mcp-trust-result {
  font-size: var(--font-xs);
  color: var(--text-3);
}
</style>

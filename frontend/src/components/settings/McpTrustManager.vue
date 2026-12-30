<template>
  <div class="mcp-trust-manager">
    <div class="mcp-trust-head">
      <div class="mcp-trust-title">MCP 只读工具信任清单（{{ items.length }}）</div>
      <span class="mcp-trust-flex"></span>
      <el-button size="small" :loading="loading" @click="load">刷新</el-button>
    </div>
    <div class="provider-hint">
      首次调用某 MCP 服务器时会弹一次「信任只读工具」配置卡；交互/执行类工具
      （点击、输入、上传、执行脚本、修改数据等）永远需要人工确认，不会进入信任清单。
      撤销后该服务器的只读工具下次调用会重新询问并再次弹出配置卡。
    </div>
    <div v-if="!items.length" class="provider-empty">还没有已信任的 MCP 服务器。</div>
    <div v-else class="mcp-trust-list">
      <div v-for="item in items" :key="item.server_id" class="mcp-trust-row">
        <div class="mcp-trust-row-head">
          <span class="mcp-trust-server">{{ item.server_name || item.server_id }}</span>
          <span class="mcp-trust-id">{{ item.server_id }}</span>
          <el-tag v-if="item.declined" size="small" type="info" effect="light">已拒绝信任</el-tag>
          <span class="mcp-trust-meta">
            {{ item.granted_by || 'user' }}
            <template v-if="item.granted_at"> · {{ shortTime(item.granted_at) }}</template>
          </span>
          <el-button link type="danger" size="small" @click="revoke(item)">撤销</el-button>
        </div>
        <div v-if="(item.tools || []).length" class="mcp-trust-tools">
          <code v-for="tool in item.tools" :key="tool" class="mcp-trust-tool">{{ tool }}</code>
        </div>
        <div v-else class="mcp-trust-meta">未信任任何只读工具（调用时始终询问）。</div>
      </div>
    </div>
    <div class="mcp-trust-add">
      <el-input
        v-model="serverId"
        size="small"
        placeholder="MCP 服务器 ID（如 playwright）"
        class="mcp-trust-input"
      />
      <el-input
        v-model="serverName"
        size="small"
        placeholder="显示名称（可选）"
        class="mcp-trust-input"
      />
      <el-button size="small" :loading="trusting" @click="trust">信任其只读工具</el-button>
    </div>
  </div>
</template>

<script setup>
/**
 * MCP 只读工具信任管理（权限模型 v2 · Phase 2 / C6）：
 * 查看 / 撤销 app_meta.mcp_trust（GET/POST/DELETE /api/mcp/trust）。
 * 首次调用时的信任配置卡在对话页（McpTrustCard.vue），此处是事后管理与撤销入口。
 */
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus/es/components/message/index'
import { ElMessageBox } from 'element-plus/es/components/message-box/index'
import { listMcpTrust, revokeMcpTrust, trustMcpServer } from '../../api'

const loading = ref(false)
const trusting = ref(false)
const items = ref([])
const serverId = ref('')
const serverName = ref('')

function shortTime(value) {
  return String(value || '').replace('T', ' ').slice(0, 19)
}

async function load() {
  loading.value = true
  try {
    const data = await listMcpTrust()
    items.value = data.items || []
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '读取 MCP 信任清单失败')
  } finally {
    loading.value = false
  }
}

async function trust() {
  const sid = String(serverId.value || '').trim()
  if (!sid) {
    ElMessage.warning('请填写 MCP 服务器 ID')
    return
  }
  trusting.value = true
  try {
    await trustMcpServer({ server_id: sid, server_name: serverName.value.trim() })
    ElMessage.success('已信任该服务器的只读工具')
    serverId.value = ''
    serverName.value = ''
    await load()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '信任失败（该服务器可能没有只读工具）')
  } finally {
    trusting.value = false
  }
}

async function revoke(item) {
  try {
    await ElMessageBox.confirm(
      `撤销「${item.server_name || item.server_id}」的只读工具信任？之后调用会重新询问。`,
      '撤销 MCP 信任',
      { confirmButtonText: '撤销', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await revokeMcpTrust(item.server_id)
    ElMessage.success('已撤销信任')
    await load()
  } catch (error) {
    ElMessage.error(error.response?.data?.detail || '撤销失败')
  }
}

onMounted(load)
defineExpose({ reload: load })
</script>

<style scoped>
.mcp-trust-manager {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.mcp-trust-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.mcp-trust-title {
  font-size: var(--font-sm);
  font-weight: 600;
  color: var(--text-1);
}

.mcp-trust-flex {
  flex: 1 1 auto;
}

.mcp-trust-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.mcp-trust-row {
  padding: 8px 10px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--bg-card-2);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.mcp-trust-row-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.mcp-trust-server {
  font-size: var(--font-sm);
  font-weight: 600;
  color: var(--text-1);
}

.mcp-trust-id,
.mcp-trust-meta {
  font-size: var(--font-xs);
  color: var(--text-3);
  font-family: var(--font-mono);
}

.mcp-trust-tools {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.mcp-trust-tool {
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  font-family: var(--font-mono);
  font-size: var(--font-2xs);
  color: var(--text-1);
}

.mcp-trust-add {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.mcp-trust-input {
  width: 200px;
}
</style>

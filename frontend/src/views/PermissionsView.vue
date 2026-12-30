<template>
  <div class="permissions-page">
    <h1 class="perm-page-title">权限与规则</h1>
    <div class="perm-page-sub">
      管理作用域化权限规则、迁移旧命令白名单、查看最近权限决定；设置页「工具与审批 → 审批与安全」
      内嵌同一套面板。
    </div>
    <el-card shadow="never" class="perm-card">
      <PermissionRulesPanel />
    </el-card>
    <el-card shadow="never" class="perm-card">
      <McpTrustManager />
    </el-card>
  </div>
</template>

<script setup>
/** 权限与规则页（/permissions，权限模型 v2 · Phase 2）：与设置页内嵌面板同源。 */
import PermissionRulesPanel from '../components/settings/PermissionRulesPanel.vue'
import McpTrustManager from '../components/settings/McpTrustManager.vue'
</script>

<style scoped>
.permissions-page {
  height: 100%;
  overflow-y: auto;
  padding: 16px 20px 28px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.perm-page-title {
  margin: 0;
  font-size: var(--font-xl);
  color: var(--text-1);
}

.perm-page-sub {
  font-size: var(--font-sm);
  color: var(--text-2);
}

.perm-card {
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
}
</style>

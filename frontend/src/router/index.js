import { createRouter, createWebHistory } from 'vue-router'
import {
  capabilityEnabled,
  ensureCapabilities,
} from '../composables/useCapabilities'

const routes = [
  {
    path: '/',
    name: 'chat',
    component: () => import('../views/ChatView.vue'),
    meta: { title: '知问 ZhiWen' },
  },
  {
    path: '/knowledge',
    name: 'knowledge',
    component: () => import('../views/KnowledgeView.vue'),
    meta: { title: '知识库', requiresCapability: 'knowledge_base' },
  },
  {
    path: '/runs',
    name: 'runs',
    component: () => import('../views/RunsView.vue'),
    meta: { title: '运行记录' },
  },
  {
    path: '/prompts',
    name: 'prompts',
    component: () => import('../views/PromptWorkbenchView.vue'),
    meta: { title: '提示词工作台' },
  },
  {
    // 原独立「权限与规则」页已并入 设置 → 工具与审批 → 高级选项；旧深链回到首页
    path: '/permissions',
    redirect: '/',
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

// 扩展关闭时禁止深链进入受控路由（首次进入先拉能力快照；旧后端自动回退启用）
router.beforeEach(async (to) => {
  await ensureCapabilities()
  const required = to.meta?.requiresCapability
  if (required && !capabilityEnabled(required)) {
    return { path: '/', query: { capability_disabled: required } }
  }
  return true
})

export default router

import { createApp } from 'vue'
// element-plus 按需引入（2026-11-19 P2·C6）：
// - 模板组件由 vite 的 unplugin-vue-components + ElementPlusResolver 精确注入，
//   不再整包 import ElementPlus（此前 vendor-element ~956KB）；
// - 程序式组件（ElMessage / ElMessageBox）与 v-loading 指令不走模板扫描，
//   样式必须手动引一次，否则暗色主题下无样式/白条；
// - 中文 locale 从全局 app.use 移到 App.vue 的 ElConfigProvider。
import 'element-plus/theme-chalk/dark/css-vars.css'
import 'element-plus/es/components/message/style/css'
import 'element-plus/es/components/message-box/style/css'
import 'element-plus/es/components/loading/style/css'
import { ElLoadingDirective } from 'element-plus/es/components/loading/index'
import './styles/theme.css'

import App from './App.vue'
import router from './router'

const app = createApp(App)
app.directive('loading', ElLoadingDirective)
app.use(router)
// 必须立即挂载，不要 await router.isReady() 再 mount：
// 路由先就绪会让 ChatView 在 App 首次渲染中同步挂载，单列布局（Claude/Hermes）
// 或「合并侧栏」下 SessionList 的 <Teleport to="#nav-session-slot"> 后续更新会抛
// "Cannot read properties of null (reading 'emitsOptions')"，导致会话列表、欢迎页
// 推荐与设置弹窗全部更新中断。能力守卫在首次导航里 await ensureCapabilities()，
// ChatView 仍会在能力快照之后挂载，不会闪现知识库导航。
app.mount('#app')

/**
 * 外观状态：主题 / 内容宽度 / 界面风格 / 布局 / 字体（从 App.vue 抽出，2026-10-09）。
 *
 * 全局生效：直接写 documentElement（class/dataset/CSS 变量）+ localStorage 持久化，
 * 因此由 App.vue 持有**唯一实例**（启动时 init() 读取 + mount() 应用），设置页
 * 外观面板通过 inject('settingsAppearance') 读写同一份状态。
 * 选项清单（themeOptions 等）属于展示数据，留在面板组件里。
 */
import { ref, watch } from 'vue'

const THEME_KEY = 'rag_theme'
const WIDTH_KEY = 'rag_content_width'
const STYLE_KEY = 'rag_style'
const LAYOUT_KEY = 'rag_layout'
const FONT_KEY = 'rag_font'
const SIDEBAR_KEY = 'rag_sidebar_merged'
const SIDEBAR_COLLAPSED_KEY = 'rag_sidebar_collapsed'
const HOME_KEY = 'rag_home_style'
const GROUP_WS_KEY = 'rag_group_sessions_by_workspace'

export function useAppearance() {
  const theme = ref('system')
  // 内容宽度：默认全宽（自适应铺满，窄窗口/分栏自动收缩）；可选像素上限档位
  const contentWidth = ref('100%')
  const styleMode = ref('default')
  const layoutMode = ref('standard')
  const fontMode = ref('auto')
  // 会话列表与导航是否合成一条侧栏（图标条 + 列表）
  const mergedSidebar = ref(false)
  // 单列布局（Claude/Hermes）整列收起，鼠标移回左边缘再悬浮出来
  const sidebarCollapsed = ref(false)
  // 主页（欢迎页）样式：classic / minimal / hero / studio
  const homeStyle = ref('classic')
  // 会话列表按工作区（会话 project_dir）分组；默认开启
  const groupSessionsByWorkspace = ref(true)

  function applyStyle() {
    if (styleMode.value === 'default') {
      delete document.documentElement.dataset.style
    } else {
      document.documentElement.dataset.style = styleMode.value
    }
    syncDesktopTitlebar()
  }

  /** 布局总是写到 dataset：html[data-layout="standard"] 也要能命中。 */
  function applyLayout() {
    document.documentElement.dataset.layout = layoutMode.value
  }

  /** 字体同理：auto 时由 theme.css 按 data-style 解析成该风格的默认字体。 */
  function applyFont() {
    document.documentElement.dataset.font = fontMode.value
    syncDesktopTitlebar()
  }

  /** split = 导航与会话列表两条栏；merged = 合成一条（导轨 + 列表贴身）。 */
  function applyHomeStyle() {
    document.documentElement.dataset.home = homeStyle.value
  }

  function applySidebar() {
    document.documentElement.dataset.sidebar = mergedSidebar.value ? 'merged' : 'split'
    // 收起态只在单列布局下有意义，其它布局忽略
    document.documentElement.dataset.sidebarCollapsed = sidebarCollapsed.value ? '1' : '0'
  }

  function resolveDark() {
    if (theme.value === 'dark') return true
    if (theme.value === 'light') return false
    return window.matchMedia('(prefers-color-scheme: dark)').matches
  }

  function applyTheme() {
    const dark = resolveDark()
    document.documentElement.classList.toggle('dark', dark)
    document.documentElement.dataset.theme = dark ? 'dark' : 'light'
    syncDesktopTitlebar()
  }

  // 启动页 / 原生标题栏与主界面共用同一组实际 token，避免启动器维护第二套配色
  const DESKTOP_APPEARANCE_VARS = [
    '--bg-app', '--bg-sidebar', '--bg-panel', '--bg-chat', '--bg-card', '--bg-card-2',
    '--border', '--border-strong', '--text-1', '--text-2', '--text-3',
    '--primary', '--primary-text', '--primary-grad', '--primary-solid', '--primary-soft',
    '--text-on-brand', '--radius-sm', '--radius-md', '--radius-lg', '--shadow-soft',
    '--shadow-pop', '--font-ui', '--font-display', '--font-mono', '--success',
    '--success-text', '--warning', '--warning-text', '--warning-bg', '--warning-border',
    '--danger', '--danger-text', '--danger-bg', '--danger-border', '--focus-ring',
  ]

  /** 桌面端隐藏式标题栏 + 启动器外观快照：把当前主题实际的底色/符号色同步给主进程（浏览器 no-op）。 */
  function syncDesktopTitlebar() {
    try {
      const shell = typeof window !== 'undefined' ? window.zhiwenShell : undefined
      if (!shell) return
      if (typeof shell.setTitleBarTheme !== 'function' && typeof shell.setAppearance !== 'function') return
      const styles = getComputedStyle(document.documentElement)
      const vars = {}
      for (const name of DESKTOP_APPEARANCE_VARS) {
        const value = styles.getPropertyValue(name).trim()
        if (value) vars[name] = value
      }
      const color = (vars['--bg-app'] || '').trim()
      const symbolColor = (vars['--text-2'] || '').trim()
      if (color && typeof shell.setTitleBarTheme === 'function') {
        shell.setTitleBarTheme({ color, symbolColor })
      }
      if (typeof shell.setAppearance === 'function') {
        const dark =
          document.documentElement.dataset.theme === 'dark' ||
          document.documentElement.classList.contains('dark')
        shell.setAppearance({
          theme: theme.value,
          resolvedTheme: dark ? 'dark' : 'light',
          style: styleMode.value,
          font: fontMode.value,
          color,
          symbolColor,
          vars,
        })
      }
    } catch {
      // 非桌面环境忽略
    }
  }

  function applyWidth() {
    document.documentElement.style.setProperty(
      '--chat-content-width',
      contentWidth.value,
    )
  }

  watch(styleMode, () => {
    applyStyle()
    localStorage.setItem(STYLE_KEY, styleMode.value)
  })
  watch(layoutMode, () => {
    applyLayout()
    localStorage.setItem(LAYOUT_KEY, layoutMode.value)
  })
  watch(fontMode, () => {
    applyFont()
    localStorage.setItem(FONT_KEY, fontMode.value)
  })
  watch(mergedSidebar, () => {
    applySidebar()
    applyHomeStyle()
    localStorage.setItem(SIDEBAR_KEY, mergedSidebar.value ? '1' : '0')
  })
  watch(homeStyle, (value) => {
    document.documentElement.dataset.home = value
    localStorage.setItem(HOME_KEY, value)
  })
  watch(groupSessionsByWorkspace, (value) => {
    localStorage.setItem(GROUP_WS_KEY, value ? '1' : '0')
  })

  watch(sidebarCollapsed, () => {
    document.documentElement.dataset.sidebarCollapsed = sidebarCollapsed.value ? '1' : '0'
    localStorage.setItem(SIDEBAR_COLLAPSED_KEY, sidebarCollapsed.value ? '1' : '0')
  })
  watch(theme, () => {
    applyTheme()
    localStorage.setItem(THEME_KEY, theme.value)
  })
  watch(contentWidth, () => {
    applyWidth()
    localStorage.setItem(WIDTH_KEY, contentWidth.value)
  })

  /** 启动时从 localStorage 读取（旧版 px 档位迁移到按比例档位）。 */
  function init() {
    try {
      theme.value = localStorage.getItem(THEME_KEY) || 'system'
      styleMode.value = localStorage.getItem(STYLE_KEY) || 'default'
      layoutMode.value = localStorage.getItem(LAYOUT_KEY) || 'standard'
      fontMode.value = localStorage.getItem(FONT_KEY) || 'auto'
      mergedSidebar.value = localStorage.getItem(SIDEBAR_KEY) === '1'
      sidebarCollapsed.value = localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1'
      // 旧值/坏值回落到 classic：样式名参与 html[data-home] 选择器，必须可枚举
      const savedHome = localStorage.getItem(HOME_KEY) || 'classic'
      homeStyle.value = ['classic', 'minimal', 'hero', 'studio'].includes(savedHome)
        ? savedHome
        : 'classic'
      // 默认开启的布尔项：只有显式存过 '0' 才关闭
      groupSessionsByWorkspace.value = localStorage.getItem(GROUP_WS_KEY) !== '0'
      const savedWidth = localStorage.getItem(WIDTH_KEY)
      // 2026-11-26：档位从"按比例"改为"按像素上限"。
      // 2026-12-19：旧默认 70% / 1200px 在当时就是映射到全宽的，不能再映射成
      // 720px（用户没动过设置却突然被收窄成居中小列）；其余旧值就近迁移。
      const legacyMap = {
        '1440px': '960px',
        none: '100%',
        '1200px': '100%',
        '55%': '560px',
        '70%': '100%',
        '85%': '960px',
        '640px': '560px',
        '820px': '720px',
        '1100px': '960px',
      }
      const mappedWidth = legacyMap[savedWidth] || savedWidth
      const validWidths = ['560px', '720px', '960px', '100%']
      contentWidth.value = validWidths.includes(mappedWidth) ? mappedWidth : '100%'
    } catch {
      // ignore
    }
  }

  /** 设置页「使用默认值」：恢复默认外观并立即应用、写回 localStorage。 */
  function resetAppearance() {
    theme.value = 'system'
    contentWidth.value = '100%'
    styleMode.value = 'default'
    layoutMode.value = 'standard'
    fontMode.value = 'auto'
    mergedSidebar.value = false
    homeStyle.value = 'classic'
    groupSessionsByWorkspace.value = true
    applyTheme()
    applyWidth()
    applyStyle()
    applyLayout()
    applyFont()
    applySidebar()
    applyHomeStyle()
    try {
      localStorage.setItem(THEME_KEY, theme.value)
      localStorage.setItem(WIDTH_KEY, contentWidth.value)
      localStorage.setItem(STYLE_KEY, styleMode.value)
      localStorage.setItem(LAYOUT_KEY, layoutMode.value)
      localStorage.setItem(FONT_KEY, fontMode.value)
      localStorage.setItem(SIDEBAR_KEY, mergedSidebar.value ? '1' : '0')
      localStorage.setItem(HOME_KEY, homeStyle.value)
      localStorage.setItem(GROUP_WS_KEY, groupSessionsByWorkspace.value ? '1' : '0')
    } catch {
      // ignore
    }
  }

  /** onMounted 时应用初始外观。 */
  function mount() {
    applyTheme()
    applyWidth()
    applyStyle()
    applyLayout()
    applyFont()
    applySidebar()
    applyHomeStyle()
  }

  return {
    theme,
    contentWidth,
    styleMode,
    layoutMode,
    fontMode,
    mergedSidebar,
    sidebarCollapsed,
    homeStyle,
    groupSessionsByWorkspace,
    applyTheme,
    applyWidth,
    applyStyle,
    applyLayout,
    applyFont,
    applySidebar,
    init,
    mount,
    resetAppearance,
  }
}
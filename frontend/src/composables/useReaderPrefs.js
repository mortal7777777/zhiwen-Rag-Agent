/**
 * 阅读器偏好（全查看器共享）：纸张主题、字号、行高、版心宽度、DOCX 缩放。
 * 独立于界面明暗主题，存 localStorage；EPUB 通过注入 iframe 样式生效，
 * TXT/DOCX 通过 CSS 变量/zoom 生效，PDF 保持原排版不参与。
 */
import { reactive, watch } from 'vue'

const STORAGE_KEY = 'rag_reader_prefs_v1'

export const READER_THEMES = [
  { value: 'light', label: '浅色' },
  { value: 'sepia', label: '护眼' },
  { value: 'dark', label: '深色' },
]

// 行距 / 版心：拖动条（ReaderControls）连续调节，范围与步长集中在这里；
// 只对可重排格式（TXT/MD/EPUB）生效，PDF/DOCX 固定版式用缩放代替
export const LINE_HEIGHT_RANGE = { min: 1.4, max: 2.2, step: 0.1 }
export const MAX_WIDTH_RANGE = { min: 560, max: 1200, step: 20 }

export const DOCX_ZOOMS = [
  { value: 0.6, label: '60%' },
  { value: 0.8, label: '80%' },
  { value: 1, label: '100%' },
  { value: 1.2, label: '120%' },
  { value: 1.5, label: '150%' },
]

const DEFAULTS = {
  theme: 'light',
  fontSize: 18,
  lineHeight: 1.8,
  maxWidth: 820,
  docxZoom: 1,
}

function loadPrefs() {
  try {
    const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}')
    return { ...DEFAULTS, ...raw }
  } catch {
    return { ...DEFAULTS }
  }
}

const prefs = reactive(loadPrefs())

watch(
  prefs,
  (value) => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(value))
    } catch {
      // 存储不可用只影响下次默认值
    }
  },
  { deep: true },
)

/** 读取某个纸张主题的调色板（变量定义在 styles/theme.css）。 */
export function readerPalette(theme = prefs.theme) {
  const name = READER_THEMES.some((t) => t.value === theme) ? theme : 'light'
  const styles = getComputedStyle(document.documentElement)
  const read = (key, fallback) =>
    String(styles.getPropertyValue(key) || '').trim() || fallback
  return {
    bg: read(`--reader-${name}-bg`, '#ffffff'),
    fg: read(`--reader-${name}-fg`, '#1f2329'),
    muted: read(`--reader-${name}-muted`, '#6b7280'),
    border: read(`--reader-${name}-border`, '#e5e7eb'),
  }
}

export function useReaderPrefs() {
  return prefs
}

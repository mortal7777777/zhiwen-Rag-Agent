/**
 * 快捷键层的纯逻辑：权限模式循环、可编辑目标判定、速查表，
 * 以及全局快捷键的键盘识别（按键事件 → Electron accelerator）与平台化键位显示。
 * （全局事件接线在 ChatView.vue；Node 自检 check_shortcuts.mjs。）
 */

export const PERMISSION_CYCLE = ['manual', 'readonly', 'auto', 'bypass']

/** Shift+Tab 循环：manual → readonly → auto → bypass → manual。 */
export function nextPermissionMode(current) {
  const index = PERMISSION_CYCLE.indexOf(String(current || ''))
  if (index < 0) return PERMISSION_CYCLE[0]
  return PERMISSION_CYCLE[(index + 1) % PERMISSION_CYCLE.length]
}

/** 焦点是否在文本输入类元素内（INPUT / TEXTAREA / SELECT / contenteditable）。 */
export function isEditableTarget(target) {
  if (!target || typeof target !== 'object') return false
  const tag = String(target.tagName || '').toUpperCase()
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true
  if (target.isContentEditable === true) return true
  return false
}

/** /help 与 `?` 速查卡、应用设置页展示的快捷键分组（共 14 项：全局 7 + 输入框 7）。 */
export const SHORTCUT_GROUPS = [
  {
    title: '全局',
    items: [
      { keys: ['Ctrl/⌘', 'N'], desc: '新建会话' },
      { keys: ['Ctrl/⌘', 'K'], desc: '快速切换：搜索会话 / 命令 / 设置页签' },
      { keys: ['Ctrl/⌘', 'F'], desc: '在当前会话内查找' },
      { keys: ['Ctrl/⌘', 'Shift', 'B'], desc: '显示 / 隐藏会话面板' },
      { keys: ['Shift', 'Tab'], desc: '循环切换敏感操作确认模式（输入框外）' },
      { keys: ['Esc'], desc: '关闭弹层；生成中则停止生成' },
      { keys: ['?'], desc: '打开命令与快捷键帮助（输入框外）' },
    ],
  },
  {
    title: '输入框',
    items: [
      { keys: ['Enter'], desc: '发送' },
      { keys: ['Shift', 'Enter'], desc: '换行' },
      { keys: ['↑'], desc: '空输入框调出上一条发送过的内容' },
      { keys: ['Tab'], desc: '采纳下一步建议（ghost）' },
      { keys: ['/'], desc: '斜杠命令面板' },
      { keys: ['@'], desc: '引用知识库文档' },
      { keys: ['Ctrl/⌘', 'V'], desc: '粘贴图片' },
    ],
  },
]

// ---------------- 平台识别与键位显示 ----------------

/** 检测平台：'mac' | 'win' | 'other'（用于按平台显示 Ctrl/⌘ 等键位）。 */
export function detectShortcutPlatform(nav) {
  const source = nav || (typeof navigator !== 'undefined' ? navigator : null)
  if (!source) return 'other'
  const platform = String(
    source.platform || (source.userAgentData && source.userAgentData.platform) || ''
  )
  const ua = String(source.userAgent || '')
  if (/mac|iphone|ipad|ipod/i.test(platform) || /mac os x|iphone|ipad|ipod/i.test(ua)) {
    return 'mac'
  }
  if (/win/i.test(platform) || /windows/i.test(ua)) return 'win'
  return 'other'
}

const MAC_KEY_LABELS = {
  'Ctrl/⌘': '⌘',
  Ctrl: '⌃',
  Control: '⌃',
  CommandOrControl: '⌘',
  CmdOrCtrl: '⌘',
  Command: '⌘',
  Cmd: '⌘',
  Meta: '⌘',
  Super: '⌘',
  Alt: '⌥',
  Option: '⌥',
  AltGr: '⌥',
  Shift: '⇧',
  Return: '↩',
  Enter: '↩',
  Backspace: '⌫',
  Delete: '⌦',
  Tab: '⇥',
}

const PC_KEY_LABELS = {
  'Ctrl/⌘': 'Ctrl',
  Ctrl: 'Ctrl',
  Control: 'Ctrl',
  CommandOrControl: 'Ctrl',
  CmdOrCtrl: 'Ctrl',
  Command: 'Command',
  Cmd: 'Command',
  Meta: 'Meta',
  Alt: 'Alt',
  Option: 'Alt',
  AltGr: 'Alt',
  Shift: 'Shift',
  Return: 'Enter',
  Enter: 'Enter',
}

/** 把 "Control+Alt+Z" 拆成 token 数组（空值返回 []）。 */
export function parseAccelerator(accelerator) {
  if (!accelerator || typeof accelerator !== 'string') return []
  return accelerator
    .split('+')
    .map((part) => part.trim())
    .filter(Boolean)
}

/** 把 token 数组或 accelerator 字符串按平台格式化（mac 用 ⌘⌥⇧⌃ 符号，PC 用 Ctrl/Alt/Shift）。 */
export function formatShortcutKeys(keys, platform = 'other') {
  const list = Array.isArray(keys) ? keys : parseAccelerator(keys)
  const mac = platform === 'mac'
  const map = mac ? MAC_KEY_LABELS : PC_KEY_LABELS
  return list
    .map((token) => {
      const raw = String(token || '').trim()
      if (!raw) return ''
      if (raw === 'Super' && !mac) return platform === 'win' ? 'Win' : 'Super'
      if (map[raw]) return map[raw]
      return raw.length === 1 ? raw.toUpperCase() : raw
    })
    .filter(Boolean)
}

// ---------------- 全局快捷键的键盘识别 ----------------

const MODIFIER_EVENT_CODES = new Set([
  'ControlLeft',
  'ControlRight',
  'AltLeft',
  'AltRight',
  'ShiftLeft',
  'ShiftRight',
  'MetaLeft',
  'MetaRight',
  'OSLeft',
  'OSRight',
  'SuperLeft',
  'SuperRight',
])

// 使用 KeyboardEvent.code 映射到 Electron accelerator 键名（不受输入法与 Shift 字符影响）。
const KEY_CODE_NAMES = {
  Space: 'Space',
  Enter: 'Return',
  NumpadEnter: 'Return',
  Tab: 'Tab',
  Backspace: 'Backspace',
  Delete: 'Delete',
  Insert: 'Insert',
  Home: 'Home',
  End: 'End',
  PageUp: 'PageUp',
  PageDown: 'PageDown',
  ArrowUp: 'Up',
  ArrowDown: 'Down',
  ArrowLeft: 'Left',
  ArrowRight: 'Right',
  Escape: 'Escape',
  PrintScreen: 'PrintScreen',
  CapsLock: 'Capslock',
  NumLock: 'Numlock',
  ScrollLock: 'Scrolllock',
  Minus: '-',
  Equal: '=',
  Comma: ',',
  Period: '.',
  Slash: '/',
  Backslash: '\\',
  Semicolon: ';',
  Quote: "'",
  BracketLeft: '[',
  BracketRight: ']',
  Backquote: '`',
  NumpadAdd: 'numadd',
  NumpadSubtract: 'numsub',
  NumpadMultiply: 'nummult',
  NumpadDivide: 'numdiv',
  NumpadDecimal: 'numdec',
}

function keyNameFromEvent(event) {
  const code = String(event.code || '')
  if (/^Key[A-Z]$/.test(code)) return code.slice(3)
  if (/^Digit[0-9]$/.test(code)) return code.slice(5)
  if (/^Numpad[0-9]$/.test(code)) return `num${code.slice(6)}`
  if (/^F([1-9]|1[0-9]|2[0-4])$/.test(code)) return code
  if (KEY_CODE_NAMES[code]) return KEY_CODE_NAMES[code]
  const key = typeof event.key === 'string' ? event.key : ''
  if (key === ' ') return 'Space'
  if (key.length === 1) return key
  return ''
}

function modifiersFromEvent(event, platform) {
  const mods = []
  if (event.metaKey) mods.push(platform === 'mac' ? 'Command' : 'Super')
  if (event.ctrlKey) mods.push('Control')
  if (event.altKey) mods.push('Alt')
  if (event.shiftKey) mods.push('Shift')
  return mods
}

/**
 * 把键盘事件识别为全局快捷键。
 * 返回：
 * - { type: 'pending', keys }           只按住了修饰键（预览用，等待主键）
 * - { type: 'commit', accelerator, keys } 识别成功（如 Control+Alt+Z）
 * - { type: 'clear' }                   裸 Backspace / Delete：清空
 * - { type: 'cancel' }                  裸 Esc：取消录制
 * - { type: 'ignore' }                  不拦截（裸 Tab 让焦点继续移动）
 * - { type: 'invalid', reason, keys }   组合不合法，reason 为提示文案
 */
export function hotkeyFromKeyEvent(event, { platform } = {}) {
  if (!event || typeof event !== 'object') {
    return { type: 'invalid', reason: '无法识别的按键', keys: [] }
  }
  const plat = platform || detectShortcutPlatform()
  const code = String(event.code || '')
  const mods = modifiersFromEvent(event, plat)

  if (MODIFIER_EVENT_CODES.has(code)) {
    return { type: 'pending', keys: mods }
  }

  const hasNonShift = !!(event.ctrlKey || event.altKey || event.metaKey)
  if (!hasNonShift) {
    if (code === 'Escape') return { type: 'cancel', keys: [] }
    if (code === 'Backspace' || code === 'Delete') return { type: 'clear', keys: [] }
    if (code === 'Tab') return { type: 'ignore', keys: [] }
  }

  const key = keyNameFromEvent(event)
  if (!hasNonShift) {
    return {
      type: 'invalid',
      reason: mods.length
        ? '至少同时按 Ctrl / Alt / ⌘ 之一（仅 Shift 不能作为全局热键）'
        : '全局热键需要按住 Ctrl / Alt / ⌘ 等修饰键，再按一个主键',
      keys: mods,
    }
  }
  if (!key) {
    return { type: 'invalid', reason: '不支持该按键作为全局快捷键', keys: mods }
  }
  const keys = [...mods, key]
  return { type: 'commit', accelerator: keys.join('+'), keys }
}

/**
 * 快捷键层纯逻辑检查（Node，无浏览器/后端）：
 * 权限模式循环 / 可编辑目标 / 输入历史 / 会话内查找 / 快速切换面板。
 */
import {
  PERMISSION_CYCLE,
  SHORTCUT_GROUPS,
  detectShortcutPlatform,
  formatShortcutKeys,
  hotkeyFromKeyEvent,
  isEditableTarget,
  nextPermissionMode,
  parseAccelerator,
} from '../src/utils/shortcuts.js'
import {
  INPUT_HISTORY_KEY,
  loadHistory,
  rememberSent,
  saveHistory,
  stepHistory,
} from '../src/utils/inputHistory.js'
import {
  collectTextMatches,
  formatMatchCounter,
  moveMatchIndex,
} from '../src/utils/findInSession.js'
import {
  SETTINGS_TABS,
  buildPaletteSections,
  flattenPaletteSections,
  movePaletteIndex,
  paletteSessionItems,
} from '../src/utils/commandPalette.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('快捷键层检查')

check('权限模式循环顺序', PERMISSION_CYCLE.join(',') === 'manual,readonly,auto,bypass')
check('manual → readonly', nextPermissionMode('manual') === 'readonly')
check('readonly → auto', nextPermissionMode('readonly') === 'auto')
check('auto → bypass', nextPermissionMode('auto') === 'bypass')
check('bypass → manual', nextPermissionMode('bypass') === 'manual')
check('未知值回到 manual', nextPermissionMode('weird') === 'manual')

check('文本输入框判定', isEditableTarget({ tagName: 'INPUT' }) && isEditableTarget({ tagName: 'textarea' }))
check('contenteditable 判定', isEditableTarget({ tagName: 'DIV', isContentEditable: true }))
check('普通元素不视为输入', !isEditableTarget({ tagName: 'DIV' }) && !isEditableTarget(null))

const flatShortcuts = SHORTCUT_GROUPS.flatMap((g) => g.items)
check(
  '速查表共 14 项（全局 7 + 输入框 7）',
  flatShortcuts.length === 14 &&
    SHORTCUT_GROUPS.map((g) => g.items.length).join(',') === '7,7',
  `实际 ${flatShortcuts.length} 项`,
)
check(
  '速查表覆盖核心快捷键',
  flatShortcuts.some((i) => i.desc.includes('新建会话')) &&
    flatShortcuts.some((i) => i.desc.includes('快速切换')) &&
    flatShortcuts.some((i) => i.desc.includes('查找')) &&
    flatShortcuts.some((i) => i.desc.includes('确认模式')),
)

// 平台识别与键位显示
check('平台识别 macOS', detectShortcutPlatform({ platform: 'MacIntel', userAgent: '' }) === 'mac')
check('平台识别 Windows', detectShortcutPlatform({ platform: 'Win32', userAgent: '' }) === 'win')
check(
  '平台识别 Linux',
  detectShortcutPlatform({ platform: 'Linux x86_64', userAgent: 'Mozilla/5.0 (X11; Linux x86_64)' }) ===
    'other',
)
check(
  '平台识别回退 UA',
  detectShortcutPlatform({ platform: '', userAgent: 'Mozilla/5.0 (Windows NT 10.0)' }) === 'win',
)
check(
  'Windows 键位显示',
  formatShortcutKeys(['Ctrl/⌘', 'Shift', 'K'], 'win').join('+') === 'Ctrl+Shift+K',
)
check(
  'macOS 键位显示',
  formatShortcutKeys(['Ctrl/⌘', 'Shift', 'K'], 'mac').join('+') === '⌘+⇧+K',
)
check(
  '加速键字符串按平台显示',
  formatShortcutKeys('Control+Alt+Z', 'win').join('+') === 'Ctrl+Alt+Z' &&
    formatShortcutKeys('Control+Alt+Z', 'mac').join('+') === '⌃+⌥+Z',
)
check('Windows 键名 Super 显示为 Win', formatShortcutKeys(['Super', 'Alt', 'Z'], 'win').join('+') === 'Win+Alt+Z')
check('加速键解析', parseAccelerator('Control+Alt+Z').join('|') === 'Control|Alt|Z')
check('空加速键解析为空数组', parseAccelerator('').length === 0 && parseAccelerator(null).length === 0)

// 全局快捷键键盘识别（按键事件 → Electron accelerator）
const keyEvent = (code, mods = {}, extra = {}) => ({
  code,
  key: extra.key || '',
  ctrlKey: !!mods.ctrl,
  altKey: !!mods.alt,
  shiftKey: !!mods.shift,
  metaKey: !!mods.meta,
})

let rec = hotkeyFromKeyEvent(keyEvent('KeyZ', { ctrl: true, alt: true }), { platform: 'win' })
check(
  'Ctrl+Alt+Z 识别',
  rec.type === 'commit' && rec.accelerator === 'Control+Alt+Z' && rec.keys.join('+') === 'Control+Alt+Z',
)
rec = hotkeyFromKeyEvent(keyEvent('KeyB', { ctrl: true, shift: true }), { platform: 'win' })
check('修饰键顺序规范为 Control+Shift+B', rec.type === 'commit' && rec.accelerator === 'Control+Shift+B')
rec = hotkeyFromKeyEvent(keyEvent('KeyK', { meta: true, shift: true }, { key: 'K' }), { platform: 'mac' })
check('macOS ⌘+⇧+K 识别为 Command+Shift+K', rec.type === 'commit' && rec.accelerator === 'Command+Shift+K')
rec = hotkeyFromKeyEvent(keyEvent('KeyK', { meta: true }, { key: 'K' }), { platform: 'win' })
check('Windows 徽标键识别为 Super+K', rec.type === 'commit' && rec.accelerator === 'Super+K')
rec = hotkeyFromKeyEvent(keyEvent('ControlLeft', { ctrl: true }), { platform: 'win' })
check('仅按修饰键为预览态', rec.type === 'pending' && rec.keys.join('+') === 'Control')
rec = hotkeyFromKeyEvent(keyEvent('KeyA', {}, { key: 'a' }), { platform: 'win' })
check('无修饰键普通字母拒绝并给出原因', rec.type === 'invalid' && !!rec.reason)
rec = hotkeyFromKeyEvent(keyEvent('KeyA', { shift: true }, { key: 'A' }), { platform: 'win' })
check('仅 Shift 不作为全局热键', rec.type === 'invalid' && /Ctrl|Alt|⌘/.test(rec.reason))
rec = hotkeyFromKeyEvent(keyEvent('Escape', {}, { key: 'Escape' }), { platform: 'win' })
check('裸 Esc 取消录制', rec.type === 'cancel')
rec = hotkeyFromKeyEvent(keyEvent('Escape', { ctrl: true, alt: true }, { key: 'Escape' }), {
  platform: 'win',
})
check('Ctrl+Alt+Esc 仍可识别为主键', rec.type === 'commit' && rec.accelerator === 'Control+Alt+Escape')
rec = hotkeyFromKeyEvent(keyEvent('Backspace', {}, { key: 'Backspace' }), { platform: 'win' })
check('裸 Backspace 清空', rec.type === 'clear')
rec = hotkeyFromKeyEvent(keyEvent('Delete', {}, { key: 'Delete' }), { platform: 'win' })
check('裸 Delete 清空', rec.type === 'clear')
rec = hotkeyFromKeyEvent(keyEvent('Tab', {}, { key: 'Tab' }), { platform: 'win' })
check('裸 Tab 不拦截（焦点照常移动）', rec.type === 'ignore')
rec = hotkeyFromKeyEvent(keyEvent('Tab', { ctrl: true, shift: true }, { key: 'Tab' }), {
  platform: 'win',
})
check('Ctrl+Shift+Tab 可识别', rec.type === 'commit' && rec.accelerator === 'Control+Shift+Tab')
rec = hotkeyFromKeyEvent(keyEvent('Digit1', { ctrl: true, shift: true }, { key: '!' }), {
  platform: 'win',
})
check('Shift+数字识别为 Digit 键名而非字符', rec.type === 'commit' && rec.accelerator === 'Control+Shift+1')
rec = hotkeyFromKeyEvent(keyEvent('F5', { ctrl: true }), { platform: 'win' })
check('功能键 F5 识别', rec.type === 'commit' && rec.accelerator === 'Control+F5')
rec = hotkeyFromKeyEvent(keyEvent('F5', {}), { platform: 'win' })
check('裸功能键无修饰键拒绝', rec.type === 'invalid')
rec = hotkeyFromKeyEvent(keyEvent('ArrowUp', { ctrl: true, alt: true }), { platform: 'win' })
check('方向键映射为 Up', rec.type === 'commit' && rec.accelerator === 'Control+Alt+Up')
rec = hotkeyFromKeyEvent(keyEvent('Numpad5', { ctrl: true, alt: true }), { platform: 'win' })
check('小键盘数字映射为 num5', rec.type === 'commit' && rec.accelerator === 'Control+Alt+num5')
rec = hotkeyFromKeyEvent(keyEvent('UnknownKey', { ctrl: true, alt: true }, { key: 'Unidentified' }), {
  platform: 'win',
})
check('未知主键给出无效提示', rec.type === 'invalid' && !!rec.reason)

// 输入历史
let history = []
history = rememberSent(history, ' 第一条  ')
history = rememberSent(history, '第二条')
history = rememberSent(history, '第一条')
check('历史最新置顶且去重', history.join('|') === '第一条|第二条')
check('空文本不计入历史', rememberSent(history, '   ').length === 2)
const limited = rememberSent(['a', 'b', 'c'], 'd', 3)
check('历史按上限截断', limited.join('') === 'dab')

check('空历史按 ↑ 保持草稿', stepHistory([], -1, 'older', '草稿').cursor === -1)
let cursor = -1
let step = stepHistory(history, cursor, 'older', '草稿')
check('↑ 调出最近一条并记住草稿', step.cursor === 0 && step.text === '第一条')
step = stepHistory(history, step.cursor, 'older', '草稿')
check('再 ↑ 回到更早一条', step.cursor === 1 && step.text === '第二条')
step = stepHistory(history, step.cursor, 'older', '草稿')
check('最早一条后不再前进', step.cursor === 1 && step.text === '第二条')
step = stepHistory(history, step.cursor, 'newer', '草稿')
check('↓ 回到较新一条', step.cursor === 0 && step.text === '第一条')
step = stepHistory(history, step.cursor, 'newer', '草稿')
check('↓ 回到草稿', step.cursor === -1 && step.text === '草稿')

const histStorage = {
  data: {},
  getItem(key) {
    return this.data[key] ?? null
  },
  setItem(key, value) {
    this.data[key] = String(value)
  },
}
saveHistory(history, histStorage)
check('历史持久化键名', INPUT_HISTORY_KEY in histStorage.data)
check('历史读取一致', loadHistory(histStorage).join('|') === '第一条|第二条')
histStorage.data[INPUT_HISTORY_KEY] = '{"bad":true}'
check('坏数据回退空历史', loadHistory(histStorage).length === 0)

// 会话内查找
const texts = ['你好，RAG 是检索增强。', '再讲一次 rag 吧', '别的内容']
const hits = collectTextMatches(texts, 'rag')
check('查找大小写不敏感', hits.length === 2)
check('命中位置正确', hits[0].nodeIndex === 0 && hits[0].start === 3 && hits[0].end === 6)
check('同段多命中不重叠', collectTextMatches(['aaaa'], 'aa').length === 2)
check('空查询无命中', collectTextMatches(texts, '').length === 0)
check('命中上限生效', collectTextMatches(['aaaaaa'], 'a', { limit: 3 }).length === 3)
check('命中循环：下一个', moveMatchIndex(0, 3, 1) === 1 && moveMatchIndex(2, 3, 1) === 0)
check('命中循环：上一个', moveMatchIndex(0, 3, -1) === 2)
check('无命中索引 -1', moveMatchIndex(0, 0, 1) === -1)
check('计数格式', formatMatchCounter(0, 5) === '1 / 5' && formatMatchCounter(-1, 0) === '0 / 0')

// 快速切换面板
const sessions = [
  { id: 1, title: 'RAG 学习笔记', project_dir: 'D:/notes' },
  { id: 2, title: '周报整理' },
]
const providers = [{ id: 'p1', name: 'DeepSeek', model: 'deepseek-v4-flash' }]
const allSections = buildPaletteSections({
  query: '',
  sessions,
  providers,
  permissionMode: 'ask',
})
const sectionIds = allSections.map((s) => s.id)
check(
  '空查询包含会话/操作/命令/设置/供应商分组',
  ['sessions', 'actions', 'commands', 'settings', 'providers'].every((id) => sectionIds.includes(id)),
  sectionIds.join(','),
)
const allFlat = flattenPaletteSections(allSections)
check('扁平条目数等于分组条目之和', allFlat.length === allSections.reduce((n, s) => n + s.items.length, 0))

const modelSections = buildPaletteSections({ query: '模型', sessions, providers })
const modelFlat = flattenPaletteSections(modelSections)
check(
  '搜索「模型」命中设置页签',
  modelFlat.some((i) => i.kind === 'settings' && i.key === 'models'),
)
const providerSections = buildPaletteSections({ query: 'deepseek', sessions, providers })
check(
  '搜索供应商名 / 模型名命中供应商',
  flattenPaletteSections(providerSections).some((i) => i.kind === 'provider' && i.providerId === 'p1'),
)
const modelQueryFlat = flattenPaletteSections(buildPaletteSections({ query: '模型', sessions, providers }))
check(
  '搜索「模型」只命中设置页签与相关命令',
  modelQueryFlat.some((i) => i.kind === 'settings' && i.key === 'models') &&
    !modelQueryFlat.some((i) => i.kind === 'provider'),
)

const settingsSections = buildPaletteSections({ query: '设置', sessions })
const settingsFlat = flattenPaletteSections(settingsSections)
check('搜索「设置」列出设置页签', settingsFlat.filter((i) => i.kind === 'settings').length >= 5)

const actionSections = buildPaletteSections({ query: '新建', sessions })
check(
  '搜索「新建」命中新建会话操作',
  flattenPaletteSections(actionSections).some((i) => i.kind === 'action' && i.action === 'new-chat'),
)

const cmdSections = buildPaletteSections({ query: '/compact', sessions })
check(
  '搜索 /compact 命中斜杠命令',
  flattenPaletteSections(cmdSections).some((i) => i.kind === 'command' && i.command === '/compact'),
)

const desktopHidden = flattenPaletteSections(buildPaletteSections({ query: '应用设置', sessions }))
check('非桌面环境不列「应用设置」', !desktopHidden.some((i) => i.key === 'desktop'))
const desktopShown = flattenPaletteSections(
  buildPaletteSections({ query: '应用设置', sessions, isDesktop: true }),
)
check('桌面环境列出「应用设置」', desktopShown.some((i) => i.key === 'desktop'))
check('设置页签键集合完整', SETTINGS_TABS.length >= 9)

const mergedSessions = paletteSessionItems({
  query: 'rag',
  sessions,
  searchResults: [{ id: 1, title: 'RAG 学习笔记', snippet: '命中片段' }, { id: 3, title: 'rag 新会话' }],
})
check('会话候选：后端搜索结果优先并去重', mergedSessions.length === 2 && mergedSessions[0].desc === '命中片段')
check('最近会话空查询最多 6 条', paletteSessionItems({ query: '', sessions }).length === 2)

check('面板上下移动循环', movePaletteIndex(3, 0, -1) === 2 && movePaletteIndex(3, 2, 1) === 0)
check('空列表索引为 0', movePaletteIndex(0, 5, 1) === 0)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')

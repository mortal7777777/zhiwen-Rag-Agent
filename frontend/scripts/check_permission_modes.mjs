/**
 * 权限模式展示元数据检查（Node，无浏览器/后端）：
 * 模式全集与后端 runtime_config 一致 / tooltip 文案含人话说明与规则数 / 计数口径。
 */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import {
  PERMISSION_MODE_KEYS,
  PERMISSION_MODE_META,
  PERMISSION_MODE_OPTIONS,
  normalizePermissionMode,
  permissionEnvLabel,
  permissionModeLabel,
  permissionRuleCount,
  permissionTooltip,
} from '../src/utils/permissionModes.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('权限模式展示检查')

// 后端枚举一致性（runtime_config.py 的 choices 含四个模式）
const py = readFileSync(
  fileURLToPath(new URL('../../backend/app/runtime_config.py', import.meta.url)),
  'utf8',
)
const block = py.match(/"tool_permission_mode": FieldSpec\(([\s\S]*?)\),/)?.[1] || ''
for (const key of PERMISSION_MODE_KEYS) {
  check(`后端枚举含 ${key}`, block.includes(`"${key}"`))
}
check(
  '模式全集 = manual/auto/readonly/bypass',
  PERMISSION_MODE_KEYS.join(',') === 'manual,auto,readonly,bypass',
)
check('下拉选项覆盖全部模式', PERMISSION_MODE_OPTIONS.length === 4)
check('旧值 ask 映射 manual', normalizePermissionMode('ask') === 'manual')
check('旧值 acceptedits 映射 auto', normalizePermissionMode('acceptedits') === 'auto')
check('旧值 allow 映射 bypass', normalizePermissionMode('allow') === 'bypass')
check('未知模式回退每次确认', permissionModeLabel('weird') === '每次确认')
check('标签：只读模式', permissionModeLabel('readonly') === '只读模式')
check('标签：Bypass', permissionModeLabel('bypass').includes('Bypass'))
check('执行环境文案', permissionEnvLabel('host') === '本机' && permissionEnvLabel('docker') === 'Docker')

const summary = {
  mode: 'auto',
  execution_env: 'host',
  allowlist_count: 3,
  builtin_readonly_commands: 40,
  readonly_safe_tools: 11,
  sensitive_tools: 8,
  file_edit_tools: 3,
  rules_count: 2,
  legacy_allowlist_rules: 1,
  sandbox_auto_allow: false,
  bypass_host_warning: false,
}
check('manual 规则数 = 内置 + 规则 + 旧白名单兼容', permissionRuleCount('manual', summary).count === 43)
check('readonly 规则数 = 只读工具数', permissionRuleCount('readonly', summary).count === 11)
check('auto 规则数 = 内置 + 规则 + 旧白名单 + 工作区自动', permissionRuleCount('auto', summary).count === 44)
check('bypass 规则数 = 敏感工具数', permissionRuleCount('bypass', summary).count === 8)
check(
  '沙箱免确认只计有效时',
  permissionRuleCount('manual', { ...summary, sandbox_auto_allow: true }).count === 44,
)
check('缺省 summary 不崩', permissionRuleCount('auto', null).count === 1)

for (const key of PERMISSION_MODE_KEYS) {
  const tip = permissionTooltip(key, summary)
  check(`${key} tooltip 含模式说明`, tip.includes(PERMISSION_MODE_META[key].description))
  check(`${key} tooltip 含生效规则数`, /当前生效 \d+ 条规则/.test(tip))
}
const readonlyTip = permissionTooltip('readonly', summary)
check('只读模式 tooltip 说明直接拒绝写/命令', readonlyTip.includes('写文件、执行命令、数据写入等直接拒绝'))
check('tooltip 提示点击入口', readonlyTip.includes('规则管理'))
const bypassTip = permissionTooltip('bypass', summary)
check('bypass host tooltip 强警告', bypassTip.includes('Bypass 在 host 下等价本机用户权限'))
check(
  'bypass docker 不显示 host 警告',
  !permissionTooltip('bypass', { ...summary, execution_env: 'docker' }).includes('Bypass 在 host 下等价本机用户权限'),
)

if (failures.length) {
  console.error(`\n失败 ${failures.length} 项：${failures.join('、')}`)
  process.exit(1)
}
console.log('\n全部通过')

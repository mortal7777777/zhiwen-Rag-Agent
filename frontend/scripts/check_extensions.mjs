/**
 * 扩展包面板纯逻辑检查（Node，无浏览器/后端）。
 * 覆盖：来源/时间/进度/按钮可用性/字节格式/sha256/详情合并。
 */
import {
  extensionActions,
  formatBytes,
  formatInstalledAt,
  isJobRunning,
  jobMessage,
  jobPercent,
  mergeExtensionDetails,
  phaseLabel,
  sourceLabel,
} from '../src/utils/extensionStatus.js'

const failures = []
function check(name, cond, extra = '') {
  if (cond) console.log(`  ok   ${name}`)
  else {
    failures.push(name)
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}

console.log('扩展包状态逻辑检查')

check('来源 label 映射', sourceLabel('catalog') === '扩展目录' && sourceLabel('local') === '本地安装包' && sourceLabel('official') === '官方源' && sourceLabel('attached') === '接入已有服务')
check('未知来源回退原名', sourceLabel('custom-src') === 'custom-src' && sourceLabel('') === '未知来源')
check('ISO 时间格式化', formatInstalledAt('2026-12-17T08:05:00Z').length === 16)
check('空时间返回空串', formatInstalledAt('') === '')

check('job running 判定', isJobRunning({ state: 'running' }) && !isJobRunning({ state: 'succeeded' }))
check('job 百分比裁剪', jobPercent({ progress: 0.456 }) === 46 && jobPercent({ progress: 2 }) === 100 && jobPercent(null) === 0)
check('失败 job 显示错误', jobMessage({ state: 'failed', error: 'sha256 校验失败' }) === 'sha256 校验失败')
check('运行中 job 显示当前阶段', jobMessage({ state: 'running', phase: 'extract', message: '' }) === '解压中')
check('成功 job 显示消息', jobMessage({ state: 'succeeded', message: '已安装' }) === '已安装')
check('取消 job 显示消息且不再运行', jobMessage({ state: 'cancelled', message: '' }) === '任务已取消' && !isJobRunning({ state: 'cancelled' }))

const catalog = { id: 'ocr', version: '1.2.0', url: 'http://x/a.zip', sha256: 'a'.repeat(64) }

const notInstalled = extensionActions(
  { id: 'ocr', installed: false, managed: false, catalog_entry: catalog, available_version: '1.2.0' },
  null,
)
check('未安装：可目录安装/可本地包/不可卸载/开关禁用', notInstalled.badge === '未安装' && notInstalled.canInstallCatalog && notInstalled.canInstallLocal && !notInstalled.canUninstall && !notInstalled.canToggle)

const legacyInstalled = extensionActions(
  { id: 'ocr', installed: true, managed: false, toggleable: true, catalog_entry: catalog },
  null,
)
check('开发环境旧路径：可安装扩展包覆盖、不可卸载', legacyInstalled.badge === '开发环境' && legacyInstalled.canInstallCatalog && legacyInstalled.canInstallLocal && !legacyInstalled.canUninstall && legacyInstalled.canToggle)

const brokenManaged = extensionActions(
  {
    id: 'ocr',
    installed: false,
    managed: true,
    manifest_error: '扩展清单无效：缺少 manifest.json',
    catalog_entry: catalog,
    available_version: '1.2.0',
  },
  null,
)
check('清单损坏：进入重新安装模式且可安装/上传', brokenManaged.repairMode && brokenManaged.canInstallCatalog && brokenManaged.canInstallLocal)

const managedInstalled = extensionActions(
  {
    id: 'ocr',
    installed: true,
    managed: true,
    uninstallable: true,
    toggleable: true,
    version: '1.0.0',
    update_available: false,
    catalog_entry: catalog,
    available_version: '1.2.0',
  },
  null,
)
check('已安装：不可重复安装、可卸载/可本地升级、不可目录升级', managedInstalled.badge === '已安装' && !managedInstalled.canInstallCatalog && !managedInstalled.canInstallLocal && managedInstalled.canUninstall && managedInstalled.canUpgradeLocal && !managedInstalled.canUpgradeCatalog)

const upgradable = extensionActions(
  {
    id: 'ocr',
    installed: true,
    managed: true,
    uninstallable: true,
    version: '1.0.0',
    update_available: true,
    catalog_entry: catalog,
    available_version: '1.2.0',
  },
  null,
)
check('可升级：目录升级可用且徽标可升级', upgradable.badge === '可升级' && upgradable.canUpgradeCatalog && upgradable.availableVersion === '1.2.0')

const running = extensionActions({ installed: true, managed: true, toggleable: true }, { state: 'running' })
check('任务运行中：全部操作禁用', running.running && !running.canToggle && !running.canUninstall && !running.canUpgradeLocal)

const kbRecipe = { version: '1.0.0', models_optional: true }
const kbOfficialNotInstalled = extensionActions(
  { id: 'knowledge_base', installed: false, managed: false, official_recipe: kbRecipe },
  null,
)
check('知识库未安装：可官方源安装', kbOfficialNotInstalled.canInstallOfficial && !kbOfficialNotInstalled.canUpgradeOfficial && !kbOfficialNotInstalled.canDownloadModels && kbOfficialNotInstalled.officialVersion === '1.0.0')

const kbOfficialInstalledNoModels = extensionActions(
  {
    id: 'knowledge_base',
    installed: true,
    managed: true,
    version: '1.0.0',
    official_recipe: kbRecipe,
    official_update_available: false,
    models_installed: false,
  },
  null,
)
check('知识库已装无模型：不可重复安装/可补下模型/无可用升级', !kbOfficialInstalledNoModels.canInstallOfficial && kbOfficialInstalledNoModels.canDownloadModels && !kbOfficialInstalledNoModels.canUpgradeOfficial)

const kbOfficialUpdatable = extensionActions(
  {
    id: 'knowledge_base',
    installed: true,
    managed: true,
    version: '1.0.0',
    official_recipe: { version: '1.1.0', models_optional: true },
    official_update_available: true,
    models_installed: true,
  },
  null,
)
check('知识库官方升级：可升级/模型已齐不再补下', kbOfficialUpdatable.canUpgradeOfficial && kbOfficialUpdatable.officialVersion === '1.1.0' && kbOfficialUpdatable.badge === '可升级' && kbOfficialUpdatable.availableVersion === '1.1.0' && !kbOfficialUpdatable.canDownloadModels && !kbOfficialUpdatable.canUpgradeCatalog)

const kbRepair = extensionActions(
  { id: 'knowledge_base', installed: false, managed: true, manifest_error: '损坏', official_recipe: kbRecipe },
  null,
)
check('清单损坏：可用官方源重新安装', kbRepair.repairMode && kbRepair.canInstallOfficial)

const kbFrozenNoLocalModels = extensionActions(
  {
    id: 'knowledge_base',
    installed: true,
    managed: true,
    official_recipe: { version: '1.0.0', models_optional: true, local_models_supported: false },
    models_installed: false,
  },
  null,
)
check('冻结核心不支持本地模型：隐藏补下模型按钮', !kbFrozenNoLocalModels.canDownloadModels && kbFrozenNoLocalModels.localModelsSupported === false)

check('官方源阶段标签', phaseLabel('models') === '下载模型' && phaseLabel('pip') === '安装依赖' && phaseLabel('reuse') === '复用组件')

check('字节格式化', formatBytes(0) === '0 B' && formatBytes(1536) === '1.5 KB' && formatBytes(1024 * 1024 * 3) === '3 MB')

const digest = await (async () => {
  const data = new TextEncoder().encode('abc')
  const { createHash } = await import('node:crypto')
  const expected = createHash('sha256').update(Buffer.from(data)).digest('hex')
  const { sha256Hex } = await import('../src/utils/extensionStatus.js')
  const actual = await sha256Hex(data.buffer, globalThis.crypto.subtle)
  return { expected, actual }
})()
check('sha256Hex 与 Node crypto 一致', digest.actual === digest.expected)

const merged = mergeExtensionDetails(
  { id: 'ocr', installed: false, status: 'not_installed' },
  { id: 'ocr', managed: false, catalog_entry: catalog, job: { state: 'failed' } },
)
check('合并详情：覆盖元数据并保留能力字段', merged.status === 'not_installed' && merged.catalog_entry?.version === '1.2.0' && merged.job?.state === 'failed')

if (failures.length) {
  console.log(`\n${failures.length} 项失败`)
  process.exit(1)
}
console.log('\n全部通过')

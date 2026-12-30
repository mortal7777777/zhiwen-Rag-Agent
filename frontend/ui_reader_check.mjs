// 阅读器浏览器回归（手工执行，不进 CI：需要后端已启动 + data/ 里的私有样本书）。
//
// 用法（frontend 目录）：
//   node ui_reader_check.mjs                              # 默认 BASE=http://localhost:5173
//   BASE=http://localhost:5174 node ui_reader_check.mjs   # 预览/别的端口
//   READER_DOCX_NAME=xxx.docx node ui_reader_check.mjs    # 可选：DOCX 目录/跳转（文档需已在知识库）
//
// 覆盖：
//   PDF  文字层透明/可选中/与画布对齐、跳页落点 ~8px、150% 缩放对齐、
//        引用定位（page+anchorText）、划选操作条
//   TXT  目录数/无标记提示、跳转落点 ~12px、字号/行高/版心即时生效并持久化、
//        引用定位高亮、划选操作条
//   EPUB 目录/跳章、字号注入 iframe、引用定位全章扫描、划选操作条
//   全屏  抽屉 100% + localStorage 记忆
//   DOCX  目录与跳转 ~12px（需 READER_DOCX_NAME）
//
// 截图写 ../scratch/check_outputs/reader-check-*.png；有失败时退出码 1。
import { chromium } from 'playwright'
import { mkdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { epubHrefKey } from './src/components/viewer/epubHref.js'

const BASE = process.env.BASE || 'http://localhost:5173'
const OUT = fileURLToPath(new URL('../scratch/check_outputs/', import.meta.url))
mkdirSync(OUT, { recursive: true })

let failures = 0
function check(name, cond, extra = '') {
  if (cond) {
    console.log(`  ok   ${name}`)
  } else {
    failures += 1
    console.log(`  FAIL ${name}${extra ? ` — ${extra}` : ''}`)
  }
}
function near(name, actual, expected, tolerance = 2) {
  check(name, Math.abs(actual - expected) <= tolerance, `got ${actual}, want ${expected}±${tolerance}`)
}

async function launch() {
  for (const channel of ['chrome', 'msedge', undefined]) {
    try {
      return await chromium.launch(channel ? { channel } : {})
    } catch (e) {
      console.log('launch failed', channel || 'bundled', String(e).slice(0, 80))
    }
  }
  throw new Error('没有可用浏览器：安装 Chrome/Edge，或 npx playwright install chromium')
}

const browser = await launch()
const page = await (await browser.newContext({ viewport: { width: 1440, height: 900 } })).newPage()
page.on('pageerror', (e) => console.log('PAGEERROR', String(e).slice(0, 200)))
const sleep = (ms) => page.waitForTimeout(ms)
const T = (v) => Number(process.env.CHECK_TIMEOUT_MS || v)

async function openKnowledge() {
  await page.goto(BASE + '/knowledge', { waitUntil: 'domcontentloaded' })
  await page.waitForSelector('.el-table__row', { timeout: T(30000) })
  await sleep(500)
}

async function openDoc(name, waitSelector) {
  const row = page.locator('.el-table__row', { hasText: name }).first()
  await row.locator('button', { hasText: '预览' }).click()
  await page.waitForSelector('.doc-viewer-drawer ' + waitSelector, { timeout: T(60000) })
  await sleep(1300)
}

async function closeDrawer() {
  await page.locator('.doc-viewer-drawer .el-drawer__close-btn').click().catch(() => {})
  await sleep(600)
}

/** 调查看器 defineExpose 方法（dev 构建下组件根 DOM 带 __vueParentComponent）。 */
async function viewerCall(method, arg) {
  return page.evaluate(
    ({ method, arg }) => {
      const root = document.querySelector(
        '.doc-viewer-drawer .dv-main :is(.pdf-viewer,.text-viewer,.epub-viewer,.docx-viewer)',
      )
      let inst = root?.__vueParentComponent
      while (inst && !inst.exposed?.[method]) inst = inst.parent
      if (!inst) return { ok: false, error: 'viewer instance not found' }
      return Promise.resolve(inst.exposed[method](arg))
        .then((value) => ({ ok: true, value: value === undefined ? null : value }))
        .catch((e) => ({ ok: false, error: String(e) }))
    },
    { method, arg },
  )
}

/** 在容器内选中第一段足够长的文本并派发 mouseup（触发划选操作条）。 */
async function selectFirstText(selector, min = 20) {
  return page.evaluate(
    ({ selector, min }) => {
      let node = null
      for (const el of document.querySelectorAll(selector)) {
        const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT)
        while (walker.nextNode()) {
          if ((walker.currentNode.nodeValue || '').trim().length >= min) {
            node = walker.currentNode
            break
          }
        }
        if (node) break
      }
      if (!node) return ''
      const text = node.nodeValue
      const start = text.search(/\S/)
      const range = document.createRange()
      range.setStart(node, start)
      range.setEnd(node, Math.min(start + 40, text.length))
      const sel = window.getSelection()
      sel.removeAllRanges()
      sel.addRange(range)
      document
        .querySelector('.doc-viewer-drawer .dv-main')
        ?.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }))
      return text.trim().slice(0, 40)
    },
    { selector, min },
  )
}

async function selectionBarText() {
  return page.evaluate(() => {
    const bar = document.querySelector('.doc-viewer-drawer .dv-selection-bar')
    return bar ? String(bar.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60) : ''
  })
}

async function closeSelectionBar() {
  await page.locator('.doc-viewer-drawer .dv-selection-close').click().catch(() => {})
  await sleep(200)
}

async function storedPrefs() {
  return page.evaluate(() => {
    try {
      return JSON.parse(localStorage.getItem('rag_reader_prefs_v1') || '{}')
    } catch {
      return {}
    }
  })
}

async function pickSelectOption(selectSelector, optionText) {
  await page.locator(selectSelector + ' .el-select__wrapper').click()
  await sleep(250)
  await page.locator('.el-select-dropdown__item:visible', { hasText: optionText }).last().click()
  await sleep(300)
}

// ================= PDF =================
try {
  console.log('\n== PDF ==')
  await openKnowledge()
  await openDoc('太傻天书.pdf', '.pv-text-layer span')
  const pdf = await page.evaluate(() => {
    const drawer = document.querySelector('.doc-viewer-drawer')
    const sc = drawer.querySelector('.pv-scroll')
    const scRect = sc.getBoundingClientRect()
    const p = [...drawer.querySelectorAll('.pv-page')].find((el) => {
      const r = el.getBoundingClientRect()
      return r.bottom > scRect.top && r.top < scRect.bottom
    })
    const canvas = p.querySelector('canvas')
    const layer = p.querySelector('.pv-text-layer')
    const span = [...layer.querySelectorAll('span:not(.markedContent)')].find(
      (s) => s.textContent.trim().length > 4,
    )
    const cs = getComputedStyle(span)
    const cr = canvas.getBoundingClientRect()
    const lr = layer.getBoundingClientRect()
    const count = Number(
      (drawer.querySelector('.pv-page-indicator')?.textContent.match(/(\d+)\s*$/) || [])[1] || 0,
    )
    return {
      page: Number(p.dataset.page),
      spans: layer.querySelectorAll('span:not(.markedContent)').length,
      position: cs.position,
      color: cs.color,
      delta: [
        Math.round(lr.x - cr.x),
        Math.round(lr.y - cr.y),
        Math.round(lr.width - cr.width),
        Math.round(lr.height - cr.height),
      ],
      pageCount: count,
    }
  })
  check('PDF 文字层有足量文本 span', pdf.spans >= 50, `spans=${pdf.spans}`)
  check(
    'PDF 文字层绝对定位且字色透明',
    pdf.position === 'absolute' && /rgba\(0, 0, 0, 0\)|transparent/.test(pdf.color),
    `${pdf.position} ${pdf.color}`,
  )
  check(
    'PDF 文字层与画布四边对齐（<=1px）',
    pdf.delta.every((d) => Math.abs(d) <= 1),
    JSON.stringify(pdf.delta),
  )
  check('PDF 页数已读出', pdf.pageCount > 0, `pageCount=${pdf.pageCount}`)

  // 书签上限 400 条；超长目录必须给出截断提示
  const pdfToc = await page.evaluate(() => ({
    count: document.querySelectorAll('.doc-viewer-drawer .dv-toc-item').length,
    head: document.querySelector('.doc-viewer-drawer .dv-toc-head')?.textContent.trim() || '',
    note: document.querySelector('.doc-viewer-drawer .dv-toc-note')?.textContent.trim() || '',
  }))
  check('PDF 目录不超过 400 条', pdfToc.count <= 400, `toc=${pdfToc.count}`)
  if (pdfToc.head.includes('+')) {
    check('PDF 目录截断提示可见', pdfToc.note.includes('仅显示前'), pdfToc.note)
  } else {
    console.log(`  skip PDF 目录截断：书签 ${pdfToc.count} 条未超过 400`)
  }

  // 页尺寸采样缓存（按 path+mtime；等后台采样完成再断言）
  const pdfCache = await page
    .waitForFunction(
      () => {
        const keys = Object.keys(localStorage).filter((k) => k.startsWith('rag_pdf_meta_v1:'))
        if (!keys.length) return null
        const data = JSON.parse(localStorage.getItem(keys[0]) || '{}')
        const samples = data.samples && Object.keys(data.samples).length
        return samples ? { count: data.count, samples, mtime: data.mtime } : null
      },
      null,
      { timeout: T(20000) },
    )
    .then((handle) => handle.jsonValue())
    .catch(() => null)
  check('PDF 页尺寸采样已写入缓存', Boolean(pdfCache?.samples), JSON.stringify(pdfCache))

  async function jumpPdf(n) {
    await page.evaluate((target) => {
      const input = document.querySelector('.doc-viewer-drawer .pv-page-input')
      input.value = String(target)
      input.dispatchEvent(new Event('change', { bubbles: true }))
    }, n)
    await sleep(1600)
    return page.evaluate((target) => {
      const sc = document.querySelector('.doc-viewer-drawer .pv-scroll')
      const el = document.querySelector(`.doc-viewer-drawer .pv-page[data-page="${target}"]`)
      return el ? +(el.getBoundingClientRect().top - sc.getBoundingClientRect().top).toFixed(2) : null
    }, n)
  }

  for (const n of [25, Math.max(2, Math.floor(pdf.pageCount / 2))]) {
    const delta = await jumpPdf(n)
    check(`PDF 跳页 ${n}：目标页存在`, delta != null)
    if (delta != null) near(`PDF 跳页 ${n} 落点`, delta, 8, 3)
  }
  await page.screenshot({ path: OUT + 'reader-check-pdf.png' })

  // 150% 缩放后文字层仍与画布对齐
  await pickSelectOption('.doc-viewer-drawer .pv-zoom', '150%')
  await sleep(2200)
  const pdf150 = await page.evaluate(() => {
    const drawer = document.querySelector('.doc-viewer-drawer')
    const sc = drawer.querySelector('.pv-scroll')
    const scRect = sc.getBoundingClientRect()
    const p = [...drawer.querySelectorAll('.pv-page')].find((el) => {
      const r = el.getBoundingClientRect()
      return r.bottom > scRect.top && r.top < scRect.bottom
    })
    const cr = p.querySelector('canvas').getBoundingClientRect()
    const lr = p.querySelector('.pv-text-layer').getBoundingClientRect()
    return {
      spans: p.querySelectorAll('.pv-text-layer span:not(.markedContent)').length,
      delta: [Math.round(lr.x - cr.x), Math.round(lr.y - cr.y)],
    }
  })
  check('PDF 150% 下文字层仍有 span', pdf150.spans > 0, `spans=${pdf150.spans}`)
  check(
    'PDF 150% 下文字层与画布对齐（<=1px）',
    pdf150.delta.every((d) => Math.abs(d) <= 1),
    JSON.stringify(pdf150.delta),
  )

  // 引用定位：取 25 页的一段原文，跳到别处后用 locator 回到 25 页
  await jumpPdf(25)
  await page.waitForSelector('.doc-viewer-drawer .pv-page[data-page="25"] .pv-text-layer span', {
    timeout: T(20000),
  })
  const anchorText = await page.evaluate(() => {
    const p = document.querySelector('.doc-viewer-drawer .pv-page[data-page="25"]')
    return [...p.querySelectorAll('.pv-text-layer span:not(.markedContent)')]
      .map((s) => s.textContent)
      .join('')
      .replace(/\s+/g, '')
      .slice(0, 24)
  })
  check('PDF 取到引用锚点文本', anchorText.length >= 8, anchorText)
  await jumpPdf(1)
  const pdfLoc = await viewerCall('applyLocator', { page: 25, anchorText })
  check('PDF 引用定位返回 true', pdfLoc.ok && pdfLoc.value === true, JSON.stringify(pdfLoc))
  await sleep(1800)
  const pdfLocState = await page.evaluate(() => {
    const input = document.querySelector('.doc-viewer-drawer .pv-page-input')
    const sc = document.querySelector('.doc-viewer-drawer .pv-scroll')
    const el = document.querySelector('.doc-viewer-drawer .pv-page[data-page="25"]')
    return {
      page: input?.value,
      top: el ? +(el.getBoundingClientRect().top - sc.getBoundingClientRect().top).toFixed(2) : null,
    }
  })
  check('PDF 引用定位落在第 25 页', String(pdfLocState.page) === '25', `page=${pdfLocState.page}`)
  if (pdfLocState.top != null) near('PDF 引用定位落点', pdfLocState.top, 8, 3)

  // 划选操作条（PDF 文本层；span 可能被 pdf.js 切得很短，且远处页文字层会被清空，
  // 所以在所有可见层里找第一段可用文本）
  const pdfSel = await selectFirstText('.doc-viewer-drawer .pv-text-layer', 2)
  await sleep(300)
  check('PDF 划选得到原文', pdfSel.length >= 2, pdfSel)
  check('PDF 划选出现操作条', (await selectionBarText()).includes('解释'), await selectionBarText())
  await closeSelectionBar()

  // 全屏（wide）
  await page.locator('.dv-wide-btn').click()
  await sleep(500)
  const wideOn = await page.evaluate(() => {
    const drawer = document.querySelector('.doc-viewer-drawer')
    return {
      wide: drawer?.classList.contains('wide'),
      width: Math.round(drawer?.getBoundingClientRect().width || 0),
      stored: localStorage.getItem('rag_reader_wide'),
      vw: window.innerWidth,
    }
  })
  check(
    '全屏：抽屉铺满视口',
    wideOn.wide && Math.abs(wideOn.width - wideOn.vw) <= 2,
    JSON.stringify(wideOn),
  )
  check('全屏：localStorage 记忆=1', wideOn.stored === '1')
  await page.locator('.dv-wide-btn').click()
  await sleep(400)
  const wideOff = await page.evaluate(() => ({
    wide: document.querySelector('.doc-viewer-drawer')?.classList.contains('wide'),
    stored: localStorage.getItem('rag_reader_wide'),
  }))
  check('退出全屏：记忆=0', !wideOff.wide && wideOff.stored === '0')
  await closeDrawer()
} catch (e) {
  failures += 1
  console.log('FAIL PDF 段执行异常：', String(e).slice(0, 200))
}

// ================= TXT =================
try {
  console.log('\n== TXT ==')
  await openKnowledge()
  await openDoc('与神对话1.txt', '.tv-scroll')
  const txtToc = await page.locator('.doc-viewer-drawer .dv-toc-item').count()
  check('TXT 目录识别 14 章', txtToc === 14, `got ${txtToc}`)

  await page.locator('.doc-viewer-drawer .dv-toc-item').nth(Math.floor(txtToc / 2)).click()
  await sleep(1800)
  const txtJump = await page.evaluate(() => {
    const drawer = document.querySelector('.doc-viewer-drawer')
    const sc = drawer.querySelector('.tv-scroll')
    const active = drawer.querySelector('.dv-toc-item.active')
    const el = document.getElementById(active?.dataset.id || '')
    const anchor = el?.querySelector('h1,h2,h3,h4,h5,h6') || el?.querySelector('.tv-plain') || el
    return {
      label: active?.querySelector('.dv-toc-label')?.textContent,
      top: anchor ? +(anchor.getBoundingClientRect().top - sc.getBoundingClientRect().top).toFixed(2) : null,
    }
  })
  check('TXT 跳转目录高亮正确', Boolean(txtJump.label), JSON.stringify(txtJump))
  if (txtJump.top != null) near('TXT 跳转标题落点', txtJump.top, 12, 2)

  // 字号 +1
  const fontBefore = await page.evaluate(() => ({
    label: Number(document.querySelector('.doc-viewer-drawer .rc-font')?.textContent || 0),
    computed: parseFloat(
      getComputedStyle(document.querySelector('.doc-viewer-drawer .doc-section')).fontSize,
    ),
  }))
  await page.locator('.doc-viewer-drawer .reader-controls .rc-icon').last().click()
  await sleep(400)
  const fontAfter = await page.evaluate(() => ({
    label: Number(document.querySelector('.doc-viewer-drawer .rc-font')?.textContent || 0),
    computed: parseFloat(
      getComputedStyle(document.querySelector('.doc-viewer-drawer .doc-section')).fontSize,
    ),
  }))
  check('TXT 字号 +1 生效', fontAfter.label === fontBefore.label + 1 && fontAfter.computed === fontAfter.label, JSON.stringify({ fontBefore, fontAfter }))
  check('TXT 字号写入 localStorage', (await storedPrefs()).fontSize === fontAfter.label)
  await page.locator('.doc-viewer-drawer .reader-controls .rc-icon').first().click()
  await sleep(300)

  // 行高 2.0
  await pickSelectOption('.doc-viewer-drawer .rc-select-line', '宽松')
  const lh = await page.evaluate(() => {
    const cs = getComputedStyle(document.querySelector('.doc-viewer-drawer .doc-section'))
    return { ratio: parseFloat(cs.lineHeight) / parseFloat(cs.fontSize) }
  })
  near('TXT 行高 2.0 生效', lh.ratio, 2.0, 0.05)
  check('TXT 行高写入 localStorage', (await storedPrefs()).lineHeight === 2)
  await pickSelectOption('.doc-viewer-drawer .rc-select-line', '标准')

  // 版心 640px
  await pickSelectOption('.doc-viewer-drawer .reader-controls .rc-select:not(.rc-select-line)', '窄版')
  const widthState = await page.evaluate(() => ({
    maxWidth: getComputedStyle(document.querySelector('.doc-viewer-drawer .tv-column')).maxWidth,
  }))
  check('TXT 版心 640px 生效', widthState.maxWidth === '640px', widthState.maxWidth)
  check('TXT 版心写入 localStorage', (await storedPrefs()).maxWidth === 640)
  await pickSelectOption('.doc-viewer-drawer .reader-controls .rc-select:not(.rc-select-line)', '适中')

  // 引用定位：取倒数第二节的一段唯一文本，定位后高亮应落在同一节
  const locatorTarget = await page.evaluate(() => {
    const flat = (text) => String(text || '').toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, '')
    const secs = [...document.querySelectorAll('.doc-viewer-drawer .doc-section')]
    const target = secs[Math.max(0, secs.length - 2)]
    const pre = target?.querySelector('.tv-plain') || target
    const text = flat(pre?.textContent)
    const before = flat(
      secs
        .slice(0, secs.indexOf(target))
        .map((s) => s.textContent)
        .join(''),
    )
    for (let offset = 0; offset + 24 <= text.length; offset += 7) {
      const slice = text.slice(offset, offset + 24)
      if (!before.includes(slice)) return { id: target?.id || '', text: slice }
    }
    return { id: target?.id || '', text: text.slice(0, 24) }
  })
  const txtLoc = await viewerCall('applyLocator', { anchorText: locatorTarget.text })
  check('TXT 引用定位返回 true', txtLoc.ok && txtLoc.value === true, JSON.stringify(txtLoc))
  await sleep(1200)
  const txtFlash = await page.evaluate(() => {
    const el = document.querySelector('.doc-viewer-drawer .viewer-flash')
    return { section: el?.closest('.doc-section')?.id || '', has: Boolean(el) }
  })
  check('TXT 引用定位高亮出现', txtFlash.has)
  check('TXT 引用定位落在目标节', txtFlash.section === locatorTarget.id, `want ${locatorTarget.id}, got ${txtFlash.section}`)

  // 划选操作条
  const txtSel = await selectFirstText('.doc-viewer-drawer .tv-plain', 20)
  await sleep(300)
  check('TXT 划选得到原文', txtSel.length >= 2, txtSel)
  check('TXT 划选出现操作条', (await selectionBarText()).includes('解释'), await selectionBarText())
  await closeSelectionBar()
  await page.screenshot({ path: OUT + 'reader-check-txt.png' })
  await closeDrawer()

  // 无章节标记样本：目录为空 + 明确提示
  await openDoc('与神对话2.TXT', '.tv-scroll')
  const noMarker = await page.evaluate(() => ({
    toc: document.querySelectorAll('.doc-viewer-drawer .dv-toc-item').length,
    hint: String(document.querySelector('.doc-viewer-drawer .tv-outline-hint')?.textContent || ''),
  }))
  check('TXT 无标记：目录为空', noMarker.toc === 0, `toc=${noMarker.toc}`)
  check('TXT 无标记：提示按 120 行分段', noMarker.hint.includes('120 行'), noMarker.hint)
  await closeDrawer()
} catch (e) {
  failures += 1
  console.log('FAIL TXT 段执行异常：', String(e).slice(0, 200))
}

// ================= EPUB =================
try {
  console.log('\n== EPUB ==')
  await openKnowledge()
  // 知识库里同时有《毛泽东选集》PDF 与「毛泽东选集一至七卷」EPUB，必须用书名全称区分
  await openDoc('毛泽东选集一至七卷', '.ep-toolbar[data-href]')
  const epub = await page.evaluate(() => ({
    toc: document.querySelectorAll('.doc-viewer-drawer .dv-toc-item').length,
    href: document.querySelector('.doc-viewer-drawer .ep-toolbar')?.dataset.href || '',
  }))
  check('EPUB 目录已加载（>=50 项）', epub.toc >= 50, `toc=${epub.toc}`)

  const tocItems = page.locator('.doc-viewer-drawer .dv-toc-item')
  await tocItems.nth(Math.floor(epub.toc / 2)).click()
  await sleep(1800)
  const epubJump = await page.evaluate(() => ({
    href: document.querySelector('.doc-viewer-drawer .ep-toolbar')?.dataset.href || '',
    active: document.querySelector('.doc-viewer-drawer .dv-toc-item.active .dv-toc-label')?.textContent || '',
  }))
  check('EPUB 跳章后 href 变化', Boolean(epubJump.href) && epubJump.href !== epub.href, `${epub.href} -> ${epubJump.href}`)
  check('EPUB 跳章后目录高亮', Boolean(epubJump.active), epubJump.active)

  // 畸形目录 href（Text/Volume01.xhtml.xhtml）必须解析并落到目标章。
  // spine 里本身可能就是重复扩展名，按归一化 key 比较、不要求 href 变干净。
  const malformed = await page.evaluate(() => {
    const items = [...document.querySelectorAll('.doc-viewer-drawer .dv-toc-item')]
    const idx = items.findIndex((el) => String(el.dataset.href || '').includes('.xhtml.xhtml'))
    return idx < 0
      ? null
      : { idx, href: String(items[idx].dataset.href || ''), label: items[idx].textContent.trim() }
  })
  if (malformed) {
    await tocItems.nth(malformed.idx).click()
    await sleep(1800)
    const malformedState = await page.evaluate(() => {
      const doc = document.querySelector('.doc-viewer-drawer .ep-container iframe')?.contentDocument
      return {
        href: document.querySelector('.doc-viewer-drawer .ep-toolbar')?.dataset.href || '',
        active: document.querySelector('.doc-viewer-drawer .dv-toc-item.active .dv-toc-label')?.textContent || '',
        text: String(doc?.body?.textContent || '').trim().slice(0, 24),
      }
    })
    check(
      'EPUB 畸形 href 跳转落到目标章节',
      epubHrefKey(malformedState.href) === epubHrefKey(malformed.href),
      `${malformed.href} -> ${malformedState.href}`,
    )
    check(
      'EPUB 畸形 href 跳转后有正文与高亮',
      malformedState.text.length > 0 && Boolean(malformedState.active),
      JSON.stringify(malformedState),
    )
  } else {
    console.log('  skip EPUB 畸形 href：本书目录没有重复扩展名条目')
  }

  // 字号注入 iframe
  const epubFontBefore = (await storedPrefs()).fontSize || 18
  await page.locator('.doc-viewer-drawer .reader-controls .rc-icon').last().click()
  await sleep(700)
  const iframeFont = await page.evaluate(() => {
    const doc = document.querySelector('.doc-viewer-drawer .ep-container iframe')?.contentDocument
    return doc ? parseFloat(getComputedStyle(doc.body).fontSize) : 0
  })
  check('EPUB 字号 +1 注入 iframe', iframeFont === epubFontBefore + 1, `iframe=${iframeFont}, want=${epubFontBefore + 1}`)
  await page.locator('.doc-viewer-drawer .reader-controls .rc-icon').first().click()
  await sleep(500)

  // 引用定位：取前几章里第一段有正文的文本 → 跳到中间章 → 定位回去
  let early = { text: '', href: '' }
  for (let i = 0; i < Math.min(5, epub.toc); i += 1) {
    await tocItems.nth(i).click()
    await sleep(1400)
    const text = await page.evaluate(() => {
      const doc = document.querySelector('.doc-viewer-drawer .ep-container iframe')?.contentDocument
      // 与 textSearch.flattenText 同口径（lower + 去空白/标点），否则 innerText
      // 与 textContent 的隐藏节点差异会让锚点跨段断点、全书扫描匹配不到
      return String(doc?.body?.textContent || '')
        .toLowerCase()
        .replace(/[\s\p{P}\p{S}]+/gu, '')
        .slice(0, 24)
    })
    if (text.length >= 8) {
      early = {
        text,
        href: await page.evaluate(
          () => document.querySelector('.doc-viewer-drawer .ep-toolbar')?.dataset.href || '',
        ),
      }
      break
    }
  }
  check('EPUB 取到引用锚点文本', early.text.length >= 8, early.text)
  await tocItems.nth(Math.floor(epub.toc / 2)).click()
  await sleep(1400)
  const epubLoc = await viewerCall('applyLocator', { anchorText: early.text })
  check('EPUB 引用定位返回 true', epubLoc.ok && epubLoc.value === true, JSON.stringify(epubLoc))
  await page.waitForSelector('.doc-viewer-drawer .ep-searching', { state: 'detached', timeout: T(60000) }).catch(() => {})
  await sleep(900)
  const epubLocHref = await page.evaluate(
    () => document.querySelector('.doc-viewer-drawer .ep-toolbar')?.dataset.href || '',
  )
  const sameChapter = (a, b) => {
    const base = (s) =>
      String(s || '')
        .split('#')[0]
        .split('/')
        .pop()
        .replace(/(\.xhtml)+$/i, '')
    return Boolean(a) && Boolean(b) && base(a) === base(b)
  }
  check('EPUB 引用定位回到目标章节', sameChapter(epubLocHref, early.href), `${early.href} -> ${epubLocHref}`)

  // 划选操作条（iframe 内选区 → 'selected' 事件）
  // 引用定位可能停在卷首页（只有书名），先跳到中间章再划选
  await tocItems.nth(Math.floor(epub.toc / 2)).click()
  await sleep(1400)
  const epubSel = await page.evaluate(() => {
    const doc = document.querySelector('.doc-viewer-drawer .ep-container iframe')?.contentDocument
    if (!doc?.body) return ''
    const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT)
    let node = null
    while (walker.nextNode()) {
      if ((walker.currentNode.nodeValue || '').trim().length >= 20) {
        node = walker.currentNode
        break
      }
    }
    if (!node) return ''
    const text = node.nodeValue
    const start = text.search(/\S/)
    const range = doc.createRange()
    range.setStart(node, start)
    range.setEnd(node, Math.min(start + 40, text.length))
    const win = doc.defaultView
    const sel = win.getSelection()
    sel.removeAllRanges()
    sel.addRange(range)
    // epub.js 监听 iframe document 的 selectionchange（250ms 后触发 selected）
    doc.dispatchEvent(new win.Event('selectionchange', { bubbles: true }))
    return text.trim().slice(0, 40)
  })
  await sleep(700)
  check('EPUB 划选得到原文', epubSel.length >= 2, epubSel)
  check('EPUB 划选出现操作条', (await selectionBarText()).includes('解释'), await selectionBarText())
  await closeSelectionBar()
  await page.screenshot({ path: OUT + 'reader-check-epub.png' })
  await closeDrawer()
} catch (e) {
  failures += 1
  console.log('FAIL EPUB 段执行异常：', String(e).slice(0, 200))
}

// ================= DOCX（可选） =================
try {
  const docxName = process.env.READER_DOCX_NAME
  if (!docxName) {
    console.log('\n== DOCX ==\n  skip DOCX：未设置 READER_DOCX_NAME（知识库里放一份 .docx 后可加测）')
  } else {
    console.log('\n== DOCX ==')
    await openKnowledge()
    await openDoc(docxName, '.dx-container')
    const docx = await page.evaluate(() => ({
      toc: document.querySelectorAll('.doc-viewer-drawer .dv-toc-item').length,
      hasHeadings: document.querySelectorAll('.doc-viewer-drawer .dx-container [id^="dx-h-"]').length,
    }))
    check('DOCX 目录已收集', docx.toc > 0, `toc=${docx.toc}`)
    check('DOCX 标题锚点存在', docx.hasHeadings > 0, `headings=${docx.hasHeadings}`)
    await page.locator('.doc-viewer-drawer .dv-toc-item').last().click()
    await sleep(1000)
    const docxDelta = await page.evaluate(() => {
      const sc = document.querySelector('.doc-viewer-drawer .dx-container')
      const active = document.querySelector('.doc-viewer-drawer .dv-toc-item.active')
      const el = document.getElementById(active?.dataset.id || '')
      return el ? +(el.getBoundingClientRect().top - sc.getBoundingClientRect().top).toFixed(2) : null
    })
    if (docxDelta != null) near('DOCX 跳转标题落点', docxDelta, 12, 3)
    await closeDrawer()
  }
} catch (e) {
  failures += 1
  console.log('FAIL DOCX 段执行异常：', String(e).slice(0, 200))
}

await browser.close()
if (failures) {
  console.error(`\n阅读器回归失败 ${failures} 项`)
  process.exit(1)
}
console.log('\n全部通过：PDF / TXT / EPUB（+ 可选 DOCX）阅读器回归符合预期。')

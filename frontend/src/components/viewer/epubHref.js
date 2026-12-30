// EPUB 目录/定位 href 归一化。
// 有些书的 navigation 路径与 spine 不一致：重复扩展名（Text/Volume01.xhtml.xhtml）、
// 带 "./" 前缀或 #anchor。epub.js 的 display() 只认 spine 里的 href，
// 直接用目录 href 会打不开章节；这里统一收敛成可比较的形式。

const DUP_EXT_RE = /(\.(?:xhtml|html|htm))\.(?:xhtml|html|htm)$/i

export function splitEpubHref(href) {
  const raw = String(href || '').trim()
  const at = raw.indexOf('#')
  const path = (at >= 0 ? raw.slice(0, at) : raw).replace(/^\.\//, '')
  const frag = at >= 0 ? raw.slice(at) : ''
  return { path: path.replace(DUP_EXT_RE, '$1'), frag }
}

// 章节比较键：去掉目录层级与 #锚点，只留文件名（大小写不敏感）
export function epubHrefKey(href) {
  return splitEpubHref(href).path.split('/').pop().toLowerCase()
}

// 把目录 href 解析成 spine 里真实存在的 href（保留 #锚点）；找不到返回 ''
export function resolveSpineHref(href, spineHrefs) {
  const target = splitEpubHref(href)
  if (!target.path) return ''
  const norm = (s) => String(s || '').trim().replace(/^\.\//, '').toLowerCase()
  const list = (spineHrefs || []).map((h) => String(h || ''))
  const targetNorm = norm(target.path)
  let hit = list.find((h) => norm(h) === targetNorm)
  if (!hit) hit = list.find((h) => norm(splitEpubHref(h).path) === targetNorm)
  if (!hit) {
    const base = targetNorm.split('/').pop()
    hit = list.find((h) => norm(h).split('/').pop() === base)
  }
  return hit ? hit + target.frag : ''
}

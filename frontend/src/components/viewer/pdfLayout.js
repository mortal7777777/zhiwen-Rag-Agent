// PDF 当前页判定（纯函数，Node 可测）。
//
// 查看器的懒渲染用 ±700px rootMargin 预取邻页，那个窗口包含视口外的缓冲页，
// 不能拿来判断“当前页”——否则打开第 1 页时，视口下方缓冲区的第 2 页会被当成
// 当前页记进位置记忆，收起/展开反复回放还会一路向更大的页码累加。
// 这里只按真实视口（scrollTop / clientHeight）计算可见面积最大的页。

// 跳页落点：目标页顶距视口顶 8px（goToPage / alignPageTop 共用）。
export const PAGE_TOP_OFFSET = 8

/**
 * 视口内可见面积最大的页；滚到顶/底时分别取首个/最后一个可见页。
 * @param {{page:number, top:number, height:number}[]} pages 页布局（offsetTop/offsetHeight）
 * @param {number} scrollTop
 * @param {number} clientHeight
 * @param {number} scrollHeight
 * @returns {number} 当前页码；无布局时返回 0
 */
export function pageAtViewport(pages, scrollTop, clientHeight, scrollHeight) {
  const list = Array.isArray(pages) ? pages : []
  if (!list.length) return 0
  const top = Math.max(0, Number(scrollTop) || 0)
  const viewH = Math.max(0, Number(clientHeight) || 0)
  const bottom = top + viewH
  let best = 0
  let bestOverlap = 0
  let first = 0
  let last = 0
  for (const p of list) {
    const h = Number(p?.height) || 0
    if (h <= 0) continue
    const pTop = Number(p.top) || 0
    const pBottom = pTop + h
    const overlap = Math.min(bottom, pBottom) - Math.max(top, pTop)
    if (overlap <= 0) continue
    if (!first) first = p.page
    last = p.page
    if (overlap > bestOverlap) {
      bestOverlap = overlap
      best = p.page
    }
  }
  if (!first) {
    // 视口落在页间空隙或页面之外：取距离视口最近的页兜底
    let nearest = 0
    let nearestDist = Infinity
    for (const p of list) {
      const h = Number(p?.height) || 0
      if (h <= 0) continue
      const pTop = Number(p.top) || 0
      const dist = top < pTop ? pTop - top : Math.max(0, top - (pTop + h))
      if (dist < nearestDist) {
        nearestDist = dist
        nearest = p.page
      }
    }
    return nearest
  }
  if (top <= 1) return first
  if (Number(scrollHeight) > 0 && bottom >= Number(scrollHeight) - 2) return last
  return best || first
}

/**
 * 视口顶部落在该页内的比例（与 goToPage 的 top 约定互逆，范围 0~0.98）。
 * @param {{top:number, height:number}|undefined} layout
 * @param {number} scrollTop
 */
export function pageTopFraction(layout, scrollTop) {
  const h = Number(layout?.height) || 0
  if (!layout || h <= 0) return 0
  const fraction =
    (Number(scrollTop) - Number(layout.top) + PAGE_TOP_OFFSET) / h
  return Math.min(0.98, Math.max(0, fraction))
}

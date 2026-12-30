/**
 * 扫描版 PDF 的 OCR 透明文字层布局（纯函数，无 DOM，便于 Node 侧检查）。
 * 输入后端 OCR 页缓存的行框（像素坐标，相对页面栅格图），输出与当前 PDF
 * 页 CSS 尺寸一致的绝对定位矩形；文字透明，只负责在页面上划选/复制。
 */
export function layoutOcrLines(lines, width, height, pageWidth, pageHeight) {
  const W = Number(width)
  const H = Number(height)
  const PW = Number(pageWidth)
  const PH = Number(pageHeight)
  if (!(W > 0) || !(H > 0) || !(PW > 0) || !(PH > 0) || !Array.isArray(lines)) {
    return []
  }
  const out = []
  for (const line of lines) {
    const text = String(line?.text ?? '').trim()
    const box = line?.bbox
    if (!text || !Array.isArray(box) || box.length < 4) continue
    const vals = box.slice(0, 4).map(Number)
    if (!vals.every(Number.isFinite)) continue
    const [rawX0, rawY0, rawX1, rawY1] = vals
    const lx = Math.max(0, Math.min(W, Math.min(rawX0, rawX1)))
    const rx = Math.max(0, Math.min(W, Math.max(rawX0, rawX1)))
    const ty = Math.max(0, Math.min(H, Math.min(rawY0, rawY1)))
    const by = Math.max(0, Math.min(H, Math.max(rawY0, rawY1)))
    if (rx - lx < 1 || by - ty < 1) continue
    const heightPx = ((by - ty) / H) * PH
    out.push({
      text,
      left: (lx / W) * PW,
      top: (ty / H) * PH,
      width: ((rx - lx) / W) * PW,
      height: heightPx,
      fontSize: Math.max(8, heightPx * 0.84),
    })
  }
  return out
}

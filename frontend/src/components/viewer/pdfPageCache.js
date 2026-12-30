/**
 * PDF 页尺寸采样缓存（localStorage）。
 *
 * 打开 PDF 时只需抽样少量页取尺寸，其余页按最近样本估高；抽样本身要发
 * getPage 请求，大书每次打开都重复一遍。按 path + mtime 缓存抽样结果，
 * 文件没变就直接复用（mtime 变化即失效，避免用旧尺寸布局新文件）。
 */

const KEY_PREFIX = 'rag_pdf_meta_v1:'

export function readPdfPageSamples(path, mtime, pageCount) {
  if (!path || !mtime || !pageCount) return null
  try {
    const raw = localStorage.getItem(KEY_PREFIX + encodeURIComponent(path))
    if (!raw) return null
    const data = JSON.parse(raw)
    if (data?.v !== 1 || data.mtime !== mtime || data.count !== pageCount) return null
    if (!data.samples || typeof data.samples !== 'object') return null
    return data.samples
  } catch {
    return null
  }
}

export function writePdfPageSamples(path, mtime, pageCount, samples) {
  if (!path || !mtime || !pageCount || !samples) return
  try {
    localStorage.setItem(
      KEY_PREFIX + encodeURIComponent(path),
      JSON.stringify({ v: 1, mtime, count: pageCount, samples }),
    )
  } catch {
    // 配额/隐私模式不可写：只是下次仍要重新采样
  }
}

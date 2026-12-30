// 本地文件预览数据源辅助（桌面壳通过 IPC 返回 { path, kind, mtime, mime, data }）。
// 纯函数、不依赖 Vue / DOM，方便 Node 侧检查。

/** 把 IPC/Blob 传来的二进制统一成 Uint8Array。 */
export function toBytes(data) {
  if (data instanceof ArrayBuffer) return new Uint8Array(data)
  if (ArrayBuffer.isView(data)) {
    return new Uint8Array(data.buffer, data.byteOffset, data.byteLength)
  }
  if (data && data.type === 'Buffer' && Array.isArray(data.data)) {
    return new Uint8Array(data.data)
  }
  return new Uint8Array(data || [])
}

/** UTF-8 优先，失败回退 GB18030（中文旧文档常见），最后宽松 UTF-8。 */
export function decodeText(bytes) {
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  } catch {
    try {
      return new TextDecoder('gb18030').decode(bytes)
    } catch {
      return new TextDecoder('utf-8').decode(bytes)
    }
  }
}

/** 取路径所在目录（兼容 Windows 反斜杠与 POSIX 正斜杠）。 */
export function dirName(path) {
  const value = String(path || '')
  const index = Math.max(value.lastIndexOf('\\'), value.lastIndexOf('/'))
  return index > 0 ? value.slice(0, index) : ''
}

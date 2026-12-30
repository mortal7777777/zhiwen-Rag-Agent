#!/usr/bin/env python3
"""文字色令牌防回退：CSS 的 `color:` 不得直接使用图形色令牌。

背景（2026-12-15 前端审查）：主题令牌把「图形/填充色」与「文字/链接色」分档
（--primary / --danger / --warning / --success 与 *-text）。前者用于按钮底、
边框、进度条等非文字场景；13px 正文用它们做 color 时对比度不足（例如浅色主题
--danger 白底仅 2.9:1）。文字场景必须用 *-text 令牌。

本脚本只静态检查 `color: var(--<图形色>)` 写法（不误伤 border-color /
background 等）；发现即失败。

用法：python scripts/check_text_tokens.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

WEAK_TOKENS = (
    "primary",
    "danger",
    "warning",
    "success",
    "el-color-primary",
    "el-color-danger",
    "el-color-warning",
    "el-color-success",
)

PATTERN = re.compile(
    r"^\s*color:\s*var\(--(?:" + "|".join(re.escape(t) for t in WEAK_TOKENS) + r")\)\s*;"
)


def main() -> int:
    root = Path(__file__).resolve().parent.parent / "frontend" / "src"
    hits: list[str] = []
    files = sorted(list(root.rglob("*.vue")) + list(root.rglob("*.css")))
    for f in files:
        if f.as_posix().endswith("styles/theme.css"):
            continue  # 令牌定义文件本身不改
        for lineno, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if PATTERN.match(line):
                rel = str(f.relative_to(root)).replace("\\", "/")
                hits.append(f"{rel}:{lineno}: {line.strip()}")
    if hits:
        print("失败：以下文字颜色直接用了图形色令牌，请改用 --*-text（或 --primary-text）：")
        for h in hits:
            print("  " + h)
        print("说明：--primary / --danger / --warning / --success 仅用于图形、边框与填充。")
        return 1
    print(f"文字色令牌检查通过：扫描 {len(files)} 个样式/组件文件，未发现图形色令牌用作文字色。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

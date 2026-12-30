r"""构建冻结的核心后端 sidecar（PyInstaller onedir）→ desktop/backend-core/。

用法（仓库根执行；需一个安装了 requirements-lite + PyInstaller 的 Python）：
    D:\conda_envs\pytorch_env\python.exe desktop/scripts/build_backend_core.py
    ...\python.exe desktop/scripts/build_backend_core.py --no-clean

产物：desktop/backend-core/zhiwen-backend-core.exe（+ _internal/），由
electron-builder extraResources 复制到安装包 resources/backend-core/。
构建产物不提交 git（见 .gitignore）。

构建后自检：扫描产物目录，若误打入 torch / sentence-transformers / pymupdf /
paddle 等核心不应包含的重依赖则失败退出（避免"核心包"变成全量包）。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

DESKTOP = Path(__file__).resolve().parent.parent
REPO = DESKTOP.parent
SPEC = DESKTOP / "backend-core.spec"
BUILD_DIR = DESKTOP / "build-core"
OUT_DIR = DESKTOP / "backend-core"
EXE_NAME = "zhiwen-backend-core.exe"

FORBIDDEN_PATTERNS = (
    "torch/",
    "torch\\",
    "torch_cuda",
    "torch_cpu",
    "cublas",
    "cudnn",
    "sentence_transformers",
    "transformers/",
    "transformers\\",
    "pymupdf",
    "fitz/",
    "fitz\\",
    "paddleocr",
    "paddlex",
    "paddle/",
    "paddle\\",
    "paddlepaddle",
    "libpaddle",
)


def _check_pyinstaller() -> str:
    try:
        import PyInstaller  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            "缺少 PyInstaller：请先安装构建依赖："
            "pip install -r desktop/requirements-build-core.txt"
        ) from exc
    try:
        import PyInstaller as _p

        return str(getattr(_p, "__version__", ""))
    except Exception:  # noqa: BLE001
        return ""


def _verify_output(out_dir: Path) -> None:
    exe = out_dir / EXE_NAME
    if not exe.exists():
        raise SystemExit(f"构建产物缺少可执行文件：{exe}")
    hits: list[str] = []
    for path in out_dir.rglob("*"):
        rel = path.relative_to(out_dir).as_posix()
        lower = rel.lower()
        for pattern in FORBIDDEN_PATTERNS:
            pat = pattern.replace("\\", "/").lower()
            if pat.endswith("/"):
                if pat in lower + "/":
                    hits.append(rel)
                    break
            elif pat in lower:
                hits.append(rel)
                break
    if hits:
        sample = "\n  ".join(sorted(set(hits))[:20])
        raise SystemExit(
            "构建产物包含不应分发的重依赖（核对 backend-core.spec excludes）：\n  "
            + sample
        )


def _force_utf8_stdio() -> None:
    """Windows CI 默认 cp1252 控制台无法打印中文日志，统一改为 UTF-8 输出。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    parser = argparse.ArgumentParser(description="构建冻结核心后端 sidecar")
    parser.add_argument(
        "--no-clean", action="store_true", help="保留旧构建目录（默认先清理）"
    )
    parser.add_argument(
        "--skip-forbidden-check",
        action="store_true",
        help="跳过构建产物重依赖扫描（仅调试用）",
    )
    args = parser.parse_args(argv)

    if not SPEC.exists():
        raise SystemExit(f"缺少 spec 文件：{SPEC}")
    version = _check_pyinstaller()
    print(f"[build-core] Python: {sys.executable}")
    print(f"[build-core] PyInstaller: {version}")

    if not args.no_clean:
        for target in (OUT_DIR, BUILD_DIR):
            if target.exists():
                print(f"[build-core] 清理 {target}")
                shutil.rmtree(target)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--log-level",
        "WARN",
        "--distpath",
        str(DESKTOP),
        "--workpath",
        str(BUILD_DIR),
        str(SPEC),
    ]
    print("[build-core] " + " ".join(cmd))
    completed = subprocess.run(cmd, cwd=str(DESKTOP))
    if completed.returncode != 0:
        return completed.returncode

    if not args.skip_forbidden_check:
        _verify_output(OUT_DIR)

    exe = OUT_DIR / EXE_NAME
    total_bytes = sum(
        p.stat().st_size for p in OUT_DIR.rglob("*") if p.is_file()
    )
    files = sum(1 for p in OUT_DIR.rglob("*") if p.is_file())
    print(
        f"[build-core] 完成：{exe}（{files} 个文件，{total_bytes / 1024 / 1024:.1f} MB）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

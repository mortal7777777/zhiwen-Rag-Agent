# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec：冻结「核心后端」sidecar（desktop/backend-core/）。

只包含核心对话/记忆/提示词/工具能力：
- 显式排除 torch / sentence-transformers / pymupdf / paddle 等重依赖（核心路径
  本就懒加载，知识库与 OCR 由扩展外置提供）；
- 打包 alembic 迁移脚本（env.py + versions/*.py，frozen 下 _alembic_versions_dir
  指向 _MEIPASS/alembic/versions）与内置技能 SKILL.md；
- 收集 tzdata 时区数据与 requirements-lite（含传递依赖）的包 metadata，
  避免 langchain/langgraph 的 importlib.metadata.version() 在冻结后报错。
"""

from __future__ import annotations

import re
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, copy_metadata

SPEC_DIR = Path(SPECPATH).resolve()  # desktop/
REPO = SPEC_DIR.parent
BACKEND = REPO / "backend"

datas: list[tuple[str, str]] = []
hiddenimports: list[str] = []
excludes: list[str] = []


def _add_tree(root: Path, target: Path) -> None:
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        rel = path.relative_to(root)
        dest = target if rel.parent == Path(".") else target / rel.parent
        datas.append((str(path), str(dest)))


def _requirement_names(text: str) -> list[str]:
    names: list[str] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.match(r"([A-Za-z0-9_.\-]+)", line)
        if match:
            names.append(match.group(1))
    return names


# 不与核心包一起分发的重依赖（metadata 也不收集；与下方 excludes 对应）
_EXCLUDED_DIST = {
    "torch", "torchvision", "torchaudio", "sentence-transformers", "transformers",
    "safetensors", "tokenizers", "accelerate", "huggingface-hub", "datasets",
    "pymupdf", "pymupdf4llm", "pymupdf-layout", "paddle", "paddlepaddle",
    "paddleocr", "paddlex", "opencv-python", "opencv-python-headless",
    "scipy", "scikit-learn", "matplotlib", "pandas", "pillow", "ipython",
    "jupyter", "notebook", "pytest", "pyqt5", "pyqt6", "pyside2", "pyside6",
    "gradio", "streamlit", "tensorboard", "onnxruntime", "sympy", "numba",
    "llvmlite", "triton", "torchtext", "torchdata", "xformers",
}


def _runtime_distributions(names: list[str]) -> list[str]:
    """核心依赖（requirements-lite）+ 非 extra 传递依赖的发行包名（收集 metadata 用）。"""
    seen: set[str] = set()
    ordered: list[str] = []
    stack = list(names)
    while stack:
        name = stack.pop()
        try:
            dist = distribution(name)
        except PackageNotFoundError:
            continue
        canonical = dist.metadata["Name"]
        key = re.sub(r"[-_.]+", "-", canonical).lower()
        if key in seen or key in _EXCLUDED_DIST:
            continue
        seen.add(key)
        ordered.append(canonical)
        for req in dist.requires or []:
            base, _, marker = req.partition(";")
            if "extra" in marker:
                continue  # 可选扩展依赖不随核心包分发
            dep = re.match(r"\s*([A-Za-z0-9_.\-]+)", base)
            if dep:
                stack.append(dep.group(1))
    return ordered


def _collect_metadata() -> None:
    req_file = BACKEND / "requirements-lite.txt"
    if not req_file.exists():
        return
    names = _requirement_names(req_file.read_text(encoding="utf-8"))
    for pkg in _runtime_distributions(names):
        try:
            datas.extend(copy_metadata(pkg))
        except Exception:
            continue


_collect_metadata()

# Alembic 迁移脚本（env.py + script.py.mako + versions/*.py）与内置技能
_add_tree(BACKEND / "alembic", Path("alembic"))
_add_tree(BACKEND / "app" / "skills" / "builtin", Path("app/skills/builtin"))

# 官方源安装配方所需辅助脚本（复制到扩展目录的 OCR Worker / 本地模型 Worker 与模型下载器）
for _script_path, _script_dest in (
    (BACKEND / "scripts" / "dev" / "paddle_ocr_worker.py", "scripts/dev"),
    (BACKEND / "scripts" / "dev" / "local_model_worker.py", "scripts/dev"),
    (REPO / "scripts" / "download_models.py", "scripts"),
):
    if _script_path.is_file():
        datas.append((str(_script_path), _script_dest))

# tzdata 时区库（Windows 无系统 zoneinfo；D 块当前时间/记忆日期渲染使用）
try:
    datas.extend(collect_data_files("tzdata"))
except Exception:
    pass

# 核心重依赖一律不打包（知识库/OCR 走扩展外置）
excludes = [
    "torch",
    "torchvision",
    "torchaudio",
    "sentence_transformers",
    "transformers",
    "safetensors",
    "tokenizers",
    "accelerate",
    "huggingface_hub",
    "datasets",
    "pymupdf",
    "fitz",
    "pymupdf4llm",
    "paddle",
    "paddlepaddle",
    "paddleocr",
    "paddlex",
    "cv2",
    "scipy",
    "sklearn",
    "matplotlib",
    "pandas",
    "PIL",
    "tkinter",
    "IPython",
    "jupyter",
    "notebook",
    "pytest",
    "PyQt5",
    "PyQt6",
    "PySide2",
    "PySide6",
    "gradio",
    "streamlit",
    "tensorboard",
    "onnxruntime",
    "sympy",
    "numba",
    "llvmlite",
    "triton",
    "torchtext",
    "torchdata",
    "xformers",
    # 核心不承载知识库文档解析（KB 扩展外置）：排除仅被可选 PDF 解析器引用的依赖，
    # 避免本地开发环境中额外安装的 pdfminer / pypdfium2 / pycryptodome / grpcio 被扫入包体。
    "grpc",
    "grpc_tools",
    "grpc_health",
    "grpc_reflection",
    "pdfminer",
    "pdfplumber",
    "pypdfium2",
    "pypdfium2_raw",
    "Crypto",
    "Cryptodome",
    # jieba 仅用 cut_for_search（dict.txt + finalseg），无需词性/关键词/LAC 模型数据
    "jieba.analyse",
    "jieba.posseg",
    "jieba.lac_small",
]

# langchain / langgraph / mcp 等可能按字符串动态导入的模块：由 PyInstaller
# hooks（pyinstaller-hooks-contrib）或显式列出兜底。
hiddenimports += [
    "app.main",
    "langgraph.checkpoint.sqlite",
    "langgraph.checkpoint.sqlite.aio",
]

a = Analysis(
    [str(BACKEND / "core_entry.py")],
    pathex=[str(BACKEND)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# jieba hook 默认打包整包数据（含 posseg/analyse/lac_small ~24MB），核心只用
# cut_for_search；在进入 COLLECT 前剔除非必要数据目录。
_JIEBA_UNUSED_DATA = ("jieba/analyse/", "jieba/posseg/", "jieba/lac_small/")
a.datas = [
    entry
    for entry in a.datas
    if not any(
        entry[0].replace("\\", "/").startswith(prefix)
        for prefix in _JIEBA_UNUSED_DATA
    )
]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="zhiwen-backend-core",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="backend-core",
)

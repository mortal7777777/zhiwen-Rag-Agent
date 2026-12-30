"""用户多模态图片的磁盘存储与历史重建（前缀缓存保真）。

用户问题带图时，发送给模型的是「文本 + image_url 块」的 HumanMessage；但落库
只存纯文本问题（UI/搜索/摘要都依赖纯文本）。为了下一轮从 MySQL 重建历史时
还原逐字节一致的消息链（DeepSeek 前缀缓存不变量），把图片引用记在 user 行的
tool_trace 内部元数据里（`_user_images`）：

- data URL（base64）：按内容哈希写到 `meta_dir/conv_images/<sha>.dataurl`，
  引用写 `conv_images/<sha>.dataurl`（相同图片天然去重，不把 MB 级 base64
  塞进 MySQL）；
- http(s) URL：原样作为引用保存。

`_rows_to_history` 通过 `image_loader` 读回引用并重建与 `prepare`
`_build_question_message` 完全一致的 content 块结构。图片文件缺失时退回纯文本
（降级但不崩溃）。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from langchain_core.messages import HumanMessage

USER_IMAGE_META_KEY = "_user_images"
IMAGE_REF_DIR = "conv_images"
# 知识库检索图注入消息在历史里的持久化标记（role='system' 行，UI 不展示）
KB_VISION_MARKER_KEY = "__kb_vision__"
KB_VISION_PATHS_KEY = "kb_vision_paths"


def kb_vision_marker_json(text: str, paths: list[str]) -> str:
    return json.dumps(
        {
            KB_VISION_MARKER_KEY: {
                "text": str(text or ""),
                "images": [str(p) for p in paths],
            }
        },
        ensure_ascii=False,
    )


def parse_kb_vision_marker(content: str) -> tuple[str, list[str]] | None:
    """解析 system 行里的知识库视觉消息标记；非标记行返回 None。"""
    raw = str(content or "").lstrip()
    if not raw.startswith('{"' + KB_VISION_MARKER_KEY + '"'):
        return None
    try:
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    body = data.get(KB_VISION_MARKER_KEY) if isinstance(data, dict) else None
    if not isinstance(body, dict):
        return None
    paths = [
        str(p) for p in (body.get("images") or []) if isinstance(p, str) and p
    ]
    return str(body.get("text") or ""), paths


def _images_root(settings) -> Path | None:
    meta_dir = getattr(settings, "meta_dir", None)
    if not meta_dir:
        return None
    try:
        return Path(meta_dir) / IMAGE_REF_DIR
    except Exception:  # noqa: BLE001
        return None


def build_multimodal_question(question: str, images: list[str] | None) -> HumanMessage:
    """与 prepare 发送口径一致：有合法图片时构造 文本+image_url 块 HumanMessage。"""
    if images:
        content: list[dict] = [{"type": "text", "text": question}]
        for image in images:
            if isinstance(image, str) and (
                image.startswith("data:") or image.startswith("http")
            ):
                content.append(
                    {"type": "image_url", "image_url": {"url": image}}
                )
        if len(content) > 1:
            return HumanMessage(content=content)
    return HumanMessage(content=question)


def persist_user_images(settings, images: list[str] | None) -> list[str]:
    """把用户图片存为引用列表（data URL 落盘，http URL 原样）。"""
    refs: list[str] = []
    root = _images_root(settings)
    for image in images or []:
        if not isinstance(image, str):
            continue
        if image.startswith("http://") or image.startswith("https://"):
            refs.append(image)
            continue
        if not image.startswith("data:") or root is None:
            continue
        try:
            digest = hashlib.sha1(image.encode("utf-8")).hexdigest()[:32]
            name = f"{digest}.dataurl"
            path = root / name
            if not path.is_file():
                root.mkdir(parents=True, exist_ok=True)
                tmp = root / f"{name}.{os.getpid()}.tmp"
                tmp.write_text(image, encoding="utf-8")
                os.replace(tmp, path)
            refs.append(f"{IMAGE_REF_DIR}/{name}")
        except Exception:  # noqa: BLE001 - 单张图片落盘失败不影响其余图片
            continue
    return refs


def load_user_images(settings, refs: list[str] | None) -> list[str]:
    """把引用列表还原为 data URL / http URL 列表（不可用条目跳过）。"""
    root = _images_root(settings)
    out: list[str] = []
    for ref in refs or []:
        if not isinstance(ref, str) or not ref:
            continue
        if ref.startswith("data:") or ref.startswith("http://") or ref.startswith(
            "https://"
        ):
            out.append(ref)
            continue
        if root is None:
            continue
        name = ref.rsplit("/", 1)[-1]
        if not name or name.startswith(".") or ".." in name:
            continue
        path = root / name
        try:
            if path.is_file():
                out.append(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
    return out


def user_image_refs_from_tool_trace(tool_trace) -> list[str]:
    """从 user 行的 tool_trace（JSON 串或列表）中取 `_user_images` 引用。"""
    items = tool_trace
    if isinstance(items, str):
        try:
            items = json.loads(items) if items else []
        except Exception:  # noqa: BLE001
            return []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return []
    for entry in items:
        if isinstance(entry, dict) and isinstance(entry.get(USER_IMAGE_META_KEY), list):
            return [
                str(x)
                for x in entry[USER_IMAGE_META_KEY]
                if isinstance(x, str) and x
            ]
    return []

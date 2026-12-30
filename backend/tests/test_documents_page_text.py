"""PDF 单页文字接口：扫描件走 OCR 页缓存，原生文本层兜底。

扫描版 PDF（如《毛泽东读文史古籍批语集》）整页是图片，pdf.js 文本层为空、
无法划选复制；解析阶段已按页 OCR 并缓存，查看器通过本接口取当前页文字。
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_service
from app.api.documents import router
from app.rag.paddle_ocr import CACHE_VERSION, _file_key


class _FakeSettings:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.meta_dir = data_dir.parent / "meta"


class _FakeService:
    def __init__(self, data_dir):
        self.settings = _FakeSettings(data_dir)


def _client(tmp_path) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_service] = lambda: _FakeService(tmp_path)
    return TestClient(app)


def _write_cache(
    tmp_path,
    pdf: Path,
    page: int,
    markdown: str,
    dpi: int = 200,
    *,
    lines=None,
    width: int = 0,
    height: int = 0,
) -> None:
    cache_dir = (
        tmp_path.parent / "meta" / "ocr_cache" / CACHE_VERSION / _file_key(pdf)
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / f"p{page:04d}_d{dpi}.json").write_text(
        json.dumps(
            {
                "cache_version": CACHE_VERSION,
                "page": page,
                "dpi": dpi,
                "markdown": markdown,
                "lines": lines or [],
                "width": width,
                "height": height,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_page_text_from_ocr_cache(tmp_path):
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"%PDF-1.4 scanned")
    _write_cache(tmp_path, pdf, 7, "# 标题\n\n正文内容")

    resp = _client(tmp_path).get(
        "/documents/page-text", params={"path": "book.pdf", "page": 7}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["text"] == "# 标题\n\n正文内容"
    assert data["source"] == "ocr"
    assert data["chars"] == len(data["text"])
    assert data["lines"] == []
    assert data["width"] == 0 and data["height"] == 0


def test_page_text_includes_ocr_line_boxes(tmp_path):
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"%PDF-1.4 scanned")
    lines = [
        {"text": "第一行", "bbox": [10, 20, 200, 50], "score": 0.98},
        {"text": "第二行", "bbox": [10, 60, 180, 90], "score": 0.95},
    ]
    _write_cache(tmp_path, pdf, 3, "第一行\n第二行", lines=lines, width=800, height=1200)

    resp = _client(tmp_path).get(
        "/documents/page-text", params={"path": "book.pdf", "page": 3}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["lines"] == lines
    assert data["width"] == 800 and data["height"] == 1200


def test_page_text_missing_page_returns_empty(tmp_path):
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"not a real pdf")

    resp = _client(tmp_path).get(
        "/documents/page-text", params={"path": "book.pdf", "page": 2}
    )
    assert resp.status_code == 200
    assert resp.json()["text"] == ""


def test_page_text_native_fallback(tmp_path):
    import pymupdf

    pdf = tmp_path / "native.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "native text")
    doc.save(str(pdf))
    doc.close()

    resp = _client(tmp_path).get(
        "/documents/page-text", params={"path": "native.pdf", "page": 1}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "native text" in data["text"]
    assert data["source"] == "native"


def test_page_text_rejects_non_pdf_and_traversal(tmp_path):
    (tmp_path / "a.md").write_text("x", encoding="utf-8")
    client = _client(tmp_path)

    resp = client.get("/documents/page-text", params={"path": "a.md", "page": 1})
    assert resp.status_code == 400

    resp = client.get(
        "/documents/page-text", params={"path": "../secret.pdf", "page": 1}
    )
    assert resp.status_code == 400

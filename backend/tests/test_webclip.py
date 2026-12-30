"""网页剪藏：正文提取 / 文件名 / URL 校验单测 + import-url 接口流程测试。

不联网：HTML 提取用内联样例；API 测试 monkeypatch 掉 clip_url，
复用 test_documents_versions_api 的 TestClient + 内存假 repo 夹具。
"""

from __future__ import annotations

import dataclasses
import re

import pytest

from app.rag import webclip

# 复用文档 API 测试的应用夹具（TestClient + 假 repo + stub 服务）
from test_documents_versions_api import app_env  # noqa: F401

SAMPLE_HTML = """
<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta property="og:title" content="检索增强生成入门">
<script>var tracking = 1;</script>
<style>.x { color: red; }</style>
</head><body>
<nav>首页 | 关于我们</nav>
<article>
  <h1>检索增强生成入门</h1>
  <p>这是第一段正文，介绍 RAG 的基本流程、适用场景与常见误区，足够长以参与正文密度评分。</p>
  <p>这是第二段正文，讨论向量召回与关键词召回如何互补，以及为什么需要融合排序。</p>
  <p>这是第三段正文，说明引用与出处对个人知识库问答的重要性，并给出实践建议。</p>
  <h2>核心步骤</h2>
  <ul><li>检索</li><li>生成</li></ul>
  <pre>pip install zhiwen</pre>
  <table>
    <tr><th>指标</th><th>值</th></tr>
    <tr><td>hit@5</td><td>0.9</td></tr>
  </table>
  <blockquote>引用一段话。</blockquote>
  <img src="/img/a.png" alt="示意图">
</article>
<footer>版权所有</footer>
</body></html>
"""


# ---------------- URL 校验 ----------------


def test_validate_url_accepts_http_and_https():
    assert webclip.validate_url(" https://example.com/a?b=1 ") == "https://example.com/a?b=1"
    assert webclip.validate_url("http://127.0.0.1:8000/doc") == "http://127.0.0.1:8000/doc"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://example.com/a",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://",
        "https://user:pass@example.com/a",
        "https://example.com/" + "a" * 3000,
    ],
)
def test_validate_url_rejects_bad_input(url):
    with pytest.raises(webclip.WebClipError):
        webclip.validate_url(url)


# ---------------- 正文提取 ----------------


def test_extract_article_title_and_markdown():
    title, markdown = webclip.extract_article(SAMPLE_HTML, "https://example.com/post")
    assert title == "检索增强生成入门"
    assert "## 核心步骤" in markdown
    assert "- 检索" in markdown and "- 生成" in markdown
    assert "```\npip install zhiwen\n```" in markdown
    assert "| 指标 | 值 |" in markdown
    assert "| --- | --- |" in markdown
    assert "> 引用一段话。" in markdown
    assert "![示意图](https://example.com/img/a.png)" in markdown
    # 噪音节点被剔除
    assert "首页" not in markdown
    assert "版权所有" not in markdown
    assert "tracking" not in markdown


def test_extract_article_falls_back_to_title_tag():
    html = "<html><head><title>普通标题</title></head><body><p>" + "正文" * 100 + "</p></body></html>"
    title, markdown = webclip.extract_article(html, "https://example.com/p")
    assert title == "普通标题"
    assert "正文正文" in markdown


def test_clip_html_adds_source_header_and_raises_on_empty():
    clip = webclip.clip_html(
        SAMPLE_HTML, "https://example.com/post", final_url="https://example.com/post?from=rss"
    )
    assert clip.markdown.startswith("# 检索增强生成入门")
    assert "> 来源：https://example.com/post?from=rss" in clip.markdown
    assert "> 抓取时间：" in clip.markdown
    assert clip.char_count == len(clip.markdown)
    assert clip.filename.startswith("网页-检索增强生成入门-")

    with pytest.raises(webclip.WebClipError):
        webclip.clip_html("<html><body><p>太短</p></body></html>", "https://example.com/x")


# ---------------- 文件名 ----------------


def test_build_filename_is_stable_and_sanitized():
    first = webclip.build_filename('a/b:c*?"<>| 标题', "https://example.com/a")
    second = webclip.build_filename('a/b:c*?"<>| 标题', "https://example.com/a")
    assert first == second
    assert first.startswith("网页-")
    assert first.endswith(".md")
    assert not set('<>:"/\\|?*') & set(first)
    assert len(first) < 80


def test_build_filename_differs_by_url_and_falls_back_to_host():
    one = webclip.build_filename("同一标题", "https://example.com/a")
    two = webclip.build_filename("同一标题", "https://example.com/b")
    assert one != two
    fallback = webclip.build_filename("", "https://example.com/a")
    assert "example.com" in fallback


# ---------------- 编码 ----------------


def test_decode_html_honors_meta_charset():
    raw = '<html><head><meta charset="gbk"></head><body>中文正文</body></html>'.encode("gbk")
    text = webclip._decode_html(raw, None)
    assert "中文正文" in text


def test_clip_html_without_url_uses_canonical():
    html = SAMPLE_HTML.replace(
        "</head>", '<link rel="canonical" href="https://example.com/canonical"></head>'
    )
    clip = webclip.clip_html(html, "")
    assert clip.final_url == "https://example.com/canonical"
    assert "> 来源：https://example.com/canonical" in clip.markdown
    assert clip.filename.startswith("网页-检索增强生成入门-")


def test_clip_html_without_url_marks_manual_paste():
    clip = webclip.clip_html(SAMPLE_HTML, "")
    assert "> 来源：手动粘贴" in clip.markdown
    assert clip.filename.startswith("网页-检索增强生成入门-")


def test_untitled_pastes_get_distinct_filenames():
    """无网址、无 canonical、无页面标题时，文件名不能全部撞到「网页-网页剪藏」。"""

    def page(text: str) -> str:
        return f"<html><body><p>{text}</p></body></html>"

    first = webclip.clip_html(page("第一篇文章。" * 30), "")
    second = webclip.clip_html(page("完全不同的第二篇文章。" * 30), "")
    assert first.title == second.title == "网页剪藏"
    assert first.filename != second.filename


def test_data_uri_images_do_not_enter_markdown():
    html = SAMPLE_HTML.replace(
        '<img src="/img/a.png" alt="示意图">',
        '<img src="data:image/png;base64,' + "A" * 5000 + '" alt="内联图">',
    )
    clip = webclip.clip_html(html, "https://example.com/p")
    assert "data:image" not in clip.markdown
    assert "[图片：内联图]" in clip.markdown


def test_relative_and_script_images_become_placeholders_without_base():
    html = (
        "<html><body><p>" + "正文内容。" * 40 + "</p>"
        '<img src="/a.png" alt="相对图">'
        '<img src="javascript:alert(1)" alt="脚本图">'
        "</body></html>"
    )
    clip = webclip.clip_html(html, "")
    assert "/a.png" not in clip.markdown
    assert "javascript:" not in clip.markdown
    assert "[图片：相对图]" in clip.markdown
    assert "[图片：脚本图]" in clip.markdown


# ---------------- import-url 接口 ----------------


def _fake_clip(filename: str, content: str) -> webclip.WebClip:
    body = f"# 剪藏标题\n\n> 来源：https://example.com/a\n> 抓取时间：2026-12-08 10:00\n\n{content}\n"
    return webclip.WebClip(
        url="https://example.com/a",
        final_url="https://example.com/a",
        title="剪藏标题",
        markdown=body,
        char_count=len(body),
        filename=filename,
    )


def test_import_url_creates_file_and_starts_ingest(app_env, monkeypatch):
    clip = _fake_clip("网页-剪藏标题-abc12345.md", "第一版正文。" * 30)
    monkeypatch.setattr(webclip, "clip_url", lambda url, title=None: clip)

    resp = app_env.client.post(
        "/documents/import-url", json={"url": "https://example.com/a"}
    )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "imported"
    assert data["relative_path"] == clip.filename
    assert (app_env.data / clip.filename).read_text(encoding="utf-8") == clip.markdown
    assert resp.headers.get("x-zhiwen-index-async") == "1"
    assert app_env.calls["ingest"] == 1


def test_import_url_changed_content_archives_previous_version(app_env, monkeypatch):
    filename = "网页-剪藏标题-abc12345.md"
    first = _fake_clip(filename, "第一版正文。" * 30)
    monkeypatch.setattr(webclip, "clip_url", lambda url, title=None: first)
    assert app_env.client.post(
        "/documents/import-url", json={"url": "https://example.com/a"}
    ).status_code == 200

    second = dataclasses.replace(first, markdown=first.markdown + "新增的一段内容。\n")
    monkeypatch.setattr(webclip, "clip_url", lambda url, title=None: second)
    resp = app_env.client.post(
        "/documents/import-url", json={"url": "https://example.com/a"}
    )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "replaced"
    assert data["archived_version_no"] == "v1"
    assert (app_env.data / filename).read_text(encoding="utf-8") == second.markdown
    assert len(app_env.state["versions"]) == 1
    # 归档目录模型：data_versions/<相对路径>/<版本文件>（同名目录也以 .md 结尾，需过滤）
    archived = [
        path
        for path in (app_env.tmp_path / "data_versions").rglob("*.md")
        if path.is_file()
    ]
    assert archived and "第一版正文" in archived[0].read_text(encoding="utf-8")


def test_import_url_identical_content_returns_duplicate(app_env, monkeypatch):
    filename = "网页-剪藏标题-abc12345.md"
    clip = _fake_clip(filename, "内容不变。" * 30)
    monkeypatch.setattr(webclip, "clip_url", lambda url, title=None: clip)

    assert app_env.client.post(
        "/documents/import-url", json={"url": "https://example.com/a"}
    ).status_code == 200
    resp = app_env.client.post(
        "/documents/import-url", json={"url": "https://example.com/a"}
    )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "duplicate"
    assert data["duplicate_of"] == filename
    assert app_env.state["versions"] == {}
    assert app_env.calls["ingest"] == 1  # 第二次不再触发索引


def test_import_url_reports_extraction_error(app_env, monkeypatch):
    def _boom(url, title=None):
        raise webclip.WebClipError("未能从页面提取到正文")

    monkeypatch.setattr(webclip, "clip_url", _boom)
    resp = app_env.client.post(
        "/documents/import-url", json={"url": "https://example.com/a"}
    )
    assert resp.status_code == 400
    assert "未能从页面提取到正文" in resp.json()["detail"]


# ---------------- import-html 接口（浏览器粘贴） ----------------


def test_import_html_creates_file_and_starts_ingest(app_env):
    resp = app_env.client.post(
        "/documents/import-html",
        json={"url": "https://example.com/post", "html": SAMPLE_HTML},
    )

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "imported"
    assert data["title"] == "检索增强生成入门"
    content = (app_env.data / data["relative_path"]).read_text(encoding="utf-8")
    assert "## 核心步骤" in content
    assert "> 来源：https://example.com/post" in content
    assert resp.headers.get("x-zhiwen-index-async") == "1"
    assert app_env.calls["ingest"] == 1


def test_import_html_without_url_derives_canonical(app_env):
    html = SAMPLE_HTML.replace(
        "</head>", '<link rel="canonical" href="https://example.com/canonical"></head>'
    )
    resp = app_env.client.post("/documents/import-html", json={"html": html})

    assert resp.status_code == 200
    content = (app_env.data / resp.json()["relative_path"]).read_text(encoding="utf-8")
    assert "> 来源：https://example.com/canonical" in content


def test_import_html_text_only(app_env):
    text = "纯文本正文，来自不能抓取的页面。" * 10
    resp = app_env.client.post("/documents/import-html", json={"text": text})

    assert resp.status_code == 200
    content = (app_env.data / resp.json()["relative_path"]).read_text(encoding="utf-8")
    assert "纯文本正文，来自不能抓取的页面。" in content
    assert "> 来源：手动粘贴" in content


def test_import_html_requires_content(app_env):
    resp = app_env.client.post(
        "/documents/import-html", json={"url": "https://example.com/a"}
    )
    assert resp.status_code == 400
    assert "没有可导入的内容" in resp.json()["detail"]


def test_import_html_rejects_bad_url(app_env):
    resp = app_env.client.post(
        "/documents/import-html",
        json={"url": "javascript:alert(1)", "html": SAMPLE_HTML},
    )
    assert resp.status_code == 400
    assert "只支持 http/https" in resp.json()["detail"]


def test_import_html_falls_back_to_text_when_html_empty(app_env):
    resp = app_env.client.post(
        "/documents/import-html",
        json={
            "html": "<html><body><div></div></body></html>",
            "text": "纯文本正文，来自空壳 DOM。" * 20,
        },
    )
    assert resp.status_code == 200
    content = (app_env.data / resp.json()["relative_path"]).read_text(encoding="utf-8")
    assert "纯文本正文，来自空壳 DOM。" in content


def test_import_html_duplicate_ignores_capture_time(app_env):
    """抓取时间不同不应被当成新内容：去掉时间行后正文相同 → duplicate。"""
    payload = {"url": "https://example.com/a", "html": SAMPLE_HTML}
    first = app_env.client.post("/documents/import-html", json=payload)
    assert first.status_code == 200

    path = app_env.data / first.json()["relative_path"]
    text = re.sub(r"> 抓取时间：.*", "> 抓取时间：2020-01-01 00:00", path.read_text(encoding="utf-8"))
    path.write_text(text, encoding="utf-8")

    second = app_env.client.post("/documents/import-html", json=payload)
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    assert app_env.state["versions"] == {}

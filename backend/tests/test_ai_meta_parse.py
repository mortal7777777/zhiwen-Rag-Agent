"""AI 元数据纯函数：采样 / 提示词 / 解析。"""

from __future__ import annotations

from app.rag.ai_meta import (
    build_meta_prompt,
    normalize_tags,
    parse_meta_response,
    sample_from_parents,
)


def _parent(content: str, relative_path: str, heading=None):
    metadata = {"relative_path": relative_path}
    if heading is not None:
        metadata["heading_path"] = heading
    return {"page_content": content, "metadata": metadata}


def test_sample_short_document_uses_full_text():
    parents = [_parent("短文档内容。" * 10, "a.md")]
    sample = sample_from_parents(parents, "a.md")
    assert sample.startswith("短文档内容。")
    assert "##" not in sample


def test_sample_outline_uses_headings_for_long_document():
    parents = [
        _parent("第一章开头" + "甲" * 1200, "book.pdf", ["第一章"]),
        _parent("第一章后半" + "乙" * 1200, "book.pdf", ["第一章"]),
        _parent("第二章开头" + "丙" * 1200, "book.pdf", ["第二章"]),
        _parent("第三章开头" + "丁" * 1200, "book.pdf", ["第三章"]),
    ]
    sample = sample_from_parents(parents, "book.pdf")
    assert "## 第一章" in sample
    assert "## 第二章" in sample
    assert "## 第三章" in sample
    # 同一章节只取开头，后续块不重复进样本
    assert "第一章后半" not in sample
    assert len(sample) <= 6000


def test_sample_without_headings_covers_document_evenly():
    parents = [
        _parent(f"第{i}段" + "字" * 300, "plain.txt") for i in range(40)
    ]
    sample = sample_from_parents(parents, "plain.txt")
    assert sample
    assert "##" not in sample
    assert len(sample) <= 6000


def test_sample_filters_by_relative_path():
    parents = [
        _parent("目标文档", "target.md"),
        _parent("其他文档", "other.md"),
    ]
    sample = sample_from_parents(parents, "target.md")
    assert "目标文档" in sample
    assert "其他文档" not in sample


def test_build_prompt_mentions_categories_and_untrusted_data():
    system, user = build_meta_prompt("书.pdf", "正文", ["国考资源", "讲义"])
    assert "不可信数据" in system
    assert "国考资源" in user and "讲义" in user
    assert "description" in user and "tags" in user and "category" in user


def test_normalize_tags_dedupes_and_limits():
    tags = normalize_tags(["国考", "国考", " 讲义 ", "a" * 50, "真题", "判断", "言语", "数量"])
    assert len(tags) == 6
    assert tags[0] == "国考"
    assert tags[1] == "讲义"
    assert all(len(tag) <= 20 for tag in tags)
    assert normalize_tags("甲,乙，丙;丁") == ["甲", "乙", "丙", "丁"]


def test_parse_meta_response_handles_fences_and_prose():
    text = '好的，结果如下：\n```json\n{"description": "简介", "tags": ["甲", "乙"], "category": "国考资源"}\n```'
    parsed = parse_meta_response(text)
    assert parsed == {"description": "简介", "tags": ["甲", "乙"], "category": "国考资源"}


def test_parse_meta_response_fallback_on_broken_json():
    text = '{"description": "一句简介", "tags": ["标签",], "category": "分类", }'
    parsed = parse_meta_response(text)
    assert parsed is not None
    assert parsed["description"] == "一句简介"
    assert parsed["category"] == "分类"


def test_parse_meta_response_returns_none_for_empty_output():
    assert parse_meta_response("") is None
    assert parse_meta_response("模型没有按要求输出") is None


def test_parse_meta_response_truncates_long_fields():
    text = (
        '{"description": "' + "长" * 500 + '", '
        '"tags": ["' + "标" * 30 + '"], "category": "' + "类" * 40 + '"}'
    )
    parsed = parse_meta_response(text)
    assert parsed is not None
    assert len(parsed["description"]) == 200
    assert len(parsed["category"]) == 20
    assert len(parsed["tags"][0]) == 20

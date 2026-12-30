"""知识库清单生成：书名全列 + 分类/标签 + 简介按预算填充。"""

from app.agent.prompts import KB_INVENTORY_MAX_CHARS, kb_inventory_lines


def _docs(names: list[str], modified: str = "2026-01-01T00:00:00") -> list[dict]:
    return [
        {"name": name, "relative_path": f"dir/{name}", "modified": modified}
        for name in names
    ]


def test_small_library_lists_all_names():
    names = [f"book{i}.pdf" for i in range(40)]
    lines, total, described = kb_inventory_lines(_docs(names))
    assert [line.split("｜")[0] for line in lines] == names
    assert total == 40
    assert described == 0
    assert all("未分类" in line for line in lines)


def test_category_tags_and_description_rendered():
    docs = [{"name": "国考讲义.pdf", "relative_path": "a.pdf", "modified": "2026-12-01"}]
    metas = {
        "a.pdf": {
            "category": "国考资源",
            "tags": "讲义,判断推理,真题",
            "description": "判断推理阶段讲义。",
        }
    }
    lines, total, described = kb_inventory_lines(docs, metas)
    assert total == 1
    assert lines[0] == "国考讲义.pdf｜国考资源｜讲义、判断推理｜判断推理阶段讲义。"
    assert described == 1


def test_char_budget_truncates_and_reports_total():
    names = [f"《很长的中文书名编号{i:04d}》.pdf" for i in range(500)]
    lines, total, _ = kb_inventory_lines(_docs(names), max_chars=1000)
    assert 0 < len(lines) < len(names)
    assert total == 500
    assert sum(len(line) + 3 for line in lines) <= 1000 + max(
        len(line) + 3 for line in lines
    )


def test_descriptions_fill_remaining_budget_by_modified_desc():
    docs = [
        {"name": f"book{i}.pdf", "relative_path": f"b{i}.pdf", "modified": f"2026-01-{i + 1:02d}"}
        for i in range(10)
    ]
    metas = {
        f"b{i}.pdf": {"description": "简" * 60} for i in range(10)
    }
    lines, total, described = kb_inventory_lines(docs, metas, max_chars=600)
    assert total == 10
    assert 0 < described < 10
    # 先覆盖 modified 更新的书
    assert "简" in lines[-1]
    assert "简" not in lines[0]


def test_budget_degrades_category_first_then_names():
    names = [f"《很长的中文书名编号{i:04d}》.pdf" for i in range(60)]
    docs = _docs(names)
    metas = {f"dir/{name}": {"category": "超长分类" * 5} for name in names}
    lines, total, _ = kb_inventory_lines(docs, metas, max_chars=2000)
    assert total == 60
    assert len(lines) <= 60
    # 预算装不下书名+分类时，分类被整体去掉
    if len(lines) == total:
        assert all("超长分类" not in line for line in lines)


def test_empty_and_blank_names_filtered():
    lines, total, _ = kb_inventory_lines(
        [{"name": "", "relative_path": "a"}, {"name": "  ", "relative_path": "b"}]
    )
    assert lines == []
    assert total == 0
    lines, total, _ = kb_inventory_lines([])
    assert lines == []
    assert total == 0


def test_default_budget_covers_realistic_library():
    assert KB_INVENTORY_MAX_CHARS >= 2000

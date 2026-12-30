"""data_dir 下的内部运行时目录不应被知识库扫描（cognition / agent_workspace 等）。"""

from __future__ import annotations

from app.rag.loader import INTERNAL_DATA_DIR_NAMES, list_data_files


def test_list_data_files_skips_internal_runtime_dirs(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    (root / "book.pdf").write_bytes(b"%PDF-1.4")
    (root / "notes.md").write_text("# 笔记", encoding="utf-8")
    (root / "guide.txt").write_text("指南", encoding="utf-8")
    # 业务子目录里的文档仍应被扫描
    nested = root / "books" / "sub"
    nested.mkdir(parents=True)
    (nested / "chapter.md").write_text("# 章节", encoding="utf-8")
    # 内部目录里的 Markdown/文本不应进入知识库
    for dirname in sorted(INTERNAL_DATA_DIR_NAMES):
        internal = root / dirname
        internal.mkdir(exist_ok=True)
        (internal / "INDEX.md").write_text("# 内部产物", encoding="utf-8")
        (internal / "note.txt").write_text("内部产物", encoding="utf-8")
    (root / "cognition" / "methods" / "digests").mkdir(parents=True)
    (root / "cognition" / "methods" / "digests" / "digest-1.md").write_text(
        "# 技能摘要", encoding="utf-8"
    )

    rels = {p.relative_to(root).as_posix() for p in list_data_files(root)}
    assert rels == {"book.pdf", "notes.md", "guide.txt", "books/sub/chapter.md"}

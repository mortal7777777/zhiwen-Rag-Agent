"""查询扩展：/chat 透传的全量历史必须截断到最近几轮，避免扩展输入随会话膨胀。"""

from app.rag.query_expander import HISTORY_MAX_MESSAGES, QueryExpander, _trim_history


def _history(turns: int) -> list[dict]:
    out: list[dict] = []
    for i in range(turns):
        out.append({"role": "user", "content": f"问题{i}"})
        out.append({"role": "assistant", "content": f"回答{i}"})
    return out


class _StubChat:
    """记录每次策略调用收到的 history，返回固定结果。"""

    def __init__(self) -> None:
        self.seen: dict[str, list[dict]] = {}

    def rewrite_queries(self, question, history=None, n=3):
        self.seen["rewrite"] = list(history or [])
        return [f"改写{i}" for i in range(n)]

    def hypothetical_document(self, question, history=None):
        self.seen["hyde"] = list(history or [])
        return "假设片段"

    def disambiguate(self, question, history=None):
        self.seen["disambiguate"] = list(history or [])
        return "补全问题"

    def per_book_queries(self, question, titles, history=None):
        self.seen["per_book"] = list(history or [])
        return {titles[0]: ["书内查询"]}


def test_trim_history_none_and_short():
    assert _trim_history(None) is None
    short = _history(1)
    assert _trim_history(short) == short


def test_trim_history_keeps_tail():
    full = _history(10)
    trimmed = _trim_history(full)
    assert len(trimmed) == HISTORY_MAX_MESSAGES
    assert trimmed == full[-HISTORY_MAX_MESSAGES:]


def test_expand_passes_trimmed_history_to_all_strategies():
    chat = _StubChat()
    expander = QueryExpander(chat)
    # 长问题（>16 字）触发 Multi-Query 与 HyDE；有历史触发多轮补全
    expander.expand("请对比这两本书的核心观点并总结一下", _history(10))
    assert set(chat.seen) == {"rewrite", "hyde", "disambiguate"}
    for name, seen in chat.seen.items():
        assert len(seen) == HISTORY_MAX_MESSAGES, name


def test_expand_with_books_passes_trimmed_history_to_per_book():
    chat = _StubChat()
    expander = QueryExpander(chat)
    expander.expand_with_books("《示例书》讲了什么", _history(10), ["示例书"])
    assert len(chat.seen["per_book"]) == HISTORY_MAX_MESSAGES

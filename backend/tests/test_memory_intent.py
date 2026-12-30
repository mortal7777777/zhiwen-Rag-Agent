"""记忆意图判定：显式指令 vs 个人弱信号，避免高频词每轮触发 force 提取。"""

from __future__ import annotations

from app.agent.context import ContextService


def _service() -> ContextService:
    return ContextService(object(), chat=None)


def test_explicit_remember_intent_only():
    service = _service()
    for text in ("请记住我偏好 pnpm", "牢记这个约定", "别忘了我的生日", "记下来"):
        assert service.has_memory_intent(text) is True, text


def test_common_question_words_do_not_trigger_force_extraction():
    service = _service()
    for text in (
        "我的代码报错了",
        "这是怎么回事",
        "我以后再说吧",  # 口语拖延，不是明确要求记住
        "今天天气如何",
        "帮我看看这个函数",
    ):
        assert service.has_memory_intent(text) is False, text


def test_personal_cue_triggers_non_force_extraction():
    service = _service()
    for text in ("我以后都用 pnpm", "我住在成都", "我喜欢深色主题", "我的名字是小明"):
        assert service.has_memory_intent(text) is False, text
        assert service.has_memory_cue(text) is True, text
    # 显式指令同时属于 cue（宽松长度门槛）
    assert service.has_memory_cue("请记住我喜欢深色主题") is True
    # 普通提问连 cue 也不是
    assert service.has_memory_cue("我的代码报错了") is False


def test_empty_text_is_neither_intent_nor_cue():
    service = _service()
    assert service.has_memory_intent("") is False
    assert service.has_memory_cue("") is False

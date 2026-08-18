"""mb_core.ingest.upload 字符分类 / 非文本护栏测试。"""

from __future__ import annotations

from mb_core.ingest.upload import _check_non_text_ratio, _count_char_categories


def test_emoji_not_counted_as_non_text() -> None:
    """emoji/符号是合法文本, 不计入 non_text (否则 emoji 密集转写会被误拒)。"""
    text = "谢谢学姐！🤞 我们周四见。💪" + "中" * 100
    _, _, non_text, _ = _count_char_categories(text)
    assert non_text == 0


def test_emoji_heavy_text_passes_non_text_guard() -> None:
    """纯 emoji 文本不应触发 30% 非文本护栏。"""
    text = "🤞💪🔥" * 50  # 150 个 emoji, 全都不该算 non_text
    _check_non_text_ratio(text)  # 不抛 IngestionRejectedError 即通过


def test_control_chars_still_counted_as_non_text() -> None:
    """emoji 分支不能误伤护栏: 控制字符仍是 non_text。"""
    _, _, non_text, _ = _count_char_categories("a\x00b\x01c")
    assert non_text >= 2

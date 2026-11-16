import re

import pytest

from faffmonkey.config import CompactionConfig
from faffmonkey.runtime.tokens import BudgetResult, check_budget, count_tokens, cut_to_budget


class TestCountTokens:
    @pytest.mark.parametrize(("text", "expected"), [
        ("", 0),
        ("abc", 1),
        ("abcd", 1),
        ("abcde", 2),
        ("hello world", 3),
        ("a" * 350, 88),
        ("一", 1),
        ("あ", 1),
        ("ア", 1),
        ("한", 1),
        ("Ａ", 1),
        ("一二三", 3),
        ("一" * 100, 100),
        ("é", 1),
        ("éé", 1),
        ("😀", 1),
        ("😀😀", 2),
        ("😀" * 50, 50),
        ("👨‍👩‍👧‍👦" * 10, 63),
        ("hello 一二三", 5),
        ("hello world " + "一二三" * 30, 93),
        ("a" * 100 + "一", 26),
        ("a一b二c三d", 4),
        ("é一é", 2),
    ])
    def test_cjk_characters_and_rounded_total_of_other_utf8_bytes(self, text, expected):
        assert count_tokens(text) == expected

    @pytest.mark.parametrize("character", [
        "一", "㐀", "豈", "𠀀", "あ", "ア", "ㇰ", "한", "ᄀ", "ㄱ", "Ａ",
    ])
    def test_each_cjk_character_costs_a_whole_token(self, character):
        assert count_tokens(character * 4) == 4

    def test_returns_int(self):
        assert isinstance(count_tokens("any text"), int)


@pytest.mark.parametrize("text", [
    "abcdefghijklmnopqrstuvwxyz" * 2000,
    "一二三四五六七八九十" * 2000,
    "😀🚀🌍🎉" * 5000,
    "a" * 20000 + "一😀" * 10000 + "z" * 20000,
    "一😀" * 10000 + "a" * 20000 + "一😀" * 10000,
], ids=["ascii", "cjk", "emoji", "ascii-ends", "unicode-ends"])
def test_cut_text_fits_and_preserves_both_ends_with_an_exact_removed_count(text):
    """The budget includes the marker, whose count measures removed Unicode characters."""
    budget = 2000
    assert count_tokens(text) > budget
    result = cut_to_budget(text, budget)
    assert count_tokens(result) <= budget
    marker = re.search(r"\[\.\.\. (\d+) characters cut \.\.\.\]", result)
    assert marker is not None
    start, end = result[:marker.start()], result[marker.end():]
    assert start and text.startswith(start)
    assert end and text.endswith(end)
    assert int(marker[1]) == len(text) - len(start) - len(end)


@pytest.mark.parametrize("text", ["", "hello", "一二三", "😀🚀", "x" * 8000],
                         ids=["empty", "ascii", "cjk", "emoji", "exact-budget"])
def test_cut_text_within_budget_is_unchanged(text):
    """Text that fits, including an exact fit, is preserved byte for byte."""
    assert cut_to_budget(text, 2000) == text


class TestCheckBudget:
    def test_within_budget(self):
        text = "a" * 350  # 88 tokens
        result = check_budget(text, model_context_window=1000, config=CompactionConfig())
        assert result.ok is True
        assert result.total_tokens == 88
        assert result.max_tokens == 500

    def test_over_budget(self):
        text = "a" * 3500  # 875 tokens
        result = check_budget(text, model_context_window=1000, config=CompactionConfig())
        assert result.ok is False
        assert result.total_tokens == 875
        assert result.max_tokens == 500

    def test_exactly_at_budget(self):
        text = "a" * 2000  # 500 tokens
        result = check_budget(text, model_context_window=1000, config=CompactionConfig())
        assert result.ok is True
        assert result.total_tokens == 500
        assert result.max_tokens == 500

    @pytest.mark.parametrize("threshold,limit", [(0.15, 100), (0.03, 20), (0.9, 600)])
    def test_limit_tracks_compaction_threshold(self, threshold, limit):
        """The startup allowance is two thirds of the configured compaction threshold."""
        text = "a" * 700
        result = check_budget(text, 1000, CompactionConfig(threshold=threshold))
        assert result.ok is (175 <= limit)
        assert result.total_tokens == 175
        assert result.max_tokens == limit

    def test_tool_definitions_and_reminder_count_towards_the_budget(self):
        """All fixed request content consumes the startup allowance."""
        result = check_budget(
            "x" * 1600, 1000, CompactionConfig(),
            tool_definitions="x" * 320, reminder="x" * 84,
        )
        assert result == BudgetResult(ok=False, total_tokens=501, max_tokens=500)

    def test_returns_budget_result(self):
        result = check_budget("x", model_context_window=10000, config=CompactionConfig())
        assert isinstance(result, BudgetResult)

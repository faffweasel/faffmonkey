import re

import pytest

from faffmonkey.config import CompactionConfig
from faffmonkey.runtime.tokens import BudgetResult, check_budget, count_tokens, cut_to_budget


class TestCountTokens:
    @pytest.mark.parametrize(("text", "expected"), [
        pytest.param("", 0, id="empty"),
        pytest.param("abc", 1, id="three-ascii-bytes"),
        pytest.param("abcd", 1, id="four-ascii-bytes"),
        pytest.param("abcde", 2, id="five-ascii-bytes"),
        pytest.param("a b c", 2, id="spaces-count-as-bytes"),
        pytest.param("a" * 350, 88, id="rounded-long-ascii"),
        pytest.param("ééé", 2, id="two-byte-characters"),
        pytest.param("😀😀", 2, id="four-byte-emoji"),
        pytest.param("👨‍👩‍👧‍👦" * 10, 63, id="joined-emoji"),
        pytest.param("hello 一二三", 5, id="mixed-rounded"),
        pytest.param("a一b二c三d", 4, id="interleaved-ascii"),
        pytest.param("é一é", 2, id="interleaved-two-byte"),
    ])
    def test_cjk_characters_and_rounded_total_of_other_utf8_bytes(self, text, expected):
        assert count_tokens(text) == expected

    @pytest.mark.parametrize("character", [
        "一", "㐀", "豈", "𠀀", "あ", "ア", "ㇰ", "한", "ᄀ", "ㄱ", "Ａ",
    ])
    def test_each_cjk_character_costs_a_whole_token(self, character):
        assert count_tokens(character * 4) == 4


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
    @pytest.mark.parametrize("size,expected", [
        (350, BudgetResult(ok=True, total_tokens=88, max_tokens=500)),
        (2000, BudgetResult(ok=True, total_tokens=500, max_tokens=500)),
        (2001, BudgetResult(ok=False, total_tokens=501, max_tokens=500)),
    ], ids=["below", "exact", "above"])
    def test_default_budget_boundaries(self, size, expected):
        """The default allowance accepts an exact fit and refuses the next token."""
        result = check_budget("a" * size, 1000, CompactionConfig())
        assert result.ok is expected.ok
        assert result == expected

    @pytest.mark.parametrize("threshold,limit", [(0.15, 100), (0.151, 100), (0.9, 600)],
                             ids=["lower-cap", "fractional-cap", "higher-cap"])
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
            "x" * 1599, 1000, CompactionConfig(),
            tool_definitions="x" * 319, reminder="x" * 81,
        )
        assert result == BudgetResult(ok=False, total_tokens=501, max_tokens=500)

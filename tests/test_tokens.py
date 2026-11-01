import re

import pytest

from faffmonkey.runtime.tokens import BudgetResult, check_budget, count_tokens, cut_to_budget


class TestCountTokens:
    def test_empty_string(self):
        assert count_tokens("") == 0

    def test_short_string(self):
        result = count_tokens("hello world")
        assert result == 4

    def test_ascii_uses_conservative_estimate(self):
        text = "a" * 350
        assert count_tokens(text) == 140

    def test_cjk_not_undercounted(self):
        cjk = "一" * 100
        ascii_equiv_len = len(cjk.encode("utf-8"))
        result = count_tokens(cjk)
        assert result >= int(ascii_equiv_len / 2.5)

    def test_emoji_not_undercounted(self):
        emoji = "\U0001f600" * 50
        result = count_tokens(emoji)
        assert result >= int(len(emoji.encode("utf-8")) / 2.5)

    def test_mixed_ascii_and_cjk(self):
        text = "hello " + "一" * 50
        result = count_tokens(text)
        assert result >= int(len(text.encode("utf-8")) / 2.5)

    def test_cjk_within_20_percent_of_upper_bound(self):
        cjk = "一二三四五六七八九十" * 10  # 100 CJK chars
        conservative_real = len(cjk) * 2  # ~2 tokens/char worst case
        estimate = count_tokens(cjk)
        assert estimate >= conservative_real * 0.8

    def test_emoji_zwj_within_20_percent(self):
        zwj_emoji = "\U0001F468‍\U0001F469‍\U0001F467‍\U0001F466"
        text = zwj_emoji * 10
        conservative_real = len(text) * 2  # ~2 tokens/codepoint worst case
        estimate = count_tokens(text)
        assert estimate >= conservative_real * 0.8

    def test_mixed_ascii_nonascii_within_20_percent(self):
        text = "hello world " + "一二三" * 30  # 12 ASCII + 90 CJK chars
        utf8_len = len(text.encode("utf-8"))
        non_ascii = sum(1 for b in text.encode("utf-8") if b > 0x7F)
        assert non_ascii / utf8_len > 0.5  # triggers tighter divisor
        conservative_real = 12 // 4 + 90 * 2  # ~3 + 180 = 183
        estimate = count_tokens(text)
        assert estimate >= conservative_real * 0.8

    def test_pure_ascii_unchanged(self):
        text = "The quick brown fox jumps over the lazy dog. " * 10
        utf8 = text.encode("utf-8")
        assert count_tokens(text) == int(len(utf8) / 2.5)

    def test_low_nonascii_uses_standard_divisor(self):
        text = "a" * 100 + "一"  # 103 bytes, 3 non-ASCII
        utf8 = text.encode("utf-8")
        non_ascii = sum(1 for b in utf8 if b > 0x7F)
        assert non_ascii / len(utf8) < 0.5
        assert count_tokens(text) == int(len(utf8) / 2.5)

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


@pytest.mark.parametrize("text", ["", "hello", "一二三", "😀🚀", "x" * 5000],
                         ids=["empty", "ascii", "cjk", "emoji", "exact-budget"])
def test_cut_text_within_budget_is_unchanged(text):
    """Text that fits, including an exact fit, is preserved byte for byte."""
    assert cut_to_budget(text, 2000) == text


class TestCheckBudget:
    def test_within_budget(self):
        text = "a" * 350  # 140 tokens (conservative estimate)
        result = check_budget(text, model_context_window=1000, max_fraction=0.6)
        assert result.ok is True
        assert result.total_tokens == 140
        assert result.max_tokens == 600

    def test_over_budget(self):
        text = "a" * 3500  # 1400 tokens (conservative estimate)
        result = check_budget(text, model_context_window=1000, max_fraction=0.6)
        assert result.ok is False
        assert result.total_tokens == 1400
        assert result.max_tokens == 600

    def test_exactly_at_budget(self):
        text = "a" * 1500  # 600 tokens (conservative estimate)
        result = check_budget(text, model_context_window=1000, max_fraction=0.6)
        assert result.ok is True
        assert result.total_tokens == 600
        assert result.max_tokens == 600

    def test_custom_fraction(self):
        text = "a" * 700
        result = check_budget(text, model_context_window=1000, max_fraction=0.1)
        assert result.ok is False
        assert result.max_tokens == 100

    def test_returns_budget_result(self):
        result = check_budget("x", model_context_window=10000)
        assert isinstance(result, BudgetResult)

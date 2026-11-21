import re
from dataclasses import dataclass

from faffmonkey.config import CompactionConfig


_CJK = re.compile(
    "["
    "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
    "\U00020000-\U0002fa1f\U00030000-\U0003347f"
    "\u3040-\u30ff\u31f0-\u31ff\U0001aff0-\U0001afff\U0001b000-\U0001b16f"
    "\u1100-\u11ff\u3130-\u318f\ua960-\ua97f\uac00-\ud7ff"
    "\uff00-\uffef"
    "]"
)


@dataclass
class BudgetResult:
    ok: bool
    total_tokens: int
    max_tokens: int


def count_tokens(text: str) -> int:
    """Estimate one token per CJK character and per four other UTF-8 bytes."""
    other, cjk_count = _CJK.subn("", text)
    return cjk_count + (len(other.encode("utf-8")) + 3) // 4


def cut_to_budget(text: str, max_tokens: int) -> str:
    """Keep both ends around a character-count marker within the token budget.

    When even the marker exceeds the budget, the marker alone is returned.
    """
    if count_tokens(text) <= max_tokens:
        return text
    low, high = 0, len(text) - 1
    result = f"[... {len(text)} characters cut ...]"
    while low <= high:
        kept = (low + high) // 2
        start = (kept + 1) // 2
        end = len(text) - kept // 2
        candidate = (
            f"{text[:start]}[... {len(text) - kept} characters cut ...]{text[end:]}"
        )
        if count_tokens(candidate) <= max_tokens:
            result = candidate
            low = kept + 1
        else:
            high = kept - 1
    return result


def check_budget(
    bootstrap: str,
    model_context_window: int,
    config: CompactionConfig,
    *,
    tool_definitions: str = "",
    reminder: str = "",
) -> BudgetResult:
    total = count_tokens(bootstrap) + count_tokens(tool_definitions) + count_tokens(reminder)
    max_tokens = int(model_context_window * config.threshold * 2 / 3)
    return BudgetResult(
        ok=total <= max_tokens,
        total_tokens=total,
        max_tokens=max_tokens,
    )

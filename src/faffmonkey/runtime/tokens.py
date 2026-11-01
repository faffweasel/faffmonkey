from dataclasses import dataclass


@dataclass
class BudgetResult:
    ok: bool
    total_tokens: int
    max_tokens: int


def count_tokens(text: str) -> int:
    utf8 = text.encode("utf-8")
    utf8_len = len(utf8)
    char_estimate = int(len(text) / 3.5)
    # Use a more conservative byte estimate when most bytes are non-ASCII.
    # This heuristic does not guarantee accuracy for a model's tokenizer.
    non_ascii = sum(1 for b in utf8 if b > 0x7F)
    if utf8_len > 0 and non_ascii / utf8_len > 0.5:
        byte_estimate = int(utf8_len / 1.5)
    else:
        byte_estimate = int(utf8_len / 2.5)
    return max(char_estimate, byte_estimate)


def cut_to_budget(text: str, max_tokens: int) -> str:
    """Keep both ends around a character-count marker within the token budget."""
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
    max_fraction: float = 0.6,
) -> BudgetResult:
    total = count_tokens(bootstrap)
    max_tokens = int(model_context_window * max_fraction)
    return BudgetResult(
        ok=total <= max_tokens,
        total_tokens=total,
        max_tokens=max_tokens,
    )

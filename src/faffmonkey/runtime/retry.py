import logging
import math
import threading
import time
from collections.abc import Callable
from typing import TypeVar

from faffmonkey.seams.provider import Provider
from faffmonkey.types import (
    AuthError,
    CompletionRequest,
    CompletionResponse,
    ProviderUnavailableError,
    RetryableError,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

BASE_DELAY = 1.0
MAX_DELAY = 30.0


def run_with_timeout(fn: Callable[[], T], timeout: float, label: str) -> T:
    """Run fn in a daemon thread; raise TimeoutError if it outlives timeout.

    The thread is abandoned on timeout (daemon threads cannot be killed),
    so fn must not hold locks the caller needs.
    """
    result: list[T] = []
    exc: list[Exception] = []

    def _run() -> None:
        try:
            result.append(fn())
        except Exception as e:
            exc.append(e)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"{label} timed out after {timeout}s")
    if exc:
        raise exc[0]
    return result[0]


def provider_complete_with_timeout(
    provider: Provider,
    request: CompletionRequest,
    timeout: float,
) -> CompletionResponse:
    try:
        return run_with_timeout(
            lambda: provider.complete(request), timeout, "provider.complete()"
        )
    except TimeoutError as e:
        raise RetryableError(str(e)) from None


def _attempt_with_retries(
    fn: Callable[[], T],
    label: str,
    retries: int,
    max_retry_wait: int,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    last_error: Exception | None = None
    attempts = 1 + retries
    for attempt in range(attempts):
        try:
            return fn()
        except AuthError:
            raise
        except RetryableError as e:
            last_error = e
            if attempt < attempts - 1:
                if e.retry_after is not None:
                    delay = e.retry_after
                    if math.isnan(delay):
                        delay = 0.0
                    if delay > max_retry_wait:
                        logger.warning(
                            "%s: requested wait %.1fs exceeds max_retry_wait %ds",
                            label, delay, max_retry_wait,
                        )
                        raise
                    delay = max(0.0, delay)
                else:
                    delay = min(BASE_DELAY * (2 ** attempt), MAX_DELAY)
                logger.warning(
                    "%s: attempt %d/%d failed (%s), retrying in %.1fs",
                    label, attempt + 1, attempts, e, delay,
                )
                sleep_fn(delay)
    raise last_error  # type: ignore[misc]


def retry_with_fallback(
    primary: Callable[[], T],
    fallbacks: list[tuple[Callable[[], T], int, int]],
    label: str = "provider",
    sleep_fn: Callable[[float], None] = time.sleep,
    *,
    primary_retries: int,
    primary_max_retry_wait: int,
    on_fallback: Callable[[int], None],
) -> T:
    last_error: Exception
    try:
        return _attempt_with_retries(
            primary, f"{label}[primary]", primary_retries, primary_max_retry_wait, sleep_fn,
        )
    except AuthError as e:
        last_error = e
        logger.warning("%s[primary]: auth error, trying fallbacks", label)
    except (RetryableError, ProviderUnavailableError) as e:
        last_error = e
        logger.warning("%s[primary]: exhausted retries, trying fallbacks", label)

    for i, fallback in enumerate(fallbacks):
        fb_label = f"{label}[fallback-{i}]"
        call, retries, max_retry_wait = fallback
        try:
            result = _attempt_with_retries(call, fb_label, retries, max_retry_wait, sleep_fn)
        except AuthError as e:
            last_error = e
            logger.warning("%s: auth error, skipping", fb_label)
            continue
        except (RetryableError, ProviderUnavailableError) as e:
            last_error = e
            logger.warning("%s: exhausted retries", fb_label)
            continue
        on_fallback(i)
        return result

    raise RetryableError(f"{label}: all providers exhausted: {last_error}")

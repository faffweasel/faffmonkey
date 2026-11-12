import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from faffmonkey.config import DEFAULT_RETRIES, load_config
from faffmonkey.runtime.retry import retry_with_fallback
from faffmonkey.runtime.scheduler import _complete_cron
from faffmonkey.types import AuthError, CompletionRequest, ProviderUnavailableError, RetryableError


class TestRetryWithFallback:
    @pytest.mark.parametrize("primary_retries,fallback_retries", [(0, [2, 4]), (4, [0, 1])])
    def test_each_model_uses_its_own_retry_count(self, primary_retries: int, fallback_retries: list[int]) -> None:
        """Each model exhausts its own allowance before the next model is tried."""
        calls = []
        delays = []

        def fail(model: str) -> None:
            calls.append(model)
            raise RetryableError("timeout")

        with pytest.raises(RetryableError, match="all providers exhausted"):
            retry_with_fallback(
                lambda: fail("primary"),
                [
                    (lambda: fail("fallback-a"), fallback_retries[0]),
                    (lambda: fail("fallback-b"), fallback_retries[1]),
                ],
                sleep_fn=delays.append,
                primary_retries=primary_retries,
            )
        assert calls == (
            ["primary"] * (1 + primary_retries)
            + ["fallback-a"] * (1 + fallback_retries[0])
            + ["fallback-b"] * (1 + fallback_retries[1])
        )
        assert len(delays) == primary_retries + sum(fallback_retries)

    @pytest.mark.parametrize("settings,primary_tries", [({"primary_retries": DEFAULT_RETRIES}, 3), ({"primary_retries": 0}, 1)])
    def test_default_fallback_allowance(self, settings: dict, primary_tries: int) -> None:
        """Models default to three tries, even when the primary's allowance differs."""
        calls = []

        def fail(model: str) -> None:
            calls.append(model)
            raise RetryableError("timeout")

        with pytest.raises(RetryableError, match="all providers exhausted"):
            retry_with_fallback(
                lambda: fail("primary"), [(lambda: fail("fallback"), DEFAULT_RETRIES)],
                sleep_fn=lambda _: None, **settings,
            )
        assert calls == ["primary"] * primary_tries + ["fallback"] * 3

    def test_primary_succeeds_first_try(self):
        result = retry_with_fallback(
            primary=lambda: "ok",
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "ok"

    def test_primary_retries_on_retryable_then_succeeds(self):
        calls = []

        def primary():
            calls.append(1)
            if len(calls) < 3:
                raise RetryableError("fail")
            return "recovered"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "recovered"
        assert len(calls) == 3

    def test_exponential_backoff_delays(self):
        delays = []

        def primary():
            raise RetryableError("fail")

        def fallback():
            return "fallback-ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[(fallback, DEFAULT_RETRIES)],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda d: delays.append(d),
        )
        assert result == "fallback-ok"
        assert len(delays) >= 2
        assert delays[0] < delays[1]

    def test_retry_after_header_respected(self):
        delays = []
        calls = []

        def primary():
            calls.append(1)
            if len(calls) == 1:
                raise RetryableError("rate limited", retry_after=10.0)
            return "ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda d: delays.append(d),
        )
        assert result == "ok"
        assert delays[0] == 10.0

    def test_falls_back_after_primary_exhausted(self):
        result = retry_with_fallback(
            primary=lambda: (_ for _ in ()).throw(RetryableError("fail")),
            fallbacks=[(lambda: "from-fallback", DEFAULT_RETRIES)],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "from-fallback"

    def test_auth_error_skips_to_fallback_immediately(self):
        primary_calls = []
        fallback_calls = []

        def primary():
            primary_calls.append(1)
            raise AuthError("bad key")

        def fallback():
            fallback_calls.append(1)
            return "fallback-ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[(fallback, DEFAULT_RETRIES)],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "fallback-ok"
        assert len(primary_calls) == 1
        assert len(fallback_calls) == 1

    def test_auth_error_in_fallback_skips_to_next(self):
        def primary():
            raise RetryableError("fail")

        def fallback_a():
            raise AuthError("bad key A")

        def fallback_b():
            return "B-ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[(fallback_a, DEFAULT_RETRIES), (fallback_b, DEFAULT_RETRIES)],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "B-ok"

    @pytest.mark.parametrize("last_error", [
        AuthError("HTTP 401: authentication failed"),
        RetryableError("provider.complete() timed out after 120.0s"),
        ProviderUnavailableError("connection refused"),
    ])
    def test_all_providers_exhausted(self, last_error):
        """Exhaustion reports the last fallback's failure as a RetryableError."""
        def primary():
            raise RetryableError("HTTP 429: rate limited")

        def fallback():
            raise last_error

        with pytest.raises(RetryableError, match="all providers exhausted") as exc_info:
            retry_with_fallback(
                primary=primary,
                fallbacks=[(fallback, DEFAULT_RETRIES)],
                primary_retries=DEFAULT_RETRIES,
                sleep_fn=lambda _: None,
            )
        assert str(last_error) in str(exc_info.value)

    @pytest.mark.parametrize("last_error", [
        AuthError("HTTP 401: authentication failed"),
        RetryableError("provider.complete() timed out after 120.0s"),
    ])
    def test_no_fallbacks_raises_all_exhausted(self, last_error):
        """Exhaustion without fallbacks retains the primary's failure text."""
        def primary():
            raise last_error

        with pytest.raises(RetryableError, match="all providers exhausted") as exc_info:
            retry_with_fallback(
                primary=primary,
                fallbacks=[],
                primary_retries=DEFAULT_RETRIES,
                sleep_fn=lambda _: None,
            )
        assert str(last_error) in str(exc_info.value)

    def test_fallback_retries_before_giving_up(self):
        fallback_calls = []

        def primary():
            raise RetryableError("fail")

        def fallback():
            fallback_calls.append(1)
            if len(fallback_calls) < 3:
                raise RetryableError("not yet")
            return "fallback-recovered"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[(fallback, DEFAULT_RETRIES)],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "fallback-recovered"
        assert len(fallback_calls) == 3

    def test_retry_after_capped_at_max_delay(self):
        delays = []
        calls = []

        def primary():
            calls.append(1)
            if len(calls) == 1:
                raise RetryableError("slow down", retry_after=300.0)
            return "ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda d: delays.append(d),
        )
        assert result == "ok"
        assert delays[0] == 30.0

    def test_provider_unavailable_falls_back(self):
        def primary():
            raise ProviderUnavailableError("connection refused")

        def fallback():
            return "fallback-ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[(fallback, DEFAULT_RETRIES)],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "fallback-ok"

    def test_provider_unavailable_no_fallbacks_raises(self):
        def primary():
            raise ProviderUnavailableError("connection refused")

        with pytest.raises(RetryableError, match="all providers exhausted") as exc_info:
            retry_with_fallback(
                primary=primary,
                fallbacks=[],
                primary_retries=DEFAULT_RETRIES,
                sleep_fn=lambda _: None,
            )
        assert "connection refused" in str(exc_info.value)

    def test_provider_unavailable_in_fallback_skips_to_next(self):
        def primary():
            raise RetryableError("fail")

        def fallback_a():
            raise ProviderUnavailableError("down")

        def fallback_b():
            return "B-ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[(fallback_a, DEFAULT_RETRIES), (fallback_b, DEFAULT_RETRIES)],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda _: None,
        )
        assert result == "B-ok"

    def test_retry_after_nan_results_in_zero_delay(self):
        delays = []
        calls = []

        def primary():
            calls.append(1)
            if len(calls) == 1:
                raise RetryableError("rate limited", retry_after=float("nan"))
            return "ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda d: delays.append(d),
        )
        assert result == "ok"
        assert delays[0] == 0.0

    def test_retry_after_negative_clamped_to_zero(self):
        delays = []
        calls = []

        def primary():
            calls.append(1)
            if len(calls) == 1:
                raise RetryableError("negative", retry_after=-5.0)
            return "ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda d: delays.append(d),
        )
        assert result == "ok"
        assert delays[0] == 0.0

    def test_retry_after_inf_bounded_by_max_delay(self):
        delays = []
        calls = []

        def primary():
            calls.append(1)
            if len(calls) == 1:
                raise RetryableError("slow down", retry_after=float("inf"))
            return "ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            sleep_fn=lambda d: delays.append(d),
        )
        assert result == "ok"
        assert delays[0] == 30.0


@pytest.mark.parametrize("primary_settings,fallback_settings,expected_calls", [
    ({"retries": 0}, {}, ["main"] + ["fallback"] * 3),
    ({"retries": 3}, {"retries": 1}, ["main"] * 4 + ["fallback"] * 2),
])
def test_cron_uses_configured_retries_per_model(
    tmp_path: Path, primary_settings: dict, fallback_settings: dict, expected_calls: list[str],
) -> None:
    """Cron preserves each model's configured allowance, including fallback defaults."""
    common = {"provider": "test", "base_url": "http://localhost:11434/v1"}
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "models": {"main": {**common, "model": "main", **primary_settings}},
        "fallback_models": [{**common, "model": "fallback", **fallback_settings}],
    }))
    config = load_config(path)
    calls = []

    def timeout(request: CompletionRequest) -> None:
        calls.append(request.model)
        raise TimeoutError("hung provider")

    provider = Mock()
    provider.complete.side_effect = timeout
    with patch("faffmonkey.runtime.retry.BASE_DELAY", 0.0):
        with pytest.raises(RetryableError, match="all providers exhausted"):
            _complete_cron(
                config.models["main"], lambda _: provider, [], "", config.fallback_models, "test",
            )
    assert calls == expected_calls

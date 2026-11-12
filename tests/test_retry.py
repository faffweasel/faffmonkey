import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from faffmonkey.config import DEFAULT_MAX_RETRY_WAIT, DEFAULT_RETRIES, load_config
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
                    (lambda: fail("fallback-a"), fallback_retries[0], DEFAULT_MAX_RETRY_WAIT),
                    (lambda: fail("fallback-b"), fallback_retries[1], DEFAULT_MAX_RETRY_WAIT),
                ],
                sleep_fn=delays.append,
                primary_retries=primary_retries,
                primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
                lambda: fail("primary"), [(lambda: fail("fallback"), DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
                primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
                sleep_fn=lambda _: None, **settings,
            )
        assert calls == ["primary"] * primary_tries + ["fallback"] * 3

    def test_primary_succeeds_first_try(self):
        result = retry_with_fallback(
            primary=lambda: "ok",
            fallbacks=[],
            primary_retries=DEFAULT_RETRIES,
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
            sleep_fn=lambda _: None,
        )
        assert result == "recovered"
        assert len(calls) == 3

    def test_exponential_backoff_delays(self):
        """Without a requested wait, backoff doubles from one second up to thirty."""
        primary = Mock(side_effect=RetryableError("fail"))
        delays = []
        with pytest.raises(RetryableError, match="all providers exhausted"):
            retry_with_fallback(
                primary, [], primary_retries=7, primary_max_retry_wait=1,
                sleep_fn=delays.append,
            )
        assert delays == [1, 2, 4, 8, 16, 30, 30]
        assert primary.call_count == 8

    @pytest.mark.parametrize("wait,cap", [(60, 90), (90, 90), (120, 120), (600, 600)])
    def test_retry_after_header_respected_before_each_retry(self, wait: int, cap: int) -> None:
        """Every retry waits in full, including the second retry and waits above 300s."""
        events = []

        def primary() -> str:
            events.append("call")
            if events.count("call") < 3:
                raise RetryableError("rate limited", retry_after=wait)
            return "ok"

        result = retry_with_fallback(
            primary, [], primary_retries=2, primary_max_retry_wait=cap,
            sleep_fn=events.append,
        )
        assert result == "ok"
        assert events == ["call", wait, "call", wait, "call"]

    def test_falls_back_after_primary_exhausted(self):
        result = retry_with_fallback(
            primary=lambda: (_ for _ in ()).throw(RetryableError("fail")),
            fallbacks=[(lambda: "from-fallback", DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
            primary_retries=DEFAULT_RETRIES,
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
            fallbacks=[(fallback, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
            primary_retries=DEFAULT_RETRIES,
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
            fallbacks=[(fallback_a, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT), (fallback_b, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
            primary_retries=DEFAULT_RETRIES,
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
                fallbacks=[(fallback, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
                primary_retries=DEFAULT_RETRIES,
                primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
                primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
            fallbacks=[(fallback, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
            primary_retries=DEFAULT_RETRIES,
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
            sleep_fn=lambda _: None,
        )
        assert result == "fallback-recovered"
        assert len(fallback_calls) == 3

    @pytest.mark.parametrize("wait", [121, float("inf")])
    def test_retry_after_over_default_cap_without_fallback_fails(self, wait: float) -> None:
        """A wait beyond the cap fails immediately when no fallback is available."""
        primary = Mock(side_effect=RetryableError("slow down", retry_after=wait))
        delays = []
        with pytest.raises(RetryableError, match="all providers exhausted.*slow down"):
            retry_with_fallback(
                primary, [], primary_retries=DEFAULT_RETRIES,
                primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT, sleep_fn=delays.append,
            )
        primary.assert_called_once()
        assert delays == []

    def test_over_cap_wait_skips_to_fallbacks_with_their_own_caps(self) -> None:
        """Each over-cap wait skips remaining tries; the next entry uses its own cap."""
        events = []

        def fail(model: str, wait: int) -> None:
            events.append(model)
            raise RetryableError("slow down", retry_after=wait)

        def recover() -> str:
            events.append("fallback-b")
            if events.count("fallback-b") < 3:
                raise RetryableError("slow down", retry_after=600)
            return "ok"

        result = retry_with_fallback(
            lambda: fail("primary", 600),
            [(lambda: fail("fallback-a", 60), 4, 30), (recover, 2, 600)],
            primary_retries=4, primary_max_retry_wait=90, sleep_fn=events.append,
        )
        assert result == "ok"
        assert events == ["primary", "fallback-a", "fallback-b", 600, "fallback-b", 600, "fallback-b"]

    def test_provider_unavailable_falls_back(self):
        def primary():
            raise ProviderUnavailableError("connection refused")

        def fallback():
            return "fallback-ok"

        result = retry_with_fallback(
            primary=primary,
            fallbacks=[(fallback, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
            primary_retries=DEFAULT_RETRIES,
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
                primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
            fallbacks=[(fallback_a, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT), (fallback_b, DEFAULT_RETRIES, DEFAULT_MAX_RETRY_WAIT)],
            primary_retries=DEFAULT_RETRIES,
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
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
            primary_max_retry_wait=DEFAULT_MAX_RETRY_WAIT,
            sleep_fn=lambda d: delays.append(d),
        )
        assert result == "ok"
        assert delays[0] == 0.0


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


@pytest.mark.parametrize("primary_cap,fallback_cap,expected_calls,expected_delays", [
    (90, 600, ["main", "fallback", "fallback", "fallback"], [600, 600]),
    (600, 90, ["main", "main", "main", "fallback"], [600, 600]),
])
def test_cron_uses_configured_wait_caps_per_model(
    tmp_path: Path, primary_cap: int, fallback_cap: int,
    expected_calls: list[str], expected_delays: list[int],
) -> None:
    """Cron passes the selected slot's wait cap and each fallback's own cap through."""
    common = {"provider": "test", "base_url": "http://localhost:11434/v1"}
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "models": {"main": {**common, "model": "main", "max_retry_wait": primary_cap}},
        "fallback_models": [{**common, "model": "fallback", "max_retry_wait": fallback_cap}],
    }))
    config = load_config(path)
    calls = []
    delays = []

    def rate_limit(request: CompletionRequest) -> None:
        calls.append(request.model)
        raise RetryableError("rate limited", retry_after=600)

    provider = Mock()
    provider.complete.side_effect = rate_limit
    with patch(
        "faffmonkey.runtime.scheduler.retry_with_fallback",
        side_effect=lambda *args, **kwargs: retry_with_fallback(*args, sleep_fn=delays.append, **kwargs),
    ):
        with pytest.raises(RetryableError, match="all providers exhausted"):
            _complete_cron(
                config.models["main"], lambda _: provider, [], "", config.fallback_models, "test",
            )
    assert calls == expected_calls
    assert delays == expected_delays

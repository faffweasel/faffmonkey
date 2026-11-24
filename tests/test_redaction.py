from unittest.mock import patch

import pytest

from faffmonkey.runtime.redaction import contains_secret, redact


class TestContainsSecret:
    @pytest.mark.parametrize("text", [
        "before fake-api-key-value after",
        "sk-" + "a1B2" * 6,
        "https://user:hunter2hunter2@example.com/",
        "before fake-api-\u200bkey-value after",
    ])
    def test_detects_secrets(self, monkeypatch, text):
        """Secrets remain detectable inside surrounding text and invisible characters."""
        monkeypatch.setenv("FAKE_API_KEY", "fake-api-key-value")
        assert contains_secret(text)

    @pytest.mark.parametrize("text", [
        "ordinary text",
        "https://example.com/path?query=ordinary",
        "https://example.com/pa\u200bth?query=ordinary",
    ])
    def test_accepts_text_without_secrets(self, monkeypatch, text):
        """Invisible characters alone do not make ordinary text a secret."""
        monkeypatch.setenv("FAKE_API_KEY", "fake-api-key-value")
        assert not contains_secret(text)


class TestTokenPatterns:
    """Known token formats disappear completely, with wrapped whitespace preserved."""

    @pytest.mark.parametrize("text,expected", [
        ('sk-abcdefghijklmnopqrstuvwxyz1234', '[REDACTED]'),
        ('ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl', '[REDACTED]'),
        ('xoxb-123-456-abc', '[REDACTED]'),
        ('AIzaSyB_abcdefghijklmnopqrstuvwxyz12345', '[REDACTED]'),
        ('vn_abcdefghijklmnopqrstuv', '[REDACTED]'),
        ('eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc123def456_ghi', '[REDACTED]'),
        ('sk-proj-abc123def456ghi789jkl012', '[REDACTED]'),
        ('sk-ant-api03-abcdefghijklmnopqrst', '[REDACTED]'),
        ('AKIAIOSFODNN7EXAMPLE', '[REDACTED]'),
        ('123456789:AAGlR9b_T4pKQXV5D3Xj3GzPi4fWm_abcde', '[REDACTED]'),
        ('123456789:FnR9b_T4pKQXV5D3Xj3GzPi4fWm_abcdefgh', '[REDACTED]'),
        ('gho_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', '[REDACTED]'),
        ('ghu_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB', '[REDACTED]'),
        ('ghs_CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC', '[REDACTED]'),
        ('ghr_DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD', '[REDACTED]'),
        ('xoxp-123-456-789-abcdef', '[REDACTED]'),
        ('xoxa-111-222-abc', '[REDACTED]'),
        ('xoxr-111-222-abc', '[REDACTED]'),
        ('sk_live_aaaaaaaaaaaaaaaaaaaaaaaa', '[REDACTED]'),
        ('sk_test_bbbbbbbbbbbbbbbbbbbbbbbb', '[REDACTED]'),
        ('pk_live_cccccccccccccccccccccccc', '[REDACTED]'),
        ('rk_test_dddddddddddddddddddddddd', '[REDACTED]'),
        ('npm_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', '[REDACTED]'),
        ('ASIAIOSTEMPKEY12EXAM', '[REDACTED]'),
        ('-----BEGIN RSA PRIVATE KEY-----\nMIIBog...\n-----END RSA PRIVATE KEY-----', '[REDACTED]'),
        ('-----BEGIN EC PRIVATE KEY-----\ndata\n-----END EC PRIVATE KEY-----', '[REDACTED]'),
        ('-----BEGIN PRIVATE KEY-----\ndata\n-----END PRIVATE KEY-----', '[REDACTED]'),
        ('s\u200bk-abcdefghijklmnopqrstuvwxyz1234', '[REDACTED]'),
        ('sk-proj-AAAAAAAAAA\nBBBBBBBBBBBBBBBBBBBB', '[REDACTED]\n[REDACTED]'),
        ('glpat-AAAAAAAAAAAAAAAAAAAA', '[REDACTED]'),
        ('glrt-BBBBBBBBBBBBBBBBBBBB', '[REDACTED]'),
        ('glptt-CCCCCCCCCCCCCCCCCCCC', '[REDACTED]'),
        ('glcbt-DDDDDDDDDDDDDDDDDDDD', '[REDACTED]'),
        ('hf_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', '[REDACTED]'),
        ('xoxs-1111111111111111111111111111111111111111', '[REDACTED]'),
        ('xoxe-2222222222222222222222222222222222222222', '[REDACTED]'),
        ('ACaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '[REDACTED]'),
        ('SK00000000000000000000000000000000', '[REDACTED]'),
        ('SG.AAAAAAAAAAAAAAAAAAAAAA.BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB', '[REDACTED]'),
        ('key-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '[REDACTED]'),
        ('dop_v1_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '[REDACTED]'),
        ('HRKU-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', '[REDACTED]'),
        ('sbp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '[REDACTED]'),
        ('sb_secret_AAAAAAAAAAAAAAAAAAAAAAAAA', '[REDACTED]'),
        ("github_pat_" + "A" * 22 + "_" + "B" * 59, "[REDACTED]"),
    ])
    def test_token_redacted(self, text, expected):
        assert redact(text) == expected


class TestRedactionPatterns:
    @pytest.mark.parametrize("text,expected", [
        ("Authorization: Bearer " + "a" * 40, "[REDACTED]"),
        ("header: Bearer abcdefghijklmnopqrstuvwxyz01234567890ABCDE", "header: [REDACTED]"),
        ("before sk-abcdefghijklmnopqrstuvwxyz1234 after", "before [REDACTED] after"),
        ("key1=sk-aaaabbbbccccddddeeeefffff key2=ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijkl",
         "key1=[REDACTED] key2=[REDACTED]"),
        ("sk-\nabcdefghijklmnopqrstuvwxyz1234", "[REDACTED]\n[REDACTED]"),
        ("sk\u00ad-abcdefghijklmnopqrstuvwxyz1234", "[REDACTED]"),
        ("key: sk-abcdefghij\nklmnopqrstuvwx and then some prose words here",
         "key: [REDACTED]\n[REDACTED] and then some prose words here"),
        ("Authorization: Bearer " + "a" * 30 + "\n" + "b" * 30,
         "[REDACTED]\n[REDACTED]"),
        ("sk-abcdefghij \nklmnopqrstuvwx", "[REDACTED] \n[REDACTED]"),
    ], ids=["authorization", "bearer", "surroundings", "multiple", "wrapped-prefix", "soft-hyphen",
            "wrapped-key-with-prose", "wrapped-bearer", "trailing-space"])
    def test_redaction_preserves_surroundings(self, text, expected):
        assert redact(text) == expected

    @pytest.mark.parametrize("text", [
        "Bearer abcdefghijklmnopqrstuvwxyz", "sk-short", "npm_abc", "glpat-short",
        "hf_short", "AC" + "a" * 31, "key-" + "A" * 32, "sbp_short", "sb_secret_short",
        "Hello, this is a normal message with no secrets.", "10\u202f000",
        "line one\n\n    indented\nline three",
        "The sk- prefix names a key in this ordinary sentence.",
        "a task-runner configuration file",
        "task-\nrunner\nconfig\nfiles\nhere",
    ])
    def test_non_secret_and_formatting_preserved(self, text):
        assert redact(text) == text


class TestUnicodeBypass:
    @pytest.mark.parametrize("text,expected", [
        ("sk‐ant‐abcdefghijklmnopqrstuvwxyz1234", "[REDACTED]"),
        ("ghp＿" + "A" * 36, "[REDACTED]"),
        ("glpat–" + "A" * 20, "[REDACTED]"),
        ("xoxb－123-456-abc", "[REDACTED]"),
        ("sk‐proj‐" + "A" * 10 + "\n" + "B" * 15, "[REDACTED]\n[REDACTED]"),
    ], ids=["hyphen", "underscore", "en-dash", "fullwidth", "wrapped-hyphen"])
    def test_lookalike_key_fully_redacted(self, text, expected):
        assert redact(text) == expected


class TestValueBasedRedaction:
    def _redact_with_env(self, env: dict[str, str], text: str) -> str:
        with patch.dict("os.environ", env, clear=True):
            return redact(text)

    @pytest.mark.parametrize("name,secret", [
        ("AQICN_API_KEY", "aqicn_bespoke_token_xyz987"),
        ("GATEWAY_TOKEN", "mygateway12345678"),
        ("DB_PASSWORD", "supersecretpass99"),
        ("NVIDIA_KEY", "nvidia_custom_key_value"),
        ("SERVICE_SECRET", "abcdefgh"),
    ])
    def test_secret_suffix_redacted_by_value(self, name, secret):
        assert self._redact_with_env({name: secret}, f"using {secret} for auth") == "using [REDACTED] for auth"

    def test_short_env_value_not_redacted(self):
        assert self._redact_with_env({"SERVICE_TOKEN": "1234567"}, "token is 1234567") == "token is 1234567"

    def test_long_non_secret_name_not_redacted(self):
        value = "a" * 50
        assert self._redact_with_env({"MY_CUSTOM_SETTING": value}, f"Value is {value} here") == f"Value is {value} here"

    @pytest.mark.parametrize("name,url,password", [
        ("DATABASE_URL", "postgres://user:SuperSecretPw123@db.host/app", "SuperSecretPw123"),
        ("REDIS_URL", "redis://default:longredispassword@redis.host:6379/0", "longredispassword"),
        ("REDIS_URL", "redis://:longredispassword@redis.host:6379/0", "longredispassword"),
    ], ids=["postgres", "redis", "empty-username"])
    def test_url_variable_password_extracted(self, name, url, password):
        assert self._redact_with_env({name: url}, f"password is {password}") == "password is [REDACTED]"

    def test_url_short_password_not_extracted(self):
        assert self._redact_with_env(
            {"DATABASE_URL": "postgres://user:short@db.host/app"}, "password is short in the logs",
        ) == "password is short in the logs"

    def test_values_fresh_after_env_change(self):
        with patch.dict("os.environ", {"MY_API_KEY": "first_secret_value"}, clear=True):
            assert redact("first_secret_value appears") == "[REDACTED] appears"
        with patch.dict("os.environ", {"MY_API_KEY": "second_secret_val"}, clear=True):
            assert redact("second_secret_val appears") == "[REDACTED] appears"
            assert redact("first_secret_value appears differently") == "first_secret_value appears differently"


class TestUrlCredentialRedaction:
    @pytest.mark.parametrize("text,expected", [
        ("DATABASE_URL=postgres://user:SuperSecretPw123@db.host/app",
         "DATABASE_URL=postgres://user:[REDACTED]@db.host/app"),
        ("redis://default:r3d1s_p4ss@redis.host:6379/0", "redis://default:[REDACTED]@redis.host:6379/0"),
        ("connect to redis://:longredispassword@redis.host:6379/0", "connect to redis://:[REDACTED]@redis.host:6379/0"),
        ("mysql://root:hunter2@localhost:3306/mydb", "mysql://root:[REDACTED]@localhost:3306/mydb"),
    ], ids=["postgres", "redis", "empty-username", "mysql-short-password"])
    def test_url_password_redacted(self, text, expected):
        assert redact(text) == expected

    @pytest.mark.parametrize("text", [
        "https://example.com/path?query=1", "ftp://anonymous@files.example.com/pub",
    ])
    def test_url_without_password_unchanged(self, text):
        assert redact(text) == text

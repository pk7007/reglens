"""Tests for reglens.privacy (keyed question digests)."""

import hashlib
import hmac
import logging

import pytest
from pydantic import SecretStr

from reglens.errors import ConfigError
from reglens.privacy import question_digest

KEY = SecretStr("k" * 64)


def test_digest_is_hmac_sha256_of_normalised_question() -> None:
    expected = hmac.new(b"k" * 64, b"what is a kyc?", hashlib.sha256).hexdigest()
    assert question_digest("  What is a   KYC? ", KEY) == expected
    assert len(expected) == 64


def test_same_question_same_digest_and_not_plain_sha256() -> None:
    a = question_digest("What is CKYCR?", KEY)
    assert a == question_digest("what is  ckycr?", KEY)
    assert a != hashlib.sha256(b"what is ckycr?").hexdigest()  # not guessable without the key


def test_different_key_different_digest() -> None:
    assert question_digest("q", KEY) != question_digest("q", SecretStr("z" * 64))


@pytest.mark.parametrize("key", [None, SecretStr(""), SecretStr("short")])
def test_missing_or_weak_key_rejected(key: SecretStr | None) -> None:
    with pytest.raises(ConfigError, match="QUESTION_HASH_KEY"):
        question_digest("q", key)


def test_key_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    question_digest("q", KEY)
    with pytest.raises(ConfigError) as exc:
        question_digest("q", SecretStr("short"))
    assert "k" * 64 not in caplog.text
    assert "short" not in str(exc.value)

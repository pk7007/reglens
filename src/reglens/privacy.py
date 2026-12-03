"""Privacy helpers for the audit log.

Questions are stored as an HMAC-SHA256 keyed by QUESTION_HASH_KEY, not a plain SHA-256: regulatory
questions are short and predictable, so an unkeyed hash could be reversed by hashing guesses.
Identical questions (after normalising case and whitespace) still map to the same digest, which
keeps de-duplication and eval caching working.
"""

import hashlib
import hmac
import re

from pydantic import SecretStr

from reglens.errors import ConfigError

MIN_KEY_CHARS = 32
_WS = re.compile(r"\s+")


def normalise_question(question: str) -> str:
    return _WS.sub(" ", question).strip().casefold()


def question_digest(question: str, key: SecretStr | None) -> str:
    """64-char hex HMAC-SHA256 of the normalised question."""
    secret = key.get_secret_value() if key is not None else ""
    if len(secret) < MIN_KEY_CHARS:
        raise ConfigError(
            f"QUESTION_HASH_KEY must be set to at least {MIN_KEY_CHARS} characters "
            '(generate one with: python -c "import secrets; print(secrets.token_hex(32))")'
        )
    message = normalise_question(question).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

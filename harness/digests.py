"""SHA-256 hex digests of text (#841): the hash stored for keys, codes and tickets, so the mint and lookup paths
for one token hash identically; and the constant-time comparison of a sent token with the expected one."""
from __future__ import annotations

import hashlib
import hmac


def sha256_hex(text: str) -> str:
    """The SHA-256 hex digest of `text` encoded as UTF-8. Callers truncate (`[:16]`) where they need to."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tokens_equal(sent: object, expected: str) -> bool:
    """Whether `sent` equals the secret `expected`, compared in constant time over their UTF-8 bytes. Never raises:
    `hmac.compare_digest` refuses non-ASCII `str`, and a header decoded as Latin-1 can carry any byte, so both sides
    are compared as bytes (a lone surrogate included), and a value that is not a string is simply unequal."""
    if not isinstance(sent, str) or not isinstance(expected, str):
        return False
    return hmac.compare_digest(sent.encode("utf-8", "surrogatepass"), expected.encode("utf-8", "surrogatepass"))

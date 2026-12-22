"""Refuse to remember secrets (ADR-0010).

A memory is plain text in memory.db and goes into prompts, so credentials, keys, tokens,
passwords, card and account numbers are never saved, whoever asks.
"""

from __future__ import annotations

import re

from jarvis.redact import redact

_CREDENTIAL = re.compile(
    r"github_pat_\w+|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY|xox[abprs]-[\w-]+"
    r"|\beyJ[\w-]{10,}\.[\w-]{10,}"  # a JWT
)
_PASSWORD = re.compile(
    r"\b(?:pass ?words?|passcodes?|pass ?phrases?|pins?|otps?|cvv|cvc|security (?:code|answer)"
    r"|login|credentials?|secret (?:key|code)|api[ -]?key|access token|recovery (?:code|phrase)"
    r"|seed phrase)\b",
    re.I,
)
_ACCOUNT_WORDS = re.compile(
    r"\b(?:account|acct|a/c|iban|routing|sort code|ifsc|card|aadhaa?r|ssn|social security"
    r"|pan|passport)\b",
    re.I,
)
_DIGIT_RUN = re.compile(r"(?<!\d)(?:\d[ -]?){8,}\d(?!\d)")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")
# A long random-looking token: letters and digits mixed, no spaces.
_TOKEN = re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)(?=[A-Za-z0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{24,}\b")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def secret_reason(text: str) -> str | None:
    """Why this text must not be saved, or None if it's fine."""
    if redact(text) != text or _CREDENTIAL.search(text):
        return "it contains an API key or token"
    if _TOKEN.search(text):
        return "it contains something that looks like a key or token"
    if _PASSWORD.search(text):
        return "it looks like a password, PIN or other login secret"
    for m in _DIGIT_RUN.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn(digits):
            return "it looks like a card number"
        if _ACCOUNT_WORDS.search(text):
            return "it looks like an account or ID number"
    if _IBAN.search(text):
        return "it looks like a bank account number"
    return None

"""Application login password hashing.

This is for the APPLICATION's own login (a PM authenticating to this
tool), never for Jira. Jira credentials are handled separately in
``dpapi.py`` since they need to be reversible (the app must send them to
Jira), whereas an app password only ever needs to be verified, never
recovered - so a salted PBKDF2 hash (stdlib ``hashlib``, no extra
dependency) is the right tool here.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

_PBKDF2_ITERATIONS = 390_000
_SALT_BYTES = 16


def hash_password(plain_password: str) -> tuple[str, str]:
    """Return ``(password_hash_hex, salt_hex)`` for a new password.

    Store both fields (``users.password_hash`` / ``users.password_salt``).
    The plaintext password is never stored or logged.
    """
    salt = secrets.token_bytes(_SALT_BYTES)
    derived = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return derived.hex(), salt.hex()


def verify_password(plain_password: str, password_hash_hex: str, salt_hex: str) -> bool:
    """Constant-time check of a plaintext password against a stored hash+salt."""
    salt = bytes.fromhex(salt_hex)
    expected = bytes.fromhex(password_hash_hex)
    derived = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt, _PBKDF2_ITERATIONS)
    return hmac.compare_digest(derived, expected)

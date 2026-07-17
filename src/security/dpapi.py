"""Windows DPAPI encryption for Jira credentials at rest.

Uses ``win32crypt`` (part of ``pywin32``, already a project dependency -
no new package needed) to call ``CryptProtectData``/``CryptUnprotectData``.
DPAPI ties the encrypted blob to the current Windows user account (and,
by default, the current machine): a blob encrypted by one Windows user
cannot be decrypted by another user or on another machine. This is
exactly the property we want - each PM's Jira secret is only ever
readable by the Windows account running this application under their
own login.

Import of ``win32crypt`` is lazy (inside the functions), matching the
pattern already used for ``win32com`` in ``src/outlook/client.py``, so
this module can still be imported on non-Windows platforms (e.g. for
unit tests that mock these functions).
"""
from __future__ import annotations

import base64
import logging

logger = logging.getLogger(__name__)


class DpapiError(Exception):
    """Raised when DPAPI encryption/decryption fails or is unavailable."""


# An "entropy" value is optional extra protection: without it, anything
# running as the same Windows user could decrypt the blob. Passing a
# fixed, application-specific entropy string means only THIS application
# (using this same constant) can decrypt secrets it encrypted - a second
# line of defense, not a secret in itself (it is not a substitute for
# DPAPI's user-scoping, which is the real protection).
_ENTROPY = b"jira-reminder-outlook-tracker::v1"


def encrypt_secret(plain_text: str) -> str:
    """Encrypt a secret (Jira password/API token) with DPAPI, returning a
    base64-encoded string suitable for storing in a database TEXT column.
    """
    try:
        import win32crypt  # type: ignore
    except ImportError as exc:
        raise DpapiError(
            "pywin32 is not available on this platform. DPAPI-based credential "
            "encryption requires Windows."
        ) from exc

    try:
        encrypted_blob = win32crypt.CryptProtectData(
            plain_text.encode("utf-8"),
            "Jira credential",  # description, shown in some Windows credential UIs
            _ENTROPY,
            None,
            None,
            0,
        )
    except Exception as exc:  # pragma: no cover - Windows API error surface is broad
        raise DpapiError("DPAPI encryption failed") from exc

    return base64.b64encode(encrypted_blob).decode("ascii")


def decrypt_secret(encrypted_text_b64: str) -> str:
    """Decrypt a secret previously produced by :func:`encrypt_secret`.

    Will only succeed on the same Windows machine, under the same
    Windows user account, that originally encrypted it.
    """
    try:
        import win32crypt  # type: ignore
    except ImportError as exc:
        raise DpapiError(
            "pywin32 is not available on this platform. DPAPI-based credential "
            "decryption requires Windows."
        ) from exc

    try:
        encrypted_blob = base64.b64decode(encrypted_text_b64)
        _description, decrypted_bytes = win32crypt.CryptUnprotectData(
            encrypted_blob, _ENTROPY, None, None, 0
        )
    except Exception as exc:  # pragma: no cover
        raise DpapiError(
            "DPAPI decryption failed - this usually means the stored credential was "
            "encrypted by a different Windows user account or a different machine."
        ) from exc

    return decrypted_bytes.decode("utf-8")

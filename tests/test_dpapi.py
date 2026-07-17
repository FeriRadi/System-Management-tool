"""Tests for the DPAPI wrapper.

Real DPAPI only works on Windows, so these tests use the shared
``fake_win32crypt`` fixture (see tests/conftest.py) to exercise the
encrypt/decrypt round trip and error handling logic on any platform.
"""
import base64
import sys

import pytest

from src.security.dpapi import DpapiError, decrypt_secret, encrypt_secret


def test_encrypt_then_decrypt_round_trip(fake_win32crypt):
    encrypted = encrypt_secret("my-jira-api-token")
    # Should be valid base64
    base64.b64decode(encrypted)

    decrypted = decrypt_secret(encrypted)
    assert decrypted == "my-jira-api-token"


def test_encrypt_secret_raises_dpapi_error_without_win32crypt(monkeypatch):
    monkeypatch.setitem(sys.modules, "win32crypt", None)
    # Simulate ImportError by removing any cached fake and blocking import
    import builtins

    real_import = builtins.__import__

    def _blocked_import(name, *args, **kwargs):
        if name == "win32crypt":
            raise ImportError("no win32crypt on this platform")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)

    with pytest.raises(DpapiError):
        encrypt_secret("some-secret")


def test_decrypt_secret_wraps_unexpected_errors(fake_win32crypt, monkeypatch):
    def _broken_unprotect(*args, **kwargs):
        raise RuntimeError("simulated Windows API failure")

    fake_win32crypt.CryptUnprotectData = _broken_unprotect

    with pytest.raises(DpapiError):
        decrypt_secret(base64.b64encode(b"garbage").decode("ascii"))

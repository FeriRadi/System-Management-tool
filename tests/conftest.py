import sys
from pathlib import Path

import pytest
from dotenv import load_dotenv  # ۱. اضافه کردن ایمپورت لودر دات‌ان‌وکیو

# Ensure the project root (containing the `src` package and main.py) is
# importable when running `pytest` from anywhere.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ۲. لود کردن متغیرهای فایل .env به محض شروع پروسه تست
load_dotenv(PROJECT_ROOT / ".env")


@pytest.fixture
def fake_win32crypt(monkeypatch):
    """Installs a trivial, reversible fake `win32crypt` module so that
    code depending on src.security.dpapi (which needs real Windows DPAPI
    in production) can be exercised on any platform in tests."""
    import types

    fake_module = types.ModuleType("win32crypt")

    def _protect(data_bytes, description, entropy, reserved, prompt_struct, flags):
        return b"ENC:" + entropy + b":" + data_bytes

    def _unprotect(blob, entropy, reserved, prompt_struct, flags):
        prefix = b"ENC:" + entropy + b":"
        if not blob.startswith(prefix):
            raise ValueError("bad blob")
        return ("description", blob[len(prefix) :])

    fake_module.CryptProtectData = _protect
    fake_module.CryptUnprotectData = _unprotect
    monkeypatch.setitem(sys.modules, "win32crypt", fake_module)
    return fake_module

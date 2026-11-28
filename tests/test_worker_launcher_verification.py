"""Weryfikacja przypiętego launchera, bez uruchamiania procesów."""
from hashlib import sha256

import pytest


@pytest.fixture
def verify():
    from server.worker_launcher_verification import verify_launcher

    return verify_launcher


def test_returns_only_verified_bytes(verify, tmp_path):
    launcher = tmp_path / 'start.py'
    original = b'print(1)\r\n'
    launcher.write_bytes(original)
    pin = sha256(original).hexdigest()

    verified = verify(launcher, pin)
    assert verified == original
    assert isinstance(verified, bytes)

    launcher.write_bytes(b'print(2)\r\n')
    assert verify(launcher, pin) is None
    assert verified == original


@pytest.mark.parametrize('pin', [None, '', 'not-a-digest', '0' * 64])
def test_missing_malformed_or_wrong_pin_is_denied(verify, tmp_path, pin):
    launcher = tmp_path / 'start.py'
    launcher.write_bytes(b'print(1)\n')
    assert verify(launcher, pin) is None


def test_unavailable_launcher_is_denied(verify, tmp_path):
    pin = sha256(b'print(1)\n').hexdigest()
    assert verify(tmp_path / 'missing.py', pin) is None
    assert verify(tmp_path, pin) is None

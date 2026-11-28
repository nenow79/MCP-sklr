"""Weryfikacja przypiętej wersji start.py, bez uruchamiania kodu."""
import re
from hashlib import sha256
from pathlib import Path
from typing import Optional

_SHA256_PIN = re.compile(r'[0-9a-f]{64}')


def verify_launcher(path: Path, pinned_sha256: Optional[str]) -> Optional[bytes]:
    """Zwraca zweryfikowane bajty; ścieżka i pin pochodzą z konfiguracji serwera.

    Wykonawca ma użyć zwróconych bajtów, nie otwierać ponownie ścieżki.
    Weryfikacja obejmuje tylko start.py, nie jego importy ani interpreter.
    """
    if not isinstance(pinned_sha256, str) or not _SHA256_PIN.fullmatch(pinned_sha256):
        return None
    try:
        if not path.is_file():
            return None
        source = path.read_bytes()
    except OSError:
        return None
    return source if sha256(source).hexdigest() == pinned_sha256 else None

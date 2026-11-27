"""Pamięciowe pochodzenie workerów; nie nadaje uprawnień do operacji sklr."""
from dataclasses import dataclass, field
from hashlib import sha256
from math import isfinite
import secrets
from threading import Lock
from time import monotonic
from typing import Callable, Dict, Optional
from uuid import uuid4


@dataclass(frozen=True)
class WorkerOrigin:
    job_id: str
    start_task_id: int
    worker_label: str


@dataclass(frozen=True)
class IssuedWorker:
    job_id: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class _Entry:
    origin: WorkerOrigin
    scope: str
    expires_at: float


class WorkerRegistry:
    """Rejestr jednej instancji sklr. Wywołujący odpowiada za bramkę startu i sesję."""

    def __init__(self, *, clock: Callable[[], float] = monotonic):
        self._clock = clock
        self._lock = Lock()
        self._entries: Dict[bytes, _Entry] = {}

    def issue(self, *, start_task_id: int, worker_label: str, scope: str,
              ttl_seconds: float) -> IssuedWorker:
        """Wywołanie wewnętrzne, po dopuszczeniu zatwierdzonego startu."""
        if type(start_task_id) is not int or start_task_id <= 0:
            raise ValueError("Nieprawidłowe ID zadania startowego.")
        if not isinstance(worker_label, str) or not worker_label.strip():
            raise ValueError("Brak etykiety workera.")
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError("Brak zakresu zlecenia.")
        if isinstance(ttl_seconds, bool) or not isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("TTL musi być dodatnie i skończone.")

        with self._lock:
            now = self._clock()
            expires_at = now + ttl_seconds
            if not isfinite(expires_at) or expires_at <= now:
                raise ValueError("Nieprawidłowy czas wygaśnięcia.")
            self._entries = {key: entry for key, entry in self._entries.items()
                             if now < entry.expires_at}
            token = secrets.token_urlsafe(32)
            origin = WorkerOrigin(uuid4().hex, start_task_id, worker_label)
            self._entries[sha256(token.encode("ascii")).digest()] = _Entry(
                origin, scope, expires_at)
            return IssuedWorker(origin.job_id, token)

    def authenticate(self, token: Optional[str], *, scope: str) -> Optional[WorkerOrigin]:
        """Zwraca pochodzenie na chwilę odczytu, nie zgodę na zgłoszenie zadania."""
        if not isinstance(token, str) or len(token) != 43 or not token.isascii():
            return None
        key = sha256(token.encode("ascii")).digest()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if self._clock() >= entry.expires_at:
                del self._entries[key]
                return None
            return entry.origin if entry.scope == scope else None

    def revoke(self, job_id: str) -> None:
        """Cofa poświadczenie wskazanego zlecenia; nie modyfikuje kolejki."""
        with self._lock:
            key = next((key for key, entry in self._entries.items()
                        if entry.origin.job_id == job_id), None)
            if key is not None:
                del self._entries[key]

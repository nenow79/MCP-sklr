"""Pamięciowe pochodzenie workerów; nie nadaje uprawnień do operacji sklr."""
from dataclasses import dataclass, field
from hashlib import sha256
from math import isfinite
import secrets
from threading import Lock
from time import monotonic
from typing import Callable, Dict, Optional
from uuid import uuid4

from server.worker_research_scope import ResearchScope


@dataclass(frozen=True)
class WorkerOrigin:
    job_id: str
    start_task_id: int
    worker_label: str
    research_scope: ResearchScope | None = field(default=None, repr=False)


@dataclass(frozen=True)
class IssuedWorker:
    job_id: str
    token: str = field(repr=False)


@dataclass(frozen=True)
class _Entry:
    origin: WorkerOrigin
    scope: str
    expires_at: float
    root_alias: Optional[str]


class WorkerRegistry:
    """Rejestr jednej instancji sklr. Wywołujący odpowiada za bramkę startu i sesję."""

    def __init__(self, *, clock: Callable[[], float] = monotonic):
        self._clock = clock
        self._lock = Lock()
        self._entries: Dict[bytes, _Entry] = {}

    def issue(self, *, start_task_id: int, worker_label: str, scope: str,
              ttl_seconds: float, root_alias: Optional[str] = None,
              research_scope: ResearchScope | None = None) -> IssuedWorker:
        """Wywołanie wewnętrzne, po dopuszczeniu zatwierdzonego startu."""
        if type(start_task_id) is not int or start_task_id <= 0:
            raise ValueError("Nieprawidłowe ID zadania startowego.")
        if not isinstance(worker_label, str) or not worker_label.strip():
            raise ValueError("Brak etykiety workera.")
        if not isinstance(scope, str) or not scope.strip():
            raise ValueError("Brak zakresu zlecenia.")
        if isinstance(ttl_seconds, bool) or not isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("TTL musi być dodatnie i skończone.")

        if root_alias is not None and (type(root_alias) is not str or not root_alias.strip()):
            raise ValueError('Nieprawidłowy alias roota.')
        if research_scope is not None and (not isinstance(research_scope, ResearchScope)
                                           or research_scope.root_alias != root_alias):
            raise ValueError('Nieprawidłowy zakres research.')

        with self._lock:
            now = self._clock()
            expires_at = now + ttl_seconds
            if not isfinite(expires_at) or expires_at <= now:
                raise ValueError("Nieprawidłowy czas wygaśnięcia.")
            self._entries = {key: entry for key, entry in self._entries.items()
                             if now < entry.expires_at}
            token = secrets.token_urlsafe(32)
            origin = WorkerOrigin(uuid4().hex, start_task_id, worker_label, research_scope)
            self._entries[sha256(token.encode("ascii")).digest()] = _Entry(
                origin, scope, expires_at, root_alias)
            return IssuedWorker(origin.job_id, token)

    def authenticate(self, token: Optional[str], *, scope: str) -> Optional[WorkerOrigin]:
        """Zwraca pochodzenie na chwilę odczytu, nie zgodę na zgłoszenie zadania."""
        return self._authenticate(token, scope=scope)

    def authenticate_root(self, token: Optional[str], *, scope: str, root_alias: str) -> Optional[WorkerOrigin]:
        """Odczyt powiązania; nie zastępuje kontroli ścieżki ani zgody."""
        if type(root_alias) is not str or not root_alias.strip():
            return None
        return self._authenticate(token, scope=scope, root_alias=root_alias)

    def _authenticate(self, token, *, scope, root_alias=None):
        if not isinstance(token, str) or len(token) != 43 or not token.isascii():
            return None
        key = sha256(token.encode("ascii")).digest()
        with self._lock:
            return self._live_origin(key, scope, root_alias)

    def _live_origin(self, key, scope, root_alias=None):
        # Caller holds the registry lock.
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._clock() >= entry.expires_at:
            del self._entries[key]
            return None
        if entry.scope != scope or (root_alias is not None and entry.root_alias != root_alias):
            return None
        return entry.origin

    def submit_authenticated(self, token, *, scope, submit):
        """Run an internal synchronous submission with authenticated origin.

        Acquire queue/session locks before calling this method. The callback
        must not call the registry or acquire queue/session locks.
        """
        if not isinstance(token, str) or len(token) != 43 or not token.isascii():
            return None
        key = sha256(token.encode('ascii')).digest()
        with self._lock:
            origin = self._live_origin(key, scope)
            if origin is None:
                return None
            return submit(origin)

    def revoke(self, job_id: str) -> None:
        """Cofa poświadczenie wskazanego zlecenia; nie modyfikuje kolejki."""
        with self._lock:
            key = next((key for key, entry in self._entries.items()
                        if entry.origin.job_id == job_id), None)
            if key is not None:
                del self._entries[key]

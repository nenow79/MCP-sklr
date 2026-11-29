"""Wewnętrzny adapter startu; konfiguracja i wykonawca wyłącznie z serwera."""
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable, Optional

from server.worker_launcher_verification import verify_launcher
from server.worker_registry import WorkerRegistry
from server.worker_start_gate import DEFAULT_ENABLED, start_denial
from server.worker_start_request import DEFAULT_MODEL, worker_variant


@dataclass(frozen=True)
class WorkerQueueStart:
    registry: WorkerRegistry
    launcher_path: Path
    pinned_sha256: Optional[str]
    launch: Callable
    ttl_seconds: float
    enabled: bool = DEFAULT_ENABLED
    read_confirmation: Optional[Callable] = None
    artifacts: object = None

    def prepare(self):
        return verify_launcher(self.launcher_path, self.pinned_sha256) if self.enabled is True else None

    def issue(self, *, task, ctx, scope, source):
        """Wyłącznie pod blokadą dopuszczenia sesji i kolejki; bez startu procesu."""
        if start_denial(
            enabled=self.enabled, kind=task.kind, sensitive=task.sensitive,
            offer_trust=task.offer_trust, task_decision=task.decision,
            ctx_decision=ctx.decision, original_decision=ctx.original_decision,
            autopilot=ctx.autopilot_ticket is not None,
            approved_scope=scope, current_scope=scope, session_blocked=False,
            pinned_launcher=self.pinned_sha256,
            verified_launcher=self.pinned_sha256 if source is not None else None,
        ) is not None:
            return None
        binding = getattr(ctx, 'worker_request', None)
        request = binding[0] if binding is not None else None
        variant = request.variant if request is not None else worker_variant(DEFAULT_MODEL)
        options = {}
        if request is not None and request.research_scope is not None:
            options['research_scope'] = request.research_scope
        return self.registry.issue(start_task_id=task.id, worker_label=variant.label,
                                   scope=scope, ttl_seconds=self.ttl_seconds,
                                   root_alias=request.root_alias if request is not None else None, **options)

    def dispatch(self, source, issued, **launch_fields):
        """Zleca start i zwraca odroczony odczyt potwierdzenia, jeśli go skonfigurowano."""
        try:
            child = self.launch(source=source, extra_env={'SKLR_WORKER_TOKEN': issued.token}, **launch_fields)
        except Exception:
            self.registry.revoke(issued.job_id)
            return False, None
        return True, partial(self.read_confirmation, child) if self.read_confirmation is not None else None

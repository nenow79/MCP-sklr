"""Izolowany adapter zatwierdzonego startu workera."""
from typing import Optional

from server.worker_registry import WorkerRegistry


def start_worker(
    *,
    registry: WorkerRegistry,
    start_task_id: int,
    decision: Optional[str],
    approved_scope: Optional[str],
    current_scope: Optional[str],
    pinned_launcher: Optional[str],
    verified_launcher: Optional[str],
    worker_label: str,
    ttl_seconds: float,
    launch,
) -> Optional[str]:
    """Zwraca serwerowe ID zlecenia albo None przy odmowie startu.

    Decyzja, zakresy i identyfikatory wersji pochodzą z zaufanego kodu
    serwera. Integracja odpowiada za ich świeżość i synchronizację z pauzą
    oraz za to, by launch wykonał faktycznie zweryfikowany launcher.
    """
    if (
        decision != "allow"
        or not approved_scope
        or current_scope != approved_scope
        or not pinned_launcher
        or verified_launcher != pinned_launcher
    ):
        return None

    issued = registry.issue(
        start_task_id=start_task_id,
        worker_label=worker_label,
        scope=approved_scope,
        ttl_seconds=ttl_seconds,
    )
    try:
        launch(extra_env={"SKLR_WORKER_TOKEN": issued.token})
    except Exception:
        registry.revoke(issued.job_id)
    else:
        return issued.job_id

    # Nie przekazuj dalej wyjątku launchera: może zawierać dane środowiska.
    raise RuntimeError("Nie udało się uruchomić launchera workera.")

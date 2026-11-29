"""Bramka startu workera: czysta funkcja, bez I/O i bez podpięcia do kolejki.

Wywołujący podaje fakty z zaufanego kodu serwera, nie
z MCP ani od klienta. Zwracany jest krótki powód odmowy ze stałej listy
albo None, gdy start wolno poświadczyć. Wartości wejściowe nie trafiają do
powodu, więc nie przeciekają do logów.

TaskManager.resolve_approval zamienia trust na allow, gdy zadanie jest
sensitive albo bez offer_trust. Dlatego wymagamy spójnego allow albo
auto_allow, potwierdzonego źródłową decyzją w kontekście zadania w RAM.
"""
from typing import Optional

WORKER_START_KIND = "worker_start"
DEFAULT_ENABLED = False

REASONS = frozenset({
    "disabled", "kind", "not-confidential", "decision",
    "autopilot", "scope", "session", "launcher",
})


def _text(value) -> bool:
    return isinstance(value, str) and bool(value)


def start_denial(
    *,
    enabled,
    kind,
    sensitive,
    offer_trust,
    task_decision,
    ctx_decision,
    autopilot,
    approved_scope,
    current_scope,
    session_blocked,
    pinned_launcher,
    verified_launcher,
    original_decision=None,
) -> Optional[str]:
    """None = wolno wydać poświadczenie; inaczej powód z REASONS."""
    if enabled is not True:
        return "disabled"
    if kind != WORKER_START_KIND:
        return "kind"
    if sensitive is not True or offer_trust is not False:
        return "not-confidential"
    if (original_decision not in ("allow", "auto_allow")
            or task_decision != original_decision or ctx_decision != original_decision):
        return "decision"
    if autopilot is not False:
        return "autopilot"
    if not _text(approved_scope) or current_scope != approved_scope:
        return "scope"
    if session_blocked is not False:
        return "session"
    if not _text(pinned_launcher) or verified_launcher != pinned_launcher:
        return "launcher"
    return None

#!/usr/bin/env python3
"""TaskManager: kolejka FIFO, pula wątków, stany zadań, wait/cancel.

Bez zależności od FastMCP, tkintera i skills. Wszystko zależne od skilla
(uruchomienie, weryfikacja hasha, zapis zaufania) przychodzi jako funkcje.
"""
import copy
from contextlib import nullcontext
import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Union

from tasks.approval import VALID_DECISIONS, ApprovalService
from tasks.models import Task, TaskStatus
from tasks.session_controller import SessionBlocked, SessionController, StaleSessionTask
from tasks.session_models import SessionConflict, session_id
from tasks.store import TaskStore, now_iso
from tasks.volatile_results import VolatileResult, VolatileResultStore

logger = logging.getLogger(__name__)

CANCEL_FINALIZE_WAIT_S = 7.0  # kill grace (5 s) + zapas na pętlę runnera

Executor = Callable[[threading.Event], Union[Dict[str, Any], VolatileResult]]
SECRET_KIND = "secret_reveal"
SECRET_ERROR = "Ujawnienie przerwane: konflikt, nieprawidłowy wynik lub błąd wewnętrzny."
SECRET_SUMMARY = "Wynik ujawnienia dostępny wyłącznie w pamięci przez ograniczony czas."
EXTERNAL_KIND = "external_mcp"
EXTERNAL_ERROR = "Zewnętrzne MCP: wywołanie przerwane (konflikt, limit lub błąd wewnętrzny)."
EXTERNAL_SUMMARY = "Wynik zewnętrznego MCP dostępny wyłącznie w pamięci przez ograniczony czas."
MAX_SAFE_ERROR_CHARS = 200  # komunikat błędu z kodu adaptera; nigdy z treści argumentów/wyniku


def _eligible_for_edit_auto_approval(fields: Dict[str, Any]) -> bool:
    if fields.get("sensitive") is not False:
        return False
    kind = fields.get("kind")
    if kind in ("file_edit", "tree_create"):
        return True
    payload = fields.get("payload", {})
    if kind == "file_write":
        files = payload.get("files", [])
        return len(files) == 1 and files[0].get("created") is True
    return kind == "folder" and payload.get("action") == "create"


class QueueFullError(Exception):
    pass


class TaskStateError(Exception):
    pass


@dataclass(frozen=True)
class ExternalDispatchTicket:
    """Snapshot of internal executor authority, not reusable authorization."""
    task_id: int
    session_id: str
    consent: str


class TaskResumeError(TaskStateError):
    """Fixed error code and number of confirmed cancellations only."""
    def __init__(self, cancelled_count):
        super().__init__('resume_coordination_failed')
        self.cancelled_count = cancelled_count


class ExternalApprovalRequired(Exception):
    """Internal adapter signal ONLY before dispatch; carries no foreign data.

    Adapter must guarantee no tools/call was sent. Manager cannot verify remote
    execution. Requires explicit submit opt-in; not for panel inspections.
    """


class PersistentCallUncertain(Exception):
    """Internal adapter proof of uncertainty after persistent call admission.

    Exact type only; never infer this from raw upstream exception attributes.
    Does not change finalization of legacy one-shot/HTTP/SSE operations.
    """
    def __init__(self, code):
        if code not in {'call_failed_uncertain', 'call_timeout_uncertain',
                        'call_cancelled_uncertain'}:
            code = 'call_failed_uncertain'
        self.safe_error = 'Zewnętrzne MCP: ' + code
        super().__init__(code)


class TaskNotFoundError(KeyError):
    pass


@dataclass
class _Ctx:
    executor: Executor
    verify: Optional[Callable[[], Optional[str]]] = None
    on_trust: Optional[Callable[[], None]] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    decision: str = ""
    original_decision: str = ""  # źródłowa decyzja przed normalizacją, tylko w RAM
    confidential: bool = False
    external: bool = False
    authorized: bool = False  # zewnętrzne MCP bez okna zgody (profil zaufany); weryfikuje verify()
    safe_error: Optional[str] = None
    persistent_uncertain: bool = False
    allow_external_reapproval: bool = False
    reapproval_used: bool = False
    approval_preview: Optional[Dict[str, Any]] = None
    autopilot_ticket: object = field(default=None, repr=False)
    maintenance: bool = False
    worker_request: object = field(default=None, repr=False)
    session_independent: bool = False


class TaskManager:
    def __init__(self, store: TaskStore, approval: ApprovalService, max_parallel: int = 2,
                 max_queued: int = 50, max_wait_s: float = 8,
                 volatile_store: Optional[VolatileResultStore] = None,
                 session_controller: Optional[SessionController] = None, *,
                 worker_queue_start=None):
        self._worker_queue_start = worker_queue_start
        self._worker_job_ids: Dict[int, str] = {}
        self._store = store
        self._approval = approval
        # Lock order: manager condition -> controller -> stores. Controller
        # never calls manager. No session controller means legacy behavior.
        self._sessions = session_controller
        self._max_parallel = max(1, int(max_parallel))
        self._max_queued = int(max_queued)
        self._max_wait_s = float(max_wait_s)
        self._cond = threading.Condition(threading.RLock())
        self._queue: "queue.Queue[Optional[int]]" = queue.Queue()
        self._ctx: Dict[int, _Ctx] = {}
        self._workers = []
        self._stopped = False
        self._auto_approve_edits = False
        self._auto_approve_worker_starts = False
        self._volatile = volatile_store if volatile_store is not None else VolatileResultStore()
        approval.bind(self.resolve_approval)

    @property
    def max_wait_s(self) -> float:
        return self._max_wait_s

    # --- publiczne API ---
    @property
    def auto_approve_edits(self) -> bool:
        with self._cond:
            return self._auto_approve_edits

    def set_auto_approve_edits(self, enabled: bool) -> bool:
        with self._cond:
            self._auto_approve_edits = enabled
            return self._auto_approve_edits

    @property
    def auto_approve_worker_starts(self) -> bool:
        with self._cond:
            return self._auto_approve_worker_starts

    def set_auto_approve_worker_starts(self, enabled: bool) -> bool:
        with self._cond:
            self._auto_approve_worker_starts = enabled
            return self._auto_approve_worker_starts

    def submit_worker_start(self, request, *, roots):
        with self._cond:
            if self._worker_queue_start is None or not self._worker_queue_start.enabled:
                raise TaskStateError('Delegacja jest wyłączona.')
            request.resolve_workdir(roots)
            payload = {'brief': request.brief, 'workdir': str(request.workdir),
                       'root': request.root_alias, 'model_label': request.variant.label}
            if request.research_scope is not None:
                payload['mode'] = 'research'
            return self.submit(
                {'kind': 'worker_start', 'title': 'Start workera', 'sensitive': True,
                 'offer_trust': False, 'payload': payload},
                lambda _: None, needs_approval=True,
                _worker_start=(request, roots),
            )

    def submit_worker_task(self, token, *, start_task_id, fields, executor, verify=None):
        integration = self._worker_queue_start
        if integration is None or not integration.enabled or self._sessions is None:
            raise TaskStateError('Delegacja jest niedostępna.')
        fields = dict(fields, offer_trust=False)
        if 'origin' in fields or fields.get('kind') == 'worker_start':
            raise TaskStateError('Niedozwolone pola zadania workera.')
        return self.submit(fields, executor, needs_approval=True, verify=verify,
                           _worker_auth=(token, start_task_id))

    def submit(self, fields: Dict[str, Any], executor: Executor, needs_approval: bool,
               verify: Optional[Callable[[], Optional[str]]] = None,
               on_trust: Optional[Callable[[], None]] = None,
               *, allow_external_reapproval: bool = False,
               approval_preview: Optional[Dict[str, Any]] = None,
               internal_maintenance=None, _worker_auth=None, _worker_start=None) -> Task:
        with self._cond:
            if self._stopped:
                raise TaskStateError("Menedżer zadań jest zatrzymany.")
            from autopilot.context import CURRENT, MAINTENANCE, CENTRAL_KNOWLEDGE
            scope = CURRENT.get()
            autopilot = getattr(self._sessions, '_autopilot', None)
            session_independent = internal_maintenance is CENTRAL_KNOWLEDGE
            maintenance = internal_maintenance is MAINTENANCE or session_independent
            if session_independent and (
                    fields.get('kind') != 'knowledge_refresh' or needs_approval is not False
                    or fields.get('sensitive') is not True or fields.get('offer_trust') is not False
                    or verify is not None or on_trust is not None
                    or approval_preview is not None or allow_external_reapproval):
                raise TaskStateError('Invalid central knowledge maintenance task.')
            ticket = None
            if autopilot is not None and not maintenance and autopilot.engaged:
                if _worker_auth is not None:
                    raise TaskStateError('Zadania workera są niedostępne w Autopilocie.')
                if (scope is None or scope.runtime.controller is not autopilot or not scope.queued
                        or scope.ticket is None or scope.submitted):
                    autopilot.stop('manual_required')
                    raise TaskStateError('autopilot_manual_required')
                ticket = scope.ticket
                from autopilot.adapters.files import WRITES
                if (needs_approval and ticket.tool not in WRITES
                        or ticket.tool in WRITES and fields.get('sensitive')):
                    autopilot.stop('manual_required')
                    raise TaskStateError('autopilot_manual_required')
                needs_approval = False
                on_trust = None
                allow_external_reapproval = False
                approval_preview = None
            external = fields.get("kind") == EXTERNAL_KIND
            confidential = fields.get("kind") == SECRET_KIND or external
            if approval_preview is not None:
                if (not external or type(approval_preview) is not dict
                        or set(approval_preview) != {"text", "truncated", "warning"}
                        or not isinstance(approval_preview["text"], str)
                        or len(approval_preview["text"]) > 4000
                        or type(approval_preview["truncated"]) is not bool
                        or not isinstance(approval_preview["warning"], str)
                        or len(approval_preview["warning"]) > 300):
                    raise TaskStateError("Nieprawidłowy pamięciowy podgląd zgody.")
            if (type(allow_external_reapproval) is not bool or
                    allow_external_reapproval and (not external or needs_approval is not False)):
                raise TaskStateError("Powrót do zgody dotyczy tylko autoryzowanego zewnętrznego MCP.")
            if external and (fields.get("sensitive") is not True
                             or fields.get("offer_trust", False) is not False
                             or on_trust is not None):
                raise TaskStateError("Zewnętrzne MCP wymaga flagi sensitive i braku zaufania w oknie zgody.")
            if confidential and not external and (needs_approval is not True or fields.get("sensitive") is not True
                                 or fields.get("offer_trust", False) is not False
                                 or on_trust is not None):
                raise TaskStateError("Ujawnienie wymaga panelu, flagi sensitive i braku zaufania.")
            pending = (len(self._store.list(TaskStatus.AWAITING_APPROVAL, self._max_queued))
                       + len(self._store.list(TaskStatus.QUEUED, self._max_queued)))
            if pending >= self._max_queued:
                raise QueueFullError(f"Kolejka pełna ({self._max_queued} zadań oczekuje).")
            auto_start = needs_approval and _worker_start is not None and self._auto_approve_worker_starts
            auto_edit = (needs_approval and self._auto_approve_edits
                         and (_worker_auth is None or fields.get("kind") == "file_write")
                         and _eligible_for_edit_auto_approval(fields))
            if auto_start or auto_edit:
                fields = dict(fields, decision="auto_allow", decided_at=now_iso())
                needs_approval = False
            elif _worker_auth is not None:
                # Zachowaj oznaczenie i zasady dotychczasowych ręcznych zgód workera.
                fields = dict(fields, sensitive=True)
            status = TaskStatus.AWAITING_APPROVAL if needs_approval else TaskStatus.QUEUED
            # No executor/context/queue entry exists until association succeeds.
            # Separate SQLite stores: on partial failure keep a safe terminal
            # record if possible; never schedule even if cleanup also fails.
            task = None
            guard = (self._sessions.task_submission() if self._sessions is not None and not session_independent
                     else nullcontext(None))
            try:
                with guard as associate:
                    if _worker_auth is None:
                        task = self._store.create(**dict(fields), status=status)
                    else:
                        token, start_task_id = _worker_auth

                        def save(origin):
                            if origin.start_task_id != start_task_id or origin.research_scope is not None:
                                return None
                            return self._store.create(
                                **fields, status=status,
                                origin={'job_id': origin.job_id, 'worker_label': origin.worker_label},
                            )

                        with self._sessions.worker_start_admission(start_task_id) as worker_scope:
                            task = self._worker_queue_start.registry.submit_authenticated(
                                token, scope=worker_scope, submit=save,
                            )
                        if task is None:
                            raise TaskStateError('Nieprawidłowe poświadczenie workera.')
                    if associate is not None:
                        associate(task.id)
                    if ticket is not None:
                        autopilot.associate(ticket, task.id)
            except Exception:
                if task is not None:
                    try:
                        self._store.update(task.id, status=TaskStatus.FAILED,
                                           finished_at=now_iso(),
                                           error="Nie zapisano przypisania zadania do sesji.")
                    except Exception:
                        logger.error("Nie udało się zakończyć nieprzypisanego zadania %s", task.id)
                if self._sessions is None:
                    raise
                raise TaskStateError("Sesja wstrzymana lub przypisanie zadania niedostępne.") from None
            start_decision = "auto_allow" if auto_start else ""
            self._ctx[task.id] = _Ctx(executor=executor, verify=verify, on_trust=on_trust,
                                      worker_request=_worker_start, decision=start_decision,
                                      original_decision=start_decision,
                                      confidential=confidential, external=external,
                                      authorized=external and not needs_approval,
                                      allow_external_reapproval=allow_external_reapproval,
                                      approval_preview=copy.deepcopy(approval_preview),
                                      autopilot_ticket=ticket, maintenance=maintenance,
                                      session_independent=session_independent)
            if ticket is not None:
                scope.submitted = True
            self._ensure_workers()
            if not needs_approval:
                self._queue.put(task.id)
            self._cond.notify_all()
        if needs_approval:
            self._approval.request(task)
        return task

    def get(self, task_id: int) -> Optional[Task]:
        return self._store.get(task_id)

    def get_worker_result(self, task: Task, *, include_report: bool) -> dict:
        """Read artifacts outside queue/session locks, with admission at both ends."""
        denied = {'state': 'denied'}
        if self._sessions is None or task.kind != 'worker_start':
            return denied
        try:
            with self._cond, self._sessions.worker_start_admission(task.id) as scope:
                if self._stopped:
                    return denied
                job_id = self._worker_job_ids.get(task.id) if task.status == TaskStatus.DONE else None
                if job_id is None:
                    return {
                        'confirmation': 'unconfirmed' if task.is_terminal else 'pending',
                        'job': {'state': 'unavailable'}, 'report': {'state': 'unavailable'},
                    }
                artifacts = self._worker_queue_start.artifacts
                if artifacts is None:
                    return {
                        'confirmation': 'confirmed', 'job': {'state': 'not_configured'},
                        'report': {'state': 'not_configured'},
                    }

            job, report = artifacts.read(job_id, include_report=include_report)

            with self._cond, self._sessions.worker_start_admission(task.id) as current_scope:
                if (not self._stopped and current_scope == scope
                        and self._worker_job_ids.get(task.id) == job_id):
                    return {'confirmation': 'confirmed', 'job': job, 'report': report}
        except SessionBlocked:
            pass
        return denied

    def get_worker_write_status(self, token, *, start_task_id: int, task_id: int) -> Optional[TaskStatus]:
        """Return a status only while both task links and worker credentials are current."""
        integration = self._worker_queue_start
        if (integration is None or not integration.enabled or self._sessions is None
                or type(task_id) is not int or not 0 < task_id <= 2**63 - 1):
            return None
        with self._cond:
            task = self._store.get(task_id)
            if self._stopped or task is None or task.kind != 'file_write' or not task.origin:
                return None
            if task.origin.get('kind') != 'worker':
                return None
            try:
                with self._sessions.worker_start_admission(start_task_id) as scope:
                    if self._sessions.admit_dispatch(task_id) != scope:
                        return None
                    origin = integration.registry.authenticate_root(
                        token, scope=scope, root_alias=task.payload.get('root'),
                    )
                    if (origin is not None and origin.research_scope is None and origin.start_task_id == start_task_id
                            and origin.job_id == task.origin.get('job_id')):
                        return task.status
            except SessionBlocked:
                return None
        return None

    def admit_worker_research_result(self, token, origin) -> bool:
        """Order publication against session pause, shutdown and credential revocation."""
        integration = self._worker_queue_start
        if (integration is None or not integration.enabled or self._sessions is None
                or origin.research_scope is None):
            return False
        with self._cond:
            if self._stopped:
                return False
            try:
                with self._sessions.worker_start_admission(origin.start_task_id) as scope:
                    return integration.registry.authenticate(token, scope=scope) == origin
            except SessionBlocked:
                return False

    def external_approval_granted(self, cancel_event: threading.Event) -> bool:
        """Internal adapter query: exact executor event and persisted user consent.

        Does not grant consent or trust. False for auto-authorized tasks/secrets.
        Callback takes no profile lock while the manager lock is held.
        """
        with self._cond:
            if self._stopped or cancel_event.is_set():
                return False
            for task_id, ctx in self._ctx.items():
                if ctx.cancel_event is cancel_event and ctx.external:
                    task = self._store.get(task_id)
                    return bool(task is not None and task.status == TaskStatus.RUNNING
                                and self._confidential_ok(task, ctx)
                                and task.decision == "allow" and ctx.decision == "allow")
            return False

    def admit_external_dispatch(self, event: threading.Event) -> ExternalDispatchTicket:
        """Internal persistent adapter only: exact live event/owner/consent.

        No token allocation, trust callback, I/O or consent mutation here.
        A returned snapshot alone cannot authorize a later business call.
        """
        with self._cond:
            if self._stopped or self._sessions is None or event.is_set():
                raise TaskStateError('External dispatch unavailable.')
            for task_id, ctx in self._ctx.items():
                if ctx.cancel_event is not event:
                    continue
                task = self._store.get(task_id)
                if (not ctx.external or ctx.session_independent or task is None
                        or task.kind != EXTERNAL_KIND or task.status != TaskStatus.RUNNING
                        or not self._confidential_ok(task, ctx)):
                    raise TaskStateError('External executor is not current.')
                if task.decision == 'allow' and ctx.decision == 'allow':
                    consent = 'approved'
                elif ctx.authorized and not task.decision and not ctx.decision:
                    consent = 'authorized'
                else:
                    raise TaskStateError('External consent is not current.')
                owner = self._sessions.admit_dispatch(task_id)
                return ExternalDispatchTicket(task_id, owner, consent)
            raise TaskStateError('External executor is not current.')

    def get_approval_preview(self, task_id: int) -> Optional[Dict[str, Any]]:
        """Authenticated PANEL ONLY: detached RAM preview for pending external task.

        Never attach to Task, list_tasks, MCP get_task or telemetry. Terminal tasks,
        shutdown, user decision and restart cannot expose the preview.
        """
        with self._cond:
            task = self._store.get(task_id)
            ctx = self._ctx.get(task_id)
            if (self._stopped or task is None or ctx is None or not ctx.external
                    or task.status != TaskStatus.AWAITING_APPROVAL):
                return None
            return copy.deepcopy(ctx.approval_preview)

    @staticmethod
    def _secret_allowed(task: Optional[Task]) -> bool:
        return bool(task is not None and task.kind == SECRET_KIND and task.sensitive
                    and not task.offer_trust and task.decision == "allow")

    def get_volatile_result(self, task_id: int) -> Dict[str, Any]:
        """Osobny kanał dla MCP get_task; Task/panel/list/wait/cancel bez sekretu.

        Callback dostępu działa poza _cond i lockiem magazynu. Ponowna kontrola
        menedżera po pobraniu uniemożliwia zwrot po zakończonym shutdown.
        """
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
            return {"state": "unavailable"}
        try:
            with self._cond:
                task = self._store.get(task_id)
                if self._stopped or not self._secret_allowed(task) or task.status != TaskStatus.DONE:
                    return {"state": "unavailable"}
            result = self._volatile.get(task_id)
            with self._cond:
                task = self._store.get(task_id)
                if self._stopped or not self._secret_allowed(task) or task.status != TaskStatus.DONE:
                    self._volatile.discard(task_id)
                    return {"state": "unavailable"}
                return result
        except Exception:
            self._volatile.discard(task_id)
            return {"state": "unavailable"}

    @staticmethod
    def _external_allowed(task: Optional[Task]) -> bool:
        return bool(task is not None and task.kind == EXTERNAL_KIND and task.sensitive
                    and not task.offer_trust)

    def get_external_result(self, task_id: int) -> Dict[str, Any]:
        """Osobny kanał wyniku zewnętrznego MCP (M3); nie zmienia kontraktu secret_result.

        Tylko dla zadań rodzaju external_mcp w stanie DONE. Stan available/unavailable/denied,
        bez konsumowania i bez przedłużania TTL. Callback dostępu działa poza _cond.
        """
        if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
            return {"state": "unavailable"}
        try:
            with self._cond:
                task = self._store.get(task_id)
                if (self._stopped or not self._external_allowed(task)
                        or task.status != TaskStatus.DONE):
                    return {"state": "unavailable"}
            result = self._volatile.get(task_id)
            with self._cond:
                task = self._store.get(task_id)
                if (self._stopped or not self._external_allowed(task)
                        or task.status != TaskStatus.DONE):
                    self._volatile.discard(task_id)
                    return {"state": "unavailable"}
                return result
        except Exception:
            self._volatile.discard(task_id)
            return {"state": "unavailable"}

    def list(self, status: Optional[TaskStatus] = None, limit: int = 20):
        return self._store.list(status=status, limit=limit)

    def wait(self, task_id: int, seconds: float) -> Task:
        """Czeka (maks. max_wait_s) na stan terminalny; zwraca aktualne zadanie."""
        seconds = max(0.0, min(float(seconds), self._max_wait_s))
        deadline = time.monotonic() + seconds
        with self._cond:
            while True:
                task = self._require(task_id)
                if task.is_terminal:
                    return task
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return task
                self._cond.wait(remaining)

    def resolve_approval(self, task_id: int, decision: str) -> Task:
        if decision not in VALID_DECISIONS:
            raise ValueError(f"Nieznana decyzja '{decision}'.")
        with self._cond:
            task = self._require(task_id)
            if task.status != TaskStatus.AWAITING_APPROVAL:
                raise TaskStateError(
                    f"Zadanie {task_id} nie oczekuje na zatwierdzenie (status: {task.status.value}).")
            ctx = self._ctx.get(task_id)
            if decision in ("allow", "trust"):
                original_decision = decision
                if decision == "trust" and (not task.offer_trust or task.sensitive):
                    decision = "allow"
                task = self._store.update(
                    task_id, status=TaskStatus.QUEUED, decision=decision, decided_at=now_iso())
                if ctx is not None:
                    ctx.decision = decision
                    ctx.original_decision = original_decision
                self._queue.put(task_id)
            else:
                error = "Brak odpowiedzi użytkownika w czasie oczekiwania." \
                    if decision == "timeout" else "Odrzucone przez użytkownika."
                task = self._store.update(
                    task_id, status=TaskStatus.REJECTED, decision=decision,
                    decided_at=now_iso(), finished_at=now_iso(), error=error)
                self._discard_context(task_id)
            self._cond.notify_all()
            return task

    def _resume_candidates(self, links, expected_revision):
        """Shared preflight under manager/controller locks; no effects."""
        candidates = []
        for link in links:
            task = self._store.get(link.task_id)
            if task is None or task.is_terminal:
                continue
            if task.status == TaskStatus.RUNNING:
                raise TaskStateError('Running task prevents resume.')
            if task.status not in (TaskStatus.AWAITING_APPROVAL, TaskStatus.QUEUED):
                raise TaskStateError('Unexpected pending task state.')
            if link.session_revision >= expected_revision:
                raise TaskStateError('Task generation is not old.')
            candidates.append(task.id)
        return candidates

    def end_session(self, sid, revision):
        """Authenticated panel only. Drain started actions; discard all pending work."""
        session_id(sid)
        with self._cond:
            if self._stopped or self._sessions is None:
                raise TaskStateError('Session coordination unavailable.')
            with self._sessions._lock:
                self._sessions.request_end_internal(sid, revision)
                self._worker_job_ids.clear()
                try:
                    for link in self._sessions._store.list_task_links(sid):
                        task = self._store.get(link.task_id)
                        if task is not None and task.status in (
                                TaskStatus.AWAITING_APPROVAL, TaskStatus.QUEUED):
                            self._store.update(task.id, status=TaskStatus.CANCELLED,
                                finished_at=now_iso(), error='Anulowano przy zakończeniu sesji.')
                            self._discard_context(task.id)
                            self._volatile.discard(task.id)
                    self._sessions._end_ready = True
                    self._sessions.finish_end_internal()
                    return self._sessions.snapshot()
                finally:
                    self._cond.notify_all()

    def session_resume_preview(self, panel_session_id, expected_revision):
        """Panel read: exact selection/revision and complete pending-task count.

        No normalization, cancellation, RAM preparation or executor dispatch.
        The response is only a snapshot; preparation must recheck it.
        """
        session_id(panel_session_id)
        with self._cond:
            if self._stopped or self._sessions is None:
                raise TaskStateError('Resume coordination unavailable.')
            with self._sessions.resume_coordination(
                    '', expected_revision,
                    expected_session_id=panel_session_id) as links:
                count = len(self._resume_candidates(links, expected_revision))
                state = self._sessions.snapshot()
                return {'session_id': panel_session_id, 'revision': expected_revision,
                        'cancel_count': count,
                        'resume_recovery_required': state.get('resume_recovery_required', False)}

    def prepare_session_resume(self, supplement, expected_revision, *, panel_session_id=None,
                               expected_cancel_count=None):
        """Internal panel coordinator; never expose as a model tool.

        Manager -> controller -> stores. No running task cancellation, retries,
        executor dispatch or transaction across the two databases. A partial
        failure leaves the gate closed and reports confirmed cancellations.
        """
        if panel_session_id is not None:
            session_id(panel_session_id)
            if type(expected_cancel_count) is not int or expected_cancel_count < 0:
                raise ValueError('Expected a nonnegative cancellation count.')
        elif expected_cancel_count is not None:
            raise ValueError('Cancellation count requires a panel session identifier.')
        with self._cond:
            if self._stopped or self._sessions is None:
                raise TaskStateError('Resume coordination unavailable.')
            cancelled = 0
            with self._sessions.resume_coordination(
                    supplement, expected_revision,
                    expected_session_id=panel_session_id) as links:
                try:
                    candidates = self._resume_candidates(links, expected_revision)
                except Exception:
                    raise TaskResumeError(cancelled) from None
                if expected_cancel_count is not None and len(candidates) != expected_cancel_count:
                    raise SessionConflict('Pending task count changed.')
                try:
                    # Preflight has ruled out running/unexpected task rows.
                    # An uncertain ACTIVE commit is not authorization; only this
                    # explicit coordinated path restores PAUSED metadata.
                    preparation_revision = self._sessions.normalize_resume_internal(expected_revision)
                    for task_id in candidates:
                        # No worker/approval can change this status under _cond.
                        self._store.update(task_id, status=TaskStatus.CANCELLED,
                                           finished_at=now_iso(), error='Anulowano przy wznowieniu sesji.')
                        cancelled += 1
                        self._discard_context(task_id)
                        self._volatile.discard(task_id)
                    prepared = self._sessions.prepare_resume_internal(
                        supplement, preparation_revision)
                    return {**prepared, 'cancelled_count': cancelled}
                except Exception:
                    raise TaskResumeError(cancelled) from None
                finally:
                    self._cond.notify_all()

    def cancel(self, task_id: int) -> Task:
        with self._cond:
            task = self._require(task_id)
            if task.is_terminal:
                return task
            if task.status in (TaskStatus.AWAITING_APPROVAL, TaskStatus.QUEUED):
                task = self._store.update(
                    task_id, status=TaskStatus.CANCELLED, finished_at=now_iso(),
                    error="Anulowano.")
                self._discard_context(task_id)
                self._cond.notify_all()
                return task
            ctx = self._ctx.get(task_id)
            if ctx is not None:
                ctx.cancel_event.set()
            deadline = time.monotonic() + CANCEL_FINALIZE_WAIT_S
            while True:
                task = self._require(task_id)
                remaining = deadline - time.monotonic()
                if task.is_terminal or remaining <= 0:
                    return task
                self._cond.wait(remaining)

    def shutdown(self) -> None:
        """Zatrzymuje workery (zadania w toku nie są ubijane; po restarcie -> interrupted)."""
        with self._cond:
            if self._stopped:
                return
            self._stopped = True
            self._worker_job_ids.clear()
            if self._sessions is not None:
                self._sessions.stop_admissions()
            autopilot = getattr(self._sessions, '_autopilot', None)
            if autopilot is not None and autopilot.engaged:
                try:
                    autopilot.stop('shutdown')
                except Exception:
                    logger.error('Nie udało się zapisać zamknięcia autopilota; bramka pozostaje zamknięta.')
                for task_id, ctx in list(self._ctx.items()):
                    if ctx.autopilot_ticket is not None and ctx.autopilot_ticket.phase == 'reserved':
                        try:
                            self._discard_context(task_id)
                        except Exception:
                            logger.error('Nie udało się rozliczyć rezerwacji przy zamknięciu autopilota.')
            for _ in self._workers:
                self._queue.put(None)
            self._cond.notify_all()
        # _stopped blokuje nowe publikacje/pobrania; join bez _cond.
        self._volatile.close()

    # --- wnętrze ---
    def _require(self, task_id: int) -> Task:
        task = self._store.get(task_id)
        if task is None:
            raise TaskNotFoundError(f"Brak zadania {task_id}")
        return task

    def _ensure_workers(self) -> None:
        while len(self._workers) < self._max_parallel:
            th = threading.Thread(target=self._worker_loop, daemon=True,
                                  name=f"task-worker-{len(self._workers) + 1}")
            self._workers.append(th)
            th.start()

    def _worker_loop(self) -> None:
        while True:
            task_id = self._queue.get()
            if task_id is None:
                return
            try:
                self._run(task_id)
            except Exception:
                with self._cond:
                    ctx = self._ctx.get(task_id)
                    confidential = ctx is None or ctx.confidential
                if confidential:
                    self._volatile.discard(task_id)
                    # Bez tracebacku: wyjątek może zawierać poufną treść.
                    logger.error("Błąd finalizacji poufnego zadania %s", task_id)
                else:
                    logger.exception("Błąd wewnętrzny przy zadaniu %s", task_id)
                try:
                    self._finish(task_id, TaskStatus.FAILED, error="Błąd wewnętrzny menedżera zadań.")
                except Exception:
                    if confidential:
                        logger.error("Nie udało się zakończyć poufnego zadania %s", task_id)
                    else:
                        logger.exception("Nie udało się zakończyć zadania %s", task_id)

    def _run(self, task_id: int) -> None:
        with self._cond:
            task = self._store.get(task_id)
            ctx = self._ctx.get(task_id)
            if (self._sessions is not None and self._stopped
                    or task is None or ctx is None or task.status != TaskStatus.QUEUED):
                return  # np. anulowane w kolejce
            token = None
            autopilot = getattr(self._sessions, '_autopilot', None)
            if autopilot is not None and autopilot.engaged and ctx.autopilot_ticket is None and not ctx.maintenance:
                autopilot.stop('manual_required')
                self._store.update(task_id, status=TaskStatus.CANCELLED,
                                   finished_at=now_iso(), error='autopilot_manual_required')
                self._discard_context(task_id)
                return
            if self._sessions is not None and not ctx.session_independent:
                try:
                    token = self._sessions.begin_task(task_id)
                except StaleSessionTask:
                    self._store.update(task_id, status=TaskStatus.CANCELLED,
                                       finished_at=now_iso(), error='Nieaktualny przebieg sesji.')
                    self._discard_context(task_id)
                    self._volatile.discard(task_id)
                    self._cond.notify_all()
                    return
                except SessionBlocked:
                    # Preserve status, consent, ctx and queue-limit accounting.
                    # Consume this queue entry; no retry loop or parked worker.
                    self._cond.notify_all()
                    return
            try:
                self._store.update(task_id, status=TaskStatus.RUNNING, started_at=now_iso())
            except Exception:
                self._release_session_token(token)
                if ctx.autopilot_ticket is not None:
                    autopilot.stop('storage_error', uncertain=True)
                    self._discard_context(task_id)
                raise
            self._cond.notify_all()

        try:
            if task.kind == 'worker_start':
                self._execute_worker_start(task_id, task, ctx)
            elif ctx.autopilot_ticket is None:
                self._execute_task(task_id, task, ctx)
            else:
                self._execute_autopilot(task_id, task, ctx)
        finally:
            # Also covers verify failure, executor error, timeout/cancel,
            # confidential publication and return-to-approval transitions.
            self._release_session_token(token)

    def _execute_worker_start(self, task_id, task, ctx):
        integration = self._worker_queue_start
        error = 'Start workera niedopuszczony.'
        receive_confirmation = None
        try:
            source = integration.prepare() if integration is not None else None
            issued = None
            if (source is not None and self._sessions is not None
                    and not ctx.session_independent and ctx.autopilot_ticket is None):
                with self._cond:
                    if not self._stopped and not ctx.cancel_event.is_set():
                        with self._sessions.worker_start_admission(task_id) as scope:
                            if ctx.worker_request is not None:
                                request, roots = ctx.worker_request
                                request.resolve_workdir(roots)
                            issued = integration.issue(task=task, ctx=ctx, scope=scope, source=source)
            if issued is not None:
                dispatched = False
                try:
                    with self._cond:
                        if not self._stopped and not ctx.cancel_event.is_set():
                            with self._sessions.worker_start_admission(task_id) as current_scope:
                                if current_scope == scope:
                                    # Wyłącznie szybkie zlecenie startu, bez oczekiwania na proces.
                                    launch_fields = {}
                                    if ctx.worker_request is not None:
                                        request, roots = ctx.worker_request
                                        launch_fields = {'workdir': request.resolve_workdir(roots),
                                                         'brief': request.brief,
                                                         'model': request.variant.launcher_model}
                                    started, receive_confirmation = integration.dispatch(source, issued, **launch_fields)
                                    error = '' if started else 'Nie udało się uruchomić workera.'
                                    dispatched = True
                finally:
                    if not dispatched:
                        integration.registry.revoke(issued.job_id)
        except (SessionBlocked, StaleSessionTask):
            pass
        except Exception:
            # Poświadczenia i szczegóły środowiska nie należą do wyniku zadania.
            error = 'Nie udało się uruchomić workera.'

        job_id = None
        if receive_confirmation is not None:
            try:
                job_id = receive_confirmation()
            except Exception:
                # Launcher mógł już wystartować. Odrzuć tylko potwierdzenie.
                pass

        with self._cond:
            self._finish(task_id, TaskStatus.FAILED if error else TaskStatus.DONE,
                         error=error, exit_code=1 if error else 0)
            if job_id is not None and not error and not self._stopped:
                try:
                    with self._sessions.worker_start_admission(task_id) as current_scope:
                        if current_scope == scope:
                            self._worker_job_ids[task_id] = job_id
                except SessionBlocked:
                    pass

    def _execute_autopilot(self, task_id, task, ctx):
        from autopilot.context import CURRENT
        from autopilot.adapters.files import WRITES
        from autopilot.controller import AutopilotBlocked
        runtime = self._sessions._autopilot.runtime
        scope = runtime.task_invocation(ctx.autopilot_ticket)
        marker = CURRENT.set(scope)
        failed = False
        try:
            if scope.ticket.tool in WRITES:
                # Admission occurs inside the transaction before local mutation.
                self._execute_task(task_id, task, ctx)
            else:
                with runtime.effect(scope.ticket, cancel_event=ctx.cancel_event):
                    self._execute_task(task_id, task, ctx)
        except Exception:
            failed = True
            try:
                self._finish(task_id, TaskStatus.FAILED, error='autopilot_execution_blocked')
            except Exception:
                pass
            runtime.controller.stop('recovery_required' if scope.ticket.phase == 'started' else 'session_blocked',
                                    uncertain=scope.ticket.phase == 'started')
        finally:
            CURRENT.reset(marker)
            try:
                current = self._store.get(task_id)
                uncertain = (scope.ticket.phase == 'started' and (scope.uncertain or failed or current is None
                    or scope.dispatched and current.status != TaskStatus.DONE
                    or current.status in {TaskStatus.TIMED_OUT, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED}
                    or ctx.safe_error is not None and 'uncertain' in ctx.safe_error))
                outcome_failed = failed or current is None or current.status != TaskStatus.DONE
                # Close admission BEFORE returning the running budget slot.
                # Otherwise another admitted waiter can win the gap between
                # finish() and stop(), even though this attempt has failed.
                if uncertain or outcome_failed and not runtime.controller.snapshot()['execution_blocked']:
                    runtime.controller.stop('recovery_required' if uncertain else 'failed', uncertain=uncertain)
                runtime.complete(scope, uncertain=uncertain,
                                 failed=outcome_failed)
            except Exception:
                runtime.controller.stop('storage_error', uncertain=True)
            with self._cond:
                self._cond.notify_all()

    def _discard_context(self, task_id):
        """Manager lock held. Release only an unstarted delegation reservation."""
        ctx = self._ctx.pop(task_id, None)
        if ctx is not None and ctx.autopilot_ticket is not None and ctx.autopilot_ticket.phase == 'reserved':
            self._sessions._autopilot.release(ctx.autopilot_ticket)
        return ctx

    def _release_session_token(self, token) -> None:
        if token is not None:
            try:
                self._sessions.finish_action(token)
            except Exception:
                # Do not overwrite a completed task/result or leak exception
                # details. Controller stays blocked; panel can retry finalization.
                logger.error("Nie udało się domknąć stanu pauzy sesji.")

    def _execute_task(self, task_id: int, task: Task, ctx: _Ctx) -> None:
        started = time.monotonic()
        try:
            if ctx.confidential:
                if not self._confidential_ok(task, ctx):
                    self._finish(task_id, TaskStatus.FAILED, error=self._confidential_error(ctx))
                    return
                if self._stopped or ctx.cancel_event.is_set():
                    self._finish_secret(task_id, ctx, None, started)
                    return
            if ctx.verify is not None:
                problem = ctx.verify()
                if problem:
                    self._finish(task_id, TaskStatus.FAILED,
                                 error=self._confidential_error(ctx, problem) if ctx.confidential else problem)
                    return
            if ctx.decision == "trust" and ctx.on_trust is not None:
                ctx.on_trust()
            result = ctx.executor(ctx.cancel_event)
        except Exception as exc:
            if ctx.autopilot_ticket is not None:
                # Do not let an adapter exception enter the legacy traceback or
                # Task.error path. Results retain their existing separate channel.
                from autopilot.context import mark_uncertain
                if type(exc) is ExternalApprovalRequired:
                    self._sessions._autopilot.stop('limiter')
                elif not ctx.external and ctx.autopilot_ticket.phase == 'started':
                    mark_uncertain()
                self._finish(task_id, TaskStatus.FAILED, error='autopilot_executor_failed')
                return
            if type(exc) is ExternalApprovalRequired and self._return_external_to_approval(task_id, ctx):
                return
            if ctx.external:
                # Tylko jawny atrybut safe_error adaptera; treść wyjątku nigdy nie trafia do zadania.
                ctx.safe_error = getattr(exc, "safe_error", None)
                ctx.persistent_uncertain = type(exc) is PersistentCallUncertain
            if ctx.confidential:
                self._finish_secret(task_id, ctx, None, started)
            else:
                logger.exception("Wyjątek w zadaniu %s", task_id)
                self._finish(task_id, TaskStatus.FAILED, error=f"Wyjątek: {exc}")
            return

        if isinstance(result, VolatileResult):
            ctx.confidential = True  # obejmuje także błąd wyniku z niewłaściwego kind
            self._finish_secret(task_id, ctx, result, started)
            return
        if ctx.confidential:
            # Słownik błędu może zawierać surowe stdout/error; niczego nie utrwalamy.
            cancelled = type(result) is dict and result.get("cancelled") is True
            if cancelled:
                ctx.cancel_event.set()
            self._finish_secret(task_id, ctx, None, started)
            return

        fields: Dict[str, Any] = {
            "exit_code": result.get("exit_code"),
            "stdout": result.get("stdout", ""),
            "stderr": result.get("stderr", ""),
            "stdout_truncated": bool(result.get("stdout_truncated", False)),
            "stderr_truncated": bool(result.get("stderr_truncated", False)),
            "duration_s": result.get("duration_s"),
        }
        if result.get("cancelled"):
            status, error = TaskStatus.CANCELLED, "Anulowano."
        elif not result.get("started", True):
            status, error = TaskStatus.FAILED, result.get("error", "Proces nie wystartował.")
        elif result.get("timed_out"):
            status, error = TaskStatus.TIMED_OUT, f"Przekroczono timeout {task.timeout} s."
        elif result.get("exit_code") == 0:
            status, error = TaskStatus.DONE, ""
        else:
            status, error = TaskStatus.FAILED, f"Kod wyjścia {result.get('exit_code')}."
        if status in (TaskStatus.CANCELLED, TaskStatus.TIMED_OUT):
            fields["exit_code"] = None  # kod ubitego przez nas procesu nie ma znaczenia
        self._finish(task_id, status, error=error, **fields)

    def _return_external_to_approval(self, task_id: int, ctx: _Ctx) -> bool:
        """One opt-in transition before dispatch; same task, no automatic retry."""
        with self._cond:
            task = self._store.get(task_id)
            if (self._stopped or ctx.cancel_event.is_set() or task is None
                    or task.status != TaskStatus.RUNNING or task.kind != EXTERNAL_KIND
                    or not self._confidential_ok(task, ctx)
                    or not ctx.allow_external_reapproval or ctx.reapproval_used
                    or not ctx.authorized or ctx.decision or task.decision):
                return False
            pending = (len(self._store.list(TaskStatus.AWAITING_APPROVAL, self._max_queued))
                       + len(self._store.list(TaskStatus.QUEUED, self._max_queued)))
            if pending >= self._max_queued:
                return False
            task = self._store.update(
                task_id, status=TaskStatus.AWAITING_APPROVAL, started_at=None,
                finished_at=None, decision="", decided_at=None, error="",
                approval_reason="Zewnętrzne MCP: limit zaufanych wywołań; wymagana zgoda użytkownika.")
            ctx.authorized = False
            ctx.reapproval_used = True
            ctx.safe_error = None
            self._cond.notify_all()
        # Notifier outside lock, also for synchronous test UI.
        self._approval.request(task)
        return True

    @staticmethod
    def _confidential_ok(task: Optional[Task], ctx: _Ctx) -> bool:
        if task is None or not task.sensitive or task.offer_trust:
            return False
        if task.kind == SECRET_KIND:
            return task.decision == "allow" and ctx.decision == "allow"
        if task.kind == EXTERNAL_KIND:
            return ctx.external and (ctx.decision == "allow" or ctx.authorized)
        return False

    @staticmethod
    def _confidential_error(ctx: _Ctx, safe: Optional[str] = None) -> str:
        if not ctx.external:
            return SECRET_ERROR
        candidate = safe if safe is not None else ctx.safe_error
        if (isinstance(candidate, str) and 0 < len(candidate) <= MAX_SAFE_ERROR_CHARS
                and candidate.isprintable()):
            return candidate
        return EXTERNAL_ERROR

    @staticmethod
    def _summary(ctx: _Ctx) -> str:
        return EXTERNAL_SUMMARY if ctx.external else SECRET_SUMMARY

    def _finish_secret(self, task_id: int, ctx: _Ctx,
                       result: Optional[VolatileResult], started: float) -> None:
        """Finalizacja bez surowych pól executora i bez tekstu wyjątku.

        Kolejność: _cond -> magazyn -> SQLite. Lock magazynu obejmuje zapis
        DONE i aktywację; get nie widzi częściowo opublikowanego wyniku.
        """
        with self._cond:
            with self._volatile._lock:
                token = None
                try:
                    task = self._store.get(task_id)
                    if task is None or task.status != TaskStatus.RUNNING:
                        self._volatile.discard(task_id)
                        return
                    fields = dict(exit_code=None, stdout="", stderr="",
                                  stdout_truncated=False, stderr_truncated=False,
                                  duration_s=round(time.monotonic() - started, 3))
                    if ctx.cancel_event.is_set():
                        status = TaskStatus.CANCELLED
                        error = ctx.safe_error if ctx.persistent_uncertain else "Anulowano."
                    elif self._stopped:
                        status = TaskStatus.FAILED
                        error = (ctx.safe_error if ctx.persistent_uncertain else
                                 "Serwer zatrzymany; wynik ujawnienia odrzucono.")
                    elif not self._confidential_ok(task, ctx) or result is None:
                        status, error = TaskStatus.FAILED, self._confidential_error(ctx)
                    else:
                        token = self._volatile.reserve(task_id, result)
                        status, error = TaskStatus.DONE, ""
                        fields.update(exit_code=0, stdout=self._summary(ctx))
                    self._store.update(task_id, status=status, finished_at=now_iso(),
                                       error=error, **fields)
                    if token is not None:
                        self._volatile.activate(task_id, token)
                except Exception:
                    self._volatile.discard(task_id, token)
                    # Nawet błąd magazynu/SQLite/clock nie trafia do tracebacku.
                    try:
                        self._store.update(task_id, status=TaskStatus.FAILED,
                                           finished_at=now_iso(), error=self._confidential_error(ctx),
                                           exit_code=None, stdout="", stderr="",
                                           stdout_truncated=False, stderr_truncated=False)
                    except Exception:
                        logger.error("Nie udało się utrwalić błędu poufnego zadania %s", task_id)
                finally:
                    self._ctx.pop(task_id, None)
                    self._cond.notify_all()

    def _finish(self, task_id: int, status: TaskStatus, error: str = "", **fields: Any) -> None:
        with self._cond:
            self._store.update(task_id, status=status, finished_at=now_iso(), error=error, **fields)
            self._ctx.pop(task_id, None)
            self._cond.notify_all()

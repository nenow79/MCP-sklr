"""Restricted MCP app for authenticated worker file proposals and their status."""
from contextvars import ContextVar

from fastmcp import FastMCP
from pydantic import StrictInt
from starlette.middleware import Middleware

from server.edit_tools import create_file_impl
from server.worker_endpoint import mount_worker_endpoint
from tasks.manager import TaskStateError
from tasks.session_controller import SessionBlocked, StaleSessionTask


class _WorkerSubmission:
    def __init__(self, manager, token, start_id, root):
        self._manager = manager
        self._token = token
        self._start_id = start_id
        self._root = root

    def submit(self, fields, executor, *, needs_approval, verify):
        if needs_approval is not True or fields['payload']['root'] != self._root:
            raise TaskStateError('Zapis poza zatwierdzonym folderem workera.')
        return self._manager.submit_worker_task(self._token, start_task_id=self._start_id,
                                                fields=fields, executor=executor, verify=verify)

    def get(self, task_id):
        return self._manager.get(task_id)


def attach_worker_mcp(normal_app, *, integration, controller, manager, roots,
                      transaction, after_write=None):
    if integration is None or not integration.enabled:
        return normal_app
    registry = integration.registry
    credential = ContextVar('worker_mcp_credential', default=None)
    worker = FastMCP('sklr-worker')

    def authenticate(token, root=None):
        state = controller.snapshot()
        scope = state['session_id']
        if not scope or state['state'] != 'active' or state['execution_blocked']:
            return None
        origin = (registry.authenticate(token, scope=scope) if root is None
                  else registry.authenticate_root(token, scope=scope, root_alias=root))
        if origin is None:
            return None
        try:
            return origin if controller.admit_dispatch(origin.start_task_id) == scope else None
        except (SessionBlocked, StaleSessionTask):
            return None

    @worker.tool
    def create_file(filepath: str, content: str, root: str, overwrite: bool = False,
                    description: str = '') -> dict:
        """Propose a file write in the approved root; requires manual approval."""
        token = credential.get()
        origin = authenticate(token, root)
        if origin is None:
            return {'success': False, 'error': 'Brak dostępu do folderu workera.'}
        submission = _WorkerSubmission(manager, token, origin.start_task_id, root)
        return create_file_impl(roots, submission, transaction, filepath, content,
                                overwrite, root, description, after_write=after_write)

    @worker.tool
    def get_task(task_id: StrictInt) -> dict:
        """Read the status of your own file write. Only done confirms the write."""
        token = credential.get()
        origin = authenticate(token)
        if origin is not None:
            status = manager.get_worker_write_status(token, start_task_id=origin.start_task_id,
                                                     task_id=task_id)
            if status is not None:
                return {'success': True, 'data': {'task_id': task_id, 'status': status.value}}
        return {'success': False, 'error': 'Zadanie zapisu niedostępne dla workera.'}

    def bind_credential(app):
        async def wrapped(scope, receive, send):
            marker = credential.set(scope.get('sklr.worker_token'))
            try:
                await app(scope, receive, send)
            finally:
                credential.reset(marker)
        return wrapped

    app = worker.http_app(path='/worker/mcp', stateless_http=True, json_response=True,
                          middleware=[Middleware(bind_credential)])
    return mount_worker_endpoint(normal_app, app, authenticate=authenticate)

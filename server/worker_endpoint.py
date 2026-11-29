"""Route worker MCP requests without falling back on authentication failure."""

from contextlib import AsyncExitStack, asynccontextmanager


def mount_worker_endpoint(normal_app, worker_app, *, authenticate, research_app=None):
    """Start the normal and worker app lifespans before serving MCP traffic.

    Preserve the normal application's ASGI lifespan state. The worker app
    uses app-local state (including its own FastMCP HTTP session manager).
    """
    normal_lifespan = normal_app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with AsyncExitStack() as stack:
            state = await stack.enter_async_context(normal_lifespan(app))
            await stack.enter_async_context(worker_app.router.lifespan_context(worker_app))
            if research_app is not None:
                await stack.enter_async_context(research_app.router.lifespan_context(research_app))
            yield state

    normal_app.router.lifespan_context = lifespan
    return WorkerEndpointRouter(normal_app, worker_app, authenticate=authenticate, research=research_app)


class WorkerEndpointRouter:
    def __init__(self, normal, worker, *, authenticate, research=None):
        self._normal = normal
        self._worker = worker
        self._research = research
        self._authenticate = authenticate

    async def __call__(self, scope, receive, send):
        if scope.get('path') != '/worker/mcp':
            await self._normal(scope, receive, send)
            return

        if scope['type'] == 'websocket':
            await send({'type': 'websocket.close', 'code': 1008})
            return
        if scope['type'] != 'http':
            raise ValueError('Unsupported worker endpoint scope')

        token = self._bearer_token(scope.get('headers', ()))
        origin = self._authenticate(token) if token is not None else None
        worker = self._research if getattr(origin, 'research_scope', None) is not None else self._worker
        if origin and worker is not None:
            worker_scope = {**scope, 'sklr.worker_token': token}
            await worker(worker_scope, receive, send)
            return

        await send({
            'type': 'http.response.start',
            'status': 401,
            'headers': [(b'www-authenticate', b'Bearer')],
        })
        await send({'type': 'http.response.body', 'body': b''})

    @staticmethod
    def _bearer_token(headers):
        values = [value for name, value in headers if name.lower() == b'authorization']
        if len(values) != 1:
            return None
        parts = values[0].split()
        if len(parts) != 2 or parts[0].lower() != b'bearer':
            return None
        try:
            return parts[1].decode('ascii')
        except UnicodeDecodeError:
            return None

import asyncio
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize('path,credential,status', [
    ('/worker/mcp', None, 401),
    ('/worker/mcp', b'invalid', 401),
    ('/worker/mcp', b'fixture', 204),
    ('/mcp', None, 204),
])
def test_worker_route_fails_closed(path, credential, status):
    from server.worker_endpoint import WorkerEndpointRouter

    messages = []

    async def respond(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 204, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})

    normal = AsyncMock(side_effect=respond)
    worker = AsyncMock(side_effect=respond)
    app = WorkerEndpointRouter(normal, worker, authenticate=lambda token: token == 'fixture')

    async def send(message):
        messages.append(message)

    headers = [] if credential is None else [(b'authorization', b'Bearer ' + credential)]
    scope = {'type': 'http', 'method': 'POST', 'path': path,
             'client': ('127.0.0.1', 12345), 'headers': headers}
    asyncio.run(app(scope, AsyncMock(), send))
    assert [m['status'] for m in messages if m['type'] == 'http.response.start'] == [status]
    assert normal.await_count == int(path == '/mcp')
    assert worker.await_count == int(path == '/worker/mcp' and status == 204)

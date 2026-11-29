from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp import FastMCP
from httpx2 import ASGITransport, AsyncClient

from config_store import ConfigStore
from roots import MODE_RW, Zones
from roots_registry import RootsRegistry
from server.file_transaction import FileTransaction
from server.session_admin import SessionAdmin
from server.worker_mcp import attach_worker_mcp
from server.worker_queue_start import WorkerQueueStart
from server.worker_registry import WorkerRegistry
from server.worker_research_scope import ResearchScope
from server.worker_start_request import prepare_worker_start_request
from state import load_config
from tasks.approval import ApprovalService
from tasks.manager import TaskManager
from tasks.models import TaskStatus
from tasks.session_controller import SessionController
from tasks.session_store import SessionStore
from tasks.store import TaskStore


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
async def research(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    approved = project / 'docs' / 'plan'
    approved.mkdir(parents=True)
    (approved / 'backlog.md').write_text('# Backlog\nDEL-8 — odbiór\nDalsze prace\n', encoding='utf-8')
    sibling = project / 'docs' / 'private'
    sibling.mkdir()
    (sibling / 'backlog.md').write_text('DEL-8 outside-fixture', encoding='utf-8')
    central = tmp_path / 'central'
    central.mkdir()
    config_path = tmp_path / 'config.json'
    config = ConfigStore(load_config(config_path), config_path)
    roots = RootsRegistry(config, zones=Zones(), central_dir=central)
    roots.add(project, MODE_RW, alias='project')

    launcher = tmp_path / 'fixture-launcher.py'
    source = b'# fixture launcher\n'
    launcher.write_bytes(source)
    launch = Mock()
    now = [0.0]
    registry = WorkerRegistry(clock=lambda: now[0])
    integration = WorkerQueueStart(registry, launcher, sha256(source).hexdigest(), launch, 60, enabled=True)
    sessions = SessionStore(tmp_path / 'sessions.db')
    store = TaskStore(tmp_path / 'tasks.db')
    controller = SessionController(sessions)
    session = sessions.create(['project'])
    controller.bind(session.id, session.revision)
    manager = TaskManager(store, ApprovalService(), session_controller=controller,
                          worker_queue_start=integration)
    monkeypatch.setattr(manager, '_ensure_workers', lambda: None)
    admin = SessionAdmin(sessions, controller, roots)
    admin.attach_manager(manager)

    main_mcp = FastMCP('normal-test')
    normal_read = Mock(return_value='main-endpoint-fixture')

    @main_mcp.tool
    def read_file(filepath: str) -> str:
        return normal_read(filepath)

    normal_app = main_mcp.http_app(path='/mcp', stateless_http=True, json_response=True)
    app = attach_worker_mcp(normal_app, integration=integration, controller=controller,
                            manager=manager, roots=roots, transaction=FileTransaction(roots, config.lock))
    try:
        async with (normal_app.router.lifespan_context(normal_app),
                    AsyncClient(transport=ASGITransport(app=app), base_url='http://127.0.0.1') as client):
            yield SimpleNamespace(approved=approved, sibling=sibling, roots=roots, admin=admin,
                                  controller=controller, session=session, manager=manager, store=store,
                                  now=now, launch=launch, client=client, normal_read=normal_read)
    finally:
        manager.shutdown()
        store.close()
        sessions.close()


def prepare(roots, **overrides):
    fields = dict(root_alias='project', brief='Przeczytaj backlog.', mode='research', subpath='docs/plan')
    return prepare_worker_start_request(roots, **(fields | overrides))


def approve(research):
    task = research.manager.submit_worker_start(prepare(research.roots), roots=research.roots)
    research.manager.resolve_approval(task.id, 'allow')
    research.manager._run(task.id)
    assert research.manager.get(task.id).status == TaskStatus.DONE
    research.launch.assert_called_once()
    return research.launch.call_args.kwargs['extra_env']['SKLR_WORKER_TOKEN']


async def rpc(client, token, method, **params):
    headers = {'Accept': 'application/json, text/event-stream'}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    return await client.post('/worker/mcp', headers=headers, json={
        'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params,
    })


async def call(client, token, tool, **arguments):
    return await rpc(client, token, 'tools/call', name=tool, arguments=arguments)


def payload(response):
    assert response.status_code == 200
    return response.json().get('result', {}).get('structuredContent', {})


def allowed(response):
    result = payload(response)
    assert result.get('success') is True, response.text
    return result['data']


def denied(response):
    if response.status_code == 401:
        assert not response.content
        return
    result = payload(response)
    envelope = response.json()
    assert result.get('success') is False or envelope.get('error') or envelope.get('result', {}).get('isError'), (
        response.text)
    assert not result.get('data'), response.text


@pytest.mark.anyio
async def test_research_start_shows_scope_and_requires_manual_allow(research):
    request = prepare(research.roots)
    task = research.manager.submit_worker_start(request, roots=research.roots)
    pending = research.manager.get(task.id)
    assert pending.status == TaskStatus.AWAITING_APPROVAL
    assert pending.offer_trust is False
    assert pending.payload['mode'] == 'research'
    assert pending.payload['workdir'] == str(research.approved)
    research.launch.assert_not_called()
    research.manager.resolve_approval(task.id, 'allow')
    research.manager._run(task.id)
    research.launch.assert_called_once()
    assert str(research.launch.call_args.kwargs['workdir']) == pending.payload['workdir']


@pytest.mark.anyio
@pytest.mark.parametrize('subpath', [None, '', '../', 'docs/../docs/plan', 'docs/missing', 'absolute', 'link'])
async def test_research_requires_an_explicit_existing_relative_subdirectory(research, subpath):
    if subpath == 'absolute':
        subpath = str(research.approved)
    elif subpath == 'link':
        (research.approved.parent / 'link').symlink_to(research.approved, target_is_directory=True)
        subpath = 'docs/link'
    with pytest.raises(ValueError):
        prepare(research.roots, subpath=subpath)


@pytest.mark.anyio
async def test_research_reads_line_range_and_searches_literal_text(research):
    token = approve(research)
    read = allowed(await call(research.client, token, 'read_file', filepath='backlog.md',
                              start_line=2, end_line=2))
    assert read['filepath'] == 'backlog.md'
    assert (read['start_line'], read['end_line']) == (2, 2)
    assert 'DEL-8 — odbiór' in read['content']
    assert 'Backlog' not in read['content'] and 'Dalsze prace' not in read['content']
    search = allowed(await call(research.client, token, 'search_code', query='DEL-8', context_lines=1))
    assert search['count'] == 1
    hit, = search['results']
    assert hit['file'] == 'backlog.md'
    assert hit['match_lines'] == [2]
    assert (hit['start_line'], hit['end_line']) == (1, 3)
    assert 'outside-fixture' not in hit['content']
    file_search = allowed(await call(research.client, token, 'search_code', query='DEL-8', subpath='backlog.md'))
    assert file_search['count'] == 1 and file_search['results'][0]['match_lines'] == [2]
    literal = allowed(await call(research.client, token, 'search_code', query='DEL-.*'))
    assert literal['count'] == 0


@pytest.mark.anyio
async def test_research_rejects_outside_paths_and_file_and_directory_links(research):
    token = approve(research)
    (research.approved / 'file.md').symlink_to(research.sibling / 'backlog.md')
    (research.approved / 'folder').symlink_to(research.sibling, target_is_directory=True)
    (research.approved / 'internal.md').symlink_to(research.approved / 'backlog.md')
    for path in ('../private/backlog.md', str(research.sibling / 'backlog.md'), str(research.approved / 'backlog.md'),
                 'file.md', 'folder/backlog.md', 'internal.md', 'folder/../backlog.md'):
        denied(await call(research.client, token, 'read_file', filepath=path))
        denied(await call(research.client, token, 'search_code', query='DEL-8', subpath=path))
    excluded = research.approved / '.git'
    excluded.mkdir()
    (excluded / 'hidden.txt').write_text('DEL-8 search-excluded-fixture', encoding='utf-8')
    search = allowed(await call(research.client, token, 'search_code', query='DEL-8'))
    assert [hit['file'] for hit in search['results']] == ['backlog.md']
    explicit = await call(research.client, token, 'search_code', query='DEL-8', subpath='.git/hidden.txt')
    result = payload(explicit)
    if result.get('success') is True:
        assert result['data']['count'] == 0
    else:
        denied(explicit)


@pytest.mark.anyio
async def test_research_masks_before_returning_content_and_marks_truncation(research):
    token = approve(research)
    raw = 'SYNTHETIC_FIXTURE_VALUE_987'
    (research.approved / '.env').write_text(f'TOKEN={raw}\nPUBLIC=hello\n', encoding='utf-8')
    (research.approved / 'large.md').write_text('LIMIT ' + 'a' * 100_000, encoding='utf-8')
    read = allowed(await call(research.client, token, 'read_file', filepath='.env'))
    assert 'TOKEN=***' in read['content'] and raw not in read['content']
    search = allowed(await call(research.client, token, 'search_code', query='PUBLIC', context_lines=1))
    hit, = search['results']
    assert 'TOKEN=***' in hit['content'] and raw not in hit['content']
    secret_search = await call(research.client, token, 'search_code', query=raw)
    assert allowed(secret_search)['count'] == 0 and raw not in secret_search.text
    large_read = allowed(await call(research.client, token, 'read_file', filepath='large.md'))
    large_search = allowed(await call(research.client, token, 'search_code', query='LIMIT'))
    assert large_read['truncated'] is True and len(large_read['content']) < 100_000
    assert large_search['truncated'] is True and large_search['partial'] is True
    assert large_search['truncated_reason'] == 'max_total_chars'
    assert 0 < large_search['total_chars_returned'] < 100_000
    (research.approved / 'oversized.md').write_text('LIMIT ' + 'a' * (1024 * 1024), encoding='utf-8')
    partial = allowed(await call(research.client, token, 'search_code', query='LIMIT', subpath='oversized.md'))
    assert partial['partial'] is True and partial['skipped_files'] == 1 and partial['results'] == []


@pytest.mark.anyio
async def test_research_only_exposes_read_and_search_and_cannot_queue_a_write(research):
    token = approve(research)
    response = await rpc(research.client, token, 'tools/list')
    tools = response.json()['result']['tools']
    assert {tool['name'] for tool in tools} == {'read_file', 'search_code'}
    assert all('root' not in tool['inputSchema']['properties'] for tool in tools)
    tasks = [task.id for task in research.store.list()]
    denied(await call(research.client, token, 'create_file', root='project',
                      filepath='docs/plan/unwanted.md', content='fixture'))
    assert [task.id for task in research.store.list()] == tasks
    assert not (research.approved / 'unwanted.md').exists()


@pytest.mark.anyio
@pytest.mark.parametrize('reason', ['missing', 'expired', 'paused', 'other-session'])
async def test_research_requires_an_active_bound_session_without_fallback(research, reason):
    token = approve(research)
    if reason == 'missing':
        token = None
    elif reason == 'expired':
        research.now[0] = 60
    elif reason == 'paused':
        research.controller.request_pause(research.session.revision)
    else:
        research.admin.end(research.session.id, research.session.revision)
        next_session = research.admin.start(['project'])
        assert next_session['session_id'] != research.session.id
    for name, args in [('read_file', {'filepath': 'backlog.md'}), ('search_code', {'query': 'DEL-8'})]:
        response = await call(research.client, token, name, **args)
        assert response.status_code == 401
        denied(response)
    research.normal_read.assert_not_called()


@pytest.mark.anyio
async def test_research_rejects_replaced_directory_before_and_after_launch(research):
    token = approve(research)
    pending = research.manager.submit_worker_start(prepare(research.roots), roots=research.roots)
    research.approved.rename(research.approved.with_name('old-plan'))
    research.approved.mkdir()
    (research.approved / 'backlog.md').write_text('DEL-8 replacement-fixture', encoding='utf-8')
    research.manager.resolve_approval(pending.id, 'allow')
    research.manager._run(pending.id)
    assert research.manager.get(pending.id).status == TaskStatus.FAILED
    research.launch.assert_called_once()
    denied(await call(research.client, token, 'read_file', filepath='backlog.md'))
    denied(await call(research.client, token, 'search_code', query='DEL-8'))


@pytest.mark.anyio
@pytest.mark.parametrize('invalidate', ['expired', 'paused'])
async def test_research_rechecks_access_after_read(research, monkeypatch, invalidate):
    token = approve(research)
    read = ResearchScope.read

    def read_then_invalidate(scope, parts, limit):
        raw = read(scope, parts, limit)
        if invalidate == 'expired':
            research.now[0] = 60
        else:
            research.controller.request_pause(research.session.revision)
        return raw

    monkeypatch.setattr(ResearchScope, 'read', read_then_invalidate)
    denied(await call(research.client, token, 'read_file', filepath='backlog.md'))

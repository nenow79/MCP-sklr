"""Worker result flow using only a pinned fixture launcher and temporary storage."""
from hashlib import sha256
import json
from textwrap import dedent
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from server import worker_delegation_config
from server.task_tools import get_task_impl, wait_task_impl
from server.worker_start_request import prepare_worker_start_request
from tasks.approval import ApprovalService
from tasks.manager import TaskManager
from tasks.session_controller import SessionController
from tasks.session_store import SessionStore
from tasks.store import TaskStore


JOB_ID = '20261129_155358_868f04'
OTHER_JOB_ID = '20261129_155359_abcdef'
ACK = json.dumps({'ok': True, 'job_id': JOB_ID}).encode() + b'\n'


@pytest.fixture
def worker(tmp_path, monkeypatch):
    jobs = tmp_path / 'jobs'
    jobs.mkdir()
    project = tmp_path / 'project'
    project.mkdir()
    approved = project / 'docs'
    approved.mkdir()
    roots = Mock()
    roots.resolve.side_effect = {'project': SimpleNamespace(
        alias='project', path=project, mode='rw',
    )}.__getitem__
    scratch = tmp_path / 'launcher'
    scratch.mkdir()
    launcher = scratch / 'start.py'
    source = dedent('''
        import os
        from pathlib import Path
        from time import monotonic, sleep

        files = Path(__file__).parent
        with (files / 'calls').open('ab') as calls:
            calls.write(b'start\\n')
        reply = (files / 'reply').read_bytes()
        if reply:
            try:
                os.write(1, reply)
            except BrokenPipeError:
                pass
        if (files / 'hold').exists():
            deadline = monotonic() + 15
            while not (files / 'release').exists() and monotonic() < deadline:
                sleep(0.01)
    ''').encode()
    launcher.write_bytes(source)
    launch = Mock(wraps=worker_delegation_config.launch_verified)
    children = []

    def track_child(**kwargs):
        child = launch(**kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(worker_delegation_config, 'launch_verified', track_child)
    tasks = TaskStore(tmp_path / 'tasks.db')
    sessions = SessionStore(tmp_path / 'sessions.db')
    session = sessions.create(['project'])
    controller = SessionController(sessions)
    controller.bind(session.id, session.revision)
    adapter = worker_delegation_config.configured_worker_start({
        'worker_delegation_enabled': True,
        'worker_launcher_path': str(launcher),
        'worker_launcher_sha256': sha256(source).hexdigest(),
        'worker_jobs_dir': str(jobs),
        'server': {'host': '127.0.0.1', 'port': 8113},
    }, session_controller=controller)
    manager = TaskManager(tasks, ApprovalService(), session_controller=controller,
                          worker_queue_start=adapter)
    monkeypatch.setattr(manager, '_ensure_workers', lambda: None)

    def submit(reply=ACK, *, hold=False):
        (scratch / 'reply').write_bytes(reply)
        if hold:
            (scratch / 'hold').touch()
        request = prepare_worker_start_request(roots, root_alias='project', brief='Synthetic research.',
                                               mode='research', subpath='docs')
        task = manager.submit_worker_start(request, roots=roots)
        manager.resolve_approval(task.id, 'allow')
        return task.id

    try:
        yield SimpleNamespace(manager=manager, controller=controller, session=session, sessions=sessions,
                              jobs=jobs, submit=submit, launch=launch, children=children, scratch=scratch,
                              artifacts=adapter.artifacts)
    finally:
        (scratch / 'release').touch()
        for child in children:
            child.wait(timeout=20)
        manager.shutdown()
        sessions.close()
        tasks.close()


def write_job(jobs, job_id, *, status='unreported', phase='finished', report=None):
    directory = jobs / job_id
    directory.mkdir(exist_ok=True)
    (directory / 'job.json').write_text(json.dumps({'job_id': job_id, 'status': status, 'phase': phase}),
                                        encoding='utf-8')
    if report is not None:
        (directory / 'report.md').write_text(report, encoding='utf-8')


def result(worker, task_id, *, include_report=False):
    reply = get_task_impl(worker.manager, task_id, include_report=include_report)
    assert reply['success'], reply
    return reply['data']['worker_result']


def test_report_follows_only_the_acknowledged_job(worker):
    write_job(worker.jobs, OTHER_JOB_ID, report='Wrong report')
    write_job(worker.jobs, JOB_ID, status='running', phase='analysis')
    task_id = worker.submit(hold=True)
    worker.manager._run(task_id)

    start = wait_task_impl(worker.manager, task_id)
    assert start['data']['status'] == 'done'
    assert 'worker_result' not in start['data']
    assert worker.children[0].poll() is None
    assert result(worker, task_id) == {
        'confirmation': 'confirmed',
        'job': {'state': 'available', 'status': 'running', 'phase': 'analysis'},
        'report': {'state': 'unavailable'},
    }

    write_job(worker.jobs, JOB_ID, report='# Synthetic analysis\ntoken: synthetic-secret\n')
    status = result(worker, task_id)
    assert status['job'] == {'state': 'available', 'status': 'unreported', 'phase': 'finished'}
    assert status['report'] == {'state': 'available'}
    report = result(worker, task_id, include_report=True)['report']
    assert report['state'] == 'available'
    assert 'Synthetic analysis' in report['content']
    assert 'synthetic-secret' not in report['content'] and report['masked']
    assert 'Wrong report' not in report['content']
    assert 'Synthetic analysis' not in str(worker.manager.get(task_id).to_dict())
    worker.launch.assert_called_once()


@pytest.mark.parametrize('reply', [
    b'', b'{invalid}\n', b'{"ok": false, "job_id": "20261129_155358_868f04"}\n',
    b'{"ok": 1, "job_id": "20261129_155358_868f04"}\n',
    b'{"ok": true, "job_id": "../20261129_155358_868f04"}\n', b' ' * 8192 + ACK,
    b'{"ok": false, "ok": true, "job_id": "20261129_155358_868f04"}\n',
], ids=['missing', 'malformed', 'negative', 'wrong-type', 'path', 'oversize', 'duplicate'])
def test_bad_or_missing_ack_never_guesses_or_retries(worker, reply):
    write_job(worker.jobs, JOB_ID, report='Do not disclose this report')
    task_id = worker.submit(reply)
    worker.manager._run(task_id)

    assert worker.manager.get(task_id).status.value == 'done'
    assert result(worker, task_id, include_report=True) == {
        'confirmation': 'unconfirmed', 'job': {'state': 'unavailable'},
        'report': {'state': 'unavailable'},
    }
    worker.launch.assert_called_once()
    assert (worker.scratch / 'calls').read_bytes() == b'start\n'


def test_silent_launcher_times_out_outside_the_queue_lock(worker, monkeypatch):
    from server import worker_launch_confirmation

    ready = Event()
    release = Event()
    receive = worker_launch_confirmation._read_record

    def observe(stream):
        ready.set()
        assert release.wait(timeout=5)
        return receive(stream)

    monkeypatch.setattr(worker_launch_confirmation, 'CONFIRMATION_TIMEOUT_S', 0.2)
    monkeypatch.setattr(worker_launch_confirmation, '_read_record', observe)
    task_id = worker.submit(b'', hold=True)
    execution = Thread(target=worker.manager._run, args=(task_id,), daemon=True)
    execution.start()
    try:
        assert ready.wait(timeout=5)
        acquired = worker.manager._cond.acquire(timeout=1)
        if acquired:
            worker.manager._cond.release()
        assert acquired
        assert result(worker, task_id)['confirmation'] == 'pending'
    finally:
        release.set()
        execution.join(timeout=5)
    assert not execution.is_alive()
    assert worker.children[0].poll() is None
    assert result(worker, task_id)['confirmation'] == 'unconfirmed'
    worker.launch.assert_called_once()


def test_another_session_cannot_read_the_report(worker, monkeypatch):
    write_job(worker.jobs, JOB_ID, report='Original session only')
    task_id = worker.submit()
    worker.manager._run(task_id)
    assert result(worker, task_id, include_report=True)['report']['state'] == 'available'

    worker.manager.end_session(worker.session.id, worker.session.revision)
    other = worker.sessions.create(['project'])
    worker.controller.bind(other.id, other.revision)
    read = Mock(wraps=worker.artifacts.read)
    monkeypatch.setattr(worker.artifacts, 'read', read)
    assert result(worker, task_id, include_report=True) == {'state': 'denied'}
    read.assert_not_called()


def test_pause_during_read_blocks_publication(worker, monkeypatch):
    write_job(worker.jobs, JOB_ID, report='Still private after the pause')
    task_id = worker.submit()
    worker.manager._run(task_id)
    read = worker.artifacts.read

    def read_then_pause(job_id, *, include_report):
        artifacts = read(job_id, include_report=include_report)
        assert artifacts[1]['state'] == 'available'
        worker.controller.request_pause(worker.session.revision)
        return artifacts

    monkeypatch.setattr(worker.artifacts, 'read', read_then_pause)
    assert result(worker, task_id, include_report=True) == {'state': 'denied'}


def test_replaced_jobs_directory_cannot_supply_a_report(worker):
    write_job(worker.jobs, JOB_ID, report='Original report')
    task_id = worker.submit()
    worker.manager._run(task_id)
    worker.jobs.rename(worker.jobs.with_name('moved-jobs'))
    worker.jobs.mkdir()
    write_job(worker.jobs, JOB_ID, report='Replacement')

    status = result(worker, task_id, include_report=True)
    assert status['confirmation'] == 'confirmed'
    assert status['report'] == {'state': 'unavailable'}

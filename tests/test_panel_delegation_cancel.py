import json

import pytest

from panel import delegation_cancel as cancel


@pytest.mark.parametrize('result', ['dead', 'cancelled', None])
def test_cancel_updates_only_after_verified_result(tmp_path, monkeypatch, result):
    jobs = tmp_path / 'logs' / 'jobs'
    job_id = '20261128_081652_ffe3a0'
    directory = jobs / job_id
    directory.mkdir(parents=True)
    path = directory / 'job.json'
    job = dict(job_id=job_id, pid=23192, status='running', started_at='2026-11-28T07:16:53+00:00', waiting_task_id=42)
    path.write_text(json.dumps(job), encoding='utf-8')
    monkeypatch.setattr(cancel, 'SUPPORTED', True)

    def stop(pid, started_at, script, target):
        assert (pid, started_at, script, target) == (23192, job['started_at'], tmp_path.resolve() / 'aico_task.py', directory.resolve())
        if result is None:
            raise cancel.CancelConflict('mismatch')
        return result

    monkeypatch.setattr(cancel, '_stop_worker', stop)
    if result is None:
        with pytest.raises(cancel.CancelConflict):
            cancel.cancel_delegation(jobs, job_id)
        assert json.loads(path.read_text(encoding='utf-8')) == job
    else:
        assert cancel.cancel_delegation(jobs, job_id) == {'status': result}
        saved = json.loads(path.read_text(encoding='utf-8'))
        assert saved['status'] == result
        assert saved['waiting_task_id'] == 42
        assert cancel.cancel_delegation(jobs, job_id) == {'status': result}


def test_identity_checks_script_job_and_creation_time(tmp_path):
    script = tmp_path / 'aico_task.py'
    directory = tmp_path / 'logs' / 'jobs' / '20261128_081652_ffe3a0'
    args = ['python.exe', str(script), '--job-dir', str(directory)]
    at = '2026-01-01T00:00:00+00:00'
    created = 1767225600
    assert cancel._matches(args, created, at, script, directory)
    assert not cancel._matches(args, created + 30, at, script, directory)
    assert not cancel._matches(args, created, at, script, directory.parent)
    assert not cancel._matches(['python.exe', 'aico.py', *args[2:]], created, at, script, directory)
    assert not cancel._matches(args + args[2:], created, at, script, directory)

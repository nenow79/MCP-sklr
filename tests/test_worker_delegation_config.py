from hashlib import sha256

import pytest


def test_worker_delegation_is_disabled_by_default():
    from server.worker_delegation_config import configured_worker_start

    assert configured_worker_start({}, session_controller=None) is None
    assert configured_worker_start({'worker_delegation_enabled': False}, session_controller=None) is None


@pytest.mark.parametrize('scenario', ['invalid-flag', 'missing-pin', 'invalid-pin', 'no-session'])
def test_worker_delegation_rejects_invalid_configuration(tmp_path, scenario):
    from server.worker_delegation_config import configured_worker_start

    launcher = tmp_path / 'start.py'
    source = b'# test fixture\n'
    launcher.write_bytes(source)
    config = {'worker_delegation_enabled': True,
              'worker_launcher_path': str(launcher),
              'worker_launcher_sha256': sha256(source).hexdigest()}
    if scenario == 'invalid-flag':
        config['worker_delegation_enabled'] = 'true'
    elif scenario == 'missing-pin':
        del config['worker_launcher_sha256']
    elif scenario == 'invalid-pin':
        config['worker_launcher_sha256'] = 'invalid'
    with pytest.raises(ValueError):
        configured_worker_start(config, session_controller=None if scenario == 'no-session' else object())


def test_configured_launcher_maps_approved_fields_to_cli(tmp_path, monkeypatch):
    from server import worker_delegation_config as module

    path = tmp_path / 'start.py'
    source = b'# fixture\n'
    path.write_bytes(source)
    observed = []

    def launch(**kwargs):
        observed.append(kwargs)

    monkeypatch.setattr(module, 'launch_verified', launch)
    adapter = module.configured_worker_start({
        'worker_delegation_enabled': True,
        'worker_launcher_path': str(path),
        'worker_launcher_sha256': sha256(source).hexdigest(),
        'server': {'host': '127.0.0.1', 'port': 8101},
    }, session_controller=object())
    assert adapter.prepare() == source
    adapter.launch(source=source, extra_env={}, workdir=tmp_path,
                   brief='-Przeczytaj README.\nBez zmian.', model='flash')
    assert tuple(observed[0]['args']) == (
        f'--workdir={tmp_path}', '--brief-text=-Przeczytaj README.\nBez zmian.', '--model=flash',
    )
    path.write_bytes(b'# changed\n')
    assert adapter.prepare() is None

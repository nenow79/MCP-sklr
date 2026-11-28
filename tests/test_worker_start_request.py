from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def test_request_preserves_exact_brief_and_rejects_retargeted_root(tmp_path):
    from server.worker_start_request import prepare_worker_start_request

    project = tmp_path / 'project'
    project.mkdir()
    other = tmp_path / 'other'
    other.mkdir()
    roots = Mock()
    roots.resolve.return_value = SimpleNamespace(alias='project', path=project, mode='rw')
    brief = 'Odczytaj README.\nNie zmieniaj plików.'
    request = prepare_worker_start_request(roots, root_alias='project', brief=brief)
    assert request.brief == brief
    assert request.workdir == project.resolve()
    assert request.resolve_workdir(roots) == project.resolve()
    roots.resolve.return_value = SimpleNamespace(alias='project', path=other, mode='rw')
    with pytest.raises(ValueError):
        request.resolve_workdir(roots)


def test_request_rejects_read_only_root(tmp_path):
    from server.worker_start_request import prepare_worker_start_request

    roots = Mock()
    roots.resolve.return_value = SimpleNamespace(alias='project', path=tmp_path, mode='ro')
    with pytest.raises(ValueError):
        prepare_worker_start_request(roots, root_alias='project', brief='Odczytaj README.')

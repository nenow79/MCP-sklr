"""Buduje adapter startu z konfiguracji serwera, bez startu procesu."""
from pathlib import Path
import re

from server.verified_worker_launcher import launch_verified
from server.worker_artifacts import WorkerArtifacts
from server.worker_launch_confirmation import read_launch_confirmation
from server.worker_queue_start import WorkerQueueStart
from server.worker_registry import WorkerRegistry


def configured_worker_start(config, *, session_controller):
    enabled = config.get('worker_delegation_enabled', False)
    if type(enabled) is not bool:
        raise ValueError('worker_delegation_enabled musi być wartością bool.')
    if not enabled:
        return None
    if session_controller is None:
        raise ValueError('Delegacja wymaga kontrolera sesji.')
    pin = config.get('worker_launcher_sha256')
    if not isinstance(pin, str) or re.fullmatch(r'[0-9a-f]{64}', pin) is None:
        raise ValueError('Nieprawidłowy pin SHA-256 launchera.')
    raw_path = config.get('worker_launcher_path')
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError('Brak ścieżki launchera.')
    path = Path(raw_path)
    if not path.is_absolute() or path.name != 'start.py':
        raise ValueError('Wymagana bezwzględna ścieżka do start.py.')
    server = config.get('server')
    if not isinstance(server, dict):
        raise ValueError('Brak konfiguracji lokalnego serwera MCP.')
    host, port = server.get('host'), server.get('port')
    if host not in ('127.0.0.1', '::1') or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Oznaczona delegacja wymaga adresu loopback i poprawnego portu MCP.')
    address = '[::1]' if host == '::1' else host
    endpoint = f'http://{address}:{port}/worker/mcp'
    raw_jobs_dir = config.get('worker_jobs_dir')
    artifacts = None if raw_jobs_dir is None else WorkerArtifacts(raw_jobs_dir)

    def launch(*, source, extra_env, workdir, brief, model):
        return launch_verified(launcher_path=path, source=source,
                               extra_env={**extra_env, 'SKLR_WORKER_MCP_URL': endpoint},
                               args=(f'--workdir={workdir}', f'--brief-text={brief}', f'--model={model}'),
                               capture_confirmation=True)

    return WorkerQueueStart(
        registry=WorkerRegistry(), launcher_path=path, pinned_sha256=pin,
        launch=launch,
        ttl_seconds=300, enabled=True,
        read_confirmation=read_launch_confirmation, artifacts=artifacts,
    )

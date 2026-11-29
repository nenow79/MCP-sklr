"""Bounded read-only projection of a server-bound worker job directory."""
import json
import os
from pathlib import Path
import re
import stat

from okf_engine.public_view import mask_text
from server.file_tools import decode_text
from server.path_guard import _check_raw
from server.worker_launch_confirmation import AICO_JOB_ID
from server.worker_research_scope import PinnedDirectory

METADATA_LIMIT_BYTES = 16 * 1024
REPORT_LIMIT_BYTES = 256 * 1024
REPORT_LIMIT_CHARS = 80_000
_LABEL = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{0,59}')


class WorkerArtifacts:
    def __init__(self, raw_path):
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError('worker_jobs_dir musi wskazywać lokalny katalog bezwzględny.')
        path = Path(raw_path)
        if not path.is_absolute() or '..' in path.parts:
            raise ValueError('worker_jobs_dir musi wskazywać lokalny katalog bezwzględny.')
        if os.name == 'nt':
            _check_raw(raw_path)
        try:
            self._jobs = PinnedDirectory.pin(path)
        except (OSError, ValueError):
            raise ValueError('Nie można przypiąć zaufanego katalogu worker_jobs_dir.') from None

    def read(self, job_id, *, include_report):
        unavailable = {'state': 'unavailable'}
        if not AICO_JOB_ID.fullmatch(job_id):
            return unavailable, unavailable
        try:
            directory = self._jobs.child_directory((job_id,))
            job = _read_job(directory)
            if job.get('job_id', job_id) != job_id:
                return unavailable, unavailable
            status, phase = job.get('status'), job.get('phase')
            metadata = unavailable
            if all(isinstance(value, str) and _LABEL.fullmatch(value) for value in (status, phase)):
                metadata = {'state': 'available', 'status': status, 'phase': phase}
            report = _read_report(directory, include_report=include_report)
            directory.verify_directory()
            self._jobs.verify_directory()
            return metadata, report
        except (OSError, ValueError):
            return unavailable, unavailable


def _read_job(directory):
    try:
        raw = directory.read(('job.json',), METADATA_LIMIT_BYTES)
        job = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return {}
    return job if isinstance(job, dict) else {}


def _read_report(directory, *, include_report):
    parts = ('report.md',)
    try:
        if not include_report:
            info = directory.stat(parts)
            if stat.S_ISREG(info.st_mode) and info.st_size <= REPORT_LIMIT_BYTES:
                return {'state': 'available'}
            return {'state': 'unavailable'}
        mask = mask_text(decode_text(directory.read(parts, REPORT_LIMIT_BYTES)))
        return {'state': 'available', 'content': mask.text[:REPORT_LIMIT_CHARS],
                'masked': mask.masked, 'truncated': len(mask.text) > REPORT_LIMIT_CHARS}
    except (OSError, ValueError):
        return {'state': 'unavailable'}

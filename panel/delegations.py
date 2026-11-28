"""Read-only panel projection of aico job metadata (not task provenance)."""
import json
import os
import re
from pathlib import Path

_JOB_ID = re.compile(r"[0-9]{8}_[0-9]{6}_[0-9a-f]{6}")
_MAX_BYTES = 16_384
_MAX_JOBS = 30
_STATUSES = {"running", "done", "failed", "cancelled", "blocked", "unreported", "dead"}


def _local_entry(path):
    return not path.is_symlink() and not path.is_junction()


def read_delegations(jobs_dir: Path, pending_ids: set[int]) -> list[dict] | None:
    try:
        if not _local_entry(jobs_dir) or not jobs_dir.is_dir():
            return None
        ids = sorted((p.name for p in jobs_dir.iterdir() if _JOB_ID.fullmatch(p.name)),
                     reverse=True)[:_MAX_JOBS]
    except OSError:
        return None

    result = []
    for job_id in ids:
        directory = jobs_dir / job_id
        path = directory / "job.json"
        try:
            if not (_local_entry(directory) and directory.is_dir()
                    and _local_entry(path) and path.is_file()):
                continue
            with path.open("rb") as source:
                raw = source.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                continue
            job = json.loads(raw)
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(job, dict) or job.get("job_id") != job_id:
            continue
        status = job.get("status")
        phase = job.get("phase")
        waiting = job.get("waiting_task_id")
        model = job.get("model")
        workdir = job.get("workdir")
        waiting_ids = ([waiting] if status == "running" and phase == "approval"
                       and type(waiting) is int and waiting in pending_ids else [])
        result.append({
            "job_id": job_id,
            "title": job_id,
            "worker_label": model[:100] if isinstance(model, str) else "",
            "status": status if isinstance(status, str) and status in _STATUSES else "unknown",
            "phase": phase[:60] if isinstance(phase, str) else "",
            "workdir": workdir[:400] if isinstance(workdir, str) else "",
            "pending_task_ids": waiting_ids,
        })
        if (os.name == 'nt' and status == 'running' and type(job.get('pid')) is int
                and 0 < job['pid'] <= 0xffffffff and isinstance(job.get('started_at'), str)):
            result[-1]['can_cancel'] = True
    return result

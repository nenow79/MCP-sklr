"""Ręczne zatrzymanie lokalnego workera Windows, bez poleceń powłoki."""
import ctypes as C
from ctypes import wintypes as W
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from threading import Lock

from panel.delegations import _JOB_ID, _MAX_BYTES, _local_entry

SUPPORTED = os.name == 'nt'
_LOCK = Lock()


class CancelConflict(ValueError):
    pass


def _read(path, job_id):
    if not _local_entry(path) or not path.is_file():
        raise FileNotFoundError(job_id)
    with path.open('rb') as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise CancelConflict('Nie można odczytać metadanych delegacji.')
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get('job_id') != job_id:
        raise CancelConflict('Niezgodne metadane delegacji.')
    return data


def _matches(argv, created, started_at, script, directory):
    try:
        started = datetime.fromisoformat(started_at).timestamp()
        positions = [i for i, arg in enumerate(argv) if arg == '--job-dir']
        if len(positions) != 1 or positions[0] < 2 or positions[0] + 1 >= len(argv):
            return False
        return (Path(argv[1]).is_absolute() and Path(argv[1]) == script
                and Path(argv[positions[0] + 1]).is_absolute()
                and Path(argv[positions[0] + 1]) == directory
                and -1 <= started - created <= 60)
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def _stop_worker(pid, started_at, script, directory):
    """Odczyt i zakończenie na tym samym uchwycie; ponowne użycie PID nie zmienia celu."""
    class UnicodeString(C.Structure):
        _fields_ = [('length', W.USHORT), ('maximum', W.USHORT), ('buffer', C.c_void_p)]

    kernel = C.WinDLL('kernel32', use_last_error=True)
    ntdll = C.WinDLL('ntdll')
    shell = C.WinDLL('shell32')
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
    kernel.WaitForSingleObject.restype = W.DWORD
    kernel.TerminateProcess.argtypes = [W.HANDLE, W.UINT]
    kernel.GetProcessTimes.argtypes = [W.HANDLE] + [C.POINTER(W.FILETIME)] * 4
    kernel.LocalFree.argtypes = [C.c_void_p]
    kernel.LocalFree.restype = C.c_void_p
    shell.CommandLineToArgvW.argtypes = [W.LPCWSTR, C.POINTER(C.c_int)]
    shell.CommandLineToArgvW.restype = C.POINTER(W.LPWSTR)
    ntdll.NtQueryInformationProcess.argtypes = [W.HANDLE, W.ULONG, C.c_void_p, W.ULONG, C.POINTER(W.ULONG)]
    ntdll.NtQueryInformationProcess.restype = W.LONG
    handle = kernel.OpenProcess(0x101001, False, pid)  # query limited | synchronize | terminate
    if not handle:
        if C.get_last_error() == 87:  # brak procesu o takim PID
            return 'dead'
        raise CancelConflict('Nie można otworzyć uchwytu procesu workera.')
    try:
        wait = kernel.WaitForSingleObject(handle, 0)
        if wait == 0:
            return 'dead'
        if wait != 258:
            raise CancelConflict('Nie można sprawdzić stanu procesu.')
        times = [W.FILETIME() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(C.byref(value) for value in times)):
            raise CancelConflict('Nie można sprawdzić czasu startu workera.')
        ticks = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        created = ticks / 10_000_000 - 11_644_473_600
        buf = C.create_string_buffer(131072)
        size = W.ULONG()
        if ntdll.NtQueryInformationProcess(handle, 60, buf, len(buf), C.byref(size)) != 0:
            raise CancelConflict('Nie można odczytać polecenia workera.')
        line = UnicodeString.from_buffer(buf)
        base = C.addressof(buf)
        if (not line.buffer or line.length % 2 or not line.length
                or not base <= line.buffer <= base + len(buf) - line.length):
            raise CancelConflict('Nie można zweryfikować polecenia workera.')
        argc = C.c_int()
        argv = shell.CommandLineToArgvW(C.wstring_at(line.buffer, line.length // 2), C.byref(argc))
        if not argv:
            raise CancelConflict('Nie można zweryfikować argumentów workera.')
        try:
            verified = _matches(argv[:argc.value], created, started_at, script, directory)
        finally:
            kernel.LocalFree(argv)
        if not verified:
            raise CancelConflict('Proces nie pasuje do wybranej delegacji. Niczego nie zatrzymano.')
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return 'dead'
        if not kernel.TerminateProcess(handle, 1) or kernel.WaitForSingleObject(handle, 3000) != 0:
            raise CancelConflict('Nie potwierdzono zatrzymania. Sprawdź stan przed kolejną próbą.')
        return 'cancelled'
    finally:
        kernel.CloseHandle(handle)


def cancel_delegation(jobs_dir, job_id):
    if not SUPPORTED or not _JOB_ID.fullmatch(job_id):
        raise CancelConflict('Anulowanie niedostępne.')
    if not _LOCK.acquire(blocking=False):
        raise CancelConflict('Trwa już anulowanie delegacji.')
    try:
        directory = jobs_dir / job_id
        path = directory / 'job.json'
        if not all(_local_entry(p) for p in (jobs_dir, directory)) or not directory.is_dir():
            raise FileNotFoundError(job_id)
        job = _read(path, job_id)
        if job.get('status') != 'running':
            return {'status': job.get('status')}
        pid = job.get('pid')
        if type(pid) is not int or not 0 < pid <= 0xffffffff or not isinstance(job.get('started_at'), str):
            raise CancelConflict('Brak danych do identyfikacji workera.')
        actual_jobs = jobs_dir.resolve(strict=True)
        status = _stop_worker(pid, job['started_at'], actual_jobs.parent.parent / 'aico_task.py', actual_jobs / job_id)
        latest = _read(path, job_id)
        if latest.get('status') != 'running':
            return {'status': latest.get('status')}
        if any(latest.get(k) != job.get(k) for k in ('pid', 'started_at')):
            raise CancelConflict('Metadane delegacji uległy zmianie. Odśwież panel.')
        latest.update(status=status, phase='finished',
                      reason='Anulowano w panelu.' if status == 'cancelled' else 'Proces workera już nie działa.',
                      finished_at=datetime.now(timezone.utc).isoformat() if status == 'cancelled' else None)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                json.dump(latest, tmp, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
        return {'status': status}
    finally:
        _LOCK.release()

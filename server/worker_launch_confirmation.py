"""Read one bounded confirmation from the pinned launcher's private stdout."""
import json
import os
import re
import select
import time

AICO_JOB_ID = re.compile(r'[0-9]{8}_[0-9]{6}_[0-9a-f]{6}')
CONFIRMATION_TIMEOUT_S = 2.0
CONFIRMATION_MAX_BYTES = 8 * 1024


def _windows_pipe_available(fd):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    peek = ctypes.WinDLL('kernel32', use_last_error=True).PeekNamedPipe
    peek.argtypes = (wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                     ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                     ctypes.POINTER(wintypes.DWORD))
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(fd)
    available = wintypes.DWORD()

    def available_bytes():
        if peek(handle, None, 0, None, ctypes.byref(available), None):
            return available.value
        error = ctypes.get_last_error()
        if error in (109, 232):  # ERROR_BROKEN_PIPE, ERROR_NO_DATA (closing pipe)
            return None
        raise ctypes.WinError(error)

    return available_bytes


def _read_record(stream):
    deadline = time.monotonic() + CONFIRMATION_TIMEOUT_S
    fd = stream.fileno()
    available_bytes = _windows_pipe_available(fd) if os.name == 'nt' else None
    data = bytearray()
    while (remaining := deadline - time.monotonic()) > 0:
        limit = CONFIRMATION_MAX_BYTES + 1 - len(data)
        if available_bytes is not None:
            available = available_bytes()
            if available is None:
                return bytes(data)
            if available == 0:
                time.sleep(min(0.01, remaining))
                continue
            limit = min(limit, available)
        elif not select.select([fd], [], [], remaining)[0]:
            break
        chunk = os.read(fd, limit)
        if not chunk:
            return bytes(data)
        record, newline, _ = chunk.partition(b'\n')
        data.extend(record)
        if len(data) > CONFIRMATION_MAX_BYTES:
            break
        if newline:
            return bytes(data)
    return None


def _unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError('Duplicate JSON key.')
        data[key] = value
    return data


def _invalid_constant(_value):
    raise ValueError('Invalid JSON constant.')


def read_launch_confirmation(child):
    """A missing receipt leaves the effect of a successful dispatch uncertain."""
    if child is None or child.stdout is None:
        return None
    try:
        with child.stdout as stream:
            raw = _read_record(stream)
        if raw is None:
            return None
        reply = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_keys,
                           parse_constant=_invalid_constant)
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(reply, dict) and reply.get('ok') is True:
        job_id = reply.get('job_id')
        if isinstance(job_id, str) and AICO_JOB_ID.fullmatch(job_id):
            return job_id
    return None

"""Read and literal search through the worker's pinned filesystem scope."""
import stat
import time

from server.file_tools import READ_LIMIT_BYTES, SKIP_DIRS, _integer, _mask_lines, decode_text, read_text_range
from server.path_guard import PathError
from server.search_tools import SEARCH_LIMIT_BYTES, SEARCH_SECONDS, _Deadline, _check_time, format_window, match_windows
from server.secrets_mask import is_blocked_secret
from server.worker_research_scope import is_excluded, is_link, relative_parts

READ_CHARS = 12_000
SEARCH_CHARS = 24_000
SEARCH_MATCHES = 30


def read_research(scope, filepath, start_line, end_line):
    parts = relative_parts(filepath)
    if is_excluded(parts) or is_blocked_secret(parts[-1]):
        raise PathError('Plik jest wykluczony z odczytu.')
    text = decode_text(scope.read(parts, READ_LIMIT_BYTES))
    data = read_text_range(text, parts[-1], start_line, end_line, READ_CHARS)
    return {'filepath': '/'.join(parts), **data}


def _files(scope, parts, deadline, warnings):
    mode = scope.stat(parts).st_mode
    if stat.S_ISREG(mode):
        yield parts
        return
    if not stat.S_ISDIR(mode):
        raise PathError('Wyszukiwanie wymaga zwykłego pliku lub katalogu.')
    stack = [parts]
    while stack:
        _check_time(deadline)
        current = stack.pop()
        files, directories = [], []
        try:
            with scope.scan(current) as entries:
                for entry in entries:
                    _check_time(deadline)
                    if entry.name.casefold() in SKIP_DIRS:
                        continue
                    try:
                        if relative_parts(entry.name) != (entry.name,):
                            continue
                        info = entry.stat(follow_symlinks=False)
                    except (OSError, PathError):
                        warnings.add('Pominięto niedostępny wpis.')
                        continue
                    if is_link(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        directories.append(entry.name)
                    elif stat.S_ISREG(info.st_mode):
                        files.append(entry.name)
        except (OSError, PathError):
            warnings.add('Pominięto niedostępny katalog.')
            continue
        for name in sorted(files, key=str.casefold):
            yield (*current, name)
        stack.extend((*current, name) for name in sorted(directories, key=str.casefold, reverse=True))


def search_research(scope, query, subpath, context_lines):
    if not isinstance(query, str) or not query:
        raise ValueError('query musi być niepustym tekstem.')
    parts = relative_parts(subpath, allow_empty=True)
    if is_excluded(parts):
        raise PathError('Ścieżka jest wykluczona z wyszukiwania.')
    context = _integer(context_lines, 'context_lines', 0, 30)
    deadline = time.monotonic() + SEARCH_SECONDS
    needle = query.casefold()
    results, warnings = [], set()
    count = used = skipped = 0
    reason = None
    try:
        for file in _files(scope, parts, deadline, warnings):
            _check_time(deadline)
            try:
                if is_blocked_secret(file[-1]):
                    continue
                text = decode_text(scope.read(file, SEARCH_LIMIT_BYTES))
            except (OSError, ValueError):
                skipped += 1
                continue
            mask, physical_lines = _mask_lines(file[-1], text)
            lines = [line.rstrip('\r\n') for line in physical_lines]
            windows, hit_limit = match_windows(lines, needle, False, context, SEARCH_MATCHES - count, deadline)
            for window in windows:
                _check_time(deadline)
                if used >= SEARCH_CHARS:
                    reason = 'max_total_chars'
                    break
                fragment = format_window(window, lines, mask, SEARCH_CHARS - used)
                results.append({'file': '/'.join(file), **fragment})
                count += len(window['matches'])
                used += len(fragment['content'])
                if fragment['truncated']:
                    reason = 'max_total_chars'
                    break
            if reason or hit_limit:
                reason = reason or 'max_matches'
                break
    except _Deadline:
        reason = 'time_budget'
    return {
        'count': count, 'results': results, 'total_chars_returned': used,
        'max_total_chars': SEARCH_CHARS, 'truncated': reason is not None,
        'truncated_reason': reason, 'partial': bool(reason or skipped or warnings),
        'skipped_files': skipped, 'warnings': sorted(warnings),
    }

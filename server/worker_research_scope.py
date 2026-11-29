"""Pinned local filesystem boundary used for approved worker paths."""
import ntpath
import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from roots import MODES
from server.file_tools import SKIP_DIRS
from server.path_guard import PathError, _check_raw


def relative_parts(raw, *, allow_empty=False):
    if not isinstance(raw, str):
        raise PathError('Podaj ścieżkę względną.')
    _check_raw(raw)
    normalized = raw.replace('\\', '/')
    components = normalized.split('/')
    if normalized.startswith('/') or ntpath.splitdrive(normalized)[0] or '..' in components:
        raise PathError('Podaj ścieżkę względną bez segmentu „..”.')
    parts = tuple(part for part in components if part not in ('', '.'))
    if not parts and not allow_empty:
        raise PathError('Wskaż ścieżkę w zatwierdzonym katalogu.')
    return parts


def is_excluded(parts):
    return any(part.casefold() in SKIP_DIRS for part in parts)


def is_link(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _checked(path):
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        if is_link(info):
            raise PathError('Symlinki i junctiony są niedozwolone w trybie research.')
    return info


def _identity(info):
    return info.st_dev, info.st_ino


@contextmanager
def _open_posix(parts, *, directory, parent_fd=None, anchor=None):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = (os.open(anchor, flags | os.O_DIRECTORY) if parent_fd is None else os.dup(parent_fd))
    try:
        for index, part in enumerate(parts):
            open_flags = flags | os.O_DIRECTORY if directory or index < len(parts) - 1 else flags
            child = os.open(part, open_flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class PinnedDirectory:
    path: Path
    identity: tuple[int, int]

    @classmethod
    def pin(cls, path):
        info = _checked(path)
        if not stat.S_ISDIR(info.st_mode):
            raise PathError('Zakres musi wskazywać istniejący katalog.')
        return cls(path, _identity(info))

    def child_directory(self, parts):
        info = self.stat(parts)
        if not stat.S_ISDIR(info.st_mode):
            raise PathError('Ścieżka nie wskazuje katalogu.')
        return PinnedDirectory(self.path.joinpath(*parts), _identity(info))

    def verify_directory(self):
        info = _checked(self.path)
        if not stat.S_ISDIR(info.st_mode) or _identity(info) != self.identity:
            raise PathError('Zatwierdzony katalog workera zmienił się.')

    def stat(self, parts):
        self.verify_directory()
        return _checked(self.path.joinpath(*parts))

    def _verify_entry(self, parts, expected):
        if _identity(self.stat(parts)) != _identity(expected):
            raise PathError('Ścieżka zmieniła się w trakcie odczytu.')

    @contextmanager
    def _open_in_scope(self, parts, *, directory):
        with _open_posix(self.path.parts[1:], directory=True, anchor=self.path.anchor) as base_fd:
            if _identity(os.fstat(base_fd)) != self.identity:
                raise PathError('Zatwierdzony katalog workera zmienił się.')
            with _open_posix(parts, directory=directory, parent_fd=base_fd) as fd:
                yield fd

    @contextmanager
    def scan(self, parts):
        path = self.path.joinpath(*parts)
        if os.name == 'posix':
            with self._open_in_scope(parts, directory=True) as fd:
                info = os.fstat(fd)
                self._verify_entry(parts, info)
                with os.scandir(fd) as entries:
                    yield entries
        else:
            info = self.stat(parts)
            with os.scandir(path) as entries:
                yield entries
        self._verify_entry(parts, info)

    def read(self, parts, limit):
        path = self.path.joinpath(*parts)
        # Verify the opened file before reading. On POSIX open each component
        # without following links, including when a directory is replaced mid-call.
        if not stat.S_ISREG(self.stat(parts).st_mode):
            raise PathError('Ścieżka nie wskazuje zwykłego pliku.')
        if os.name == 'posix':
            with self._open_in_scope(parts, directory=False) as fd:
                with open(fd, 'rb', closefd=False) as stream:
                    return self._read_open_file(parts, stream, limit)
        with path.open('rb') as stream:
            if os.name == 'nt' and _windows_final_path(stream.fileno()) != path:
                raise PathError('Otwarto plik poza zatwierdzoną ścieżką.')
            return self._read_open_file(parts, stream, limit)

    def _read_open_file(self, parts, stream, limit):
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise PathError('Plik jest niedostępny lub przekracza limit odczytu.')
        self._verify_entry(parts, info)
        raw = stream.read(limit + 1)
        self._verify_entry(parts, info)
        if len(raw) > limit:
            raise PathError('Plik przekracza limit odczytu.')
        return raw


@dataclass(frozen=True)
class ResearchScope(PinnedDirectory):
    root_alias: str
    root_path: Path

    @classmethod
    def pin(cls, root, subpath):
        parts = relative_parts(subpath)
        if is_excluded(parts):
            raise PathError('Podkatalog jest wykluczony z trybu research.')
        base = Path(root.path)
        if not base.is_absolute():
            raise PathError('Root workera musi być ścieżką bezwzględną.')
        directory = PinnedDirectory.pin(base.joinpath(*parts))
        return cls(directory.path, directory.identity, root.alias, base)

    def verify(self, roots):
        root = roots.resolve(self.root_alias)
        if root.alias != self.root_alias or root.mode not in MODES or Path(root.path) != self.root_path:
            raise PathError('Zatwierdzony root workera zmienił się.')
        self.verify_directory()


def _windows_final_path(fd):
    import ctypes
    import msvcrt
    from ctypes import wintypes

    final_path = ctypes.WinDLL('kernel32', use_last_error=True).GetFinalPathNameByHandleW
    final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final_path.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fd)
    size = final_path(handle, None, 0, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    length = final_path(handle, buffer, size, 0)
    if not length or length >= size:
        raise PathError('Nie można potwierdzić ścieżki otwartego pliku.')
    value = buffer.value
    if value.startswith('\\\\?\\UNC\\'):
        return Path('\\\\' + value[8:])
    return Path(value.removeprefix('\\\\?\\'))

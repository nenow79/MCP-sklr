"""Backup tasks.db i work_sessions.db do backup/ obok skryptu.

Dla spójności obu baz jako pary wstrzymaj zapisy na czas backupu.
"""
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


def backup_database(source: Path, destination: Path) -> None:
    uri = source.resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as src:
        with closing(sqlite3.connect(destination, timeout=10)) as dst:
            src.backup(dst, pages=256, sleep=0.1)
            if dst.execute('PRAGMA journal_mode=DELETE').fetchone()[0].lower() != 'delete':
                raise RuntimeError(f'Nie można ustawić trybu DELETE: {destination.name}')
            if dst.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise RuntimeError(f'Kontrola integralności nieudana: {destination.name}')


def main() -> int:
    base = Path(__file__).resolve().parent
    out = base / 'backup'
    names = ('tasks.db', 'work_sessions.db')
    staging = None
    try:
        for name in names:
            if not (base / name).is_file():
                raise FileNotFoundError(f'Brak bazy: {base / name}')
        out.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        final = out / f'sklr-{stamp}-{uuid4().hex[:8]}'
        staging = Path(tempfile.mkdtemp(prefix='.sklr-incomplete-', dir=out))
        for name in names:
            backup_database(base / name, staging / name)
        staging.rename(final)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        print(f'Backup nieudany: {exc}', file=sys.stderr)
        return 1
    finally:
        if staging is not None and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
    print(f'Backup gotowy. Obie bazy przeszły integrity_check.\n{final}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

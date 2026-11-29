"""Uruchamia bajty zweryfikowane przez serwer w osobnym interpreterze."""
import os
from pathlib import Path
import subprocess
import sys

_BOOTSTRAP = '''import sys
from pathlib import Path
path = sys.argv[1]
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(path).parent))
source = sys.stdin.buffer.read()
exec(compile(source, path, 'exec'), {'__name__': '__main__', '__file__': path, '__package__': None})
'''


def launch_verified(*, launcher_path: Path, source: bytes, extra_env, args=(), capture_confirmation=False):
    """Ścieżka jest metadanymi, nie źródłem kodu. Nie czeka na koniec procesu."""
    env = os.environ.copy()
    env.update(extra_env)
    child = subprocess.Popen(
        [sys.executable, '-I', '-u', '-c', _BOOTSTRAP, str(launcher_path), *args],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE if capture_confirmation else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False, env=env,
    )
    try:
        with_pipe = child.stdin
        try:
            with_pipe.write(source)
        finally:
            with_pipe.close()
    except Exception:
        try:
            child.kill()
        finally:
            if capture_confirmation and child.stdout is not None:
                child.stdout.close()
        raise RuntimeError('Nie udało się przekazać zweryfikowanej treści launchera.') from None
    return child

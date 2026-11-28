from hashlib import sha256
import io

from server.worker_launcher_verification import verify_launcher


def test_launcher_uses_verified_source_and_keeps_token_out_of_command(tmp_path, monkeypatch, capsys):
    from server import verified_worker_launcher

    path = tmp_path / 'start.py'
    original = b'# verified fixture\n'
    path.write_bytes(original)
    source = verify_launcher(path, sha256(original).hexdigest())
    assert source == original
    path.write_bytes(b'# replacement fixture\n')

    stdin = io.BytesIO()
    written = []
    real_write = stdin.write

    class Pipe:
        def write(self, data):
            written.append(data)
            return real_write(data)

        def close(self):
            stdin.close()

    token = 'fixture-only-token'
    calls = []

    def spawn(argv, **kwargs):
        calls.append(True)
        assert not any(token in str(arg) for arg in argv), 'Poświadczenie w argv'
        assert kwargs.get('shell', False) is False
        assert (kwargs['env'].get('SKLR_WORKER_TOKEN') == token) is True
        return type('Child', (), {'stdin': Pipe()})()

    monkeypatch.setattr(verified_worker_launcher.subprocess, 'Popen', spawn)
    verified_worker_launcher.launch_verified(
        launcher_path=path, source=source, extra_env={'SKLR_WORKER_TOKEN': token},
    )
    assert len(calls) == 1
    assert b''.join(written) == original
    out, err = capsys.readouterr()
    assert (token in out or token in err) is False

"""Zgodność task_origins ze schematem v1, wyłącznie na bazach tmp_path."""
from contextlib import closing
import sqlite3

import pytest

from tasks.store import TaskStore


# Zamrożony schemat v1. Nie importować _SCHEMA z kodu produkcyjnego:
# w przeciwnym razie test migracji zacznie tworzyć bazę bieżącą zamiast starej.
_V1_SCHEMA = """
CREATE TABLE tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    status TEXT NOT NULL,
    skill TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    script TEXT NOT NULL DEFAULT '',
    skill_dir TEXT NOT NULL DEFAULT '',
    script_preview TEXT NOT NULL DEFAULT '',
    args TEXT NOT NULL DEFAULT '[]',
    timeout INTEGER NOT NULL DEFAULT 60,
    command TEXT NOT NULL DEFAULT '[]',
    skill_hash TEXT NOT NULL DEFAULT '',
    approval_reason TEXT NOT NULL DEFAULT '',
    offer_trust INTEGER NOT NULL DEFAULT 0,
    decision TEXT NOT NULL DEFAULT '',
    decided_at TEXT,
    exit_code INTEGER,
    stdout TEXT NOT NULL DEFAULT '',
    stderr TEXT NOT NULL DEFAULT '',
    stdout_truncated INTEGER NOT NULL DEFAULT 0,
    stderr_truncated INTEGER NOT NULL DEFAULT 0,
    duration_s REAL,
    error TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'skill_script',
    title TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    sensitive INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_tasks_status ON tasks(status);
PRAGMA user_version = 1;
"""

_ORIGIN = {"job_id": "test-job-1", "worker_label": "Test worker"}


def _legacy_view(db):
    """Odtwarza kształt SELECT * używany przez stary TaskStore."""
    with closing(sqlite3.connect(db)) as conn:
        cursor = conn.execute("SELECT * FROM tasks ORDER BY id")
        rows = cursor.fetchall()
        columns = tuple(item[0] for item in cursor.description)
        schema = conn.execute("PRAGMA table_info(tasks)").fetchall()
        return columns, schema, rows


@pytest.fixture
def legacy_db(tmp_path):
    db = tmp_path / "legacy-tasks.db"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        conn.executescript(_V1_SCHEMA)
        conn.executemany(
            """INSERT INTO tasks
               (id, created_at, status, kind, decision, title, payload, stdout)
               VALUES (?, '2026-01-01T00:00:00+00:00', ?, 'file_edit', ?, ?, ?, ?)""",
            [
                (7, "done", "allow", "Zapis źródła", '{"paths":["a:x.txt"]}', "zapisano"),
                (12, "rejected", "deny", "Odrzucony zapis", '{"paths":["a:y.txt"]}', ""),
                (19, "awaiting_approval", "", "Oczekujący zapis", '{"paths":["a:z.txt"]}', ""),
            ],
        )
        conn.commit()
    return db


def test_origin_schema_upgrade_preserves_v1_tasks_and_is_idempotent(legacy_db):
    before = _legacy_view(legacy_db)
    for _ in range(2):
        with closing(TaskStore(str(legacy_db))) as store:
            assert store.get(7).decision == "allow"
            assert store.get(7).payload == {"paths": ["a:x.txt"]}
            assert store.get(12).decision == "deny"
            assert store.get(19).status.value == "awaiting_approval"
        assert _legacy_view(legacy_db) == before
        with closing(sqlite3.connect(legacy_db)) as conn:
            assert conn.execute("SELECT task_id FROM task_origins").fetchall() == []
            assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_worker_origin_survives_reopen_without_changing_v1_row_shape(legacy_db):
    before_columns, before_schema, before_rows = _legacy_view(legacy_db)
    with closing(TaskStore(str(legacy_db))) as store:
        task = store.create(origin=_ORIGIN, title="Nowa prośba")
        assert task.id > 19
    with closing(TaskStore(str(legacy_db))) as store:
        assert store.get(task.id).title == "Nowa prośba"
        with closing(sqlite3.connect(legacy_db)) as conn:
            assert conn.execute("SELECT task_id FROM task_origins").fetchall() == [(task.id,)]
    columns, schema, rows = _legacy_view(legacy_db)
    assert (columns, schema) == (before_columns, before_schema)
    assert rows[:-1] == before_rows
    assert rows[-1][0] == task.id


def test_origin_insert_failure_rolls_back_new_task(legacy_db):
    before = _legacy_view(legacy_db)
    with closing(TaskStore(str(legacy_db))) as store:
        with closing(sqlite3.connect(legacy_db)) as conn:
            conn.executescript("""
                CREATE TRIGGER fail_origin BEFORE INSERT ON task_origins
                BEGIN
                    SELECT RAISE(ABORT, 'test origin failure');
                END;
            """)
        with pytest.raises(sqlite3.IntegrityError, match="test origin failure"):
            store.create(origin=_ORIGIN, title="Nie powinno powstać")
        # Ten sam writer też nie może widzieć niezacommitowanego zadania.
        assert {task.id for task in store.list()} == {7, 12, 19}
        assert _legacy_view(legacy_db) == before
        # Późniejszy poprawny commit nie może utrwalić niekompletnego zadania.
        ordinary = store.create(title="Zwykła prośba")
    columns, schema, rows = _legacy_view(legacy_db)
    assert (columns, schema) == before[:2]
    assert rows[:-1] == before[2]
    assert rows[-1][0] == ordinary.id
    with closing(sqlite3.connect(legacy_db)) as conn:
        assert conn.execute("SELECT task_id FROM task_origins").fetchall() == []

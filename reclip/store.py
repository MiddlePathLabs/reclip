"""The authoritative job database.

Every piece of download state lives here and nowhere else: no in-memory job
dict, no sidecar history file. Each operation opens a short-lived connection,
which keeps the store usable from request threads, worker threads and the
retention sweeper without a connection pool or cross-thread sharing.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from pathlib import Path

SCHEMA_VERSION = 1

STATES = frozenset({
    "preparing",
    "downloading",
    "processing",
    "cancelling",
    "cancelled",
    "completed",
    "failed",
    "interrupted",
    "deleting",
    "deleted",
})

# States in which a job owns a running child process.
ACTIVE_STATES = frozenset({"preparing", "downloading", "processing"})
# States a user may cancel.
CANCELLABLE_STATES = ACTIVE_STATES
# States a user may resume or restart.
RESUMABLE_STATES = frozenset({"cancelled", "failed", "interrupted"})
# States whose media may be deleted.
DELETABLE_STATES = frozenset({"cancelled", "completed", "failed", "interrupted"})
# States whose files must never be swept while they are still in use.
TERMINAL_STATES = frozenset({"cancelled", "completed", "failed", "interrupted"})

_WRITABLE = {
    "source_url", "title", "uploader", "duration", "format_choice",
    "requested_format_id", "playlist_index", "state", "plan_json",
    "progress_json", "error_code", "error_message", "final_relpath",
    "filename", "size_bytes", "finished_at", "thumbnail_relpath",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id              TEXT PRIMARY KEY,
    source_url          TEXT,
    title               TEXT,
    uploader            TEXT,
    duration            REAL,
    format_choice       TEXT NOT NULL,
    requested_format_id TEXT,
    playlist_index      INTEGER,
    state               TEXT NOT NULL,
    attempt_no          INTEGER NOT NULL DEFAULT 0,
    plan_json           TEXT,
    progress_json       TEXT,
    error_code          TEXT,
    error_message       TEXT,
    final_relpath       TEXT,
    filename            TEXT,
    size_bytes          INTEGER,
    thumbnail_relpath   TEXT,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    finished_at         REAL
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created_at DESC, job_id DESC);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE TABLE IF NOT EXISTS attempts (
    job_id     TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    exit_code  INTEGER,
    outcome    TEXT NOT NULL,
    PRIMARY KEY (job_id, attempt_no)
);
CREATE TABLE IF NOT EXISTS service_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class JobStoreError(RuntimeError):
    """The database could not be used safely."""


def _json(value):
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _decode(value):
    if value is None:
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


# Columns that hold JSON; decoded on read and encoded on write so callers only
# ever see (and supply) plain Python values.
_JSON_COLUMNS = ("plan_json", "progress_json")


def _to_row_value(name, value):
    return _json(value) if name in _JSON_COLUMNS else value


def _from_row(row):
    job = dict(row)
    for name in _JSON_COLUMNS:
        job[name] = _decode(job.get(name))
    return job


def encode_cursor(created_at, job_id):
    payload = json.dumps(
        {"c": created_at, "j": job_id}, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_cursor(cursor):
    if cursor is None:
        return None
    if not isinstance(cursor, str) or not cursor or len(cursor) > 256:
        raise ValueError("Invalid cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        created_at = float(data["c"])
        job_id = data["j"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("Invalid cursor") from None
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("Invalid cursor")
    return created_at, job_id


class JobStore:
    def __init__(self, db_path):
        self.db_path = Path(db_path)

    # -- plumbing ---------------------------------------------------------
    def _connect(self):
        connection = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def initialize(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            with connection:
                connection.executescript(f"BEGIN IMMEDIATE;\n{_SCHEMA}\nCOMMIT;")
                connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        finally:
            connection.close()

    def _write(self, mutate):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            result = mutate(connection)
            connection.commit()
            return result
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _read(self, query, params=()):
        connection = self._connect()
        try:
            return connection.execute(query, params).fetchall()
        finally:
            connection.close()

    # -- creation ---------------------------------------------------------
    def create(self, job_id, *, source_url, title, uploader, duration, format_choice,
               requested_format_id, playlist_index, plan):
        now = time.time()
        self._write(lambda conn: conn.execute(
            """
            INSERT INTO jobs (
                job_id, source_url, title, uploader, duration, format_choice,
                requested_format_id, playlist_index, state, attempt_no, plan_json,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,'preparing',0,?,?,?)
            """,
            (
                job_id, source_url, title, uploader, duration, format_choice,
                requested_format_id, playlist_index, _json(plan), now, now,
            ),
        ))
        return self.get(job_id)

    def get(self, job_id):
        rows = self._read("SELECT * FROM jobs WHERE job_id=?", (job_id,))
        return _from_row(rows[0]) if rows else None

    # -- state ------------------------------------------------------------
    def update(self, job_id, **fields):
        unknown = set(fields) - _WRITABLE
        if unknown:
            raise JobStoreError(f"Refusing to write unknown job fields: {sorted(unknown)}")
        if not fields:
            return self.get(job_id)
        assignments = ", ".join(f"{name}=?" for name in fields)
        params = [_to_row_value(name, fields[name]) for name in fields]
        self._write(lambda conn: conn.execute(
            f"UPDATE jobs SET {assignments}, updated_at=? WHERE job_id=?",
            (*params, time.time(), job_id),
        ))
        return self.get(job_id)

    def transition(self, job_id, from_states, state, **fields):
        """Move a job to *state* only if it is currently in *from_states*.

        Returns True when the transition was applied. Conditional transitions
        are what keep a cancel that races completion from overwriting a finished
        job, and a finished job from overwriting a cancel.
        """
        if state not in STATES:
            raise JobStoreError(f"Unknown job state {state!r}")
        allowed = tuple(from_states)
        if not allowed:
            raise JobStoreError("A transition needs at least one source state")
        unknown = set(fields) - _WRITABLE
        if unknown:
            raise JobStoreError(f"Refusing to write unknown job fields: {sorted(unknown)}")
        assignments = "".join(f", {name}=?" for name in fields)
        params = [_to_row_value(name, fields[name]) for name in fields]
        placeholders = ",".join("?" * len(allowed))
        return self._write(lambda conn: conn.execute(
            f"UPDATE jobs SET state=?{assignments}, updated_at=? "
            f"WHERE job_id=? AND state IN ({placeholders})",
            (state, *params, time.time(), job_id, *allowed),
        ).rowcount == 1)

    def set_state(self, job_id, state, **fields):
        if state not in STATES:
            raise JobStoreError(f"Unknown job state {state!r}")
        return self.update(job_id, state=state, **fields)

    def finish(self, job_id, state, *, only_from=None, **fields):
        """Move a job into a terminal state and stamp its finish time."""
        if state not in TERMINAL_STATES:
            raise JobStoreError(f"{state!r} is not a terminal state")
        if only_from is not None:
            return self.transition(
                job_id, tuple(only_from), state, finished_at=time.time(), **fields
            )
        return self.update(job_id, state=state, finished_at=time.time(), **fields)

    # -- attempts ---------------------------------------------------------
    def begin_attempt(self, job_id, state="preparing"):
        """Claim the next attempt number for a job. Returns ``(attempt_no)``."""
        now = time.time()

        def mutate(conn):
            row = conn.execute(
                "SELECT attempt_no FROM jobs WHERE job_id=?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            attempt_no = int(row["attempt_no"]) + 1
            conn.execute(
                "UPDATE jobs SET attempt_no=?, state=?, error_code=NULL, "
                "error_message=NULL, updated_at=? WHERE job_id=?",
                (attempt_no, state, now, job_id),
            )
            conn.execute(
                "INSERT INTO attempts (job_id, attempt_no, started_at, outcome) "
                "VALUES (?,?,?,'running')",
                (job_id, attempt_no, now),
            )
            return attempt_no

        attempt_no = self._write(mutate)
        if attempt_no is None:
            return None
        return attempt_no

    def finish_attempt(self, job_id, attempt_no, outcome, exit_code=None):
        if outcome not in {"completed", "failed", "interrupted", "cancelled"}:
            raise JobStoreError(f"Invalid attempt outcome {outcome!r}")
        return self._write(lambda conn: conn.execute(
            "UPDATE attempts SET finished_at=?, exit_code=?, outcome=? "
            "WHERE job_id=? AND attempt_no=? AND outcome='running'",
            (time.time(), exit_code, outcome, job_id, attempt_no),
        ).rowcount == 1)

    def attempts(self, job_id):
        rows = self._read(
            "SELECT * FROM attempts WHERE job_id=? ORDER BY attempt_no", (job_id,)
        )
        return [dict(row) for row in rows]

    # -- queries ----------------------------------------------------------
    def list(self, limit=50, cursor=None, states=None):
        bounded = max(1, min(int(limit), 200))
        clauses = []
        params = []
        if states:
            unknown = set(states) - STATES
            if unknown:
                raise JobStoreError(f"Unknown job states {sorted(unknown)}")
            clauses.append(f"state IN ({','.join('?' * len(states))})")
            params.extend(states)
        if cursor:
            created_at, job_id = decode_cursor(cursor)
            clauses.append("(created_at < ? OR (created_at = ? AND job_id < ?))")
            params.extend([created_at, created_at, job_id])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._read(
            f"SELECT * FROM jobs {where} ORDER BY created_at DESC, job_id DESC LIMIT ?",
            (*params, bounded + 1),
        )
        items = [_from_row(row) for row in rows[:bounded]]
        next_cursor = None
        if len(rows) > bounded:
            last = items[-1]
            next_cursor = encode_cursor(last["created_at"], last["job_id"])
        return items, next_cursor

    def count_active(self):
        rows = self._read(
            "SELECT COUNT(*) AS n FROM jobs WHERE state IN (?,?,?,?)",
            (*ACTIVE_STATES, "cancelling"),
        )
        return int(rows[0]["n"]) if rows else 0

    def active_jobs(self):
        rows = self._read(
            "SELECT * FROM jobs WHERE state IN (?,?,?,?)",
            (*ACTIVE_STATES, "cancelling"),
        )
        return [_from_row(row) for row in rows]

    def completed_with_media(self):
        """Every completed job that still references a file, oldest first.

        Deliberately unpaged: the retention quota has to see the whole set, or
        it under-counts usage and silently stops enforcing once a page fills up.
        """
        rows = self._read(
            "SELECT * FROM jobs WHERE state='completed' AND final_relpath IS NOT NULL "
            "ORDER BY finished_at ASC, created_at ASC"
        )
        return [_from_row(row) for row in rows]

    def deleting_jobs(self):
        """Jobs whose deletion was interrupted, to be finished at startup."""
        rows = self._read("SELECT * FROM jobs WHERE state='deleting'")
        return [_from_row(row) for row in rows]

    def terminal_jobs_older_than(self, cutoff):
        rows = self._read(
            "SELECT * FROM jobs WHERE state IN (?,?,?,?) AND finished_at IS NOT NULL "
            "AND finished_at < ? ORDER BY finished_at ASC",
            (*TERMINAL_STATES, cutoff),
        )
        return [_from_row(row) for row in rows]

    # -- deletion ---------------------------------------------------------
    def begin_delete(self, job_id):
        return self._write(lambda conn: conn.execute(
            "UPDATE jobs SET state='deleting', updated_at=? "
            "WHERE job_id=? AND state IN (?,?,?,?)",
            (time.time(), job_id, *DELETABLE_STATES),
        ).rowcount == 1)

    def finish_delete(self, job_id):
        def mutate(conn):
            conn.execute("DELETE FROM attempts WHERE job_id=?", (job_id,))
            return conn.execute(
                """
                UPDATE jobs SET source_url=NULL, title=NULL, uploader=NULL,
                    duration=NULL, format_choice='deleted', requested_format_id=NULL,
                    playlist_index=NULL, plan_json=NULL, progress_json=NULL,
                    error_code=NULL, error_message=NULL, final_relpath=NULL,
                    filename=NULL, size_bytes=NULL, thumbnail_relpath=NULL,
                    state='deleted', updated_at=?
                WHERE job_id=? AND state='deleting'
                """,
                (time.time(), job_id),
            ).rowcount == 1

        return self._write(mutate)

    def expire(self, job_id):
        """Forget a job's files but keep its row so history still lists it."""
        return self._write(lambda conn: conn.execute(
            "UPDATE jobs SET final_relpath=NULL, thumbnail_relpath=NULL, "
            "size_bytes=NULL, updated_at=? WHERE job_id=? AND state='completed'",
            (time.time(), job_id),
        ).rowcount == 1)

    # -- recovery ---------------------------------------------------------
    def recover(self):
        """Mark attempts left running by a previous process as interrupted.

        A job whose child died with the container is not silently restarted:
        it moves to ``interrupted`` so the user can resume it deliberately with
        the files that are already on disk.
        """
        now = time.time()

        def mutate(conn):
            rows = conn.execute(
                "SELECT job_id, attempt_no, state FROM jobs WHERE state IN (?,?,?,?)",
                (*ACTIVE_STATES, "cancelling"),
            ).fetchall()
            recovered = []
            for row in rows:
                state = "cancelled" if row["state"] == "cancelling" else "interrupted"
                conn.execute(
                    "UPDATE jobs SET state=?, error_code=?, error_message=?, "
                    "updated_at=? WHERE job_id=? AND state=?",
                    (state, "interrupted", "Download was interrupted by a restart",
                     now, row["job_id"], row["state"]),
                )
                conn.execute(
                    "UPDATE attempts SET finished_at=?, outcome='interrupted' "
                    "WHERE job_id=? AND attempt_no=? AND outcome='running'",
                    (now, row["job_id"], row["attempt_no"]),
                )
                recovered.append(row["job_id"])
            return recovered

        return self._write(mutate)

    # -- metadata ---------------------------------------------------------
    def meta_get(self, key, default=None):
        rows = self._read("SELECT value FROM service_meta WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    def meta_set(self, key, value):
        self._write(lambda conn: conn.execute(
            "INSERT INTO service_meta(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        ))

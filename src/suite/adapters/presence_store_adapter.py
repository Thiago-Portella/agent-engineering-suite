# Role: adapter
"""Adaptador SQLite WAL em PLUGIN_DATA com papéis de sessão, fila tipada de subagentes e esquemas de verificação."""

import atexit
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from suite.adapters.plugin_data_paths import append_diagnostic_log, presence_db_path
from suite.adapters.subagent_binding_adapter import BINDINGS_SCHEMA_SQL, lookup_binding
from suite.policies.agent_gate_policy import normalize_agent_role

ACTIVE_HEARTBEAT_TTL_SECONDS = 180.0
IDLE_FILE_TTL_SECONDS = 1200.0
SUBAGENT_GRACE_SECONDS = 120.0
_INITIALIZED_DBS: set[str | tuple[str, int]] = set()
_GENERIC_ROLES = frozenset({"", "main", "subagent"})
_CACHED_TEST_CONN: tuple[str, sqlite3.Connection] | None = None


class _PooledConn:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
    def close(self) -> None:
        return None
    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def _close_cached_test_conn() -> None:
    global _CACHED_TEST_CONN
    if _CACHED_TEST_CONN is not None:
        try:
            _CACHED_TEST_CONN[1].close()
        except sqlite3.Error as exc:
            append_diagnostic_log("presence_store", f"Falha ao fechar cache: {exc}")
        _CACHED_TEST_CONN = None


atexit.register(_close_cached_test_conn)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_sessions (conversation_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL DEFAULT '', agent_role TEXT NOT NULL DEFAULT 'main', repo_root TEXT NOT NULL, workspace_path TEXT NOT NULL, model_name TEXT NOT NULL, current_task TEXT NOT NULL, status TEXT NOT NULL, started_at REAL NOT NULL, last_heartbeat_at REAL NOT NULL, last_notified_peers_hash TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_sessions_repo_hb ON agent_sessions(repo_root, last_heartbeat_at);
CREATE TABLE IF NOT EXISTS agent_touched_files (conversation_id TEXT NOT NULL, repo_root TEXT NOT NULL, rel_path TEXT NOT NULL, touched_at REAL NOT NULL, PRIMARY KEY (conversation_id, rel_path), FOREIGN KEY (conversation_id) REFERENCES agent_sessions(conversation_id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS idx_touched_repo_path ON agent_touched_files(repo_root, rel_path);
CREATE TABLE IF NOT EXISTS agent_handshakes (sender_id TEXT NOT NULL, recipient_id TEXT NOT NULL, repo_root TEXT NOT NULL, message_excerpt TEXT NOT NULL, sent_at REAL NOT NULL, PRIMARY KEY (sender_id, recipient_id));
CREATE TABLE IF NOT EXISTS agent_file_alignments (sender_root_id TEXT NOT NULL, recipient_root_id TEXT NOT NULL, repo_root TEXT NOT NULL, message_text TEXT NOT NULL, sent_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_alignments_pair ON agent_file_alignments(sender_root_id, recipient_root_id, repo_root);
CREATE TABLE IF NOT EXISTS subagent_spawns (parent_id TEXT NOT NULL, root_session_id TEXT NOT NULL DEFAULT '', agent_role TEXT NOT NULL DEFAULT 'subagent', remaining_slots INTEGER NOT NULL DEFAULT 1, repo_root TEXT NOT NULL, spawned_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS verification_trees (root_session_id TEXT PRIMARY KEY, repo_root TEXT NOT NULL DEFAULT '', dirty_code INTEGER NOT NULL DEFAULT 0, new_prod_files_json TEXT NOT NULL DEFAULT '[]', touched_files_json TEXT NOT NULL DEFAULT '[]', pre_cmd_snapshot_json TEXT NOT NULL DEFAULT '[]', last_edit_ts REAL NOT NULL DEFAULT 0.0, last_verified_ts REAL NOT NULL DEFAULT 0.0, last_verified_cmd TEXT NOT NULL DEFAULT '', last_verified_digest TEXT NOT NULL DEFAULT '', async_wait_ts REAL NOT NULL DEFAULT 0.0);
CREATE TABLE IF NOT EXISTS review_verdicts (root_session_id TEXT NOT NULL, reviewer_role TEXT NOT NULL, reviewer_conv_id TEXT NOT NULL, verdict TEXT NOT NULL, files_digest TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', recorded_at REAL NOT NULL, PRIMARY KEY (root_session_id, reviewer_role));
""" + BINDINGS_SCHEMA_SQL


class PresenceStoreAdapter:
    """Gerencia conexão SQLite WAL em PLUGIN_DATA fechando descritores deterministicamente."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or presence_db_path()
        self._db_key = os.path.abspath(str(self.db_path))
        if self._db_key not in _INITIALIZED_DBS or not self.db_path.is_file():
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._ensure_schema()

    def connect(self, *, init_wal: bool = False) -> sqlite3.Connection:
        global _CACHED_TEST_CONN
        if os.environ.get("SUITE_DATA_DIR") and not init_wal:
            key = self._db_key
            if _CACHED_TEST_CONN is not None and _CACHED_TEST_CONN[0] == key:
                return _PooledConn(_CACHED_TEST_CONN[1])  # type: ignore[return-value] — proxy compatível com sqlite3.Connection
            _close_cached_test_conn()
            raw = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            raw.row_factory = sqlite3.Row
            raw.execute("PRAGMA synchronous=OFF;")
            raw.execute("PRAGMA foreign_keys=ON;")
            raw.execute("PRAGMA busy_timeout=5000;")
            _CACHED_TEST_CONN = (key, raw)
            return _PooledConn(raw)  # type: ignore[return-value] — proxy compatível com sqlite3.Connection
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if init_wal:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=OFF;" if os.environ.get("SUITE_DATA_DIR") else "PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _ensure_schema(self) -> None:
        resolved = self._db_key
        if self.db_path.is_file() and (resolved, self.db_path.stat().st_ctime_ns) in _INITIALIZED_DBS:
            return
        with closing(self.connect(init_wal=True)) as conn:
            conn.executescript(SCHEMA_SQL)
            migrations = (
                ("agent_sessions", "agent_role", "TEXT NOT NULL DEFAULT 'main'"),
                ("subagent_spawns", "agent_role", "TEXT NOT NULL DEFAULT 'subagent'"),
                ("subagent_spawns", "remaining_slots", "INTEGER NOT NULL DEFAULT 1"),
                ("verification_trees", "async_wait_ts", "REAL NOT NULL DEFAULT 0.0"),
            )
            cols_cache: dict[str, set[str]] = {}
            for tbl, col, spec in migrations:
                cols = cols_cache.setdefault(tbl, {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()})
                if col not in cols:
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {spec}")
        if self.db_path.is_file():
            _INITIALIZED_DBS.add((resolved, self.db_path.stat().st_ctime_ns))
            _INITIALIZED_DBS.add(resolved)

    def _find_root_from_spawn_or_tree(
        self, conn: sqlite3.Connection, conversation_id: str, repo_root: str, now_ts: float
    ) -> str:
        cutoff = now_ts - SUBAGENT_GRACE_SECONDS
        spawn = conn.execute(
            "SELECT parent_id, root_session_id FROM subagent_spawns "
            "WHERE repo_root = ? AND spawned_at >= ? AND parent_id != ? AND remaining_slots > 0 "
            "ORDER BY spawned_at ASC LIMIT 1",
            (repo_root, cutoff, conversation_id),
        ).fetchone()
        if spawn is not None:
            return spawn["root_session_id"] or spawn["parent_id"]
        top_active = conn.execute(
            "SELECT DISTINCT root_session_id FROM agent_sessions "
            "WHERE repo_root = ? AND conversation_id != ? "
            "AND status = 'ACTIVE' AND last_heartbeat_at >= ? AND current_task != ''",
            (repo_root, conversation_id, now_ts - ACTIVE_HEARTBEAT_TTL_SECONDS),
        ).fetchall()
        return top_active[0]["root_session_id"] if len(top_active) == 1 else conversation_id

    def _resolve_root_and_role_for_new_session(
        self, conn: sqlite3.Connection, conversation_id: str, repo_root: str,
        current_task: str, now_ts: float, explicit_role: str = "",
    ) -> tuple[str, str]:
        if (direct := lookup_binding(conn, conversation_id)) is not None:
            return direct
        norm_explicit = normalize_agent_role(explicit_role) if (explicit_role or "").strip() else ""
        if norm_explicit not in _GENERIC_ROLES:
            return self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts), norm_explicit
        if current_task:
            return conversation_id, "main"
        spawn = conn.execute(
            "SELECT rowid, parent_id, root_session_id, agent_role, remaining_slots FROM subagent_spawns "
            "WHERE repo_root = ? AND spawned_at >= ? AND parent_id != ? AND remaining_slots > 0 "
            "ORDER BY spawned_at ASC LIMIT 1",
            (repo_root, now_ts - SUBAGENT_GRACE_SECONDS, conversation_id),
        ).fetchone()
        if spawn is not None:
            rem = int(spawn["remaining_slots"]) - 1
            if rem <= 0:
                conn.execute("DELETE FROM subagent_spawns WHERE rowid = ?", (spawn["rowid"],))
            else:
                conn.execute("UPDATE subagent_spawns SET remaining_slots = ? WHERE rowid = ?", (rem, spawn["rowid"]))
            return (spawn["root_session_id"] or spawn["parent_id"]), normalize_agent_role(spawn["agent_role"])
        root_id = self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
        return (root_id, "subagent") if root_id != conversation_id else (conversation_id, "main")

    def upsert_session(
        self, conversation_id: str, repo_root: str, workspace_path: str, model_name: str,
        current_task: str, status: str, now_ts: float, explicit_role: str = "",
    ) -> str:
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT conversation_id, root_session_id, agent_role, current_task "
                    "FROM agent_sessions WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if existing is None:
                    root_id, ag_role = self._resolve_root_and_role_for_new_session(
                        conn, conversation_id, repo_root, current_task, now_ts, explicit_role
                    )
                    conn.execute(
                        "INSERT INTO agent_sessions (conversation_id, root_session_id, agent_role, repo_root, "
                        "workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (conversation_id, root_id, ag_role, repo_root, workspace_path, model_name, current_task, status, now_ts, now_ts),
                    )
                else:
                    direct = lookup_binding(conn, conversation_id)
                    norm_explicit = normalize_agent_role(explicit_role) if (explicit_role or "").strip() else ""
                    if direct is not None:
                        root_id, ag_role = direct
                    elif norm_explicit not in _GENERIC_ROLES:
                        root_id = existing["root_session_id"] or conversation_id
                        if root_id == conversation_id:
                            root_id = self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
                        ag_role = norm_explicit
                    else:
                        root_id = existing["root_session_id"] or conversation_id
                        ag_role = normalize_agent_role(existing["agent_role"])
                    conn.execute(
                        "UPDATE agent_sessions SET root_session_id = ?, agent_role = ?, repo_root = ?, "
                        "workspace_path = ?, model_name = ?, current_task = ?, status = ?, last_heartbeat_at = ? "
                        "WHERE conversation_id = ?",
                        (root_id, ag_role, repo_root, workspace_path, model_name, current_task or existing["current_task"], status, now_ts, conversation_id),
                    )
                conn.execute("COMMIT")
                return root_id
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get_session_identity(self, conversation_id: str) -> tuple[str, str]:
        """Retorna (root_session_id, agent_role) da sessão consultada."""
        if not conversation_id:
            return "default", "main"
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT root_session_id, agent_role FROM agent_sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row:
                return (row["root_session_id"] or conversation_id), normalize_agent_role(row["agent_role"])
            return conversation_id, "main"

    def get_root_session_id(self, conversation_id: str) -> str:
        return self.get_session_identity(conversation_id)[0]

    def get_notified_hash(self, conversation_id: str) -> str:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT last_notified_peers_hash FROM agent_sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return row["last_notified_peers_hash"] if row else ""

    def update_notified_hash(self, conversation_id: str, peers_hash: str) -> None:
        with closing(self.connect()) as conn:
            conn.execute(
                "UPDATE agent_sessions SET last_notified_peers_hash = ? WHERE conversation_id = ?",
                (peers_hash, conversation_id),
            )

    def mark_session_status(self, conversation_id: str, status: str, now_ts: float) -> None:
        with closing(self.connect()) as conn:
            conn.execute(
                "UPDATE agent_sessions SET status = ?, last_heartbeat_at = ? WHERE conversation_id = ?",
                (status, now_ts, conversation_id),
            )

    def clear_stale(self, now_ts: float, ttl_sec: float = IDLE_FILE_TTL_SECONDS) -> int:
        cutoff = now_ts - ttl_sec
        with closing(self.connect()) as conn:
            cur = conn.execute("DELETE FROM agent_sessions WHERE last_heartbeat_at < ?", (cutoff,))
            conn.execute("DELETE FROM subagent_direct_bindings WHERE bound_at < ?", (cutoff,))
            return cur.rowcount

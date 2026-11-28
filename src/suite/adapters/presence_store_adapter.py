# Role: adapter
"""Adaptador SQLite WAL em PLUGIN_DATA com closing() explícito e verificação rápida de esquema."""

import sqlite3
from contextlib import closing
from pathlib import Path

from suite.adapters.plugin_data_paths import presence_db_path

ACTIVE_HEARTBEAT_TTL_SECONDS = 180.0
IDLE_FILE_TTL_SECONDS = 1200.0
SUBAGENT_GRACE_SECONDS = 120.0

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_sessions (
    conversation_id TEXT PRIMARY KEY,
    root_session_id TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    model_name TEXT NOT NULL,
    current_task TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL NOT NULL,
    last_heartbeat_at REAL NOT NULL,
    last_notified_peers_hash TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_repo_hb
    ON agent_sessions(repo_root, last_heartbeat_at);
CREATE TABLE IF NOT EXISTS agent_touched_files (
    conversation_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    touched_at REAL NOT NULL,
    PRIMARY KEY (conversation_id, rel_path),
    FOREIGN KEY (conversation_id) REFERENCES agent_sessions(conversation_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_touched_repo_path
    ON agent_touched_files(repo_root, rel_path);
CREATE TABLE IF NOT EXISTS agent_handshakes (
    sender_id TEXT NOT NULL,
    recipient_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    message_excerpt TEXT NOT NULL,
    sent_at REAL NOT NULL,
    PRIMARY KEY (sender_id, recipient_id)
);
CREATE TABLE IF NOT EXISTS agent_file_alignments (
    sender_root_id TEXT NOT NULL,
    recipient_root_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    message_text TEXT NOT NULL,
    sent_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alignments_pair
    ON agent_file_alignments(sender_root_id, recipient_root_id, repo_root);
CREATE TABLE IF NOT EXISTS subagent_spawns (
    parent_id TEXT NOT NULL,
    root_session_id TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL,
    spawned_at REAL NOT NULL
);
"""


class PresenceStoreAdapter:
    """Gerencia conexão SQLite WAL em PLUGIN_DATA fechando descritores deterministicamente."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or presence_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _ensure_schema(self) -> None:
        with closing(self.connect()) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='subagent_spawns'"
            ).fetchone()
            if exists is None:
                with conn:
                    conn.executescript(SCHEMA_SQL)

    def _resolve_root_for_new_session(
        self, conn: sqlite3.Connection, conversation_id: str, repo_root: str, current_task: str, now_ts: float
    ) -> str:
        # Chats iniciados explicitamente pelo humano possuem lastUserInput preenchido e são raízes de topo
        if current_task:
            return conversation_id
        cutoff = now_ts - SUBAGENT_GRACE_SECONDS
        spawn = conn.execute(
            "SELECT rowid, parent_id, root_session_id FROM subagent_spawns "
            "WHERE repo_root = ? AND spawned_at >= ? AND parent_id != ? "
            "ORDER BY spawned_at DESC LIMIT 1",
            (repo_root, cutoff, conversation_id),
        ).fetchone()
        if spawn is not None:
            conn.execute("DELETE FROM subagent_spawns WHERE rowid = ?", (spawn["rowid"],))
            return spawn["root_session_id"] or spawn["parent_id"]
        active_cutoff = now_ts - ACTIVE_HEARTBEAT_TTL_SECONDS
        top_active = conn.execute(
            "SELECT DISTINCT root_session_id FROM agent_sessions "
            "WHERE repo_root = ? AND conversation_id != ? "
            "AND status = 'ACTIVE' AND last_heartbeat_at >= ? AND current_task != ''",
            (repo_root, conversation_id, active_cutoff),
        ).fetchall()
        if len(top_active) == 1:
            return top_active[0]["root_session_id"]
        return conversation_id

    def upsert_session(
        self,
        conversation_id: str,
        repo_root: str,
        workspace_path: str,
        model_name: str,
        current_task: str,
        status: str,
        now_ts: float,
    ) -> str:
        with closing(self.connect()) as conn, conn:
            existing = conn.execute(
                "SELECT conversation_id, root_session_id, current_task "
                "FROM agent_sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if existing is None:
                root_id = self._resolve_root_for_new_session(
                    conn, conversation_id, repo_root, current_task, now_ts
                )
                conn.execute(
                    "INSERT INTO agent_sessions ("
                    "conversation_id, root_session_id, repo_root, workspace_path, "
                    "model_name, current_task, status, started_at, last_heartbeat_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (conversation_id, root_id, repo_root, workspace_path, model_name, current_task, status, now_ts, now_ts),
                )
            else:
                root_id = existing["root_session_id"] or conversation_id
                task_to_save = current_task or existing["current_task"]
                conn.execute(
                    "UPDATE agent_sessions SET root_session_id = ?, repo_root = ?, workspace_path = ?, "
                    "model_name = ?, current_task = ?, status = ?, last_heartbeat_at = ? "
                    "WHERE conversation_id = ?",
                    (root_id, repo_root, workspace_path, model_name, task_to_save, status, now_ts, conversation_id),
                )
            return root_id

    def get_root_session_id(self, conversation_id: str) -> str:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT root_session_id FROM agent_sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return row["root_session_id"] if (row and row["root_session_id"]) else conversation_id

    def get_notified_hash(self, conversation_id: str) -> str:
        with closing(self.connect()) as conn:
            row = conn.execute(
                "SELECT last_notified_peers_hash FROM agent_sessions WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            return row["last_notified_peers_hash"] if row else ""

    def update_notified_hash(self, conversation_id: str, peers_hash: str) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "UPDATE agent_sessions SET last_notified_peers_hash = ? WHERE conversation_id = ?",
                (peers_hash, conversation_id),
            )

    def mark_session_status(self, conversation_id: str, status: str, now_ts: float) -> None:
        with closing(self.connect()) as conn, conn:
            conn.execute(
                "UPDATE agent_sessions SET status = ?, last_heartbeat_at = ? WHERE conversation_id = ?",
                (status, now_ts, conversation_id),
            )

    def clear_stale(self, now_ts: float, ttl_sec: float = IDLE_FILE_TTL_SECONDS) -> int:
        cutoff = now_ts - ttl_sec
        with closing(self.connect()) as conn, conn:
            cur = conn.execute("DELETE FROM agent_sessions WHERE last_heartbeat_at < ?", (cutoff,))
            return cur.rowcount

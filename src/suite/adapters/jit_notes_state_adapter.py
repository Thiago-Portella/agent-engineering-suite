# Role: adapter
"""Adaptador SQLite WAL em $PLUGIN_DATA/presence_mesh.db para deduplicação JIT (root_session_id, note_id)."""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.subagent_binding_adapter import lookup_binding

_LOGGER = logging.getLogger(__name__)
_JIT_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS session_injected_notes ("
    "root_session_id TEXT NOT NULL, "
    "note_id TEXT NOT NULL, "
    "injected_at REAL NOT NULL, "
    "PRIMARY KEY (root_session_id, note_id)"
    ");"
)
_DbKey = tuple[str, int, int]
_ENSURED_JIT_DBS: set[_DbKey] = set()


def _db_identity(db_path: Path) -> _DbKey | None:
    try:
        st = db_path.stat()
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao inspecionar '%s': %s", db_path.name, exc)
        return None
    return None if st.st_ino == 0 else (str(db_path.resolve(strict=False)), st.st_dev, st.st_ino)


class JitNotesStateAdapter:
    """Persiste e consulta IDs de knowledge_notes já injetados via JIT por árvore de sessão."""

    def __init__(self, store: PresenceStoreAdapter | None = None) -> None:
        self.store = store or PresenceStoreAdapter()

    def _ensure_table(self, conn: sqlite3.Connection) -> None:
        key = _db_identity(self.store.db_path)
        if key is not None and key in _ENSURED_JIT_DBS:
            return
        conn.execute(_JIT_SCHEMA_SQL)
        new_key = _db_identity(self.store.db_path)
        if new_key is not None:
            if len(_ENSURED_JIT_DBS) >= 256:
                _ENSURED_JIT_DBS.clear()
            _ENSURED_JIT_DBS.add(new_key)

    def resolve_root_and_injected_ids(self, conversation_id: str) -> tuple[str, set[str]]:
        """Resolve root_session_id e note_ids já injetados em uma única conexão SQLite."""
        conv = str(conversation_id or "").strip()
        if not conv:
            return "default", self.get_injected_note_ids("default")
        with closing(self.store.connect()) as conn:
            direct = lookup_binding(conn, conv)
            if direct is not None:
                root_id = direct[0]
            else:
                row = conn.execute(
                    "SELECT root_session_id FROM agent_sessions WHERE conversation_id = ?;",
                    (conv,),
                ).fetchone()
                root_id = str(row["root_session_id"] or conv) if row else conv
            self._ensure_table(conn)
            rows = conn.execute(
                "SELECT note_id FROM session_injected_notes WHERE root_session_id = ?;",
                (root_id,),
            ).fetchall()
        return root_id, {str(r["note_id"]) for r in rows if r["note_id"]}

    def get_injected_note_ids(self, root_session_id: str) -> set[str]:
        """Retorna o conjunto de note_ids já injetados para root_session_id."""
        sid = str(root_session_id or "").strip()
        if not sid:
            return set()
        with closing(self.store.connect()) as conn:
            self._ensure_table(conn)
            rows = conn.execute(
                "SELECT note_id FROM session_injected_notes WHERE root_session_id = ?;",
                (sid,),
            ).fetchall()
        return {str(row["note_id"]) for row in rows if row["note_id"]}

    def mark_notes_injected(
        self, root_session_id: str, note_ids: list[str] | tuple[str, ...], *, now_ts: float | None = None,
    ) -> list[str]:
        """Registra atomicamente note_ids ainda não injetados e retorna os IDs efetivamente inseridos."""
        sid = str(root_session_id or "").strip()
        clean_ids = [str(nid).strip() for nid in note_ids if str(nid or "").strip()]
        if not sid or not clean_ids:
            return []
        ts = time.time() if now_ts is None else float(now_ts)
        inserted: list[str] = []
        with closing(self.store.connect()) as conn:
            self._ensure_table(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for nid in clean_ids:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO session_injected_notes (root_session_id, note_id, injected_at) "
                        "VALUES (?, ?, ?);",
                        (sid, nid, ts),
                    )
                    if cur.rowcount == 1:
                        inserted.append(nid)
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        self.store.mark_initialized()
        return inserted

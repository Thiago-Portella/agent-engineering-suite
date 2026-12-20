# Role: adapter
"""Adaptador SQLite WAL em $PLUGIN_DATA/presence_mesh.db para estado JIT e fila session_pending_jit_context."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from suite.adapters.presence_store_adapter import ACTIVE_HEARTBEAT_TTL_SECONDS, IDLE_FILE_TTL_SECONDS, PresenceStoreAdapter
from suite.adapters.subagent_binding_adapter import lookup_binding

_LOGGER = logging.getLogger(__name__)
PENDING_JIT_TTL_SECONDS = IDLE_FILE_TTL_SECONDS
DEFAULT_JIT_DEDUP_TTL_SEC = 2700.0
_WALL_CLOCK_EPOCH_FLOOR = 1_000_000_000.0
MAX_PENDING_JIT_ITEMS_PER_SESSION = 8
MAX_PENDING_JIT_CONTENT_CHARS = 8192
_ALL_JIT_SCHEMAS = (
    "CREATE TABLE IF NOT EXISTS session_injected_notes ("
    "root_session_id TEXT NOT NULL, note_id TEXT NOT NULL, injected_at REAL NOT NULL, "
    "PRIMARY KEY (root_session_id, note_id));",
    "CREATE TABLE IF NOT EXISTS session_injected_blast_radius ("
    "root_session_id TEXT NOT NULL, repo_key TEXT NOT NULL, rel_path TEXT NOT NULL, injected_at REAL NOT NULL, "
    "PRIMARY KEY (root_session_id, repo_key, rel_path));",
    "CREATE TABLE IF NOT EXISTS session_auto_checkpoints ("
    "root_session_id TEXT NOT NULL, repo_root TEXT NOT NULL, ref_name TEXT NOT NULL DEFAULT '', "
    "status TEXT NOT NULL DEFAULT 'claimed', created_at REAL NOT NULL, PRIMARY KEY (root_session_id, repo_root));",
    "CREATE TABLE IF NOT EXISTS session_pending_jit_context ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL, content TEXT NOT NULL, created_at REAL NOT NULL);",
    "CREATE INDEX IF NOT EXISTS idx_pending_jit_conv ON session_pending_jit_context(conversation_id, id);",
)
_DbKey = tuple[str, int, int]
_ENSURED_JIT_DBS: set[_DbKey] = set()


def _dedup_window(now_ts: float | None, ttl_sec: float) -> tuple[float, float | None, float | None]:
    ts = time.time() if now_ts is None else float(now_ts)
    ttl = float(ttl_sec)
    if ttl <= 0.0:
        return ts, None, None
    return ts, ts - ttl, (_WALL_CLOCK_EPOCH_FLOOR if now_ts is None else None)


def _db_identity(db_path: Path) -> _DbKey | None:
    try:
        st = db_path.stat()
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao inspecionar '%s': %s", db_path.name, exc)
        return None
    return None if st.st_ino == 0 else (str(db_path.resolve(strict=False)), st.st_dev, st.st_ino)


class JitNotesStateAdapter:
    """Persiste e consulta estado JIT (notas, blast-radius, auto-checkpoints e fila pendente) por sessão."""

    def __init__(self, store: PresenceStoreAdapter | None = None) -> None:
        self.store = store or PresenceStoreAdapter()

    def _ensure_table(self, conn: sqlite3.Connection) -> None:
        key = _db_identity(self.store.db_path)
        if key is not None and key in _ENSURED_JIT_DBS:
            return
        for ddl in _ALL_JIT_SCHEMAS:
            conn.execute(ddl)
        new_key = _db_identity(self.store.db_path)
        if new_key is not None:
            if len(_ENSURED_JIT_DBS) >= 256:
                _ENSURED_JIT_DBS.clear()
            _ENSURED_JIT_DBS.add(new_key)

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with closing(self.store.connect()) as conn:
            self._ensure_table(conn)
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        self.store.mark_initialized()

    @staticmethod
    def _resolve_root_on_conn(conn: sqlite3.Connection, conv: str) -> str:
        direct = lookup_binding(conn, conv)
        if direct is not None:
            return direct[0]
        row = conn.execute(
            "SELECT root_session_id FROM agent_sessions WHERE conversation_id = ?;",
            (conv,),
        ).fetchone()
        return str(row["root_session_id"] or conv) if row else conv

    def resolve_root_session_id(self, conversation_id: str) -> str:
        """Resolve root_session_id via binding direto, agent_sessions ou fallback."""
        conv = str(conversation_id or "").strip()
        if not conv:
            return "default"
        with closing(self.store.connect()) as conn:
            return self._resolve_root_on_conn(conn, conv)

    @staticmethod
    def _select_active_note_ids(
        conn: sqlite3.Connection, sid: str, now_ts: float | None, ttl_sec: float,
    ) -> set[str]:
        _, cutoff, floor = _dedup_window(now_ts, ttl_sec)
        if cutoff is None:
            rows = conn.execute("SELECT note_id FROM session_injected_notes WHERE root_session_id = ?;", (sid,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT note_id FROM session_injected_notes "
                "WHERE root_session_id = ? AND (injected_at >= ? OR (? IS NOT NULL AND injected_at < ?));",
                (sid, cutoff, floor, floor),
            ).fetchall()
        return {str(r["note_id"]) for r in rows if r["note_id"]}

    def resolve_root_and_injected_ids(
        self, conversation_id: str, *, now_ts: float | None = None, ttl_sec: float = DEFAULT_JIT_DEDUP_TTL_SEC,
    ) -> tuple[str, set[str]]:
        """Resolve root_session_id e note_ids ativos (dentro de ttl_sec) em uma única conexão SQLite."""
        conv = str(conversation_id or "").strip()
        if not conv:
            return "default", self.get_injected_note_ids("default", now_ts=now_ts, ttl_sec=ttl_sec)
        with closing(self.store.connect()) as conn:
            root_id = self._resolve_root_on_conn(conn, conv)
            self._ensure_table(conn)
            return root_id, self._select_active_note_ids(conn, root_id, now_ts, ttl_sec)

    def get_injected_note_ids(
        self, root_session_id: str, *, now_ts: float | None = None, ttl_sec: float = DEFAULT_JIT_DEDUP_TTL_SEC,
    ) -> set[str]:
        """Retorna o conjunto de note_ids já injetados e ativos dentro de ttl_sec para root_session_id."""
        sid = str(root_session_id or "").strip()
        if not sid:
            return set()
        with closing(self.store.connect()) as conn:
            self._ensure_table(conn)
            return self._select_active_note_ids(conn, sid, now_ts, ttl_sec)

    def mark_notes_injected(
        self, root_session_id: str, note_ids: list[str] | tuple[str, ...], *,
        now_ts: float | None = None, ttl_sec: float = DEFAULT_JIT_DEDUP_TTL_SEC,
    ) -> list[str]:
        """Registra atomicamente note_ids não injetados (expirando TTL) e retorna os IDs efetivamente inseridos."""
        sid = str(root_session_id or "").strip()
        clean_ids = [str(nid).strip() for nid in note_ids if str(nid or "").strip()]
        if not sid or not clean_ids:
            return []
        ts, cutoff, floor = _dedup_window(now_ts, ttl_sec)
        inserted: list[str] = []
        with self._write_tx() as conn:
            if cutoff is not None:
                conn.execute(
                    "DELETE FROM session_injected_notes "
                    "WHERE root_session_id = ? AND injected_at < ? AND (? IS NULL OR injected_at >= ?);",
                    (sid, cutoff, floor, floor),
                )
            for nid in clean_ids:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO session_injected_notes (root_session_id, note_id, injected_at) VALUES (?, ?, ?);",
                    (sid, nid, ts),
                )
                if cur.rowcount == 1:
                    inserted.append(nid)
        return inserted

    def claim_blast_radius_injection(
        self, root_session_id: str, repo_key: str, rel_path: str, *,
        now_ts: float | None = None, ttl_sec: float = DEFAULT_JIT_DEDUP_TTL_SEC,
    ) -> bool:
        """Reivindica atomicamente 1x/(sessão, repo, arquivo) dentro de ttl_sec para injeção [BLAST-RADIUS-JIT]."""
        sid, rkey, rpath = str(root_session_id or "").strip(), str(repo_key or "").strip(), str(rel_path or "").strip()
        if not sid or not rkey or not rpath:
            return False
        ts, cutoff, floor = _dedup_window(now_ts, ttl_sec)
        with self._write_tx() as conn:
            if cutoff is not None:
                conn.execute(
                    "DELETE FROM session_injected_blast_radius "
                    "WHERE root_session_id = ? AND repo_key = ? AND rel_path = ? AND injected_at < ? AND (? IS NULL OR injected_at >= ?);",
                    (sid, rkey, rpath, cutoff, floor, floor),
                )
            cur = conn.execute(
                "INSERT OR IGNORE INTO session_injected_blast_radius (root_session_id, repo_key, rel_path, injected_at) VALUES (?, ?, ?, ?);",
                (sid, rkey, rpath, ts),
            )
            claimed = cur.rowcount == 1
        return claimed

    def release_blast_radius_claim(self, root_session_id: str, repo_key: str, rel_path: str) -> None:
        """Libera a chave de blast-radius quando o cálculo aborta por arquivo novo ou timeout frio."""
        sid = str(root_session_id or "").strip()
        rkey = str(repo_key or "").strip()
        rpath = str(rel_path or "").strip()
        if not sid or not rkey or not rpath:
            return
        with self._write_tx() as conn:
            conn.execute(
                "DELETE FROM session_injected_blast_radius "
                "WHERE root_session_id = ? AND repo_key = ? AND rel_path = ?;",
                (sid, rkey, rpath),
            )

    def has_auto_checkpoint(self, root_session_id: str, repo_root: str) -> bool:
        """Verifica em modo somente leitura se (root_session_id, repo_root) já possui auto-checkpoint."""
        sid = str(root_session_id or "").strip()
        rroot = str(repo_root or "").strip()
        if not sid or not rroot:
            return False
        with closing(self.store.connect()) as conn:
            self._ensure_table(conn)
            row = conn.execute(
                "SELECT 1 FROM session_auto_checkpoints WHERE root_session_id = ? AND repo_root = ? LIMIT 1;",
                (sid, rroot),
            ).fetchone()
        return row is not None

    def claim_auto_checkpoint(
        self, root_session_id: str, repo_root: str, *, now_ts: float | None = None,
    ) -> bool:
        """Reivindica atomicamente 1x/(sessão, repo) para auto-checkpoint silencioso."""
        sid = str(root_session_id or "").strip()
        rroot = str(repo_root or "").strip()
        if not sid or not rroot:
            return False
        ts = time.time() if now_ts is None else float(now_ts)
        with self._write_tx() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO session_auto_checkpoints "
                "(root_session_id, repo_root, ref_name, status, created_at) "
                "VALUES (?, ?, '', 'claimed', ?);",
                (sid, rroot, ts),
            )
            claimed = cur.rowcount == 1
        return claimed

    def finalize_auto_checkpoint(
        self, root_session_id: str, repo_root: str, *, ref_name: str = "", status: str = "saved",
    ) -> None:
        """Atualiza ref_name e status da linha de auto-checkpoint para (root_session_id, repo_root)."""
        sid = str(root_session_id or "").strip()
        rroot = str(repo_root or "").strip()
        if not sid or not rroot:
            return
        clean_ref = str(ref_name or "").strip()
        clean_status = str(status or "saved").strip() or "saved"
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE session_auto_checkpoints SET ref_name = ?, status = ? "
                "WHERE root_session_id = ? AND repo_root = ?;",
                (clean_ref, clean_status, sid, rroot),
            )

    def list_active_root_session_ids(self, *, now_ts: float | None = None) -> set[str]:
        """Lista root_session_ids ACTIVE dentro da janela ACTIVE_HEARTBEAT_TTL_SECONDS."""
        ts = time.time() if now_ts is None else float(now_ts)
        cutoff = ts - ACTIVE_HEARTBEAT_TTL_SECONDS
        with closing(self.store.connect()) as conn:
            rows = conn.execute(
                "SELECT DISTINCT root_session_id FROM agent_sessions "
                "WHERE status = 'ACTIVE' AND last_heartbeat_at >= ?;",
                (cutoff,),
            ).fetchall()
        return {
            cleaned
            for row in rows
            if row["root_session_id"] and (cleaned := str(row["root_session_id"]).strip())
        }

    def enqueue_pending_jit_context(
        self, conversation_id: str, content: str, *,
        now_ts: float | None = None, max_per_session: int = MAX_PENDING_JIT_ITEMS_PER_SESSION,
    ) -> bool:
        """Enfileira contexto JIT pendente com TTL e limite por sessão."""
        conv = str(conversation_id or "").strip()
        text = str(content or "").strip()
        if not conv or not text:
            return False
        text = text[:MAX_PENDING_JIT_CONTENT_CHARS]
        ts = time.time() if now_ts is None else float(now_ts)
        cutoff = ts - PENDING_JIT_TTL_SECONDS
        cap = max(1, int(max_per_session))
        with self._write_tx() as conn:
            conn.execute("DELETE FROM session_pending_jit_context WHERE created_at < ?;", (cutoff,))
            dup = conn.execute(
                "SELECT id FROM session_pending_jit_context WHERE conversation_id = ? AND content = ? ORDER BY id DESC LIMIT 1;",
                (conv, text),
            ).fetchone()
            if dup is not None:
                conn.execute("UPDATE session_pending_jit_context SET created_at = ? WHERE id = ?;", (ts, int(dup["id"])))
                return True
            existing = conn.execute(
                "SELECT id FROM session_pending_jit_context WHERE conversation_id = ? ORDER BY id ASC;",
                (conv,),
            ).fetchall()
            excess = len(existing) - (cap - 1)
            if excess > 0:
                trim_upto_id = int(existing[excess - 1]["id"])
                conn.execute(
                    "DELETE FROM session_pending_jit_context WHERE conversation_id = ? AND id <= ?;",
                    (conv, trim_upto_id),
                )
            conn.execute(
                "INSERT INTO session_pending_jit_context (conversation_id, content, created_at) VALUES (?, ?, ?);",
                (conv, text, ts),
            )
        return True

    def drain_pending_jit_context(self, conversation_id: str, *, now_ts: float | None = None) -> list[str]:
        """Drena atomicamente blocos JIT pendentes com fast-path read-only quando a fila está vazia."""
        conv = str(conversation_id or "").strip()
        if not conv:
            return []
        ts = time.time() if now_ts is None else float(now_ts)
        cutoff = ts - PENDING_JIT_TTL_SECONDS
        with closing(self.store.connect()) as conn:
            self._ensure_table(conn)
            has_pending = conn.execute(
                "SELECT 1 FROM session_pending_jit_context WHERE conversation_id = ? AND created_at >= ? LIMIT 1;",
                (conv, cutoff),
            ).fetchone()
        if has_pending is None:
            return []
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT id, content FROM session_pending_jit_context "
                "WHERE conversation_id = ? AND created_at >= ? ORDER BY id ASC;",
                (conv, cutoff),
            ).fetchall()
            if rows:
                max_id = int(rows[-1]["id"])
                conn.execute(
                    "DELETE FROM session_pending_jit_context WHERE conversation_id = ? AND id <= ?;",
                    (conv, max_id),
                )
            conn.execute("DELETE FROM session_pending_jit_context WHERE created_at < ?;", (cutoff,))
        return [str(r["content"]) for r in rows if r["content"]]

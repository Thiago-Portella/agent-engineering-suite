# Role: adapter
"""Adaptador SQLite WAL em PLUGIN_DATA com papéis de sessão, fila tipada de subagentes e esquemas de verificação."""

import logging, os, sqlite3
from contextlib import closing
from pathlib import Path

from suite.adapters.plugin_data_paths import presence_db_path
from suite.adapters.subagent_binding_adapter import (
    BINDINGS_SCHEMA_SQL,
    lookup_binding,
    persist_explicit_role_binding,
    query_reconciliation_context,
)
from suite.policies.agent_gate_policy import GENERIC_SPAWN_ROLES, is_top_level_agent_role, normalize_agent_role, resolve_preserved_role

_LOGGER = logging.getLogger(__name__)
PRESENCE_SCHEMA_VERSION = 4
ACTIVE_HEARTBEAT_TTL_SECONDS = 180.0
IDLE_FILE_TTL_SECONDS = 1200.0
SUBAGENT_GRACE_SECONDS = 120.0
_DbStatKey = tuple[str, int, int, int, int]
_INITIALIZED_DBS: set[_DbStatKey] = set()


def _presence_db_stat_key(db_path: Path) -> _DbStatKey | None:
    try:
        st = db_path.stat()
    except OSError as exc:
        _LOGGER.debug("Falha transitória ao inspecionar '%s': %s", db_path.name, exc)
        return None
    return None if st.st_ino == 0 else (str(db_path.resolve(strict=False)), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _is_presence_db_initialized(db_path: Path) -> bool:
    return db_path.is_file() and (key := _presence_db_stat_key(db_path)) is not None and key in _INITIALIZED_DBS


def _mark_presence_db_initialized(db_path: Path) -> None:
    if db_path.is_file() and (key := _presence_db_stat_key(db_path)) is not None:
        if len(_INITIALIZED_DBS) >= 256:
            _INITIALIZED_DBS.clear()
        _INITIALIZED_DBS.add(key)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_sessions (conversation_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL DEFAULT '', agent_role TEXT NOT NULL DEFAULT 'main', repo_root TEXT NOT NULL, workspace_path TEXT NOT NULL, model_name TEXT NOT NULL, current_task TEXT NOT NULL, status TEXT NOT NULL, started_at REAL NOT NULL, last_heartbeat_at REAL NOT NULL, last_notified_peers_hash TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_sessions_repo_hb ON agent_sessions(repo_root, last_heartbeat_at);
CREATE TABLE IF NOT EXISTS agent_touched_files (conversation_id TEXT NOT NULL, repo_root TEXT NOT NULL, rel_path TEXT NOT NULL, touched_at REAL NOT NULL, PRIMARY KEY (conversation_id, rel_path), FOREIGN KEY (conversation_id) REFERENCES agent_sessions(conversation_id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS idx_touched_repo_path ON agent_touched_files(repo_root, rel_path);
CREATE TABLE IF NOT EXISTS agent_handshakes (sender_id TEXT NOT NULL, recipient_id TEXT NOT NULL, repo_root TEXT NOT NULL, message_excerpt TEXT NOT NULL, sent_at REAL NOT NULL, PRIMARY KEY (sender_id, recipient_id));
CREATE TABLE IF NOT EXISTS agent_file_alignments (sender_root_id TEXT NOT NULL, recipient_root_id TEXT NOT NULL, repo_root TEXT NOT NULL, message_text TEXT NOT NULL, sent_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_alignments_pair ON agent_file_alignments(sender_root_id, recipient_root_id, repo_root);
CREATE TABLE IF NOT EXISTS subagent_spawns (parent_id TEXT NOT NULL, root_session_id TEXT NOT NULL DEFAULT '', agent_role TEXT NOT NULL DEFAULT 'subagent', remaining_slots INTEGER NOT NULL DEFAULT 1, repo_root TEXT NOT NULL, spawned_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS verification_trees (root_session_id TEXT PRIMARY KEY, repo_root TEXT NOT NULL DEFAULT '', dirty_code INTEGER NOT NULL DEFAULT 0, new_prod_files_json TEXT NOT NULL DEFAULT '[]', touched_files_json TEXT NOT NULL DEFAULT '[]', pre_cmd_snapshot_json TEXT NOT NULL DEFAULT '[]', last_edit_ts REAL NOT NULL DEFAULT 0.0, last_verified_ts REAL NOT NULL DEFAULT 0.0, last_verified_cmd TEXT NOT NULL DEFAULT '', last_verified_digest TEXT NOT NULL DEFAULT '', async_wait_ts REAL NOT NULL DEFAULT 0.0, last_verified_mutants_survived INTEGER NOT NULL DEFAULT 0, active_spec_id TEXT NOT NULL DEFAULT '', last_verified_static_passed INTEGER NOT NULL DEFAULT 0, last_verified_smoke_passed INTEGER NOT NULL DEFAULT 0, last_verified_smoke_cmd TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS review_verdicts (root_session_id TEXT NOT NULL, reviewer_role TEXT NOT NULL, reviewer_conv_id TEXT NOT NULL, verdict TEXT NOT NULL, files_digest TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '', recorded_at REAL NOT NULL, PRIMARY KEY (root_session_id, reviewer_role));
CREATE TABLE IF NOT EXISTS session_runtime_flags (root_session_id TEXT PRIMARY KEY, explicit_orchestrator INTEGER NOT NULL DEFAULT 0, has_spawned_subagent INTEGER NOT NULL DEFAULT 0, has_direct_edit INTEGER NOT NULL DEFAULT 0, mvi_guard_prompted INTEGER NOT NULL DEFAULT 0, session_manifest_initialized INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0.0);
CREATE TABLE IF NOT EXISTS mutation_cache (cache_key TEXT PRIMARY KEY, target_path TEXT NOT NULL, result_json TEXT NOT NULL, updated_at REAL NOT NULL);
""" + BINDINGS_SCHEMA_SQL


class PresenceStoreAdapter:
    """Gerencia conexão SQLite WAL em PLUGIN_DATA fechando descritores deterministicamente."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or presence_db_path()
        if not _is_presence_db_initialized(self.db_path):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._ensure_schema()

    def connect(self, *, init_wal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        if init_wal:
            conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=OFF;" if os.environ.get("PYTEST_CURRENT_TEST") else "PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def mark_initialized(self) -> None:
        """Atualiza a chave física de inicialização após escrita concluída neste banco."""
        _mark_presence_db_initialized(self.db_path)

    def _ensure_schema(self) -> None:
        if _is_presence_db_initialized(self.db_path): return
        migrations = (
            ("agent_sessions", "agent_role", "TEXT NOT NULL DEFAULT 'main'"), ("subagent_spawns", "agent_role", "TEXT NOT NULL DEFAULT 'subagent'"), ("subagent_spawns", "remaining_slots", "INTEGER NOT NULL DEFAULT 1"),
            ("verification_trees", "async_wait_ts", "REAL NOT NULL DEFAULT 0.0"), ("verification_trees", "last_verified_mutants_survived", "INTEGER NOT NULL DEFAULT 0"), ("verification_trees", "active_spec_id", "TEXT NOT NULL DEFAULT ''"),
            ("verification_trees", "last_verified_static_passed", "INTEGER NOT NULL DEFAULT 0"), ("verification_trees", "last_verified_smoke_passed", "INTEGER NOT NULL DEFAULT 0"), ("verification_trees", "last_verified_smoke_cmd", "TEXT NOT NULL DEFAULT ''"),
        )
        with closing(self.connect()) as conn:
            row = conn.execute("PRAGMA user_version;").fetchone()
            if row is not None and int(row[0]) >= PRESENCE_SCHEMA_VERSION:
                self.mark_initialized()
                return
            migrated = False
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("PRAGMA user_version;").fetchone()
                if row is None or int(row[0]) < PRESENCE_SCHEMA_VERSION:
                    for stmt in SCHEMA_SQL.split(";"):
                        if stmt.strip(): conn.execute(stmt)
                    cols_cache: dict[str, set[str]] = {}
                    for tbl, col, spec in migrations:
                        cols = cols_cache.setdefault(tbl, {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()})
                        if col not in cols: conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {spec}")
                    conn.execute(f"PRAGMA user_version = {PRESENCE_SCHEMA_VERSION};")
                    migrated = True
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction: conn.execute("ROLLBACK")
                raise
            if migrated: conn.execute("PRAGMA journal_mode=WAL;")
        self.mark_initialized()

    @staticmethod
    def _consume_spawn_slot(conn: sqlite3.Connection, spawn: sqlite3.Row) -> str:
        rem = int(spawn["remaining_slots"]) - 1
        if rem <= 0:
            conn.execute("DELETE FROM subagent_spawns WHERE rowid = ?", (spawn["rowid"],))
        else:
            conn.execute("UPDATE subagent_spawns SET remaining_slots = ? WHERE rowid = ?", (rem, spawn["rowid"]))
        return str(spawn["root_session_id"] or spawn["parent_id"])

    def _find_root_from_spawn_or_tree(self, conn: sqlite3.Connection, conversation_id: str, repo_root: str, now_ts: float) -> str:
        spawn = conn.execute(
            "SELECT parent_id, root_session_id FROM subagent_spawns WHERE repo_root = ? AND spawned_at >= ? "
            "AND parent_id != ? AND remaining_slots > 0 ORDER BY spawned_at ASC LIMIT 1",
            (repo_root, now_ts - SUBAGENT_GRACE_SECONDS, conversation_id),
        ).fetchone()
        if spawn is not None:
            return str(spawn["root_session_id"] or spawn["parent_id"])
        top_active = conn.execute(
            "SELECT DISTINCT root_session_id FROM agent_sessions WHERE repo_root = ? AND conversation_id != ? "
            "AND status = 'ACTIVE' AND last_heartbeat_at >= ? AND current_task != ''",
            (repo_root, conversation_id, now_ts - ACTIVE_HEARTBEAT_TTL_SECONDS),
        ).fetchall()
        return str(top_active[0]["root_session_id"]) if len(top_active) == 1 else conversation_id

    def _consume_generic_workflow_spawn(
        self, conn: sqlite3.Connection, conversation_id: str, repo_root: str, now_ts: float
    ) -> tuple[str, str] | None:
        cutoff = now_ts - SUBAGENT_GRACE_SECONDS
        row = conn.execute(
            "SELECT rowid, parent_id, root_session_id, agent_role, remaining_slots FROM subagent_spawns "
            "WHERE repo_root = ? AND spawned_at >= ? AND parent_id != ? AND root_session_id != ? "
            "AND remaining_slots > 0 AND agent_role IN ('', 'main', 'subagent', 'run_workflow', 'swarm') "
            "ORDER BY spawned_at ASC LIMIT 1",
            (repo_root, cutoff, conversation_id, conversation_id),
        ).fetchone()
        if row is None:
            return None
        root_id = self._consume_spawn_slot(conn, row)
        raw_role = normalize_agent_role(row["agent_role"])
        return root_id, ("subagent" if raw_role == "main" else raw_role)

    def _consume_spawn_for_direct_binding(
        self, conn: sqlite3.Connection, direct_root: str, resolved_role: str,
        repo_root: str, cutoff: float, *, is_workflow_child: bool,
    ) -> None:
        matched = conn.execute(
            "SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns "
            "WHERE repo_root = ? AND spawned_at >= ? AND remaining_slots > 0 "
            "AND (root_session_id = ? OR parent_id = ?) AND agent_role = ? ORDER BY spawned_at ASC LIMIT 1",
            (repo_root, cutoff, direct_root, direct_root, resolved_role),
        ).fetchone()
        if matched is None and is_workflow_child:
            matched = conn.execute(
                "SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns "
                "WHERE repo_root = ? AND spawned_at >= ? AND remaining_slots > 0 "
                "AND (root_session_id = ? OR parent_id = ?) "
                "AND agent_role IN ('', 'main', 'subagent', 'run_workflow', 'swarm') ORDER BY spawned_at ASC LIMIT 1",
                (repo_root, cutoff, direct_root, direct_root),
            ).fetchone()
        if matched is not None:
            self._consume_spawn_slot(conn, matched)

    def _resolve_root_and_role_for_new_session(
        self, conn: sqlite3.Connection, conversation_id: str, repo_root: str,
        current_task: str, now_ts: float, explicit_role: str = "", *, is_workflow_child: bool = False,
    ) -> tuple[str, str]:
        norm_explicit = normalize_agent_role(explicit_role) if (explicit_role or "").strip() else ""
        cutoff = now_ts - SUBAGENT_GRACE_SECONDS
        if (direct := lookup_binding(conn, conversation_id)) is not None:
            resolved_role = resolve_preserved_role(norm_explicit, direct[1])
            if direct[0] != conversation_id:
                self._consume_spawn_for_direct_binding(
                    conn, direct[0], resolved_role, repo_root, cutoff, is_workflow_child=is_workflow_child,
                )
            return direct[0], resolved_role
        if is_top_level_agent_role(norm_explicit):
            return conversation_id, norm_explicit
        if norm_explicit not in GENERIC_SPAWN_ROLES:
            matched = conn.execute(
                "SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns "
                "WHERE repo_root = ? AND spawned_at >= ? AND parent_id != ? AND remaining_slots > 0 "
                "AND (agent_role = ? OR agent_role IN ('', 'main', 'subagent', 'run_workflow', 'swarm')) "
                "ORDER BY CASE WHEN agent_role = ? THEN 0 ELSE 1 END ASC, spawned_at ASC LIMIT 1",
                (repo_root, cutoff, conversation_id, norm_explicit, norm_explicit),
            ).fetchone()
            root_id = self._consume_spawn_slot(conn, matched) if matched is not None else self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
            return root_id, norm_explicit
        if is_workflow_child and (wf_match := self._consume_generic_workflow_spawn(conn, conversation_id, repo_root, now_ts)) is not None:
            return wf_match
        if current_task:
            return conversation_id, "main"
        spawn = conn.execute(
            "SELECT rowid, parent_id, root_session_id, agent_role, remaining_slots FROM subagent_spawns "
            "WHERE repo_root = ? AND spawned_at >= ? AND parent_id != ? AND remaining_slots > 0 "
            "ORDER BY CASE WHEN agent_role IN ('', 'main', 'subagent', 'run_workflow', 'swarm') THEN 1 ELSE 0 END ASC, spawned_at ASC LIMIT 1",
            (repo_root, cutoff, conversation_id),
        ).fetchone()
        if spawn is not None:
            return self._consume_spawn_slot(conn, spawn), normalize_agent_role(spawn["agent_role"])
        root_id = self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
        return (root_id, "subagent") if root_id != conversation_id else (conversation_id, "main")

    def upsert_session(
        self, conversation_id: str, repo_root: str, workspace_path: str, model_name: str,
        current_task: str, status: str, now_ts: float, explicit_role: str = "", *, is_workflow_child: bool = False,
    ) -> str:
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT conversation_id, root_session_id, agent_role, current_task FROM agent_sessions WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                norm_explicit = normalize_agent_role(explicit_role) if (explicit_role or "").strip() else ""
                if existing is None:
                    root_id, ag_role = self._resolve_root_and_role_for_new_session(
                        conn, conversation_id, repo_root, current_task, now_ts, explicit_role, is_workflow_child=is_workflow_child,
                    )
                    conn.execute(
                        "INSERT INTO agent_sessions (conversation_id, root_session_id, agent_role, repo_root, "
                        "workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (conversation_id, root_id, ag_role, repo_root, workspace_path, model_name, current_task, status, now_ts, now_ts),
                    )
                else:
                    direct = lookup_binding(conn, conversation_id)
                    root_id = existing["root_session_id"] or conversation_id
                    if direct is not None:
                        root_id = direct[0]
                        ag_role = resolve_preserved_role(resolve_preserved_role(existing["agent_role"], norm_explicit), direct[1])
                    elif (
                        is_workflow_child
                        and root_id == conversation_id
                        and not is_top_level_agent_role(norm_explicit)
                        and normalize_agent_role(existing["agent_role"]) != "orchestrator"
                        and (wf_match := self._consume_generic_workflow_spawn(conn, conversation_id, repo_root, now_ts)) is not None
                    ):
                        root_id = wf_match[0]
                        ag_role = resolve_preserved_role(resolve_preserved_role(wf_match[1], existing["agent_role"]), norm_explicit)
                    else:
                        top_session = (
                            is_top_level_agent_role(norm_explicit)
                            or is_top_level_agent_role(existing["agent_role"])
                            or (root_id == conversation_id and bool(existing["current_task"]))
                        )
                        if not top_session and norm_explicit not in GENERIC_SPAWN_ROLES and root_id == conversation_id:
                            root_id = self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
                        ag_role = resolve_preserved_role(existing["agent_role"], norm_explicit if norm_explicit not in GENERIC_SPAWN_ROLES else "")
                    conn.execute(
                        "UPDATE agent_sessions SET root_session_id = ?, agent_role = ?, repo_root = ?, workspace_path = ?, "
                        "model_name = ?, current_task = ?, status = ?, last_heartbeat_at = ? WHERE conversation_id = ?",
                        (root_id, ag_role, repo_root, workspace_path, model_name, current_task or existing["current_task"], status, now_ts, conversation_id),
                    )
                if (
                    norm_explicit not in GENERIC_SPAWN_ROLES
                    and not is_top_level_agent_role(norm_explicit)
                    and root_id != conversation_id
                ):
                    persist_explicit_role_binding(conn, conversation_id, root_id, ag_role, now_ts)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.mark_initialized()
        return root_id

    def get_reconciliation_context(
        self, conversation_id: str, repo_root: str, now_ts: float
    ) -> tuple[bool, str, str, list[str]]:
        """Retorna (has_specific_direct, existing_role, existing_root, candidate_parents[:6]) em 1 conexão."""
        with closing(self.connect()) as conn:
            return query_reconciliation_context(
                conn, conversation_id, repo_root, now_ts,
                spawn_grace_sec=SUBAGENT_GRACE_SECONDS,
                heartbeat_ttl_sec=ACTIVE_HEARTBEAT_TTL_SECONDS,
            )

    def get_session_identity(self, conversation_id: str) -> tuple[str, str]:
        """Retorna (root_session_id, agent_role) reconciliando subagent_direct_bindings e agent_sessions."""
        if not conversation_id:
            return "default", "main"
        with closing(self.connect()) as conn:
            direct = lookup_binding(conn, conversation_id)
            row = conn.execute("SELECT root_session_id, agent_role FROM agent_sessions WHERE conversation_id = ?", (conversation_id,)).fetchone()
            if direct is not None:
                return direct[0], (resolve_preserved_role(row["agent_role"], direct[1]) if row is not None else direct[1])
            return ((row["root_session_id"] or conversation_id), normalize_agent_role(row["agent_role"])) if row else (conversation_id, "main")

    def get_root_session_id(self, conversation_id: str) -> str:
        return self.get_session_identity(conversation_id)[0]

    def get_notified_hash(self, conversation_id: str) -> str:
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT last_notified_peers_hash FROM agent_sessions WHERE conversation_id = ?", (conversation_id,)).fetchone()
            return row["last_notified_peers_hash"] if row else ""

    def update_notified_hash(self, conversation_id: str, peers_hash: str) -> None:
        with closing(self.connect()) as conn:
            conn.execute("UPDATE agent_sessions SET last_notified_peers_hash = ? WHERE conversation_id = ?", (peers_hash, conversation_id))
        self.mark_initialized()

    def mark_session_status(self, conversation_id: str, status: str, now_ts: float) -> None:
        with closing(self.connect()) as conn:
            conn.execute("UPDATE agent_sessions SET status = ?, last_heartbeat_at = ? WHERE conversation_id = ?", (status, now_ts, conversation_id))
        self.mark_initialized()

    def clear_stale(self, now_ts: float, ttl_sec: float = IDLE_FILE_TTL_SECONDS) -> int:
        cutoff = now_ts - ttl_sec
        with closing(self.connect()) as conn:
            cur = conn.execute("DELETE FROM agent_sessions WHERE last_heartbeat_at < ?", (cutoff,))
            conn.execute("DELETE FROM subagent_direct_bindings WHERE bound_at < ?", (cutoff,))
            removed = cur.rowcount
        self.mark_initialized()
        return removed

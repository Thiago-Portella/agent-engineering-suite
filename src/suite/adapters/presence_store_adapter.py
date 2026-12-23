# Role: adapter
"""Adaptador SQLite WAL em PLUGIN_DATA com papéis de sessão, fila tipada de subagentes e esquemas de verificação."""

import logging, os, sqlite3, time
from contextlib import closing
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import presence_db_path
from suite.adapters.subagent_binding_adapter import BINDINGS_SCHEMA_SQL, lookup_binding, persist_explicit_role_binding, query_reconciliation_context
from suite.policies.agent_gate_policy import GENERIC_SPAWN_ROLES, is_top_level_agent_role, normalize_agent_role, resolve_preserved_role

_LOGGER = logging.getLogger(__name__)
PRESENCE_SCHEMA_VERSION = 5
ACTIVE_HEARTBEAT_TTL_SECONDS, IDLE_FILE_TTL_SECONDS, SUBAGENT_GRACE_SECONDS, WORKFLOW_SPAWN_GRACE_SECONDS = 180.0, 1200.0, 120.0, 1800.0
_WF_POOL_SQL = "('', 'main', 'subagent', 'run_workflow', 'swarm')"
_WF_ALL_SQL = "('', 'main', 'subagent', 'run_workflow', 'swarm', 'sub_orchestrator_wf')"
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
        if len(_INITIALIZED_DBS) >= 256: _INITIALIZED_DBS.clear()
        _INITIALIZED_DBS.add(key)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_sessions (conversation_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL DEFAULT '', parent_root_id TEXT NOT NULL DEFAULT '', agent_role TEXT NOT NULL DEFAULT 'main', repo_root TEXT NOT NULL, workspace_path TEXT NOT NULL, model_name TEXT NOT NULL, current_task TEXT NOT NULL, status TEXT NOT NULL, started_at REAL NOT NULL, last_heartbeat_at REAL NOT NULL, last_notified_peers_hash TEXT NOT NULL DEFAULT '');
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
        if init_wal: conn.execute("PRAGMA journal_mode=WAL;")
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
            ("agent_sessions", "parent_root_id", "TEXT NOT NULL DEFAULT ''"), ("agent_sessions", "agent_role", "TEXT NOT NULL DEFAULT 'main'"), ("subagent_spawns", "agent_role", "TEXT NOT NULL DEFAULT 'subagent'"), ("subagent_spawns", "remaining_slots", "INTEGER NOT NULL DEFAULT 1"),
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
        conn.execute("DELETE FROM subagent_spawns WHERE rowid = ?", (spawn["rowid"],)) if rem <= 0 else conn.execute("UPDATE subagent_spawns SET remaining_slots = ? WHERE rowid = ?", (rem, spawn["rowid"]))
        return str(spawn["root_session_id"] or spawn["parent_id"])

    @staticmethod
    def _is_depth1_session(conn: sqlite3.Connection, conv_id: str) -> bool:
        row = conn.execute("SELECT parent_root_id FROM agent_sessions WHERE conversation_id = ?", (conv_id,)).fetchone()
        return row is not None and bool(str(row["parent_root_id"] or "").strip())

    def _consume_sub_orchestrator_spawn(self, conn: sqlite3.Connection, conv_id: str, repo_root: str, now_ts: float, *, roles: tuple[str, ...], prefer_role: str = "") -> str:
        ph = ",".join("?" for _ in roles)
        rows = conn.execute(f"SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns WHERE repo_root = ? AND ((agent_role = 'sub_orchestrator_wf' AND spawned_at >= ?) OR (agent_role != 'sub_orchestrator_wf' AND spawned_at >= ?)) AND parent_id != ? AND root_session_id != ? AND remaining_slots > 0 AND agent_role IN ({ph}) ORDER BY CASE WHEN agent_role = ? THEN 0 ELSE 1 END ASC, spawned_at ASC", (repo_root, now_ts - WORKFLOW_SPAWN_GRACE_SECONDS, now_ts - SUBAGENT_GRACE_SECONDS, conv_id, conv_id, *roles, prefer_role)).fetchall()
        for row in rows:
            if not self._is_depth1_session(conn, str(row["root_session_id"] or row["parent_id"])):
                return self._consume_spawn_slot(conn, row)
        return ""

    def _try_promote_detached_sub_orchestrator(self, conn: sqlite3.Connection, conv_id: str, repo_root: str, now_ts: float, norm_explicit: str, *, is_workflow_child: bool) -> str:
        if is_workflow_child and (norm_explicit in GENERIC_SPAWN_ROLES or norm_explicit == "orchestrator"):
            if norm_explicit != "orchestrator" and conn.execute(f"SELECT 1 FROM subagent_spawns WHERE repo_root = ? AND spawned_at >= ? AND remaining_slots > 0 AND agent_role IN {_WF_POOL_SQL} LIMIT 1", (repo_root, now_ts - WORKFLOW_SPAWN_GRACE_SECONDS)).fetchone() is not None:
                return ""
            roles = ("orchestrator", "sub_orchestrator_wf") if norm_explicit == "orchestrator" else ("sub_orchestrator_wf",)
            return self._consume_sub_orchestrator_spawn(conn, conv_id, repo_root, now_ts, roles=roles, prefer_role="sub_orchestrator_wf")
        if not is_workflow_child and norm_explicit == "orchestrator":
            return self._consume_sub_orchestrator_spawn(conn, conv_id, repo_root, now_ts, roles=("orchestrator",), prefer_role="orchestrator")
        return ""

    def _find_root_from_spawn_or_tree(self, conn: sqlite3.Connection, conversation_id: str, repo_root: str, now_ts: float) -> str:
        spawn = conn.execute(f"SELECT parent_id, root_session_id FROM subagent_spawns WHERE repo_root = ? AND ((agent_role IN {_WF_POOL_SQL} AND spawned_at >= ?) OR spawned_at >= ?) AND parent_id != ? AND remaining_slots > 0 AND agent_role != 'sub_orchestrator_wf' ORDER BY spawned_at ASC LIMIT 1", (repo_root, now_ts - WORKFLOW_SPAWN_GRACE_SECONDS, now_ts - SUBAGENT_GRACE_SECONDS, conversation_id)).fetchone()
        if spawn is not None:
            return str(spawn["root_session_id"] or spawn["parent_id"])
        top_active = conn.execute("SELECT DISTINCT root_session_id FROM agent_sessions WHERE repo_root = ? AND conversation_id != ? AND status = 'ACTIVE' AND last_heartbeat_at >= ? AND current_task != ''", (repo_root, conversation_id, now_ts - ACTIVE_HEARTBEAT_TTL_SECONDS)).fetchall()
        return str(top_active[0]["root_session_id"]) if len(top_active) == 1 else conversation_id

    def _consume_generic_workflow_spawn(self, conn: sqlite3.Connection, conversation_id: str, repo_root: str, now_ts: float, *, forbid_depth1_parent: bool = False) -> tuple[str, str] | None:
        order_sql = "spawned_at ASC" if forbid_depth1_parent else "CASE WHEN agent_role = 'sub_orchestrator_wf' THEN 1 ELSE 0 END ASC, spawned_at ASC"
        rows = conn.execute(f"SELECT rowid, parent_id, root_session_id, agent_role, remaining_slots FROM subagent_spawns WHERE repo_root = ? AND spawned_at >= ? AND parent_id != ? AND root_session_id != ? AND remaining_slots > 0 AND agent_role IN {_WF_ALL_SQL} ORDER BY {order_sql}", (repo_root, now_ts - WORKFLOW_SPAWN_GRACE_SECONDS, conversation_id, conversation_id)).fetchall()
        for row in rows:
            cand_root = str(row["root_session_id"] or row["parent_id"])
            is_sub_wf = str(row["agent_role"] or "").strip().lower() == "sub_orchestrator_wf"
            if (is_sub_wf or forbid_depth1_parent) and self._is_depth1_session(conn, cand_root):
                continue
            root_id = self._consume_spawn_slot(conn, row)
            if is_sub_wf:
                return root_id, "orchestrator"
            raw_role = normalize_agent_role(row["agent_role"])
            return root_id, ("subagent" if raw_role == "main" else raw_role)
        return None

    def _consume_spawn_for_direct_binding(self, conn: sqlite3.Connection, direct_root: str, resolved_role: str, repo_root: str, cutoff: float, wf_cutoff: float, *, is_workflow_child: bool) -> None:
        matched = conn.execute("SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns WHERE repo_root = ? AND spawned_at >= ? AND remaining_slots > 0 AND (root_session_id = ? OR parent_id = ?) AND agent_role = ? ORDER BY spawned_at ASC LIMIT 1", (repo_root, cutoff, direct_root, direct_root, resolved_role)).fetchone()
        if matched is None and is_workflow_child:
            matched = conn.execute(f"SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns WHERE repo_root = ? AND spawned_at >= ? AND remaining_slots > 0 AND (root_session_id = ? OR parent_id = ?) AND agent_role IN {_WF_ALL_SQL} ORDER BY spawned_at ASC LIMIT 1", (repo_root, wf_cutoff, direct_root, direct_root)).fetchone()
        if matched is not None: self._consume_spawn_slot(conn, matched)

    def _resolve_root_and_role_for_new_session(self, conn: sqlite3.Connection, conversation_id: str, repo_root: str, current_task: str, now_ts: float, explicit_role: str = "", *, is_workflow_child: bool = False) -> tuple[str, str, str]:
        norm_explicit = normalize_agent_role(explicit_role) if (explicit_role or "").strip() else ""
        cutoff, wf_cutoff = now_ts - SUBAGENT_GRACE_SECONDS, now_ts - WORKFLOW_SPAWN_GRACE_SECONDS
        if (direct := lookup_binding(conn, conversation_id)) is not None:
            resolved_role = resolve_preserved_role(norm_explicit, direct[1])
            if direct[0] != conversation_id:
                self._consume_spawn_for_direct_binding(conn, direct[0], resolved_role, repo_root, cutoff, wf_cutoff, is_workflow_child=is_workflow_child)
                if resolved_role == "orchestrator" and not self._is_depth1_session(conn, direct[0]):
                    return conversation_id, "orchestrator", direct[0]
            return direct[0], resolved_role, ""
        if is_top_level_agent_role(norm_explicit):
            if norm_explicit == "orchestrator":
                if is_workflow_child:
                    if parent_root := self._consume_sub_orchestrator_spawn(conn, conversation_id, repo_root, now_ts, roles=("orchestrator", "sub_orchestrator_wf"), prefer_role="sub_orchestrator_wf"):
                        return conversation_id, "orchestrator", parent_root
                    if (wf_orch := self._consume_generic_workflow_spawn(conn, conversation_id, repo_root, now_ts, forbid_depth1_parent=True)) is not None:
                        return conversation_id, "orchestrator", wf_orch[0]
                elif not str(current_task or "").strip():
                    if parent_root := self._consume_sub_orchestrator_spawn(conn, conversation_id, repo_root, now_ts, roles=("orchestrator",), prefer_role="orchestrator"):
                        return conversation_id, "orchestrator", parent_root
            return conversation_id, norm_explicit, ""
        if norm_explicit not in GENERIC_SPAWN_ROLES:
            matched = conn.execute(f"SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns WHERE repo_root = ? AND parent_id != ? AND remaining_slots > 0 AND ((agent_role = ? AND spawned_at >= ?) OR (agent_role IN {_WF_POOL_SQL} AND spawned_at >= ?)) ORDER BY CASE WHEN agent_role = ? THEN 0 ELSE 1 END ASC, spawned_at ASC LIMIT 1", (repo_root, conversation_id, norm_explicit, cutoff, wf_cutoff, norm_explicit)).fetchone()
            root_id = self._consume_spawn_slot(conn, matched) if matched is not None else self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
            return root_id, norm_explicit, ""
        if is_workflow_child and (wf_match := self._consume_generic_workflow_spawn(conn, conversation_id, repo_root, now_ts)) is not None:
            return (conversation_id, "orchestrator", wf_match[0]) if wf_match[1] == "orchestrator" else (wf_match[0], wf_match[1], "")
        if current_task:
            return conversation_id, "main", ""
        spawn = conn.execute(f"SELECT rowid, parent_id, root_session_id, agent_role, remaining_slots FROM subagent_spawns WHERE repo_root = ? AND ((agent_role IN {_WF_POOL_SQL} AND spawned_at >= ?) OR spawned_at >= ?) AND parent_id != ? AND remaining_slots > 0 AND agent_role != 'sub_orchestrator_wf' ORDER BY CASE WHEN agent_role IN {_WF_POOL_SQL} THEN 1 ELSE 0 END ASC, spawned_at ASC LIMIT 1", (repo_root, wf_cutoff, cutoff, conversation_id)).fetchone()
        if spawn is not None:
            sp_role = normalize_agent_role(spawn["agent_role"])
            if sp_role == "orchestrator":
                cand_root = str(spawn["root_session_id"] or spawn["parent_id"])
                return (conversation_id, "orchestrator", self._consume_spawn_slot(conn, spawn)) if not self._is_depth1_session(conn, cand_root) else (conversation_id, "main", "")
            return self._consume_spawn_slot(conn, spawn), sp_role, ""
        root_id = self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
        return (root_id, "subagent", "") if root_id != conversation_id else (conversation_id, "main", "")

    def upsert_session(self, conversation_id: str, repo_root: str, workspace_path: str, model_name: str, current_task: str, status: str, now_ts: float, explicit_role: str = "", *, is_workflow_child: bool = False) -> str:
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute("SELECT conversation_id, root_session_id, parent_root_id, agent_role, current_task, workspace_path FROM agent_sessions WHERE conversation_id = ?", (conversation_id,)).fetchone()
                norm_explicit = normalize_agent_role(explicit_role) if (explicit_role or "").strip() else ""
                if existing is None:
                    root_id, ag_role, parent_root_id = self._resolve_root_and_role_for_new_session(conn, conversation_id, repo_root, current_task, now_ts, explicit_role, is_workflow_child=is_workflow_child)
                    eff_ws = workspace_path
                    if root_id != conversation_id and os.path.normcase(workspace_path) == os.path.normcase(repo_root):
                        r_row = conn.execute("SELECT parent_root_id, workspace_path FROM agent_sessions WHERE conversation_id = ?", (root_id,)).fetchone()
                        if r_row is not None and str(r_row["parent_root_id"] or "").strip() and (r_ws := str(r_row["workspace_path"] or "")) and os.path.normcase(r_ws) != os.path.normcase(repo_root):
                            eff_ws = r_ws
                    conn.execute("INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (conversation_id, root_id, parent_root_id, ag_role, repo_root, eff_ws, model_name, current_task, status, now_ts, now_ts))
                else:
                    direct = lookup_binding(conn, conversation_id)
                    root_id, parent_root_id = existing["root_session_id"] or conversation_id, str(existing["parent_root_id"] or "")
                    existing_role = normalize_agent_role(existing["agent_role"])
                    if direct is not None:
                        ag_role = resolve_preserved_role(resolve_preserved_role(existing["agent_role"], norm_explicit), direct[1])
                        if ag_role == "orchestrator" and direct[0] != conversation_id:
                            root_id = conversation_id
                            if not parent_root_id and not self._is_depth1_session(conn, direct[0]):
                                parent_root_id = direct[0]
                        else:
                            root_id = direct[0]
                    elif is_workflow_child and root_id == conversation_id and existing_role == "orchestrator" and not parent_root_id and (norm_explicit in GENERIC_SPAWN_ROLES or norm_explicit == "orchestrator"):
                        if promoted := self._consume_sub_orchestrator_spawn(conn, conversation_id, repo_root, now_ts, roles=("sub_orchestrator_wf",), prefer_role="sub_orchestrator_wf"):
                            parent_root_id = promoted
                        ag_role = "orchestrator"
                    elif is_workflow_child and root_id == conversation_id and not is_top_level_agent_role(norm_explicit) and existing_role != "orchestrator" and (wf_match := self._consume_generic_workflow_spawn(conn, conversation_id, repo_root, now_ts)) is not None:
                        if wf_match[1] == "orchestrator":
                            root_id, ag_role, parent_root_id = conversation_id, "orchestrator", wf_match[0]
                        else:
                            root_id, ag_role = wf_match[0], resolve_preserved_role(resolve_preserved_role(wf_match[1], existing["agent_role"]), norm_explicit)
                    elif not parent_root_id and existing_role in GENERIC_SPAWN_ROLES and root_id != conversation_id and not self._is_depth1_session(conn, root_id) and (promoted := self._try_promote_detached_sub_orchestrator(conn, conversation_id, repo_root, now_ts, norm_explicit, is_workflow_child=is_workflow_child)):
                        root_id, parent_root_id, ag_role = conversation_id, promoted, "orchestrator"
                    else:
                        top_session = is_top_level_agent_role(norm_explicit) or is_top_level_agent_role(existing["agent_role"]) or (root_id == conversation_id and bool(existing["current_task"]))
                        if not top_session and norm_explicit not in GENERIC_SPAWN_ROLES and root_id == conversation_id:
                            root_id = self._find_root_from_spawn_or_tree(conn, conversation_id, repo_root, now_ts)
                        ag_role = resolve_preserved_role(existing["agent_role"], norm_explicit if norm_explicit not in GENERIC_SPAWN_ROLES else "")
                    eff_ws, ex_ws = workspace_path, str(existing["workspace_path"] or "")
                    is_sub_tree = bool(parent_root_id) or (root_id != conversation_id and self._is_depth1_session(conn, root_id))
                    if is_sub_tree and ex_ws and os.path.normcase(ex_ws) != os.path.normcase(repo_root) and os.path.normcase(workspace_path) == os.path.normcase(repo_root):
                        eff_ws = ex_ws
                    conn.execute("UPDATE agent_sessions SET root_session_id = ?, parent_root_id = ?, agent_role = ?, repo_root = ?, workspace_path = ?, model_name = ?, current_task = ?, status = ?, last_heartbeat_at = ? WHERE conversation_id = ?", (root_id, parent_root_id, ag_role, repo_root, eff_ws, model_name, current_task or existing["current_task"], status, now_ts, conversation_id))
                if norm_explicit not in GENERIC_SPAWN_ROLES and not is_top_level_agent_role(norm_explicit) and root_id != conversation_id:
                    persist_explicit_role_binding(conn, conversation_id, root_id, ag_role, now_ts)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.mark_initialized()
        return root_id

    @staticmethod
    def _resolve_identity_in_conn(conn: sqlite3.Connection, conversation_id: str) -> tuple[str, str]:
        direct = lookup_binding(conn, conversation_id)
        row = conn.execute("SELECT root_session_id, agent_role FROM agent_sessions WHERE conversation_id = ?", (conversation_id,)).fetchone()
        if direct is not None:
            eff_role = resolve_preserved_role(row["agent_role"], direct[1]) if row is not None else direct[1]
            return (conversation_id if eff_role == "orchestrator" else direct[0]), eff_role
        return ((row["root_session_id"] or conversation_id), normalize_agent_role(row["agent_role"])) if row else (conversation_id, "main")

    def register_sub_orchestrator_spawn(self, parent_conv_id: str, child_conv_id: str, workspace_path: str = "", *, repo_root: str = "", now_ts: float | None = None) -> dict[str, Any]:
        """Registra Sub-Orchestrator com sub-árvore isolada (root_session_id=child_conv_id) e fail-closed depth<=1."""
        clean_parent, clean_child = (parent_conv_id or "").strip(), (child_conv_id or "").strip()
        if not clean_parent or not clean_child: raise ValueError("parent_conv_id e child_conv_id não podem ser vazios.")
        ts = time.time() if now_ts is None else float(now_ts)
        with closing(self.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                parent_root, _ = self._resolve_identity_in_conn(conn, clean_parent)
                if clean_child.lower() in {clean_parent.lower(), parent_root.lower()}:
                    raise ValueError("Sub-Orchestrator não pode ter a si mesmo como parent_root_id.")
                p_row = conn.execute("SELECT parent_root_id, repo_root, workspace_path FROM agent_sessions WHERE conversation_id = ?", (parent_root,)).fetchone()
                if p_row is None and clean_parent != parent_root:
                    p_row = conn.execute("SELECT parent_root_id, repo_root, workspace_path FROM agent_sessions WHERE conversation_id = ?", (clean_parent,)).fetchone()
                if (p_row is not None and str(p_row["parent_root_id"] or "").strip()) or (clean_parent != parent_root and self._is_depth1_session(conn, clean_parent)):
                    raise ValueError("SUB-ORCHESTRATOR RECURSION GUARD (max_depth=1): profundidade > 1 proibida.")
                if conn.execute("SELECT 1 FROM agent_sessions WHERE parent_root_id = ? LIMIT 1", (clean_child,)).fetchone() is not None:
                    raise ValueError("SUB-ORCHESTRATOR RECURSION GUARD (max_depth=1): sessão já possui Sub-Orchestrator filho.")
                existing = conn.execute("SELECT parent_root_id, repo_root, workspace_path FROM agent_sessions WHERE conversation_id = ?", (clean_child,)).fetchone()
                ex_parent = str(existing["parent_root_id"] or "").strip() if existing is not None else ""
                if ex_parent and ex_parent != parent_root:
                    raise ValueError("Sub-Orchestrator já vinculado a outro parent_root_id distinto.")
                p_repo, p_ws = (str(p_row["repo_root"]), str(p_row["workspace_path"])) if p_row else ("", "")
                req_repo, req_ws = (repo_root or "").strip(), (workspace_path or "").strip()
                conn.execute("DELETE FROM subagent_direct_bindings WHERE child_conversation_id = ?", (clean_child,))
                if not ex_parent and (orch_sp := conn.execute("SELECT rowid, parent_id, root_session_id, remaining_slots FROM subagent_spawns WHERE (root_session_id = ? OR parent_id = ?) AND ((agent_role = 'sub_orchestrator_wf' AND spawned_at >= ?) OR (agent_role = 'orchestrator' AND spawned_at >= ?)) AND remaining_slots > 0 ORDER BY CASE WHEN agent_role = 'orchestrator' THEN 0 ELSE 1 END ASC, spawned_at ASC LIMIT 1", (parent_root, clean_parent, ts - WORKFLOW_SPAWN_GRACE_SECONDS, ts - SUBAGENT_GRACE_SECONDS)).fetchone()) is not None:
                    self._consume_spawn_slot(conn, orch_sp)
                if existing is not None:
                    conn.execute("UPDATE agent_sessions SET root_session_id = ?, parent_root_id = ?, agent_role = 'orchestrator', repo_root = ?, workspace_path = ?, last_heartbeat_at = ? WHERE conversation_id = ?", (clean_child, parent_root, req_repo or existing["repo_root"] or p_repo, req_ws or existing["workspace_path"] or p_ws, ts, clean_child))
                else:
                    conn.execute("INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) VALUES (?, ?, ?, 'orchestrator', ?, ?, '', '', 'ACTIVE', ?, ?)", (clean_child, clean_child, parent_root, req_repo or p_repo, req_ws or p_ws, ts, ts))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.mark_initialized()
        return {"child_conversation_id": clean_child, "root_session_id": clean_child, "parent_root_id": parent_root, "agent_role": "orchestrator", "updated_existing_session": existing is not None}

    def get_parent_root_id(self, conversation_id: str) -> str:
        """Retorna parent_root_id da sessão (vazio para sessões de topo ou inexistentes)."""
        if not conversation_id: return ""
        with closing(self.connect()) as conn:
            row = conn.execute("SELECT parent_root_id FROM agent_sessions WHERE conversation_id = ?", (conversation_id,)).fetchone()
            return str(row["parent_root_id"] or "") if row else ""

    def get_reconciliation_context(self, conversation_id: str, repo_root: str, now_ts: float) -> tuple[bool, str, str, list[str]]:
        """Retorna (has_specific_direct, existing_role, existing_root, candidate_parents[:6]) em 1 conexão."""
        with closing(self.connect()) as conn:
            return query_reconciliation_context(conn, conversation_id, repo_root, now_ts, spawn_grace_sec=SUBAGENT_GRACE_SECONDS, heartbeat_ttl_sec=ACTIVE_HEARTBEAT_TTL_SECONDS, workflow_grace_sec=WORKFLOW_SPAWN_GRACE_SECONDS)

    def get_session_identity(self, conversation_id: str) -> tuple[str, str]:
        """Retorna (root_session_id, agent_role) reconciliando subagent_direct_bindings e agent_sessions."""
        if not conversation_id: return "default", "main"
        with closing(self.connect()) as conn:
            return self._resolve_identity_in_conn(conn, conversation_id)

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
            removed = conn.execute("DELETE FROM agent_sessions WHERE last_heartbeat_at < ?", (cutoff,)).rowcount
            conn.execute("DELETE FROM subagent_direct_bindings WHERE bound_at < ?", (cutoff,))
        self.mark_initialized()
        return removed

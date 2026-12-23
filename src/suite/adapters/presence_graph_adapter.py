# Role: adapter
"""Adaptador SQLite para consultas em lote de árvores de topo, handshakes e colisões."""

import os
from contextlib import closing
from typing import Any

from suite.adapters.presence_store_adapter import (
    ACTIVE_HEARTBEAT_TTL_SECONDS, IDLE_FILE_TTL_SECONDS, SUBAGENT_GRACE_SECONDS, WORKFLOW_SPAWN_GRACE_SECONDS, _WF_ALL_SQL, PresenceStoreAdapter,
)
from suite.adapters.repo_root_adapter import canonicalize_fs_path, is_secondary_git_worktree


def _pick_effective_ws(current_ws: str, candidate_ws: str, repo_canon: str) -> str:
    """Prefere worktree secundário (distinto de repo_root) sobre repo_root herdado."""
    cur_c = canonicalize_fs_path(current_ws) if current_ws else ""
    cand_c = canonicalize_fs_path(candidate_ws) if candidate_ws else ""
    if not cand_c:
        return current_ws
    return candidate_ws if (not cur_c or (repo_canon and cur_c == repo_canon and cand_c != repo_canon)) else current_ws


def resolve_secondary_worktree_root(target_path: str, ws_path: str) -> str:
    """Retorna a raiz canônica do worktree Git secundário de target_path quando distinto de ws_path."""
    if not target_path:
        return ""
    raw = target_path if os.path.isabs(target_path) or not ws_path else os.path.join(ws_path, target_path)
    cand_abs = os.path.abspath(os.path.expanduser(raw))
    if not is_secondary_git_worktree(cand_abs):
        return ""
    cur = os.path.dirname(cand_abs) if os.path.isfile(cand_abs) else cand_abs
    ws_canon = canonicalize_fs_path(ws_path) if ws_path else ""
    while True:
        if os.path.isfile(os.path.join(cur, ".worktree_root")) or os.path.isfile(os.path.join(cur, ".git")):
            wt_canon = canonicalize_fs_path(cur)
            return wt_canon if wt_canon and wt_canon != ws_canon else ""
        parent = os.path.dirname(cur)
        if parent == cur:
            return ""
        cur = parent


class PresenceGraphAdapter:
    """Executa consultas em lote e registros de handshakes, arquivos e árvores de agentes."""

    def __init__(self, store: PresenceStoreAdapter) -> None:
        self.store = store

    def record_subagent_spawn(
        self, parent_id: str, repo_root: str, now_ts: float, agent_role: str = "subagent", slots: int = 1,
        *, child_conv_id: str = "", workspace_path: str = "",
    ) -> None:
        norm_role, clean_child = (agent_role or "subagent").strip().lower(), (child_conv_id or "").strip()
        if norm_role == "orchestrator" and clean_child:
            self.store.register_sub_orchestrator_spawn(parent_id, clean_child, workspace_path=workspace_path, repo_root=repo_root, now_ts=now_ts)
            return
        root_id, safe_slots = self.store.get_root_session_id(parent_id), max(1, int(slots))
        with closing(self.store.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(f"DELETE FROM subagent_spawns WHERE remaining_slots <= 0 OR (agent_role IN {_WF_ALL_SQL} AND spawned_at < ?) OR (agent_role NOT IN {_WF_ALL_SQL} AND spawned_at < ?)", (now_ts - WORKFLOW_SPAWN_GRACE_SECONDS, now_ts - SUBAGENT_GRACE_SECONDS * 2))
                conn.execute(
                    "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (parent_id, root_id, norm_role, safe_slots, repo_root, now_ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.store.mark_initialized()

    def clear_generic_workflow_spawns(self, parent_id: str, repo_root: str) -> int:
        """Remove slots residuais de pool genérico de run_workflow/swarm daquele parent_id."""
        if not parent_id:
            return 0
        with closing(self.store.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                sql = "DELETE FROM subagent_spawns WHERE parent_id = ? AND agent_role IN ('', 'subagent', 'run_workflow', 'swarm', 'sub_orchestrator_wf')"
                cur = conn.execute(f"{sql} AND repo_root = ?", (parent_id, repo_root)) if repo_root else conn.execute(sql, (parent_id,))
                removed = cur.rowcount
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.store.mark_initialized()
        return removed

    def update_subtree_workspace_path(self, root_session_id: str, workspace_path: str) -> int:
        """Atualiza o workspace_path efetivo de toda a sub-árvore de um Sub-Orchestrator."""
        clean_root, clean_ws = (root_session_id or "").strip(), (workspace_path or "").strip()
        if not clean_root or not clean_ws:
            return 0
        with closing(self.store.connect()) as conn:
            updated = conn.execute(
                "UPDATE agent_sessions SET workspace_path = ? WHERE root_session_id = ? OR conversation_id = ?",
                (clean_ws, clean_root, clean_root),
            ).rowcount
        self.store.mark_initialized()
        return updated

    def get_effective_workspace_path(self, conversation_id: str, repo_root: str = "") -> str:
        """Retorna o workspace_path efetivo da sub-árvore priorizando worktree secundário sobre repo_root."""
        if not conversation_id:
            return ""
        my_root, repo_canon, eff_ws = self.store.get_root_session_id(conversation_id), (canonicalize_fs_path(repo_root) if repo_root else ""), ""
        with closing(self.store.connect()) as conn:
            for r in conn.execute(
                "SELECT workspace_path FROM agent_sessions WHERE root_session_id = ? OR conversation_id = ? "
                "ORDER BY CASE WHEN conversation_id = ? THEN 0 ELSE 1 END ASC, last_heartbeat_at DESC",
                (my_root, my_root, my_root),
            ).fetchall():
                eff_ws = _pick_effective_ws(eff_ws, str(r["workspace_path"] or ""), repo_canon)
        return eff_ws

    def list_orchestrator_reconciliation_parents(
        self, conversation_id: str, repo_root: str, now_ts: float, *, include_active_top: bool = False
    ) -> list[str]:
        """Lista pais candidatos para Sub-Orchestrator sem parent_root_id (pós-corrida SessionStart)."""
        clean_conv = (conversation_id or "").strip()
        if not clean_conv:
            return []
        with closing(self.store.connect()) as conn:
            row = conn.execute("SELECT parent_root_id, started_at FROM agent_sessions WHERE conversation_id = ?", (clean_conv,)).fetchone()
            if row is not None:
                if (
                    str(row["parent_root_id"] or "").strip()
                    or conn.execute("SELECT 1 FROM agent_sessions WHERE (root_session_id = ? AND conversation_id != ?) OR parent_root_id = ? LIMIT 1", (clean_conv, clean_conv, clean_conv)).fetchone()
                    or conn.execute("SELECT 1 FROM subagent_spawns WHERE parent_id = ? OR root_session_id = ? LIMIT 1", (clean_conv, clean_conv)).fetchone()
                    or conn.execute("SELECT 1 FROM session_runtime_flags WHERE root_session_id = ? AND (has_spawned_subagent = 1 OR has_direct_edit = 1) LIMIT 1", (clean_conv,)).fetchone()
                ):
                    return []
                max_spawn_ts = float(row["started_at"] or 0.0) + 5.0
            else:
                max_spawn_ts = now_ts + 5.0
            cands, seen = [], {clean_conv.lower()}
            def _add(raw_id: object) -> None:
                cand = str(raw_id or "").strip()
                if cand and (low := cand.lower()) not in seen:
                    seen.add(low)
                    cands.append(cand)
            for sp in conn.execute(
                "SELECT parent_id, root_session_id FROM subagent_spawns WHERE repo_root = ? AND spawned_at <= ? AND remaining_slots > 0 "
                "AND ((agent_role = 'sub_orchestrator_wf' AND spawned_at >= ?) OR (agent_role = 'orchestrator' AND spawned_at >= ?)) ORDER BY spawned_at DESC",
                (repo_root, max_spawn_ts, now_ts - WORKFLOW_SPAWN_GRACE_SECONDS, now_ts - SUBAGENT_GRACE_SECONDS),
            ).fetchall():
                _add(sp["parent_id"])
                _add(sp["root_session_id"])
            if include_active_top or row is None:
                for top in conn.execute(
                    "SELECT root_session_id FROM agent_sessions WHERE repo_root = ? AND conversation_id != ? "
                    "AND status = 'ACTIVE' AND last_heartbeat_at >= ? AND conversation_id = root_session_id AND parent_root_id = '' ORDER BY last_heartbeat_at DESC",
                    (repo_root, clean_conv, now_ts - ACTIVE_HEARTBEAT_TTL_SECONDS),
                ).fetchall():
                    _add(top["root_session_id"])
            return cands[:6]

    def list_child_sub_orchestrators(self, parent_root_id: str) -> list[dict[str, Any]]:
        """Lista Sub-Orchestrators filhos de uma árvore raiz com active_spec_id de verification_trees."""
        clean_parent = (parent_root_id or "").strip()
        if not clean_parent:
            return []
        resolved_parent = self.store.get_root_session_id(clean_parent)
        with closing(self.store.connect()) as conn:
            rows = conn.execute(
                "SELECT s.conversation_id, s.root_session_id, s.parent_root_id, s.workspace_path, "
                "s.status, s.current_task, s.started_at, s.last_heartbeat_at, COALESCE(v.active_spec_id, '') AS active_spec_id "
                "FROM agent_sessions s LEFT JOIN verification_trees v ON v.root_session_id = s.root_session_id "
                "WHERE s.parent_root_id = ? AND s.conversation_id = s.root_session_id ORDER BY s.started_at ASC, s.conversation_id ASC",
                (resolved_parent,),
            ).fetchall()
        return [
            {
                "conversation_id": str(r["conversation_id"]), "root_session_id": str(r["root_session_id"]),
                "parent_root_id": str(r["parent_root_id"]), "workspace_path": str(r["workspace_path"]),
                "status": str(r["status"]), "active_spec_id": str(r["active_spec_id"] or ""),
                "current_task": str(r["current_task"] or ""), "started_at": float(r["started_at"] or 0.0),
                "last_heartbeat_at": float(r["last_heartbeat_at"] or 0.0),
            }
            for r in rows
        ]

    def list_active_peers(
        self, conversation_id: str, repo_root: str, now_ts: float,
        active_ttl_sec: float = ACTIVE_HEARTBEAT_TTL_SECONDS, idle_ttl_sec: float = IDLE_FILE_TTL_SECONDS,
        *, effective_ws: str = "",
    ) -> list[dict[str, Any]]:
        """Lista árvores de topo pares em consulta agregada sem N+1."""
        my_root = self.store.get_root_session_id(conversation_id)
        idle_cutoff, active_cutoff = now_ts - idle_ttl_sec, now_ts - active_ttl_sec
        repo_canon = canonicalize_fs_path(repo_root) if repo_root else ""
        with closing(self.store.connect()) as conn:
            my_parent_root, my_ws = "", ""
            if conversation_id:
                for mr in conn.execute(
                    "SELECT conversation_id, parent_root_id, workspace_path FROM agent_sessions "
                    "WHERE root_session_id = ? OR conversation_id = ? "
                    "ORDER BY CASE WHEN conversation_id = ? THEN 0 ELSE 1 END ASC, last_heartbeat_at DESC",
                    (my_root, my_root, my_root),
                ).fetchall():
                    if not my_parent_root and mr["parent_root_id"]:
                        my_parent_root = str(mr["parent_root_id"])
                    my_ws = _pick_effective_ws(my_ws, str(mr["workspace_path"] or ""), repo_canon)
                if effective_ws:
                    my_ws = effective_ws
            rows = conn.execute(
                "SELECT conversation_id, root_session_id, parent_root_id, workspace_path, model_name, current_task, "
                "status, started_at, last_heartbeat_at FROM agent_sessions "
                "WHERE repo_root = ? AND root_session_id != ? AND last_heartbeat_at >= ? AND status != 'STOPPED' ORDER BY started_at ASC",
                (repo_root, my_root, idle_cutoff),
            ).fetchall()
            if not rows:
                return []
            groups: dict[str, dict[str, Any]] = {}
            member_to_root: dict[str, str] = {}
            for row in rows:
                r_id = row["root_session_id"] or row["conversation_id"]
                member_to_root[row["conversation_id"]] = r_id
                is_live = row["status"] == "ACTIVE" and row["last_heartbeat_at"] >= active_cutoff
                row_parent, row_ws = str(row["parent_root_id"] or ""), str(row["workspace_path"] or "")
                g = groups.get(r_id)
                if g is None:
                    groups[r_id] = {
                        "conversation_id": r_id, "root_session_id": r_id, "parent_root_id": row_parent,
                        "workspace_path": row_ws, "model_name": row["model_name"], "current_task": row["current_task"],
                        "status": "ACTIVE" if is_live else "IDLE", "is_live_active": is_live,
                        "started_at": row["started_at"], "last_heartbeat_at": row["last_heartbeat_at"], "member_ids": [row["conversation_id"]],
                    }
                else:
                    g["member_ids"].append(row["conversation_id"])
                    if row["conversation_id"] == r_id and row_ws and (not repo_canon or canonicalize_fs_path(row_ws) != repo_canon):
                        g["workspace_path"] = row_ws
                    else:
                        g["workspace_path"] = _pick_effective_ws(g["workspace_path"], row_ws, repo_canon)
                    if row["conversation_id"] == r_id and row_parent:
                        g["parent_root_id"] = row_parent
                    elif not g["parent_root_id"] and row_parent:
                        g["parent_root_id"] = row_parent
                    if not g["current_task"] and row["current_task"]:
                        g["current_task"] = row["current_task"]
                    if is_live:
                        g["status"], g["is_live_active"] = "ACTIVE", True
                    if row["last_heartbeat_at"] > g["last_heartbeat_at"]:
                        g["last_heartbeat_at"] = row["last_heartbeat_at"]
            all_members = list(member_to_root.keys())
            ph = ",".join("?" for _ in all_members)
            file_rows = conn.execute(
                f"SELECT conversation_id, rel_path, touched_at FROM agent_touched_files "
                f"WHERE repo_root = ? AND conversation_id IN ({ph}) ORDER BY touched_at DESC",
                (repo_root, *all_members),
            ).fetchall()
            files_by_root: dict[str, list[str]] = {rid: [] for rid in groups}
            for fr in file_rows:
                rid, rp = member_to_root[fr["conversation_id"]], fr["rel_path"]
                if rp not in files_by_root[rid]:
                    files_by_root[rid].append(rp)
            root_ids = list(groups.keys())
            r_ph = ",".join("?" for _ in root_ids)
            hs_rows = conn.execute(
                f"SELECT recipient_id, sent_at FROM agent_handshakes WHERE sender_id = ? AND recipient_id IN ({r_ph})",
                (my_root, *root_ids),
            ).fetchall()
            hs_map = {hr["recipient_id"]: hr["sent_at"] for hr in hs_rows}
            my_ws_c = canonicalize_fs_path(my_ws) if my_ws else ""
            peers: list[dict[str, Any]] = []
            for r_id, g in groups.items():
                if conversation_id:
                    p_parent = g["parent_root_id"]
                    peer_ws_c = canonicalize_fs_path(str(g["workspace_path"] or "")) if g["workspace_path"] else ""
                    is_child = bool(p_parent) and p_parent == my_root
                    is_parent = bool(my_parent_root) and r_id == my_parent_root
                    is_isolated_sibling = bool(my_parent_root) and p_parent == my_parent_root and bool(my_ws_c) and bool(peer_ws_c) and peer_ws_c != my_ws_c
                    if is_child or is_parent or is_isolated_sibling:
                        continue
                touched = files_by_root.get(r_id, [])
                if not g["is_live_active"] and not touched:
                    continue
                g["touched_files"], g["handshake_sent_at"] = touched, hs_map.get(r_id)
                peers.append(g)
            return peers

    def record_handshake(self, sender_id: str, recipient_id: str, repo_root: str, message_text: str, now_ts: float) -> None:
        sender_root, recipient_root = self.store.get_root_session_id(sender_id), self.store.get_root_session_id(recipient_id)
        with closing(self.store.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO agent_handshakes (sender_id, recipient_id, repo_root, message_excerpt, sent_at) VALUES (?, ?, ?, ?, ?)",
                    (sender_root, recipient_root, repo_root, message_text[:200], now_ts),
                )
                conn.execute(
                    "INSERT INTO agent_file_alignments (sender_root_id, recipient_root_id, repo_root, message_text, sent_at) VALUES (?, ?, ?, ?, ?)",
                    (sender_root, recipient_root, repo_root, message_text, now_ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.store.mark_initialized()

    def record_touched_file(self, conversation_id: str, repo_root: str, rel_path: str, now_ts: float) -> None:
        if not rel_path:
            return
        with closing(self.store.connect()) as conn:
            conn.execute("INSERT OR REPLACE INTO agent_touched_files (conversation_id, repo_root, rel_path, touched_at) VALUES (?, ?, ?, ?)", (conversation_id, repo_root, rel_path, now_ts))
        self.store.mark_initialized()

    def has_tree_touched_files(self, conversation_id: str, repo_root: str) -> bool:
        my_root = self.store.get_root_session_id(conversation_id)
        with closing(self.store.connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM agent_touched_files f JOIN agent_sessions s ON s.conversation_id = f.conversation_id "
                "WHERE f.repo_root = ? AND s.root_session_id = ? LIMIT 1",
                (repo_root, my_root),
            ).fetchone()
            return row is not None

    def get_file_owners(
        self, repo_root: str, workspace_path: str, rel_path: str, exclude_conv_id: str, now_ts: float,
        ttl_sec: float = IDLE_FILE_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        my_root, cutoff, ws_canon = self.store.get_root_session_id(exclude_conv_id), now_ts - ttl_sec, canonicalize_fs_path(workspace_path)
        with closing(self.store.connect()) as conn:
            rows = conn.execute(
                "SELECT s.root_session_id, s.workspace_path, f.touched_at, s.current_task "
                "FROM agent_touched_files f JOIN agent_sessions s ON s.conversation_id = f.conversation_id "
                "WHERE f.repo_root = ? AND f.rel_path = ? AND s.root_session_id != ? "
                "AND s.last_heartbeat_at >= ? AND s.status != 'STOPPED'",
                (repo_root, rel_path, my_root, cutoff),
            ).fetchall()
            grouped: dict[str, tuple[float, str]] = {}
            for r in rows:
                if canonicalize_fs_path(str(r["workspace_path"] or "")) != ws_canon:
                    continue
                oid, ts, task = r["root_session_id"], r["touched_at"], str(r["current_task"] or "")
                prev = grouped.get(oid)
                grouped[oid] = (ts, task) if prev is None else (max(prev[0], ts), max(prev[1], task))
            owners, rel_lower = [], rel_path.lower()
            file_name = rel_lower.rsplit("/", 1)[-1]
            for owner_root, (touched_at, current_task) in grouped.items():
                align_rows = conn.execute(
                    "SELECT message_text FROM agent_file_alignments WHERE sender_root_id = ? AND recipient_root_id = ? AND repo_root = ? AND sent_at >= ?",
                    (my_root, owner_root, repo_root, touched_at),
                ).fetchall()
                aligned = any(rel_lower in (a["message_text"] or "").lower() or file_name in (a["message_text"] or "").lower() for a in align_rows)
                owners.append({"conversation_id": owner_root, "touched_at": touched_at, "current_task": current_task, "aligned_for_file": aligned})
            return owners

# Role: adapter
"""Adaptador SQLite para consultas em lote de árvores de topo, handshakes e colisões."""

from contextlib import closing
from typing import Any

from suite.adapters.presence_store_adapter import (
    ACTIVE_HEARTBEAT_TTL_SECONDS,
    IDLE_FILE_TTL_SECONDS,
    SUBAGENT_GRACE_SECONDS,
    PresenceStoreAdapter,
)


class PresenceGraphAdapter:
    """Executa consultas em lote e registros de handshakes, arquivos e árvores de agentes."""

    def __init__(self, store: PresenceStoreAdapter) -> None:
        self.store = store

    def record_subagent_spawn(
        self, parent_id: str, repo_root: str, now_ts: float, agent_role: str = "subagent", slots: int = 1,
    ) -> None:
        root_id = self.store.get_root_session_id(parent_id)
        safe_slots = max(1, int(slots))
        with closing(self.store.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "DELETE FROM subagent_spawns WHERE spawned_at < ? OR remaining_slots <= 0",
                    (now_ts - SUBAGENT_GRACE_SECONDS * 2,),
                )
                conn.execute(
                    "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (parent_id, root_id, (agent_role or "subagent").strip().lower(), safe_slots, repo_root, now_ts),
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
                if repo_root:
                    cur = conn.execute(
                        "DELETE FROM subagent_spawns WHERE parent_id = ? AND repo_root = ? "
                        "AND agent_role IN ('', 'subagent', 'run_workflow', 'swarm')",
                        (parent_id, repo_root),
                    )
                else:
                    cur = conn.execute(
                        "DELETE FROM subagent_spawns WHERE parent_id = ? "
                        "AND agent_role IN ('', 'subagent', 'run_workflow', 'swarm')",
                        (parent_id,),
                    )
                removed = cur.rowcount
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.store.mark_initialized()
        return removed

    def list_active_peers(
        self, conversation_id: str, repo_root: str, now_ts: float,
        active_ttl_sec: float = ACTIVE_HEARTBEAT_TTL_SECONDS, idle_ttl_sec: float = IDLE_FILE_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        """Lista árvores de topo pares em consulta agregada sem N+1."""
        my_root = self.store.get_root_session_id(conversation_id)
        idle_cutoff, active_cutoff = now_ts - idle_ttl_sec, now_ts - active_ttl_sec
        with closing(self.store.connect()) as conn:
            rows = conn.execute(
                "SELECT conversation_id, root_session_id, workspace_path, model_name, current_task, "
                "status, started_at, last_heartbeat_at FROM agent_sessions "
                "WHERE repo_root = ? AND root_session_id != ? AND last_heartbeat_at >= ? AND status != 'STOPPED' "
                "ORDER BY started_at ASC",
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
                g = groups.get(r_id)
                if g is None:
                    groups[r_id] = {
                        "conversation_id": r_id, "root_session_id": r_id, "workspace_path": row["workspace_path"],
                        "model_name": row["model_name"], "current_task": row["current_task"],
                        "status": "ACTIVE" if is_live else "IDLE", "is_live_active": is_live,
                        "started_at": row["started_at"], "last_heartbeat_at": row["last_heartbeat_at"],
                        "member_ids": [row["conversation_id"]],
                    }
                else:
                    g["member_ids"].append(row["conversation_id"])
                    if row["conversation_id"] == r_id and row["workspace_path"]:
                        g["workspace_path"] = row["workspace_path"]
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
            peers: list[dict[str, Any]] = []
            for r_id, g in groups.items():
                touched = files_by_root.get(r_id, [])
                if not g["is_live_active"] and not touched:
                    continue
                g["touched_files"], g["handshake_sent_at"] = touched, hs_map.get(r_id)
                peers.append(g)
            return peers

    def record_handshake(
        self, sender_id: str, recipient_id: str, repo_root: str, message_text: str, now_ts: float
    ) -> None:
        sender_root = self.store.get_root_session_id(sender_id)
        recipient_root = self.store.get_root_session_id(recipient_id)
        with closing(self.store.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO agent_handshakes "
                    "(sender_id, recipient_id, repo_root, message_excerpt, sent_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (sender_root, recipient_root, repo_root, message_text[:200], now_ts),
                )
                conn.execute(
                    "INSERT INTO agent_file_alignments "
                    "(sender_root_id, recipient_root_id, repo_root, message_text, sent_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (sender_root, recipient_root, repo_root, message_text, now_ts),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.store.mark_initialized()

    def record_touched_file(
        self, conversation_id: str, repo_root: str, rel_path: str, now_ts: float
    ) -> None:
        if not rel_path:
            return
        with closing(self.store.connect()) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agent_touched_files "
                "(conversation_id, repo_root, rel_path, touched_at) VALUES (?, ?, ?, ?)",
                (conversation_id, repo_root, rel_path, now_ts),
            )
        self.store.mark_initialized()

    def has_tree_touched_files(self, conversation_id: str, repo_root: str) -> bool:
        my_root = self.store.get_root_session_id(conversation_id)
        with closing(self.store.connect()) as conn:
            row = conn.execute(
                """
                SELECT 1 FROM agent_touched_files f
                  JOIN agent_sessions s ON s.conversation_id = f.conversation_id
                 WHERE f.repo_root = ? AND s.root_session_id = ?
                 LIMIT 1
                """,
                (repo_root, my_root),
            ).fetchone()
            return row is not None

    def get_file_owners(
        self,
        repo_root: str,
        workspace_path: str,
        rel_path: str,
        exclude_conv_id: str,
        now_ts: float,
        ttl_sec: float = IDLE_FILE_TTL_SECONDS,
    ) -> list[dict[str, Any]]:
        my_root = self.store.get_root_session_id(exclude_conv_id)
        cutoff = now_ts - ttl_sec
        with closing(self.store.connect()) as conn:
            rows = conn.execute(
                """
                SELECT s.root_session_id, MAX(f.touched_at) AS touched_at,
                       MAX(s.current_task) AS current_task
                  FROM agent_touched_files f
                  JOIN agent_sessions s ON s.conversation_id = f.conversation_id
                 WHERE f.repo_root = ? AND s.workspace_path = ? AND f.rel_path = ?
                   AND s.root_session_id != ?
                   AND s.last_heartbeat_at >= ? AND s.status != 'STOPPED'
                 GROUP BY s.root_session_id
                """,
                (repo_root, workspace_path, rel_path, my_root, cutoff),
            ).fetchall()

            owners: list[dict[str, Any]] = []
            rel_lower = rel_path.lower()
            file_name = rel_lower.rsplit("/", 1)[-1]
            for r in rows:
                owner_root = r["root_session_id"]
                touched_at = r["touched_at"]
                align_rows = conn.execute(
                    """
                    SELECT message_text FROM agent_file_alignments
                     WHERE sender_root_id = ? AND recipient_root_id = ?
                       AND repo_root = ? AND sent_at >= ?
                    """,
                    (my_root, owner_root, repo_root, touched_at),
                ).fetchall()
                aligned_for_file = any(
                    rel_lower in (a["message_text"] or "").lower()
                    or file_name in (a["message_text"] or "").lower()
                    for a in align_rows
                )
                owners.append(
                    {
                        "conversation_id": owner_root,
                        "touched_at": touched_at,
                        "current_task": r["current_task"],
                        "aligned_for_file": aligned_for_file,
                    }
                )
            return owners

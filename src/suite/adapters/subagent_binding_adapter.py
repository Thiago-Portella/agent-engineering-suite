# Role: adapter
"""Adaptador SQLite para vínculos diretos de subagentes por conversation_id sem corrida FIFO."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any

from suite.policies.agent_gate_policy import (
    GENERIC_SPAWN_ROLES,
    is_top_level_agent_role,
    normalize_agent_role,
    resolve_preserved_role,
)

if TYPE_CHECKING:
    from suite.adapters.presence_store_adapter import PresenceStoreAdapter

BINDINGS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS subagent_direct_bindings (
    child_conversation_id TEXT PRIMARY KEY,
    root_session_id TEXT NOT NULL,
    agent_role TEXT NOT NULL,
    bound_at REAL NOT NULL
);
"""

_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_CONV_ID_KV_RE = re.compile(
    r"""(?:conversation[_-]?id|conversationId|child[_-]?conversation[_-]?id)\s*["':=]+\s*["']?([A-Za-z0-9_.:-]{4,})""",
    re.IGNORECASE,
)
_ROLE_KEYS = (
    "TypeName", "typeName", "type_name", "subagent_type", "subagentType",
    "agent_role", "agentRole", "agentName", "role", "name",
)
_ID_KEYS = ("conversationId", "conversation_id", "child_conversation_id", "childConversationId", "id")
_RESULT_KEYS = (
    "toolResult", "tool_result", "toolResponse", "tool_response",
    "toolOutput", "tool_output", "response", "result", "output", "content", "text",
)
_INPUT_KEYS = ("tool_input", "toolInput", "args", "arguments", "input")
_SKIP_FALLBACK_KEYS = frozenset({
    "conversationId", "conversation_id", "session_id", "sessionId", "root_session_id",
    "rootSessionId", "workspacePaths", "workspace_paths", "toolCall", "tool_call",
    "tool_input", "toolInput", "args", "arguments", "input",
    "lastUserInput", "last_user_input", "transcriptPath", "transcript_path",
    "artifactDirectoryPath", "artifact_directory_path", "modelName", "model_name",
    "stepIdx", "step_idx", "hookEventName", "hook_event_name",
    "cwd", "error", "terminationReason", "termination_reason",
    "invocationNum", "invocation_num", "fullyIdle", "fully_idle",
})


def ensure_bindings_schema(conn: sqlite3.Connection) -> None:
    """Garante de forma idempotente a tabela subagent_direct_bindings na conexão ativa."""
    conn.execute(BINDINGS_SCHEMA_SQL)


def lookup_binding(conn: sqlite3.Connection, conv_id: str) -> tuple[str, str] | None:
    """Consulta vínculo direto (root_session_id, agent_role) para um conversation_id."""
    if not conv_id:
        return None
    has_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'subagent_direct_bindings'"
    ).fetchone()
    if has_tbl is None:
        return None
    row = conn.execute(
        "SELECT root_session_id, agent_role FROM subagent_direct_bindings WHERE child_conversation_id = ?",
        (conv_id,),
    ).fetchone()
    return (str(row["root_session_id"]), normalize_agent_role(str(row["agent_role"]))) if row else None


def persist_explicit_role_binding(
    conn: sqlite3.Connection, child_conv_id: str, root_session_id: str, agent_role: str, now_ts: float
) -> None:
    """Persiste vínculo direto autoritativo para papel específico explícito de subagente sem sobrescrever vínculo prévio."""
    clean_child, clean_root = (child_conv_id or "").strip(), (root_session_id or "").strip()
    norm_role = normalize_agent_role(agent_role)
    if (
        not clean_child
        or not clean_root
        or clean_child.lower() == clean_root.lower()
        or norm_role in GENERIC_SPAWN_ROLES
        or is_top_level_agent_role(norm_role)
    ):
        return
    prev = lookup_binding(conn, clean_child)
    if prev is not None and normalize_agent_role(prev[1]) not in GENERIC_SPAWN_ROLES:
        return
    ensure_bindings_schema(conn)
    conn.execute(
        "INSERT OR REPLACE INTO subagent_direct_bindings "
        "(child_conversation_id, root_session_id, agent_role, bound_at) VALUES (?, ?, ?, ?)",
        (clean_child, clean_root, norm_role, now_ts),
    )


def _has_established_top_markers(conn: sqlite3.Connection, clean_conv: str) -> bool:
    """Retorna True se a sessão possui flags de runtime, filhos ou spawns próprios (chat raiz/orquestrador)."""
    has_flags_tbl = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_runtime_flags'"
    ).fetchone()
    if has_flags_tbl is not None and conn.execute(
        "SELECT 1 FROM session_runtime_flags WHERE root_session_id = ? "
        "AND (explicit_orchestrator = 1 OR has_spawned_subagent = 1 OR has_direct_edit = 1) LIMIT 1",
        (clean_conv,),
    ).fetchone() is not None:
        return True
    if conn.execute(
        "SELECT 1 FROM agent_sessions WHERE root_session_id = ? AND conversation_id != ? LIMIT 1",
        (clean_conv, clean_conv),
    ).fetchone() is not None:
        return True
    return conn.execute(
        "SELECT 1 FROM subagent_spawns WHERE parent_id = ? OR root_session_id = ? LIMIT 1",
        (clean_conv, clean_conv),
    ).fetchone() is not None


def query_reconciliation_context(
    conn: sqlite3.Connection,
    conversation_id: str,
    repo_root: str,
    now_ts: float,
    *,
    spawn_grace_sec: float,
    heartbeat_ttl_sec: float,
    workflow_grace_sec: float = 1800.0,
) -> tuple[bool, str, str, list[str]]:
    """Retorna (has_specific_direct, existing_role, existing_root, candidate_parents[:6]) sem I/O em sessões estabelecidas."""
    clean_conv = (conversation_id or "").strip()
    if not clean_conv:
        return False, "", "", []
    direct = lookup_binding(conn, clean_conv)
    if direct is not None and (direct_role := normalize_agent_role(direct[1])) not in GENERIC_SPAWN_ROLES:
        return True, direct_role, str(direct[0]), []
    row = conn.execute(
        "SELECT root_session_id, parent_root_id, agent_role, started_at FROM agent_sessions WHERE conversation_id = ?",
        (clean_conv,),
    ).fetchone()
    if row is not None:
        existing_root = str(row["root_session_id"] or "")
        existing_parent = str(row["parent_root_id"] or "").strip()
        existing_role = normalize_agent_role(row["agent_role"])
        existing_started = float(row["started_at"] or 0.0)
    else:
        existing_root, existing_parent, existing_role, existing_started = "", "", "", 0.0

    conv_low, root_low = clean_conv.lower(), existing_root.lower()
    if (root_low == conv_low and existing_role == "orchestrator" and not existing_parent) or _has_established_top_markers(conn, clean_conv):
        return False, existing_role, existing_root, []

    candidates: list[str] = []
    seen: set[str] = {conv_low}

    def _add(raw_id: object) -> None:
        cand = str(raw_id or "").strip()
        if cand and (low := cand.lower()) not in seen:
            seen.add(low)
            candidates.append(cand)

    spawn_cutoff, wf_cutoff = now_ts - spawn_grace_sec, now_ts - workflow_grace_sec
    wf_filter = "((agent_role IN ('', 'main', 'subagent', 'run_workflow', 'swarm', 'sub_orchestrator_wf') AND spawned_at >= ?) OR spawned_at >= ?)"
    if root_low == conv_low and (existing_role == "main" or (existing_role == "orchestrator" and bool(existing_parent))):
        for sp in conn.execute(
            "SELECT parent_id, root_session_id FROM subagent_spawns "
            f"WHERE repo_root = ? AND {wf_filter} AND spawned_at <= ? AND remaining_slots > 0 ORDER BY spawned_at DESC",
            (repo_root, wf_cutoff, spawn_cutoff, existing_started + 5.0),
        ).fetchall():
            _add(sp["parent_id"])
            _add(sp["root_session_id"])
        return False, existing_role, existing_root, candidates[:6]

    if root_low != conv_low:
        _add(existing_root)
        for sp in conn.execute(
            "SELECT parent_id, root_session_id FROM subagent_spawns "
            f"WHERE repo_root = ? AND {wf_filter} AND remaining_slots > 0 ORDER BY spawned_at DESC",
            (repo_root, wf_cutoff, spawn_cutoff),
        ).fetchall():
            _add(sp["parent_id"])
            _add(sp["root_session_id"])
        if existing_role in GENERIC_SPAWN_ROLES:
            for top in conn.execute(
                "SELECT root_session_id FROM agent_sessions WHERE repo_root = ? AND conversation_id != ? "
                "AND status = 'ACTIVE' AND last_heartbeat_at >= ? AND conversation_id = root_session_id ORDER BY last_heartbeat_at DESC",
                (repo_root, clean_conv, now_ts - heartbeat_ttl_sec),
            ).fetchall():
                _add(top["root_session_id"])
    return False, existing_role, existing_root, candidates[:6]


def _extract_role(mapping: Any) -> str:
    if isinstance(mapping, dict):
        for key in _ROLE_KEYS:
            val = mapping.get(key)
            if isinstance(val, str) and val.strip():
                return normalize_agent_role(val)
    return ""


def _extract_embedded_json_id(text: str, depth: int, exclude_ids: frozenset[str]) -> str:
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(text):
        pos = text.find("{", idx)
        if pos < 0:
            break
        try:
            parsed, end_pos = decoder.raw_decode(text, pos)
        except (json.JSONDecodeError, ValueError):
            idx = pos + 1
            continue
        if hit := _extract_child_id(parsed, depth + 1, exclude_ids):
            return hit
        idx = max(end_pos, pos + 1)
    return ""


def _extract_child_id(value: Any, depth: int = 0, exclude_ids: frozenset[str] = frozenset()) -> str:
    if depth > 6 or value is None:
        return ""
    exclude_low = frozenset(x.lower() for x in exclude_ids)
    if isinstance(value, dict):
        for key in _ID_KEYS:
            cand = value.get(key)
            if isinstance(cand, str) and (clean := cand.strip()) and clean.lower() not in exclude_low:
                return clean
        return next((hit for v in value.values() if (hit := _extract_child_id(v, depth + 1, exclude_low))), "")
    if isinstance(value, list):
        return next((hit for item in value if (hit := _extract_child_id(item, depth + 1, exclude_low))), "")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if (text[0] == "{" and text[-1] == "}") or (text[0] == "[" and text[-1] == "]"):
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if parsed is not None and (hit := _extract_child_id(parsed, depth + 1, exclude_low)):
                return hit
        elif "{" in text and "}" in text:
            if hit := _extract_embedded_json_id(text, depth, exclude_low):
                return hit
        for match in _CONV_ID_KV_RE.finditer(text):
            if (cand := match.group(1).strip()) and cand.lower() not in exclude_low:
                return cand
        for match in _UUID_RE.finditer(text):
            if (cand := match.group(0)).lower() not in exclude_low:
                return cand
    return ""


def extract_subagent_binding_from_post_tool(payload: dict[str, Any]) -> tuple[str, str] | None:
    """Extrai (child_conv_id, normalized_role) do payload de PostToolUse de invoke_subagent."""
    if not isinstance(payload, dict):
        return None
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    if not tool_call and isinstance(payload.get("tool_call"), dict):
        tool_call = payload["tool_call"]
    role_sources: list[Any] = [tool_call.get("args"), tool_call.get("arguments"), tool_call.get("input")]
    role_sources.extend(payload.get(k) for k in _INPUT_KEYS)
    role_sources.append(tool_call)
    role = next((r for src in role_sources if (r := _extract_role(src))), "")
    if not role:
        return None
    parent_ids = frozenset(
        str(payload.get(k) or "").strip()
        for k in ("conversationId", "conversation_id", "session_id", "sessionId")
        if str(payload.get(k) or "").strip()
    )
    for container in (payload, tool_call):
        for key in _RESULT_KEYS:
            if key in container and (child_id := _extract_child_id(container.get(key), exclude_ids=parent_ids)):
                return child_id, role
    for key, val in payload.items():
        if key not in _SKIP_FALLBACK_KEYS and (child_id := _extract_child_id(val, exclude_ids=parent_ids)):
            return child_id, role
    return None


class SubagentBindingAdapter:
    """Gerencia vínculos diretos de subagentes corrigindo corridas entre spawn e ativação."""

    def __init__(self, store: PresenceStoreAdapter) -> None:
        self.store = store
        with closing(self.store.connect()) as conn:
            ensure_bindings_schema(conn)

    def bind_child_session(
        self, child_conv_id: str, root_session_id: str, agent_role: str, now_ts: float
    ) -> dict[str, Any]:
        """Registra vínculo direto e corrige agent_sessions imediatamente se o filho já acordou."""
        clean_child, clean_root = (child_conv_id or "").strip(), (root_session_id or "").strip()
        if not clean_child or not clean_root:
            raise ValueError("child_conv_id e root_session_id não podem ser vazios.")
        if normalize_agent_role(agent_role) == "orchestrator" and clean_child.lower() != clean_root.lower():
            return self.store.register_sub_orchestrator_spawn(clean_root, clean_child, now_ts=now_ts)
        with closing(self.store.connect()) as conn:
            ensure_bindings_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                prev_binding = lookup_binding(conn, clean_child)
                sess_row = conn.execute(
                    "SELECT agent_role FROM agent_sessions WHERE conversation_id = ?",
                    (clean_child,),
                ).fetchone()
                sess_role = str(sess_row["agent_role"]) if sess_row is not None else ""
                existing_role = resolve_preserved_role(sess_role, prev_binding[1]) if prev_binding is not None else sess_role
                norm_role = resolve_preserved_role(existing_role, agent_role)
                conn.execute(
                    "INSERT OR REPLACE INTO subagent_direct_bindings "
                    "(child_conversation_id, root_session_id, agent_role, bound_at) VALUES (?, ?, ?, ?)",
                    (clean_child, clean_root, norm_role, now_ts),
                )
                cur = conn.execute(
                    "UPDATE agent_sessions SET root_session_id = ?, parent_root_id = '', agent_role = ? WHERE conversation_id = ?",
                    (clean_root, norm_role, clean_child),
                )
                conn.execute("COMMIT")
                updated = cur.rowcount > 0
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.store.mark_initialized()
        return {
            "child_conversation_id": clean_child,
            "root_session_id": clean_root,
            "agent_role": norm_role,
            "updated_existing_session": updated,
        }

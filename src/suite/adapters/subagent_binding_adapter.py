# Role: adapter
"""Adaptador SQLite para vínculos diretos de subagentes por conversation_id sem corrida FIFO."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, Any

from suite.policies.agent_gate_policy import normalize_agent_role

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
_ROLE_KEYS = ("TypeName", "typeName", "type_name", "agent_role", "role", "name")
_ID_KEYS = ("conversationId", "conversation_id", "child_conversation_id", "childConversationId", "id")
_RESULT_KEYS = ("toolResult", "toolResponse", "toolOutput", "response", "result", "output")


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


def _extract_role(mapping: Any) -> str:
    if isinstance(mapping, dict):
        for key in _ROLE_KEYS:
            val = mapping.get(key)
            if isinstance(val, str) and val.strip():
                return normalize_agent_role(val)
    return ""


def _extract_child_id(value: Any, depth: int = 0) -> str:
    if depth > 6 or value is None:
        return ""
    if isinstance(value, dict):
        for key in _ID_KEYS:
            cand = value.get(key)
            if isinstance(cand, str) and cand.strip():
                return cand.strip()
        return next((hit for v in value.values() if (hit := _extract_child_id(v, depth + 1))), "")
    if isinstance(value, list):
        return next((hit for item in value if (hit := _extract_child_id(item, depth + 1))), "")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ""
        if (text[0] == "{" and text[-1] == "}") or (text[0] == "[" and text[-1] == "]"):
            try:
                parsed = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if parsed is not None and (hit := _extract_child_id(parsed, depth + 1)):
                return hit
        if kv := _CONV_ID_KV_RE.search(text):
            return kv.group(1).strip()
        if uid := _UUID_RE.search(text):
            return uid.group(0)
    return ""


def extract_subagent_binding_from_post_tool(payload: dict[str, Any]) -> tuple[str, str] | None:
    """Extrai (child_conv_id, normalized_role) do payload de PostToolUse de invoke_subagent."""
    if not isinstance(payload, dict):
        return None
    tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    role = _extract_role(args) or _extract_role(tool_input) or _extract_role(tool_call)
    if not role:
        return None
    for container in (payload, tool_call):
        for key in _RESULT_KEYS:
            if key in container and (child_id := _extract_child_id(container.get(key))):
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
        norm_role = normalize_agent_role(agent_role)
        with closing(self.store.connect()) as conn:
            ensure_bindings_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO subagent_direct_bindings "
                    "(child_conversation_id, root_session_id, agent_role, bound_at) VALUES (?, ?, ?, ?)",
                    (clean_child, clean_root, norm_role, now_ts),
                )
                cur = conn.execute(
                    "UPDATE agent_sessions SET root_session_id = ?, agent_role = ? WHERE conversation_id = ?",
                    (clean_root, norm_role, clean_child),
                )
                conn.execute("COMMIT")
                return {
                    "child_conversation_id": clean_child,
                    "root_session_id": clean_root,
                    "agent_role": norm_role,
                    "updated_existing_session": cur.rowcount > 0,
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise

# Role: service
"""Orquestração fast-path de memória JIT ([PROJECT-NOTES-JIT]) no PreToolUse com dedup por sessão."""

from __future__ import annotations

from typing import Any

from suite.adapters.gate_telemetry_adapter import read_scoped_knowledge_notes
from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, normalize_rel_path, resolve_repo_root
from suite.policies.memory_notes_policy import note_matches_path, select_and_format_jit_notes
from suite.policies.path_identity_policy import is_canonical_subpath

JIT_MEMORY_TOOLS: frozenset[str] = frozenset({
    "read_file", "edit_file", "write_file", "write_to_file",
    "create_file", "replace_file_content", "multi_replace_file_content",
})


def _extract_tool_and_path(payload: dict[str, Any]) -> tuple[str, str]:
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    if not tc and isinstance(payload.get("tool_call"), dict):
        tc = payload["tool_call"]
    name = str(tc.get("name") or payload.get("tool_name") or payload.get("toolName") or payload.get("tool") or "").strip().lower()
    args = tc.get("args") if isinstance(tc.get("args"), dict) else (payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {})
    path = str(args.get("Path") or args.get("TargetFile") or args.get("file_path") or args.get("path") or "").strip()
    return name, path


def _is_abs_or_home_path(raw: str) -> bool:
    text = raw.strip()
    if not text:
        return False
    if text.startswith(("/", "\\", "~")):
        return True
    return len(text) >= 2 and text[0].isalpha() and text[1] == ":"


def _validated_rel_path(file_path: str, matched_ws: str) -> tuple[str, str]:
    rel_path = normalize_rel_path(file_path, matched_ws, matched_ws)
    if not rel_path or rel_path == "." or _is_abs_or_home_path(rel_path):
        return "", ""
    if ".." in rel_path.replace("\\", "/").split("/"):
        return "", ""
    return matched_ws, rel_path


def _resolve_workspace_and_rel(payload: dict[str, Any], file_path: str) -> tuple[str, str]:
    workspaces = [str(w).strip() for w in (payload.get("workspacePaths") or []) if w and str(w).strip()]
    if not _is_abs_or_home_path(file_path):
        if workspaces:
            return _validated_rel_path(file_path, workspaces[0])
        target_canon = canonicalize_fs_path(file_path)
        repo_root, _ = resolve_repo_root([file_path])
        if repo_root and repo_root != target_canon and is_canonical_subpath(target_canon, repo_root):
            return _validated_rel_path(file_path, repo_root)
        return "", ""

    target_canon = canonicalize_fs_path(file_path)
    if not target_canon:
        return "", ""
    matched_ws, best_len = "", -1
    for ws in workspaces:
        ws_canon = canonicalize_fs_path(ws)
        if ws_canon and is_canonical_subpath(target_canon, ws_canon) and len(ws_canon) > best_len:
            best_len, matched_ws = len(ws_canon), ws
    if not matched_ws:
        repo_root, _ = resolve_repo_root([file_path])
        if repo_root and repo_root != target_canon and is_canonical_subpath(target_canon, repo_root):
            matched_ws = repo_root
    return _validated_rel_path(file_path, matched_ws) if matched_ws else ("", "")


def _collect_jit_block(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> str:
    tool_name, file_path = _extract_tool_and_path(payload)
    if tool_name not in JIT_MEMORY_TOOLS or not file_path:
        return ""
    workspace, rel_path = _resolve_workspace_and_rel(payload, file_path)
    if not workspace or not rel_path:
        return ""
    scoped_notes = read_scoped_knowledge_notes(workspace)
    if not scoped_notes:
        return ""
    candidates = [n for n in scoped_notes if note_matches_path(n.get("path_globs"), rel_path)]
    if not candidates:
        return ""
    active_store = store or PresenceStoreAdapter()
    jit_state = JitNotesStateAdapter(active_store)
    root_id, injected = jit_state.resolve_root_and_injected_ids(str(payload.get("conversationId") or "").strip())
    selected = select_and_format_jit_notes(candidates, rel_path, already_injected_ids=injected)
    matched_ids = selected["matched_ids"]
    if not matched_ids:
        return ""
    claimed = jit_state.mark_notes_injected(root_id, matched_ids)
    if not claimed:
        return ""
    if len(claimed) == len(matched_ids):
        return str(selected["text"])
    final_notes = [n for n in candidates if str(n.get("id") or "").strip() in set(claimed)]
    return str(select_and_format_jit_notes(final_notes, rel_path)["text"])


def attach_pre_tool_jit_notes(
    payload: dict[str, Any], base_response: dict[str, Any], *, store: PresenceStoreAdapter | None = None,
) -> dict[str, Any]:
    """Anexa bloco [PROJECT-NOTES-JIT] em additionalContext sem jamais bloquear a ferramenta."""
    if base_response.get("decision") == "deny":
        return base_response
    try:
        block = _collect_jit_block(payload, store=store)
    except Exception as exc:
        append_diagnostic_log("jit_memory", f"Falha defensiva na memória JIT PreToolUse: {exc}")
        return base_response
    if not block:
        return base_response
    result = dict(base_response)
    existing_ctx = str(result.get("additionalContext") or "")
    result["additionalContext"] = f"{existing_ctx}\n\n{block}" if existing_ctx else block
    return result


def build_pre_tool_jit_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Fast-path exclusivo para read_file: resolve memória JIT sem overhead de Presence/Verification."""
    return attach_pre_tool_jit_notes(payload, {"decision": "allow"}, store=None)

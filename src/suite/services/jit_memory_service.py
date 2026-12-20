# Role: service
"""Orquestração fast-path de memória JIT ([PROJECT-NOTES-JIT]) no PreToolUse com dedup por sessão."""

from __future__ import annotations

import logging
from typing import Any

from suite.adapters.code_intel_cache_adapter import load_index_for_jit_fast
from suite.adapters.gate_telemetry_adapter import read_scoped_knowledge_notes
from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_scale_config_adapter import load_project_scale_config
from suite.adapters.repo_root_adapter import canonicalize_fs_path, is_artifact_path, normalize_rel_path, resolve_repo_root
from suite.policies.code_hygiene_policy import is_test_code_file
from suite.policies.code_intel_policy import compute_blast_radius
from suite.policies.hook_response_policy import sanitize_hook_response
from suite.policies.jit_blast_radius_policy import format_blast_radius_jit_block
from suite.policies.memory_notes_policy import note_matches_path, select_and_format_jit_notes
from suite.policies.path_identity_policy import is_canonical_subpath, normalize_posix_path

_LOGGER = logging.getLogger(__name__)

JIT_MEMORY_TOOLS: frozenset[str] = frozenset({
    "read_file", "edit_file", "write_file", "write_to_file",
    "create_file", "replace_file_content", "multi_replace_file_content",
})
BLAST_RADIUS_JIT_TOOLS: frozenset[str] = frozenset({
    "edit_file", "write_file", "write_to_file",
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
    ttl_sec = load_project_scale_config(workspace).jit_dedup_ttl_sec
    active_store = store or PresenceStoreAdapter()
    jit_state = JitNotesStateAdapter(active_store)
    root_id, injected = jit_state.resolve_root_and_injected_ids(_extract_conversation_id(payload, default=""), ttl_sec=ttl_sec)
    selected = select_and_format_jit_notes(candidates, rel_path, already_injected_ids=injected)
    matched_ids = selected["matched_ids"]
    if not matched_ids:
        return ""
    claimed = jit_state.mark_notes_injected(root_id, matched_ids, ttl_sec=ttl_sec)
    if not claimed:
        return ""
    if len(claimed) == len(matched_ids):
        return str(selected["text"])
    final_notes = [n for n in candidates if str(n.get("id") or "").strip() in set(claimed)]
    return str(select_and_format_jit_notes(final_notes, rel_path)["text"])


def _preserve_rel_case(file_path: str, rel_path: str) -> str:
    norm_raw = normalize_posix_path(file_path, case_fold=False)
    if len(norm_raw) >= len(rel_path):
        tail = norm_raw[-len(rel_path) :]
        boundary = len(norm_raw) == len(rel_path) or norm_raw[-len(rel_path) - 1] == "/"
        if boundary and tail.casefold() == rel_path.casefold():
            return tail
    return rel_path


def _collect_blast_radius_jit_block(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> str:
    tool_name, file_path = _extract_tool_and_path(payload)
    if tool_name not in BLAST_RADIUS_JIT_TOOLS or not file_path:
        return ""
    artifact_dir = str(payload.get("artifactDirectoryPath") or "")
    if is_artifact_path(file_path, artifact_dir):
        return ""
    workspace, rel_path = _resolve_workspace_and_rel(payload, file_path)
    if not workspace or not rel_path:
        return ""
    if is_test_code_file(rel_path):
        return ""
    if is_artifact_path(f"{workspace.rstrip('/\\')}/{rel_path}", artifact_dir):
        return ""
    ttl_sec = load_project_scale_config(workspace).jit_dedup_ttl_sec
    repo_key = canonicalize_fs_path(workspace) or workspace
    jit_state = JitNotesStateAdapter(store or PresenceStoreAdapter())
    conv_id = _extract_conversation_id(payload, default="")
    root_id = jit_state.resolve_root_session_id(conv_id)
    if not jit_state.claim_blast_radius_injection(root_id, repo_key, rel_path, ttl_sec=ttl_sec):
        return ""
    lookup_rel = _preserve_rel_case(file_path, rel_path)
    index = load_index_for_jit_fast(workspace, lookup_rel)
    if index is None:
        jit_state.release_blast_radius_claim(root_id, repo_key, rel_path)
        return ""
    effective_rel = str(index.get("target_rel_path") or rel_path)
    blast = compute_blast_radius(
        "",
        index["entries"],
        index["config_files"],
        file_path=effective_rel,
        max_symbols=24,
        exclude_private_symbols=True,
    )
    return format_blast_radius_jit_block(
        effective_rel,
        blast,
        case_insensitive=bool(index.get("case_insensitive", False)),
    )


def _extract_conversation_id(payload: dict[str, Any], *, default: str = "default") -> str:
    return str(payload.get("conversationId") or payload.get("conversation_id") or "").strip() or default


def attach_pre_tool_jit_notes(
    payload: dict[str, Any],
    base_response: dict[str, Any],
    *,
    store: PresenceStoreAdapter | None = None,
    include_blast_radius: bool = True,
) -> dict[str, Any]:
    """Coleta [PROJECT-NOTES-JIT] e [BLAST-RADIUS-JIT] e enfileira para o próximo PreInvocation sem vazar additionalContext."""
    if base_response.get("decision") == "deny":
        return sanitize_hook_response("pre-tool", base_response)
    blocks: list[str] = []
    try:
        notes_block = _collect_jit_block(payload, store=store)
        if notes_block:
            blocks.append(notes_block)
    except Exception as exc:
        append_diagnostic_log("jit_memory", f"Falha defensiva na memória JIT PreToolUse: {exc}")
    if include_blast_radius:
        try:
            blast_block = _collect_blast_radius_jit_block(payload, store=store)
            if blast_block:
                blocks.append(blast_block)
        except Exception as exc:
            append_diagnostic_log("jit_blast_radius", f"Falha defensiva no blast-radius JIT PreToolUse: {exc}")
    if blocks:
        conv_id = _extract_conversation_id(payload)
        try:
            JitNotesStateAdapter(store or PresenceStoreAdapter()).enqueue_pending_jit_context(
                conv_id, "\n\n".join(blocks)
            )
        except Exception as exc:
            append_diagnostic_log("jit_memory", f"Falha defensiva ao enfileirar memória JIT PreToolUse: {exc}")
    return sanitize_hook_response("pre-tool", base_response)


def drain_pre_invocation_jit_blocks(
    payload: dict[str, Any],
    *,
    store: PresenceStoreAdapter | None = None,
) -> list[str]:
    """Drena atomicamente blocos JIT pendentes para injeção via injectSteps no PreInvocation."""
    conv_id = _extract_conversation_id(payload)
    try:
        return JitNotesStateAdapter(store or PresenceStoreAdapter()).drain_pending_jit_context(conv_id)
    except Exception as exc:
        append_diagnostic_log("jit_memory", f"Falha defensiva ao drenar memória JIT PreInvocation: {exc}")
        return []


def record_hook_warning_context(
    conv_id: str,
    warning_text: str,
    *,
    enqueue: bool,
    store: PresenceStoreAdapter | None = None,
) -> None:
    """Persiste aviso fail-open do hook em log diagnóstico e opcionalmente na fila JIT pendente."""
    try:
        append_diagnostic_log("hook_dispatcher", warning_text)
    except Exception as exc:
        _LOGGER.debug("Falha defensiva ao gravar log diagnóstico do hook: %s", exc)
    clean_conv = str(conv_id or "").strip()
    if not enqueue or not clean_conv:
        return
    try:
        JitNotesStateAdapter(store or PresenceStoreAdapter()).enqueue_pending_jit_context(clean_conv, warning_text)
    except Exception as exc:
        append_diagnostic_log("hook_dispatcher", f"Falha defensiva ao enfileirar aviso JIT '{clean_conv}': {exc}")


def build_pre_tool_jit_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Fast-path exclusivo para read_file: resolve memória JIT sem overhead de Presence/Verification."""
    return attach_pre_tool_jit_notes(payload, {"decision": "allow"}, store=None, include_blast_radius=False)

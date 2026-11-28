# Role: service
"""Serviço Zero-Bug Gates (PreToolUse multi-linguagem, Stop multi-stack e mutação AST)."""

from typing import Any

from suite.adapters.repo_root_adapter import detect_workspace_stack, is_artifact_path
from suite.adapters.tree_sitter_adapter import summarize_polyglot_syntax
from suite.adapters.verification_state_adapter import (
    execute_mutation_trial,
    inspect_git_modified_code_files,
    load_verification_state,
    mark_code_dirty,
    read_target_file_snapshot,
    record_verification_run,
    save_verification_state,
)
from suite.policies.code_hygiene_policy import (
    CODE_EXTENSIONS,
    is_production_code_file,
    simulate_proposed_edit,
    validate_code_hygiene,
)
from suite.policies.path_identity_policy import extract_stem_and_suffix
from suite.policies.stack_command_policy import (
    is_full_verification_command,
    suggest_verification_command,
)

EDIT_TOOLS = frozenset(
    {"write_file", "edit_file", "write_to_file", "create_file", "replace_file_content", "multi_replace_file_content"}
)
PARTIAL_TEST_HINTS = ("pytest", "unittest", "npm test", "vitest", "cargo test", "go test", "dotnet test")


def check_file_gates(
    file_path: str,
    content: str | None = None,
    is_new_file: bool | None = None,
) -> dict[str, Any]:
    """Valida sob demanda um arquivo de código contra Gate U7 e AST Guards."""
    exists, disk_text = read_target_file_snapshot(file_path)
    effective_text = disk_text if content is None else content
    new_flag = (not exists) if is_new_file is None else is_new_file
    syntax_summary = summarize_polyglot_syntax(file_path, effective_text)
    violations = validate_code_hygiene(
        file_path,
        effective_text,
        is_new_file=new_flag,
        existing_content=disk_text if exists else "",
        syntax_summary=syntax_summary,
    )
    return {"ok": len(violations) == 0, "file_path": file_path, "violations": violations}


def process_pre_tool_gate(payload: dict[str, Any]) -> dict[str, Any]:
    """Aplica Gate U7, AST Guard Python/Poliglota e rastreamento de verificação."""
    conv_id = str(payload.get("conversationId") or "default")
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").lower()
    args = tool_call.get("args") or {}

    if tool_name == "run_command":
        cmd_line = str(args.get("CommandLine") or args.get("command") or "")
        if is_full_verification_command(cmd_line):
            record_verification_run(conv_id, cmd_line, is_full_suite=True)
        elif any(tok in cmd_line.lower() for tok in PARTIAL_TEST_HINTS):
            record_verification_run(conv_id, cmd_line, is_full_suite=False)
        return {"decision": "allow"}

    if tool_name not in EDIT_TOOLS:
        return {"decision": "allow"}

    file_path = str(args.get("Path") or args.get("TargetFile") or args.get("file_path") or args.get("path") or "")
    if not file_path or is_artifact_path(file_path, str(payload.get("artifactDirectoryPath") or "")):
        return {"decision": "allow"}
    _, suffix, _ = extract_stem_and_suffix(file_path)
    if suffix not in CODE_EXTENSIONS:
        return {"decision": "allow"}

    file_exists, existing_text = read_target_file_snapshot(file_path)
    is_new = (not file_exists) or bool(args.get("Overwrite", False))
    proposed_content = simulate_proposed_edit(existing_text, args)
    syntax_summary = summarize_polyglot_syntax(file_path, proposed_content)
    violations = validate_code_hygiene(
        file_path,
        proposed_content,
        is_new_file=is_new,
        existing_content=existing_text if file_exists else "",
        syntax_summary=syntax_summary,
    )
    if violations:
        return {
            "decision": "deny",
            "reason": "BLOQUEIO DO HARNESS (Agent Engineering Suite - Gate U7/AST):\n- " + "\n- ".join(violations),
        }

    mark_code_dirty(conv_id, file_path)
    return {"decision": "allow"}


def _collect_candidate_code_files(conv_state: dict[str, Any], workspace_paths: list[str]) -> list[str]:
    seen: set[str] = set()
    candidates: list[str] = []
    for raw_path in conv_state.get("touched_files") or []:
        _, suffix, _ = extract_stem_and_suffix(raw_path)
        exists, _ = read_target_file_snapshot(raw_path)
        if suffix in CODE_EXTENSIONS and exists and raw_path not in seen:
            seen.add(raw_path)
            candidates.append(raw_path)
    for ws in workspace_paths:
        for p in inspect_git_modified_code_files(ws):
            key = str(p)
            if key not in seen:
                seen.add(key)
                candidates.append(key)
    return candidates


def evaluate_stop_gate(payload: dict[str, Any]) -> dict[str, Any]:
    """Bloqueia NO_TOOL_CALL se houver violação no disco ou suíte multi-stack pendente."""
    if str(payload.get("terminationReason") or "") != "NO_TOOL_CALL":
        return {"decision": "allow"}

    conv_id = str(payload.get("conversationId") or "default")
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    state = load_verification_state()
    conv_state = state.get(conv_id) if isinstance(state.get(conv_id), dict) else {}

    candidate_files = _collect_candidate_code_files(conv_state, workspaces)
    disk_violations: list[str] = []
    for fpath in candidate_files:
        _, text = read_target_file_snapshot(fpath)
        syn = summarize_polyglot_syntax(fpath, text)
        _, _, parts = extract_stem_and_suffix(fpath)
        fname = parts[-1] if parts else fpath
        for err in validate_code_hygiene(fpath, text, is_new_file=False, existing_content="", syntax_summary=syn):
            disk_violations.append(f"{fname}: {err}")

    if disk_violations:
        return {
            "decision": "continue",
            "reason": (
                "[SUITE STOP GATE — VIOLAÇÃO DETECTADA NO DISCO]\n"
                "Arquivos modificados violam regras arquiteturais/AST:\n- "
                + "\n- ".join(disk_violations[:8])
                + "\nCorrija todas as violações antes de encerrar."
            ),
        }

    touched = list(conv_state.get("touched_files") or [])
    dirty_code = bool(conv_state.get("dirty_code", False))
    last_edit_ts = float(conv_state.get("last_edit_ts") or 0.0)
    last_check_ts = float(conv_state.get("last_check_ts") or 0.0)
    has_modified = dirty_code or (
        bool(candidate_files) and any(is_production_code_file(p) for p in candidate_files) and last_check_ts == 0.0
    )
    if has_modified and (dirty_code or last_edit_ts > last_check_ts):
        stack_id, dev_py = detect_workspace_stack(workspaces, touched)
        suggested = suggest_verification_command(
            stack_id,
            has_dev_py=(dev_py is not None),
            dev_py_rel=str(dev_py) if dev_py else "tools/dev.py",
        )
        retry_count = int(conv_state.get("stop_block_count") or 0)
        conv_state["stop_block_count"] = retry_count + 1
        state[conv_id] = conv_state
        save_verification_state(state)
        if retry_count < 3:
            return {
                "decision": "continue",
                "reason": (
                    "[SUITE STOP GATE — VERIFICAÇÃO MULTI-STACK PENDENTE]\n"
                    f"Stack detectada: {stack_id}. Código modificado aguarda execução da suíte completa.\n"
                    f"Execute agora via run_command (sem filtros parciais):\n  {suggested}\n"
                    "Só encerre após código de saída 0."
                ),
            }
    return {"decision": "allow"}


def run_incremental_mutation_check(
    target_file: str,
    test_command: str,
    max_mutants: int = 12,
    timeout_sec: int = 20,
) -> dict[str, Any]:
    """Delega ao adaptador a execução segura de mutação AST sem shell=True."""
    return execute_mutation_trial(
        target_file=target_file,
        test_command=test_command,
        max_mutants=max_mutants,
        timeout_sec=timeout_sec,
    )

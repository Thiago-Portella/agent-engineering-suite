# Role: service
"""Serviço Zero-Bug Gates de ciclo de vida (PreToolUse read-only/AST, PostToolUse zero-falso-verde e Stop escalonado)."""

import math
from typing import Any

from suite.adapters.git_diff_stats_adapter import measure_changed_lines_by_file
from suite.adapters.integration_merge_adapter import assess_topo_integration_merge, resolve_active_worktree_root
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_scale_config_adapter import load_project_scale_config, normalize_and_contain_gate_target as normalize_and_contain_gate_target, resolve_workspace_relative_path
from suite.adapters.repo_root_adapter import canonicalize_fs_path, detect_workspace_stack, find_git_toplevel_fast, is_artifact_path, is_secondary_git_worktree, resolve_repo_root, resolve_touched_repo_root
from suite.adapters.tmp_workspace_adapter import resolve_workspace_target_path
from suite.adapters.tree_sitter_adapter import summarize_polyglot_syntax
from suite.adapters.verification_state_adapter import _collect_workspace_test_map, inspect_git_head_transition_code_files, inspect_git_modified_code_files, read_git_head_sha, read_target_file_snapshot
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import (
    diagnose_readonly_command_block, is_readonly_agent_role, is_safe_readonly_command, is_safe_readonly_mcp_tool,
    is_smoke_probe_command, missing_or_stale_reviews, requires_independent_reviews, should_require_reviews_after_integration,
)
from suite.policies.change_impact_policy import exceeds_substantial_change_threshold, is_dirty_tracked_file, relativize_to_workspace
from suite.policies.code_hygiene_policy import CODE_EXTENSIONS, is_production_code_file, is_test_code_file, simulate_proposed_edit, validate_code_hygiene
from suite.policies.orchestrator_guard_policy import extract_mcp_server_and_tool
from suite.policies.path_identity_policy import extract_stem_and_suffix
from suite.policies.stack_command_policy import is_full_verification_command, suggest_verification_command
from suite.policies.test_rigor_policy import collect_python_file_warnings, find_untested_modules_ast
from suite.services.project_gate_service import evaluate_project_stop_gate, read_project_sensitive_paths
from suite.services.review_certification_service import collect_candidate_code_files, collect_prod_candidate_files, collect_shell_watch_files, group_disk_violations, run_incremental_mutation_check

EDIT_TOOLS = frozenset({"write_file", "edit_file", "write_to_file", "create_file", "replace_file_content", "multi_replace_file_content"})
ASYNC_WAIT_TOOLS = frozenset({"schedule", "invoke_subagent", "run_workflow", "swarm", "ask_question"})
FORBIDDEN_READONLY_TOOLS = EDIT_TOOLS | frozenset({"invoke_subagent", "define_subagent", "run_workflow", "swarm", "schedule"})


def _rel(path: str, ws_base: str | None, repo_root: str = "") -> str:
    rel = relativize_to_workspace(path, ws_base)
    return relativize_to_workspace(rel, repo_root) if repo_root else rel


def _shell_watch_context(
    ws_canon: str, workspaces: list[str], repo_root: str, touched: list[str] | None, ws_base: str | None
) -> tuple[str, list[str], str | None]:
    active_wt = resolve_active_worktree_root(ws_canon if workspaces else "", repo_root, touched)
    in_ws = not active_wt or active_wt == repo_root or any(canonicalize_fs_path(w) == active_wt for w in workspaces)
    watch_ws = workspaces if in_ws else [*workspaces, active_wt]
    eff_base = active_wt if (active_wt and is_secondary_git_worktree(active_wt)) else ws_base
    return active_wt or repo_root, watch_ws, eff_base


def _load_exempt_globs(ws_base: Any, repo_root: str = "") -> tuple[str, ...]:
    checked: set[str] = set()
    for cand in (ws_base, repo_root):
        key = str(cand or "").strip()
        if not key or key in checked:
            continue
        checked.add(key)
        globs = load_project_scale_config(key).hygiene_exempt_globs
        if globs:
            return globs
    return ()


def on_pre_invocation_gate(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> None:
    """Desarma espera reativa apenas na abertura real de um novo turno (invocationNum <= 1)."""
    raw_inv = payload.get("invocationNum", 1)
    is_num = (isinstance(raw_inv, int) and not isinstance(raw_inv, bool)) or (isinstance(raw_inv, float) and math.isfinite(raw_inv))
    inv_num = int(raw_inv) if is_num or (isinstance(raw_inv, str) and raw_inv.strip().isdigit()) else 1
    if inv_num > 1:
        return
    conv_id = str(payload.get("conversationId") or "default")
    vstore = VerificationStoreAdapter(store=store or PresenceStoreAdapter())
    root_id, _ = vstore.resolve_tree_identity(conv_id)
    if conv_id == root_id:
        vstore.set_async_wait(conv_id, armed=False)


def _untested_module_warnings(rel_path: str, disk_target: str, scan_root: str) -> list[str]:
    if not scan_root or extract_stem_and_suffix(rel_path)[1] != ".py" or not is_production_code_file(rel_path):
        return []
    try:
        ws_res, _ = resolve_workspace_target_path(scan_root, disk_target)
        if not ws_res.is_dir() or not (ws_res / "tests").is_dir():
            return []
        raw_test_map = _collect_workspace_test_map(ws_res)
    except (OSError, ValueError) as exc:
        append_diagnostic_log("check_file_gates", f"Falha ao inspecionar testes de '{scan_root}' para '{rel_path}': {exc}")
        return []
    rel_test_sources = {str(p): txt for p, txt in raw_test_map.items()}
    if find_untested_modules_ast([rel_path], rel_test_sources):
        return [f"Módulo de produção '{rel_path}' ainda não possui referência direta em testes (será exigido em verify_full_suite)."]
    return []


def check_file_gates(file_path: str, content: str | None = None, is_new_file: bool | None = None, workspace: Any = None) -> dict[str, Any]:
    """Valida sob demanda um arquivo de código contra Gate U7 e AST Guards."""
    ws_str = str(workspace).strip() if workspace is not None else ""
    disk_target = resolve_workspace_relative_path(ws_str, file_path) if ws_str else file_path
    exists, disk_text = read_target_file_snapshot(disk_target)
    effective_text = disk_text if content is None else content
    new_flag = (not exists) if is_new_file is None else is_new_file
    if ws_str:
        repo_root, ws_canon = resolve_repo_root([ws_str])
        scan_root = ws_str
        rel_path = _rel(file_path, ws_canon, repo_root)
        exempt_globs = _load_exempt_globs(ws_str, repo_root)
    else:
        repo_root, _ = resolve_repo_root([file_path])
        scan_root = find_git_toplevel_fast(file_path) or repo_root
        rel_path = _rel(file_path, scan_root, repo_root)
        exempt_globs = _load_exempt_globs(scan_root, repo_root)
    syntax_summary = summarize_polyglot_syntax(rel_path, effective_text)
    old_syn = summarize_polyglot_syntax(rel_path, disk_text) if exists and disk_text else None
    violations = validate_code_hygiene(
        rel_path, effective_text, is_new_file=new_flag, existing_content=disk_text if exists else "",
        syntax_summary=syntax_summary, existing_syntax_summary=old_syn, exempt_globs=exempt_globs,
    )
    warnings = _untested_module_warnings(rel_path, disk_target, scan_root) if (exists or content is not None) else []
    if extract_stem_and_suffix(rel_path)[1] == ".py":
        warnings.extend(collect_python_file_warnings(effective_text, is_test_file=is_test_code_file(rel_path)))
    return {"ok": len(violations) == 0, "file_path": file_path, "violations": violations, "warnings": warnings}


def process_pre_tool_gate(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> dict[str, Any]:
    """Aplica Sandbox Somente-Leitura, Gate U7/AST e captura snapshot pré-comando sem limpar dirty_code."""
    conv_id = str(payload.get("conversationId") or "default")
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    repo_root, ws_canon = resolve_repo_root(workspaces)
    ws_base = ws_canon if workspaces else None
    vstore = VerificationStoreAdapter(store=store or PresenceStoreAdapter())
    root_id, agent_role = vstore.resolve_tree_identity(conv_id)

    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "").lower()
    args = tool_call.get("args") or {}

    if is_readonly_agent_role(agent_role):
        if tool_name in FORBIDDEN_READONLY_TOOLS:
            return {"decision": "deny", "reason": f"SANDBOX SOMENTE-LEITURA: agente '{agent_role}' é proibido de chamar '{tool_name}'."}
        if tool_name == "run_command":
            cmd_line = str(args.get("CommandLine") or args.get("command") or "")
            allowed_ws = tuple(dict.fromkeys(p for p in (*workspaces, ws_canon) if p)) if workspaces else ()
            if not is_safe_readonly_command(cmd_line, allowed_workspaces=allowed_ws):
                hint = diagnose_readonly_command_block(cmd_line, allowed_workspaces=allowed_ws)
                return {"decision": "deny", "reason": f"SANDBOX SOMENTE-LEITURA: comando mutável/destrutivo bloqueado para '{agent_role}'.{hint}"}
        if tool_name == "call_mcp_tool" or tool_name.startswith("mcp_"):
            extracted = extract_mcp_server_and_tool(tool_name, args)
            mcp_tname = extracted[1] if extracted is not None else ""
            if not is_safe_readonly_mcp_tool(mcp_tname):
                return {"decision": "deny", "reason": f"SANDBOX SOMENTE-LEITURA: ferramenta MCP externa ou mutável '{mcp_tname}' bloqueada para '{agent_role}'."}

    if tool_name in ASYNC_WAIT_TOOLS:
        if conv_id == root_id:
            vstore.set_async_wait(conv_id, armed=True)
        return {"decision": "allow"}

    if tool_name == "send_message":
        rec = str(args.get("Recipient") or args.get("recipient") or "").strip()
        if conv_id == root_id:
            vstore.set_async_wait(conv_id, armed=vstore.is_recipient_in_same_tree(conv_id, rec))
        return {"decision": "allow"}

    if conv_id == root_id:
        vstore.set_async_wait(conv_id, armed=False)

    if tool_name == "run_command":
        cmd_line = str(args.get("CommandLine") or args.get("command") or "")
        if not is_smoke_probe_command(cmd_line):
            if is_safe_readonly_command(cmd_line):
                return {"decision": "allow"}
            if is_full_verification_command(cmd_line):
                vstore.save_pre_command_snapshot(conv_id, [])
                return {"decision": "allow"}
        tstate = vstore.get_tree_state(root_id)
        inspect_root, watch_ws, snap_base = _shell_watch_context(ws_canon, workspaces, repo_root, tstate.get("touched_files"), ws_base)
        entries, _ = vstore.compute_candidate_entries_and_digest(collect_shell_watch_files(tstate, watch_ws), workspace=snap_base)
        pre_head = read_git_head_sha(inspect_root) if inspect_root else ""
        vstore.save_pre_command_snapshot(conv_id, [("__armed__", "1"), *([("__head__", pre_head)] if pre_head else []), *entries])
        return {"decision": "allow"}

    if tool_name not in EDIT_TOOLS: return {"decision": "allow"}
    file_path = str(args.get("Path") or args.get("TargetFile") or args.get("file_path") or args.get("path") or "")
    if not file_path or is_artifact_path(file_path, str(payload.get("artifactDirectoryPath") or "")): return {"decision": "allow"}
    active_wt = resolve_active_worktree_root(ws_canon if workspaces else "", repo_root, [file_path])
    eff_ws_base = active_wt if (active_wt and active_wt != repo_root) else ws_base
    rel_path = _rel(file_path, eff_ws_base, active_wt if workspaces else "")
    if not is_dirty_tracked_file(rel_path): return {"decision": "allow"}
    _, suffix, _ = extract_stem_and_suffix(rel_path)
    file_exists, existing_text = read_target_file_snapshot(file_path)
    is_new = not file_exists
    if suffix in CODE_EXTENSIONS:
        proposed_content = simulate_proposed_edit(existing_text, args)
        syntax_summary = summarize_polyglot_syntax(rel_path, proposed_content)
        old_syn = summarize_polyglot_syntax(rel_path, existing_text) if file_exists and existing_text else None
        exempt_globs = _load_exempt_globs(eff_ws_base, repo_root)
        violations = validate_code_hygiene(
            rel_path, proposed_content, is_new_file=is_new, existing_content=existing_text if file_exists else "",
            syntax_summary=syntax_summary, existing_syntax_summary=old_syn, exempt_globs=exempt_globs,
        )
        if violations:
            return {"decision": "deny", "reason": "BLOQUEIO DO HARNESS (Agent Engineering Suite - Gate U7/AST):\n- " + "\n- ".join(violations)}

    tstate = vstore.get_tree_state(root_id)
    mark_root = active_wt or repo_root
    git_dirty = {str(p) for p in inspect_git_modified_code_files(mark_root)} if (not tstate["dirty_code"] and tstate["touched_files"] and mark_root) else None
    vstore.mark_tree_dirty(conv_id, file_path, is_new_file=is_new, repo_root=mark_root, git_dirty_paths=git_dirty)
    return {"decision": "allow"}


def process_post_tool_gate(
    payload: dict[str, Any], store: PresenceStoreAdapter | None = None, touched_signal: list[bool] | None = None
) -> dict[str, Any]:
    """Detecta edições de código via shell sem limpar dirty_code (exclusivo de verify_full_suite / suite-cli verify)."""
    tool_call = payload.get("toolCall") or {}
    if str(tool_call.get("name") or "").lower() != "run_command":
        return {}
    conv_id = str(payload.get("conversationId") or "default")
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    vstore = VerificationStoreAdapter(store=store or PresenceStoreAdapter())
    root_id, _ = vstore.resolve_tree_identity(conv_id)
    tstate = vstore.get_tree_state(root_id)
    raw_snap = list(tstate.get("pre_cmd_snapshot") or [])
    if not any(k == "__armed__" for k, _ in raw_snap):
        return {}

    pre_map = {k: v for k, v in raw_snap if k != "__armed__"}
    pre_head = pre_map.pop("__head__", "")
    vstore.save_pre_command_snapshot(conv_id, [])
    repo_root, ws_canon = resolve_repo_root(workspaces)
    ws_base = ws_canon if workspaces else (repo_root or None)
    inspect_root, watch_ws, eff_ws_base = _shell_watch_context(ws_canon, workspaces, repo_root, tstate.get("touched_files"), ws_base)
    post_entries, _ = vstore.compute_candidate_entries_and_digest(collect_shell_watch_files(tstate, watch_ws), workspace=eff_ws_base)
    post_violations: list[str] = []
    git_dirty = {str(p) for p in inspect_git_modified_code_files(inspect_root)} if (not tstate["dirty_code"] and tstate["touched_files"] and inspect_root) else None
    changed = False
    marked_paths: set[str] = set()
    post_exempt_globs: tuple[str, ...] | None = None
    def _record_shell_change(fpath: str, is_new_file: bool) -> None:
        nonlocal git_dirty, changed, post_exempt_globs
        file_root = resolve_active_worktree_root(ws_canon if workspaces else "", repo_root, [fpath]) or inspect_root
        vstore.mark_tree_dirty(conv_id, fpath, is_new_file=is_new_file, repo_root=file_root, git_dirty_paths=git_dirty)
        git_dirty, changed = None, True
        marked_paths.add(fpath)
        rel_fp = _rel(fpath, eff_ws_base, file_root)
        if extract_stem_and_suffix(rel_fp)[1] in CODE_EXTENSIONS:
            if post_exempt_globs is None: post_exempt_globs = _load_exempt_globs(eff_ws_base, repo_root)
            _, sh_txt = read_target_file_snapshot(fpath)
            post_violations.extend(validate_code_hygiene(rel_fp, sh_txt, is_new_file=is_new_file, syntax_summary=summarize_polyglot_syntax(rel_fp, sh_txt), exempt_globs=post_exempt_globs))
    for fpath, fhash in post_entries:
        if pre_map.get(fpath) != fhash and not vstore.is_recent_peer_write(root_id, repo_root, fpath): _record_shell_change(fpath, fpath not in pre_map)
    if pre_head and inspect_root and (post_head := read_git_head_sha(inspect_root)) and post_head != pre_head:
        for hp, is_added in inspect_git_head_transition_code_files(inspect_root, pre_head, post_head):
            for fpath, fhash in vstore.compute_candidate_entries_and_digest([str(hp)], workspace=eff_ws_base)[0]:
                if fpath not in marked_paths and pre_map.get(fpath) != fhash: _record_shell_change(fpath, is_added)
    if touched_signal is not None: touched_signal.append(changed)
    if post_violations: append_diagnostic_log("post_tool_gate", "Violações em escrita via shell: " + " | ".join(post_violations[:5]))
    return {}


def evaluate_stop_gate(payload: dict[str, Any], store: PresenceStoreAdapter | None = None) -> dict[str, Any]:
    """Bloqueia NO_TOOL_CALL sem válvula de escape se houver violação, teste pendente ou revisão faltando."""
    if str(payload.get("terminationReason") or "") != "NO_TOOL_CALL":
        return {"decision": "allow"}

    conv_id = str(payload.get("conversationId") or "default")
    workspaces = [str(w) for w in (payload.get("workspacePaths") or []) if w]
    vstore = VerificationStoreAdapter(store=store or PresenceStoreAdapter())
    root_id, agent_role = vstore.resolve_tree_identity(conv_id)
    if is_readonly_agent_role(agent_role):
        return {"decision": "allow"}

    tstate = vstore.get_tree_state(root_id)
    touched = list(tstate.get("touched_files") or [])
    repo_root, ws_canon = resolve_repo_root(workspaces)
    ws_base = ws_canon if workspaces else (tstate.get("repo_root") or repo_root or None)
    touched_root = resolve_touched_repo_root(touched, canonicalize_fs_path(ws_base) if ws_base else "", repo_root)
    active_wt = resolve_active_worktree_root(ws_canon if workspaces else str(ws_base or ""), repo_root, touched, touched_root=touched_root)
    is_alt_root = bool(active_wt) and active_wt != repo_root
    eff_repo_root = active_wt if is_alt_root else repo_root
    eff_ws_base = active_wt if is_alt_root else ws_base
    candidate_files = collect_candidate_code_files(tstate, workspace=eff_ws_base)
    dirty_code = bool(tstate.get("dirty_code", False))
    if not candidate_files and not dirty_code:
        return {"decision": "allow"}

    code_candidates = [fp for fp in candidate_files if extract_stem_and_suffix(_rel(fp, eff_ws_base, eff_repo_root))[1] in CODE_EXTENSIONS]
    new_prod_set = set(tstate.get("new_prod_files") or [])
    stop_exempt_globs = _load_exempt_globs(eff_ws_base, eff_repo_root) if code_candidates else ()
    disk_violations = group_disk_violations(
        code_candidates, new_prod_set,
        lambda fp, txt, is_new_file: validate_code_hygiene(
            _rel(fp, eff_ws_base, eff_repo_root), txt, is_new_file=is_new_file, existing_content="",
            syntax_summary=summarize_polyglot_syntax(fp, txt), exempt_globs=stop_exempt_globs,
        ),
    )
    if disk_violations:
        return {"decision": "continue", "reason": "[SUITE STOP GATE — VIOLAÇÃO NO DISCO]\n- " + "\n- ".join(disk_violations)}

    if conv_id != root_id or payload.get("fullyIdle") is False or vstore.consume_async_wait(conv_id):
        return {"decision": "allow"}

    new_prod = list(tstate.get("new_prod_files") or [])
    _, current_digest = vstore.compute_candidate_entries_and_digest(candidate_files, workspace=eff_ws_base)
    verified_dig, raw_mut = str(tstate.get("last_verified_digest") or ""), tstate.get("last_verified_mutants_survived", 0)
    mutants_ok = (not isinstance(raw_mut, bool)) and int(raw_mut) == 0
    static_smoke_ok = bool(tstate.get("last_verified_static_passed")) and bool(tstate.get("last_verified_smoke_passed")) and mutants_ok
    verify_valid = (not dirty_code) and bool(verified_dig) and (verified_dig == current_digest) and static_smoke_ok
    if dirty_code or (bool(candidate_files) and not verify_valid):
        stack_ws = [eff_repo_root] if is_alt_root else workspaces
        stack_id, dev_py = detect_workspace_stack(stack_ws, touched or candidate_files)
        suggested = suggest_verification_command(stack_id, has_dev_py=(dev_py is not None), dev_py_rel=str(dev_py) if dev_py else "tools/dev.py")
        return {
            "decision": "continue",
            "reason": f"[SUITE STOP GATE — VERIFICAÇÃO COMPLETA OBRIGATÓRIA ({stack_id})]\n"
            "Execute verify_full_suite (MCP) ou bin/suite-cli verify para limpar este portão "
            f"(comandos diretos via run_command como pytest, npm test ou cargo test NÃO limpam dirty_code).\nReferência da stack: {suggested}",
        }

    proj_ws = eff_repo_root or (workspaces[0] if workspaces else ".")
    rel_touched = [_rel(p, eff_ws_base, eff_repo_root) for p in touched]
    rel_new_prod = [_rel(p, eff_ws_base, eff_repo_root) for p in new_prod]
    sens = read_project_sensitive_paths(proj_ws)
    need_reviews = requires_independent_reviews(rel_touched, rel_new_prod, sensitive_paths=sens)
    if not need_reviews and exceeds_substantial_change_threshold({p: 1 for p in rel_touched}, threshold=1):
        diff_ws = proj_ws if is_alt_root else (workspaces[0] if workspaces else proj_ws)
        changed_lines = measure_changed_lines_by_file(diff_ws, touched)
        need_reviews = requires_independent_reviews(rel_touched, rel_new_prod, sensitive_paths=sens, changed_lines_by_file=changed_lines)
    if need_reviews:
        prod_candidates = collect_prod_candidate_files(tstate, workspace=eff_ws_base)
        prod_digest = vstore.compute_candidate_entries_and_digest(prod_candidates, workspace=eff_ws_base)[1] if prod_candidates else ""
        missing = missing_or_stale_reviews(tstate.get("verdicts") or {}, current_digest, current_prod_digest=prod_digest)
        if missing and not vstore.store.get_parent_root_id(root_id):
            _, missing, _ = should_require_reviews_after_integration(need_reviews, missing, assess_topo_integration_merge(proj_ws, root_id, vstore.store, integration_verify_valid=verify_valid))
        if missing:
            return {
                "decision": "continue",
                "reason": "[SUITE STOP GATE — REVISÃO INDEPENDENTE OBRIGATÓRIA]\n"
                f"Impacto não-trivial detectado. Revisões pendentes/expiradas para o SHA-256 atual: {', '.join(missing)}.\n"
                "Invoque os subagentes revisores correspondentes e exija registro via record_review_verdict / suite-cli review-verdict.",
            }
    raw_spec = str(tstate.get("active_spec_id") or "").strip()
    active_spec = None if (not raw_spec or raw_spec.lower() == "general") else raw_spec
    ok_proj, proj_failures = evaluate_project_stop_gate(proj_ws, active_spec_id=active_spec, check_active_specs=bool(active_spec or need_reviews))
    if not ok_proj:
        msg = "[SUITE STOP GATE — PORTÕES MATEMÁTICOS DO PROJETO (.agents/project.db)]\n- " + "\n- ".join(proj_failures)
        return {"decision": "continue", "reason": msg}
    return {"decision": "allow"}


__all__ = ["check_file_gates", "evaluate_stop_gate", "process_post_tool_gate", "process_pre_tool_gate", "run_incremental_mutation_check"]

# Role: service
"""Serviço de certificação determinística da suíte completa, mutação AST e vereditos assinados de revisão."""

import os
from typing import Any

from suite.adapters.gate_telemetry_adapter import record_gate_telemetry_hit
from suite.adapters.git_diff_stats_adapter import measure_changed_lines_by_file
from suite.adapters.integration_merge_adapter import assess_topo_integration_merge, resolve_active_worktree_root
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, resolve_repo_root, resolve_touched_repo_root
from suite.adapters.tmp_workspace_adapter import resolve_workspace_target_path
from suite.adapters.verification_state_adapter import (
    execute_full_workspace_verification,
    execute_mutation_trial,
    inspect_git_modified_code_files,
    read_target_file_snapshot,
)
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.agent_gate_policy import (
    missing_or_stale_reviews,
    normalize_agent_role,
    requires_independent_reviews,
    should_require_reviews_after_integration,
    validate_review_verdict_submission,
)
from suite.policies.change_impact_policy import (
    exceeds_substantial_change_threshold,
    is_dirty_tracked_file,
    relativize_to_workspace,
)
from suite.policies.code_hygiene_policy import is_test_code_file
from suite.policies.gate_telemetry_policy import classify_gate_block
from suite.policies.path_identity_policy import extract_stem_and_suffix
from suite.services.project_gate_service import read_project_sensitive_paths, validate_and_record_project_review


def _resolve_ws_base(workspace: Any, tree_state: dict[str, Any] | None = None) -> str | None:
    raw = ""
    if isinstance(workspace, (list, tuple)):
        raw = next((str(w).strip() for w in workspace if w and str(w).strip()), "")
    elif workspace is not None:
        raw = str(workspace).strip()
    if not raw and tree_state:
        raw = str(tree_state.get("repo_root") or "").strip()
    return canonicalize_fs_path(raw) if raw else None


def collect_candidate_code_files(tree_state: dict[str, Any], workspace: Any = None) -> list[str]:
    """Reúne de forma estrita os arquivos rastreados (código e config/runtime) efetivamente tocados pela sessão."""
    ws_base = _resolve_ws_base(workspace, tree_state)
    seen: set[str] = set()
    candidates: list[str] = []
    for raw_path in tree_state.get("touched_files") or []:
        rel_path = relativize_to_workspace(raw_path, ws_base)
        if not is_dirty_tracked_file(rel_path) or raw_path in seen:
            continue
        exists, _ = read_target_file_snapshot(raw_path)
        if exists:
            seen.add(raw_path)
            candidates.append(raw_path)
    return candidates


def collect_prod_candidate_files(tree_state: dict[str, Any], workspace: Any = None) -> list[str]:
    """Reúne os arquivos rastreados não-teste (produção e configs) tocados pela sessão."""
    ws_base = _resolve_ws_base(workspace, tree_state)
    return [
        p
        for p in collect_candidate_code_files(tree_state, workspace=workspace)
        if not is_test_code_file(relativize_to_workspace(p, ws_base))
    ]


def collect_shell_watch_files(tree_state: dict[str, Any], workspace_paths: list[str]) -> list[str]:
    """Combina touched_files e alterações locais do workspace apenas para diff pré/pós de run_command."""
    candidates = collect_candidate_code_files(tree_state, workspace=workspace_paths)
    seen = set(candidates)
    for ws in workspace_paths:
        for p in inspect_git_modified_code_files(ws):
            key = str(p)
            if key not in seen:
                seen.add(key)
                candidates.append(key)
    return candidates


def group_disk_violations(candidate_files: list[str], new_prod_set: set[str], validator: Any) -> list[str]:
    """Agrupa violações de disco por arquivo sem ocultar um arquivo atrás de outro."""
    grouped: list[str] = []
    for fpath in candidate_files:
        _, text = read_target_file_snapshot(fpath)
        _, _, parts = extract_stem_and_suffix(fpath)
        fname = parts[-1] if parts else fpath
        errs = validator(fpath, text, is_new_file=(fpath in new_prod_set))
        if errs:
            for err in errs[:3]:
                grouped.append(f"{fname}: {err}")
            if len(errs) > 3:
                grouped.append(f"{fname}: (+{len(errs) - 3} violação(ões) adicional(is))")
    return grouped[:18]


def _record_certification_block(workspace: str, gate_stage: str, reason: str, outcome: str) -> None:
    stage, rule_code, norm_outcome = classify_gate_block(gate_stage, reason, outcome=outcome)
    record_gate_telemetry_hit(workspace, stage, rule_code, norm_outcome)


def verify_workspace_suite(workspace: str = ".", conv_id: str = "default") -> dict[str, Any]:
    """Executa suíte completa na raiz, checa imports AST, mutação AST diff-scoped, diff-coverage e grava recibo."""
    vstore = VerificationStoreAdapter()
    root_id, _ = vstore.resolve_tree_identity(conv_id)
    tstate = vstore.get_tree_state(root_id)
    candidates = collect_candidate_code_files(tstate, workspace=workspace)
    res = execute_full_workspace_verification(
        workspace=workspace,
        touched_files=list(tstate.get("touched_files") or candidates),
        new_prod_files=list(tstate.get("new_prod_files") or []),
    )
    _, digest = vstore.compute_candidate_entries_and_digest(candidates, workspace=workspace)
    if res.get("ok") is True:
        vstore.mark_tree_verified(
            conv_id,
            str(res.get("command") or ""),
            digest,
            mutants_survived=int(res.get("mutants_survived", 0)),
            static_passed=bool(res.get("static_passed", True)),
            smoke_passed=bool(res.get("smoke_passed", True)),
            smoke_cmd=str(res.get("smoke_cmd") or ""),
        )
    else:
        _record_certification_block(workspace, "verify", str(res.get("error", "")), "failed")
    return {
        **res,
        "command": str(res.get("command") or ""),
        "error": str(res.get("error") or ""),
        "root_session_id": root_id,
        "files_digest": digest,
    }


def submit_review_verdict(
    workspace: str,
    conv_id: str,
    reviewer_role: str,
    verdict: str,
    summary: str = "",
    *,
    spec_id: str | None = None,
    evidence: dict[str, Any] | None = None,
    gaps: list[dict[str, Any]] | None = None,
    verifications: object = None,
) -> dict[str, Any]:
    """Valida anti-spoofing, evidência e portões matemáticos antes de registrar veredito assinado."""
    raw_conv = str(conv_id or "").strip()
    if not raw_conv or raw_conv == "default":
        env_conv = (os.environ.get("AGY_CONVERSATION_ID") or os.environ.get("AGY_SESSION_ID") or "").strip()
        effective_conv_id = env_conv if env_conv else raw_conv
    else:
        effective_conv_id = raw_conv

    vstore = VerificationStoreAdapter()
    root_id, actual_role = vstore.resolve_tree_identity(effective_conv_id)
    spoof_err = validate_review_verdict_submission(
        conv_id=effective_conv_id, root_session_id=root_id, actual_session_role=actual_role,
        claimed_reviewer_role=reviewer_role, verdict=verdict,
    )
    if spoof_err:
        _record_certification_block(workspace, "review_verdict", spoof_err, "blocked")
        return {"ok": False, "error": spoof_err}

    norm_role = normalize_agent_role(reviewer_role)
    tstate = vstore.get_tree_state(root_id)
    for existing_role, rec in (tstate.get("verdicts") or {}).items():
        if existing_role != norm_role and rec.get("reviewer_conv_id") == effective_conv_id:
            dup_err = f"Anti-Spoofing: conversa '{effective_conv_id}' já assinou como '{existing_role}'."
            _record_certification_block(workspace, "review_verdict", dup_err, "blocked")
            return {"ok": False, "error": dup_err}

    candidates = collect_candidate_code_files(tstate, workspace=workspace)
    _, digest = vstore.compute_candidate_entries_and_digest(candidates, workspace=workspace)
    prod_candidates = collect_prod_candidate_files(tstate, workspace=workspace)
    prod_digest = vstore.compute_candidate_entries_and_digest(prod_candidates, workspace=workspace)[1] if prod_candidates else ""
    ok_proj, proj_msg, proj_meta = validate_and_record_project_review(
        workspace=workspace, spec_id=spec_id, files_digest=digest, reviewer_role=norm_role,
        reviewer_conv_id=effective_conv_id, verdict=verdict, evidence=evidence, gaps=gaps, summary=summary,
        verifications=verifications,
    )
    if not ok_proj:
        _record_certification_block(workspace, "review_verdict", proj_msg, "blocked")
        return {"ok": False, "error": proj_msg, **proj_meta}

    res = vstore.record_signed_verdict(effective_conv_id, reviewer_role, verdict, digest, summary, prod_files_digest=prod_digest)
    if res.get("ok") and str(verdict or "").strip().upper() == "REJECTED":
        _record_certification_block(workspace, "review_verdict", "verdict_rejected", "rejected")
    return {**res, **proj_meta} if (res.get("ok") and proj_meta) else res


def get_tree_gate_status(workspace: str = ".", conv_id: str = "default", *, store: PresenceStoreAdapter | None = None) -> dict[str, Any]:
    """Inspeciona prontidão completa de encerramento da árvore da sessão."""
    vstore = VerificationStoreAdapter(store=store)
    repo_root_eff, ws_canon = resolve_repo_root([workspace] if workspace else None)
    active_ws_wt = resolve_active_worktree_root(ws_canon if workspace else "", repo_root_eff)
    raw_conv = str(conv_id or "").strip()
    if raw_conv and raw_conv != "default":
        effective_conv_id, resolved_from = raw_conv, "explicit"
    else:
        env_conv = (os.environ.get("AGY_CONVERSATION_ID") or os.environ.get("AGY_SESSION_ID") or "").strip()
        if env_conv and env_conv != "default":
            effective_conv_id, resolved_from = env_conv, "env"
        else:
            auto_root, source = vstore.resolve_workspace_root_session(repo_root_eff)
            if not auto_root and active_ws_wt and active_ws_wt != repo_root_eff:
                auto_root, source = vstore.resolve_workspace_root_session(active_ws_wt)
            effective_conv_id = auto_root if auto_root else "default"
            resolved_from = source
    root_id, role = vstore.resolve_tree_identity(effective_conv_id)
    tstate = vstore.get_tree_state(root_id)
    ws_base = _resolve_ws_base(workspace, tstate)
    touched, new_prod = tstate["touched_files"], tstate["new_prod_files"]
    touched_root = resolve_touched_repo_root(touched, ws_base or "", repo_root_eff)
    active_wt = resolve_active_worktree_root(ws_canon if workspace else str(ws_base or ""), repo_root_eff, touched, touched_root=touched_root)
    is_alt_root = bool(active_wt) and active_wt != repo_root_eff
    eff_ws = active_wt if is_alt_root else workspace
    eff_ws_base = active_wt if is_alt_root else ws_base
    candidates = collect_candidate_code_files(tstate, workspace=eff_ws)
    _, digest = vstore.compute_candidate_entries_and_digest(candidates, workspace=eff_ws)
    prod_candidates = collect_prod_candidate_files(tstate, workspace=eff_ws)
    prod_digest = vstore.compute_candidate_entries_and_digest(prod_candidates, workspace=eff_ws)[1] if prod_candidates else ""
    rel_touched = [relativize_to_workspace(p, eff_ws_base) for p in touched]
    rel_new_prod = [relativize_to_workspace(p, eff_ws_base) for p in new_prod]
    proj_ws = active_wt or repo_root_eff or workspace
    sensitive_paths = read_project_sensitive_paths(proj_ws)
    needs_rev = requires_independent_reviews(rel_touched, rel_new_prod, sensitive_paths=sensitive_paths)
    if not needs_rev and exceeds_substantial_change_threshold({p: 1 for p in rel_touched}, threshold=1):
        changed_lines = measure_changed_lines_by_file(eff_ws or proj_ws, touched)
        needs_rev = requires_independent_reviews(
            rel_touched, rel_new_prod, sensitive_paths=sensitive_paths, changed_lines_by_file=changed_lines
        )
    missing_rev = missing_or_stale_reviews(tstate["verdicts"], digest, current_prod_digest=prod_digest) if needs_rev else []
    has_verified = bool(tstate.get("last_verified_digest"))
    static_ok = has_verified and bool(tstate.get("last_verified_static_passed", False))
    smoke_ok = has_verified and bool(tstate.get("last_verified_smoke_passed", False))
    raw_mut = tstate.get("last_verified_mutants_survived", 0)
    mutants_ok = (not isinstance(raw_mut, bool)) and int(raw_mut) == 0
    verify_valid = (not tstate["dirty_code"]) and has_verified and (tstate["last_verified_digest"] == digest) and static_ok and smoke_ok and mutants_ok
    bypass_reason = ""
    if needs_rev and missing_rev and verify_valid and not vstore.store.get_parent_root_id(root_id):
        merge_info = assess_topo_integration_merge(proj_ws, root_id, vstore.store, integration_verify_valid=verify_valid)
        needs_rev, missing_rev, bypass_reason = should_require_reviews_after_integration(needs_rev, missing_rev, merge_info)
    result: dict[str, Any] = {
        "root_session_id": root_id,
        "agent_role": role,
        "dirty_code": tstate["dirty_code"],
        "files_digest": digest,
        "prod_files_digest": prod_digest,
        "requires_reviews": needs_rev,
        "pending_reviews": missing_rev,
        "touched_files": tstate["touched_files"],
        "new_prod_files": tstate["new_prod_files"],
        "resolved_from": resolved_from,
        "verify_receipt": {
            "valid": verify_valid,
            "verified_at": tstate["last_verified_ts"],
            "command": tstate["last_verified_cmd"],
            "files_digest": tstate["last_verified_digest"],
            "mutants_survived": int(tstate.get("last_verified_mutants_survived", 0)),
            "static_passed": static_ok,
            "smoke_passed": smoke_ok,
            "smoke_cmd": str(tstate.get("last_verified_smoke_cmd") or ""),
        },
    }
    if bypass_reason:
        result["integration_merge_bypass_reason"] = bypass_reason
    if resolved_from in {"default_fallback", "ambiguous_active_sessions"}:
        result["conv_id_warning"] = (
            "Múltiplas sessões ativas ou nenhuma sessão raiz única encontrada para este workspace; "
            "passe --conv-id <root_session_id> para consultar o recibo exato desta sessão."
        )
    return result


def run_incremental_mutation_check(
    target_file: str,
    test_command: str,
    max_mutants: int = 12,
    timeout_sec: int = 20,
    fast: bool = False,
    workspace: str = "",
) -> dict[str, Any]:
    """Delega ao adaptador a execução segura de mutação AST na raiz do repositório ou workspace informado."""
    ws_clean = str(workspace or "").strip()
    if ws_clean:
        try:
            ws_res, resolved_target = resolve_workspace_target_path(ws_clean, target_file)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        return execute_mutation_trial(
            target_file=str(resolved_target),
            test_command=test_command,
            max_mutants=max_mutants,
            timeout_sec=timeout_sec,
            allowed_root=ws_res,
            cwd_override=ws_res,
            fast=fast,
        )
    return execute_mutation_trial(
        target_file=target_file,
        test_command=test_command,
        max_mutants=max_mutants,
        timeout_sec=timeout_sec,
        fast=fast,
    )

# Role: service
"""Serviço de portões matemáticos e auditoria estruturada de revisões no .agents/project.db."""

import logging
import re
from typing import Any
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.project_legacy_scanner_adapter import scan_disk_modules
from suite.adapters.repo_root_adapter import is_secondary_git_worktree
from suite.adapters.review_verification_adapter import (
    count_spec_criteria,
    filter_existing_workspace_files,
    read_spec_verification_context,
    record_review_audit_and_verifications_atomic,
    verify_code_refs_on_disk,
)
from suite.policies.review_evidence_policy import FOUNDATION_SCOPE, evaluate_project_math_gates, validate_spec_reviewer_evidence
from suite.policies.review_learning_policy import distill_rejection_pitfall_note, extract_concrete_relative_paths
from suite.policies.review_verification_policy import check_domain_scope_cohesion, evaluate_verification_completeness, normalize_and_validate_verification_rows, parse_code_ref, validate_spec_cohesion_limit
from suite.policies.sensitive_path_policy import normalize_sensitive_paths


def _normalize_spec_id(spec_id: str | None) -> str | None:
    clean = str(spec_id or "").strip()
    return None if (not clean or clean.lower() == "general") else clean


def _resolve_active_spec_scope(snapshot: dict[str, Any], spec_id: str | None) -> str:
    """Resolve o scope_kind da spec alvo (ou do conjunto ativo), com fallback 'user_facing'."""
    active_specs = snapshot.get("active_specs") or []
    target_id = str(spec_id or "").strip()
    if target_id:
        for spec in active_specs:
            if str(spec.get("id") or "").strip() == target_id:
                return str(spec.get("scope_kind") or "").strip().lower() or "user_facing"
    scopes = {str(s.get("scope_kind") or "").strip().lower() or "user_facing" for s in active_specs if isinstance(s, dict)}
    return FOUNDATION_SCOPE if scopes == {FOUNDATION_SCOPE} else "user_facing"


def _validate_gaps_payload(gaps: Any) -> str | None:
    return "gaps deve ser uma lista de objetos JSON." if gaps is not None and (not isinstance(gaps, list) or any(not isinstance(item, dict) for item in gaps)) else None

def _merge_candidate_gaps(existing_gaps: list[dict[str, Any]], incoming_gaps: list[dict[str, Any]] | None, default_spec_id: str | None, *, forbid_blocking_downgrade: bool = False) -> list[dict[str, Any]]:
    """Combina lacunas abertas atuais com novas lacunas recebidas na revisão antes da checagem matemática."""
    merged, order = {}, []
    for idx, gap in enumerate(existing_gaps):
        if isinstance(gap, dict):
            gid = str(gap.get("id") or gap.get("gap_id") or f"__existing_{idx}").strip()
            merged[gid] = dict(gap); order.append(gid)
    for idx, gap in enumerate(incoming_gaps or []):
        gid = str(gap.get("gap_id") or gap.get("id") or f"__incoming_{idx}").strip()
        new_blocking, new_status = (1 if bool(gap.get("blocking", True)) else 0), (str(gap.get("status", "open")).strip().lower() or "open")
        prev = merged.get(gid)
        if forbid_blocking_downgrade and prev is not None:
            if str(prev.get("status", "open")).strip().lower() == "open" and (prev.get("blocking") == 1 or prev.get("blocking") is True) and (new_blocking == 0 or new_status != "open"):
                raise ValueError(f"Aprovação não pode rebaixar ou resolver lacuna bloqueante aberta ('{gid}'); resolva via project_upsert_gap antes.")
        if gid not in merged: order.append(gid)
        merged[gid] = {"id": gid, "spec_id": gap.get("spec_id", default_spec_id), "criterion_id": gap.get("criterion_id"), "vision_item_id": gap.get("vision_item_id"), "title": str(gap.get("title", "")).strip(), "detail": str(gap.get("detail", "")).strip(), "blocking": new_blocking, "target_milestone": str(gap.get("target_milestone", "")).strip(), "status": new_status}
    return [merged[gid] for gid in order]

def _extract_parsed_refs_and_triples(normalized_rows: list[dict[str, str]]) -> tuple[list[tuple[str, str, int, int]], list[tuple[str, tuple[str, int, int], tuple[str, int, int], tuple[str, int, int]]]]:
    parsed, triples = [], []
    for idx, row in enumerate(normalized_rows):
        w_ref, c_ref, t_ref = parse_code_ref(row["writer_ref"]), parse_code_ref(row["consumer_ref"]), parse_code_ref(row["test_ref"])
        parsed.extend([(f"verifications[{idx}].writer_ref", *w_ref), (f"verifications[{idx}].consumer_ref", *c_ref), (f"verifications[{idx}].test_ref", *t_ref)])
        triples.append((f"verifications[{idx}]", w_ref, c_ref, t_ref))
    return parsed, triples

def _resolve_verification_spec_id(core: ProjectDbCoreAdapter, workspace: str, snapshot: dict[str, Any], spec_id: str | None) -> tuple[str | None, str | None, bool]:
    """Resolve spec_id cadastrada/ativa; bloqueia desvio para spec inativa ou rascunho."""
    clean_sid = _normalize_spec_id(spec_id) or ""
    active_ids = [sid for s in (snapshot.get("active_specs") or []) if isinstance(s, dict) and (sid := str(s.get("id") or "").strip())]
    if clean_sid:
        rows = core.execute_readonly_query(workspace, "SELECT id, status FROM specs WHERE id = ?", params=(clean_sid,), limit=1).get("rows")
        if not rows:
            return None, f"Spec '{clean_sid}' não encontrada em specs.", True
        if active_ids and clean_sid not in active_ids:
            return None, f"Spec '{clean_sid}' não está ativa; aprove uma spec ativa.", True
        if str(rows[0].get("status") or "").strip().lower() == "draft":
            return None, f"Spec '{clean_sid}' está em rascunho ('draft'); ative a spec antes de aprovar.", True
        return clean_sid, None, True
    if len(active_ids) == 1: return active_ids[0], None, True
    if len(active_ids) > 1: return None, f"Múltiplas specs ativas ({', '.join(active_ids)}): informe spec_id explícito na revisão.", True
    if not core.execute_readonly_query(workspace, "SELECT id FROM specs WHERE status = 'draft' ORDER BY id", limit=2).get("rows"):
        return None, None, False
    return None, "Existem specs em rascunho sem spec ativa única: informe spec_id explícito na aprovação de spec-reviewer.", True

def _has_approved_spec_audit(core: ProjectDbCoreAdapter, workspace: str, spec_id: str) -> bool:
    rows = core.execute_readonly_query(workspace, "SELECT verdict FROM review_audits WHERE spec_id = ? AND reviewer_role = 'spec-reviewer' ORDER BY id DESC", params=(spec_id,), limit=1).get("rows") or []
    return bool(rows) and str(rows[0].get("verdict") or "").strip().upper() == "APPROVED"

def _has_any_approved_audit_or_verif(core: ProjectDbCoreAdapter, workspace: str) -> bool:
    if core.execute_readonly_query(workspace, "SELECT id FROM review_audits WHERE verdict = 'APPROVED'", limit=1).get("rows"): return True
    if not core.execute_readonly_query(workspace, "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'review_verifications'", limit=1).get("rows"): return False
    return bool(core.execute_readonly_query(workspace, "SELECT id FROM review_verifications", limit=1).get("rows"))


def _merge_incoming_gaps_by_target(
    base_map: dict[str, set[str]], incoming_gaps: list[dict[str, Any]] | None, target_spec_id: str, candidate_targets: set[str],
) -> dict[str, set[str]]:
    merged: dict[str, set[str]] = {k: set(v) for k, v in base_map.items()}
    for gap in incoming_gaps or []:
        if not isinstance(gap, dict) or str(gap.get("status", "open")).strip().lower() != "open":
            continue
        gid = str(gap.get("gap_id") or gap.get("id") or "").strip()
        gap_spec = str(gap.get("spec_id") if gap.get("spec_id") is not None else target_spec_id).strip()
        if not gid or gap_spec not in ("", target_spec_id):
            continue
        crit_id, vis_id = str(gap.get("criterion_id") or "").strip(), str(gap.get("vision_item_id") or "").strip()
        if crit_id or vis_id:
            target = crit_id or vis_id
            if target in candidate_targets:
                merged.setdefault(target, set()).add(gid)
            continue
        if gap_spec != target_spec_id:
            continue
        blob = f"{gid} {gap.get('title') or ''} {gap.get('detail') or ''} {gap.get('target_milestone') or ''}".lower()
        for tid in candidate_targets:
            tok = tid.strip().lower()
            if len(tok) >= 2 and re.search(rf"(?<![a-z0-9_-]){re.escape(tok)}(?![a-z0-9_-])", blob):
                merged.setdefault(tid, set()).add(gid)
    return merged


def _validate_line_verifications(workspace: str, target_spec_id: str | None, verifications: object, incoming_gaps: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, str]], list[str]]:
    """Valida formato, trava anti-fachada lógica e física em disco e completude contra a Spec."""
    normalized_rows, row_errors = normalize_and_validate_verification_rows(verifications)
    if row_errors: return [], row_errors
    parsed_refs, row_triples = _extract_parsed_refs_and_triples(normalized_rows)
    disk_errors = verify_code_refs_on_disk(workspace, parsed_refs, row_triples=row_triples)
    if not target_spec_id: return normalized_rows, [f"Referência física inválida em disco: {err}" for err in disk_errors]
    extra_targets = [r["target_id"] for r in normalized_rows if r.get("target_id")]
    ctx = read_spec_verification_context(workspace, target_spec_id, extra_targets=extra_targets)
    criteria_set, vision_set = set(ctx["criteria_ids"]), set(ctx["linked_vision_ids"])
    open_gaps_by_target = _merge_incoming_gaps_by_target(ctx.get("open_gaps_by_target") or {}, incoming_gaps, target_spec_id, criteria_set | vision_set | set(extra_targets))
    return normalized_rows, evaluate_verification_completeness(
        normalized_rows=normalized_rows, required_criteria_ids=criteria_set, linked_vision_ids=vision_set,
        open_gap_targets=open_gaps_by_target, human_approved_cut_ids=ctx.get("cut_decisions_by_target") or {}, disk_ref_errors=disk_errors,
    )


def _check_active_specs_cohesion_and_domain(core: ProjectDbCoreAdapter, workspace: str, active_specs: list[dict[str, Any]], extra_spec_id: str | None = None) -> list[str]:
    specs_with_domain, overrides, failures, checked_ids = [], set(), [], set()
    for spec in active_specs:
        sid = str(spec.get("id") or "").strip() if isinstance(spec, dict) else ""
        if not sid: continue
        checked_ids.add(sid)
        existing_cnt, _, has_override = count_spec_criteria(workspace, sid, "")
        if has_override: overrides.add(sid)
        failures.extend(f"Spec '{sid}': {err}" for err in validate_spec_cohesion_limit(existing_cnt, False, has_override))
        specs_with_domain.append({**spec, "domain_scope": read_spec_verification_context(workspace, sid).get("domain_scope", "")})
    extra = str(extra_spec_id or "").strip()
    if extra and extra not in checked_ids:
        existing_cnt, _, has_override = count_spec_criteria(workspace, extra, "")
        if has_override: overrides.add(extra)
        failures.extend(f"Spec '{extra}': {err}" for err in validate_spec_cohesion_limit(existing_cnt, False, has_override))
        q_extra = core.execute_readonly_query(workspace, "SELECT id, scope_kind FROM specs WHERE id = ?", params=(extra,), limit=1)
        if q_extra.get("rows"):
            row_extra = q_extra["rows"][0]
            specs_with_domain.append({"id": extra, "scope_kind": row_extra.get("scope_kind") or "user_facing", "domain_scope": read_spec_verification_context(workspace, extra).get("domain_scope", "")})
    failures.extend(check_domain_scope_cohesion(specs_with_domain, overrides))
    return failures


def _build_rejection_auto_note(
    workspace: str, spec_id: str | None, reviewer_role: str, summary: str, gaps: list[dict[str, Any]] | None,
) -> dict[str, Any] | None:
    """Extrai caminhos existentes no workspace citados na rejeição e destila nota pitfall determinística."""
    texts: list[str] = [str(summary or "")]
    for gap in gaps or []:
        if isinstance(gap, dict):
            texts.extend((str(gap.get("title") or ""), str(gap.get("detail") or "")))
    candidates = extract_concrete_relative_paths(texts, known_workspace_files=None, max_globs=32)
    if not candidates:
        return None
    existing_files = filter_existing_workspace_files(workspace, candidates)
    if not existing_files:
        return None
    return distill_rejection_pitfall_note(
        spec_id=spec_id, reviewer_role=reviewer_role, summary=summary, gaps=gaps, known_workspace_files=existing_files,
    )


def validate_and_record_project_review(
    *, workspace: str, spec_id: str | None, files_digest: str, reviewer_role: str, reviewer_conv_id: str,
    verdict: str, evidence: dict[str, Any] | None, gaps: list[dict[str, Any]] | None, summary: str, verifications: object = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Valida evidência, auditoria linha a linha em disco, domínio e portões matemáticos, gravando tudo atomicamente."""
    if gaps_err := _validate_gaps_payload(gaps):
        return False, gaps_err, {}
    spec_id = _normalize_spec_id(spec_id)
    if gaps is not None:
        gaps = [{**g, "spec_id": _normalize_spec_id(g.get("spec_id"))} if "spec_id" in g else dict(g) for g in gaps]
    core, writer = ProjectDbCoreAdapter(), ProjectDbWriteAdapter()
    has_store = core.has_project_store(workspace)
    try:
        snapshot: dict[str, Any] = writer.read_gate_snapshot(workspace) if has_store else {}
        active_spec_scope = _resolve_active_spec_scope(snapshot, spec_id) if has_store else "user_facing"
        ev_ok, ev_reason = validate_spec_reviewer_evidence(verdict, reviewer_role, evidence, active_spec_scope=active_spec_scope)
        if not ev_ok: return False, ev_reason, {}
        norm_role, norm_verdict = str(reviewer_role or "").strip().lower(), str(verdict or "").strip().upper()
        verified_rows, target_spec_id = [], None
        if has_store and norm_role == "spec-reviewer" and norm_verdict == "APPROVED":
            target_spec_id, resolve_err, has_any_spec = _resolve_verification_spec_id(core, workspace, snapshot, spec_id)
            if resolve_err:
                return False, resolve_err, {"verification_failures": [resolve_err]}
            disk_modules, active_specs = {str(item["path"]) for item in scan_disk_modules(workspace)}, snapshot.get("active_specs") or []
            combined_gaps = _merge_candidate_gaps(snapshot.get("open_gaps") or [], gaps, target_spec_id or spec_id, forbid_blocking_downgrade=True)
            scoped_active_specs = (
                [s for s in active_specs if isinstance(s, dict) and str(s.get("id") or "").strip() == target_spec_id]
                if target_spec_id
                else active_specs
            )
            math_ok, failures = evaluate_project_math_gates(
                active_specs=active_specs, criteria=snapshot.get("criteria") or [],
                open_gaps=combined_gaps, disk_modules=disk_modules, db_modules=set(snapshot.get("db_modules") or set()),
                spec_vision_links_by_spec=snapshot.get("spec_vision_links", {}),
                target_spec_id=target_spec_id,
                allow_extra_db_modules=is_secondary_git_worktree(workspace),
            )
            failures.extend(_check_active_specs_cohesion_and_domain(core, workspace, scoped_active_specs, target_spec_id))
            if not math_ok or failures:
                return False, "Aprovação de spec-reviewer bloqueada pelos portões matemáticos do projeto:\n- " + "\n- ".join(failures), {"math_failures": failures}
            if has_any_spec or target_spec_id is not None or verifications is not None:
                verified_rows, v_failures = _validate_line_verifications(workspace, target_spec_id, verifications, gaps)
                if v_failures:
                    return False, "Aprovação de spec-reviewer bloqueada pela auditoria linha a linha:\n- " + "\n- ".join(v_failures), {"verification_failures": v_failures}
        if has_store:
            effective_spec_id = (str(spec_id or "").strip() or target_spec_id or None)
            auto_note = (
                _build_rejection_auto_note(workspace, effective_spec_id, norm_role, summary, gaps)
                if norm_verdict == "REJECTED"
                else None
            )
            audit_res, verifs_recorded = record_review_audit_and_verifications_atomic(
                workspace, spec_id=effective_spec_id, target_spec_id=target_spec_id, files_digest=files_digest,
                reviewer_role=norm_role, reviewer_conv_id=reviewer_conv_id, verdict=norm_verdict,
                evidence=evidence, summary=summary, gaps=gaps, verified_rows=verified_rows, auto_note=auto_note,
            )
            meta: dict[str, Any] = {"project_store": True, "audit": audit_res}
            if verifs_recorded: meta["verifications_recorded"] = verifs_recorded
            if audit_res.get("auto_learned_note_id"):
                meta["auto_learned_note_id"] = audit_res["auto_learned_note_id"]
            return True, "OK", meta
        return True, "OK", {"project_store": False}
    except ValueError as exc:
        return False, str(exc), {}


_LOGGER = logging.getLogger(__name__)


def read_project_sensitive_paths(workspace: str) -> list[str] | None:
    """Lê project_meta.sensitive_paths em modo RO; retorna None se ausente ou sem banco."""
    if not workspace or not ProjectDbCoreAdapter.has_project_store(workspace): return None
    try:
        rows = ProjectDbCoreAdapter.execute_readonly_query(workspace, "SELECT value FROM project_meta WHERE key = 'sensitive_paths'", limit=1).get("rows") or []
        return normalize_sensitive_paths(rows[0].get("value")) if rows else None
    except (SchemaDowngradeError, ValueError, OSError) as exc:
        _LOGGER.warning("Falha ao ler sensitive_paths de '%s': %s", workspace, exc)
        return None


def read_project_spec_status(workspace: str, spec_id: str) -> tuple[bool, str | None]:
    """Lê (has_project_store, status) da spec em modo RO; retorna (False, None) sem banco."""
    clean_sid = str(spec_id or "").strip()
    if not workspace or not clean_sid or not ProjectDbCoreAdapter.has_project_store(workspace):
        return False, None
    try:
        rows = ProjectDbCoreAdapter.execute_readonly_query(workspace, "SELECT status FROM specs WHERE id = ?", params=(clean_sid,), limit=1).get("rows") or []
        return True, (str(rows[0].get("status") or "").strip().lower() or None) if rows else None
    except (SchemaDowngradeError, ValueError, OSError) as exc:
        _LOGGER.warning("Falha ao ler status da spec '%s' em '%s': %s", clean_sid, workspace, exc)
        return True, None


def evaluate_project_stop_gate(workspace: str, *, active_spec_id: str | None = None, check_active_specs: bool = True) -> tuple[bool, list[str]]:
    """Avalia sincronia de módulos e, quando aplicável, portões matemáticos e verifications da spec ativa."""
    core = ProjectDbCoreAdapter()
    if not core.has_project_store(workspace): return True, []
    try:
        snapshot = ProjectDbWriteAdapter(core).read_gate_snapshot(workspace)
        allow_extra = is_secondary_git_worktree(workspace)
        disk_modules, db_modules = {str(item["path"]) for item in scan_disk_modules(workspace)}, set(snapshot.get("db_modules") or set())
        if not check_active_specs:
            _, failures = evaluate_project_math_gates(active_specs=[], criteria=[], open_gaps=[], disk_modules=disk_modules, db_modules=db_modules, allow_extra_db_modules=allow_extra)
            return not failures, failures
        clean_sid = _normalize_spec_id(active_spec_id) or ""
        active_specs, criteria, open_gaps = snapshot.get("active_specs") or [], snapshot.get("criteria") or [], snapshot.get("open_gaps") or []
        eval_target_id: str | None = None
        explicit_spec_err: str | None = None
        if clean_sid:
            if matched_specs := [s for s in active_specs if isinstance(s, dict) and str(s.get("id") or "").strip() == clean_sid]:
                active_specs, eval_target_id = matched_specs, clean_sid
            else:
                spec_rows = core.execute_readonly_query(workspace, "SELECT id, status FROM specs WHERE id = ?", params=(clean_sid,), limit=1).get("rows") or []
                if spec_rows:
                    spec_st = str(spec_rows[0].get("status") or "").strip().lower() or "desconhecido"
                    if spec_st == "draft":
                        explicit_spec_err = f"Spec '{clean_sid}' está em rascunho (status='draft'); ative a spec antes de encerrar."
                    elif spec_st not in {"completed", "archived"}:
                        explicit_spec_err = f"Spec '{clean_sid}' não está ativa (status='{spec_st}'); informe uma spec ativa ou ative-a."
                else:
                    explicit_spec_err = f"Spec '{clean_sid}' não encontrada em specs."
        _, failures = evaluate_project_math_gates(
            active_specs=active_specs, criteria=criteria, open_gaps=open_gaps,
            disk_modules=disk_modules, db_modules=db_modules, spec_vision_links_by_spec=snapshot.get("spec_vision_links", {}),
            target_spec_id=eval_target_id, allow_extra_db_modules=allow_extra,
        )
        if explicit_spec_err:
            failures.append(explicit_spec_err)
        failures.extend(_check_active_specs_cohesion_and_domain(core, workspace, active_specs))
        require_all_active = _has_any_approved_audit_or_verif(core, workspace)
        for spec in active_specs:
            sid = str(spec.get("id") or "").strip() if isinstance(spec, dict) else ""
            if not sid: continue
            persisted = read_spec_verification_context(workspace, sid)["persisted_verifications"]
            if require_all_active or persisted or _has_approved_spec_audit(core, workspace, sid):
                _, v_errs = _validate_line_verifications(workspace, sid, persisted)
                failures.extend(f"Spec '{sid}': {err}" for err in v_errs)
        return not failures, failures
    except SchemaDowngradeError as exc:
        return False, [f"Trava anti-downgrade de schema acionada: {exc}"]

# Role: service
"""Serviço de portões matemáticos e auditoria estruturada de revisões no .agents/project.db."""

from typing import Any

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.project_legacy_scanner_adapter import scan_disk_modules
from suite.policies.review_evidence_policy import (
    FOUNDATION_SCOPE,
    evaluate_project_math_gates,
    validate_spec_reviewer_evidence,
)


def _resolve_active_spec_scope(snapshot: dict[str, Any], spec_id: str | None) -> str:
    """Resolve o scope_kind da spec alvo (ou do conjunto ativo), com fallback 'user_facing'."""
    active_specs = snapshot.get("active_specs") or []
    target_id = str(spec_id or "").strip()
    if target_id:
        for spec in active_specs:
            if str(spec.get("id") or "").strip() == target_id:
                return str(spec.get("scope_kind") or "").strip().lower() or "user_facing"
    scopes = {
        str(spec.get("scope_kind") or "").strip().lower() or "user_facing"
        for spec in active_specs
        if isinstance(spec, dict)
    }
    if scopes == {FOUNDATION_SCOPE}:
        return FOUNDATION_SCOPE
    return "user_facing"


def _merge_candidate_gaps(
    existing_gaps: list[dict[str, Any]],
    incoming_gaps: list[dict[str, Any]] | None,
    default_spec_id: str | None,
) -> list[dict[str, Any]]:
    """Combina lacunas abertas atuais com novas lacunas recebidas na revisão antes da checagem matemática."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, gap in enumerate(existing_gaps):
        if not isinstance(gap, dict):
            continue
        gid = str(gap.get("id") or gap.get("gap_id") or f"__existing_{idx}").strip()
        merged[gid] = dict(gap)
        order.append(gid)
    for idx, gap in enumerate(incoming_gaps or []):
        if not isinstance(gap, dict):
            continue
        gid = str(gap.get("gap_id") or gap.get("id") or f"__incoming_{idx}").strip()
        normalized = {
            "id": gid,
            "spec_id": gap.get("spec_id", default_spec_id),
            "criterion_id": gap.get("criterion_id"),
            "vision_item_id": gap.get("vision_item_id"),
            "title": str(gap.get("title", "")).strip(),
            "detail": str(gap.get("detail", "")).strip(),
            "blocking": 1 if bool(gap.get("blocking", True)) else 0,
            "target_milestone": str(gap.get("target_milestone", "")).strip(),
            "status": str(gap.get("status", "open")).strip().lower() or "open",
        }
        if gid not in merged:
            order.append(gid)
        merged[gid] = normalized
    return [merged[gid] for gid in order]


def validate_and_record_project_review(
    *,
    workspace: str,
    spec_id: str | None,
    files_digest: str,
    reviewer_role: str,
    reviewer_conv_id: str,
    verdict: str,
    evidence: dict[str, Any] | None,
    gaps: list[dict[str, Any]] | None,
    summary: str,
) -> tuple[bool, str, dict[str, Any]]:
    """Valida evidência e portões matemáticos do projeto e grava auditoria quando o store existe."""
    core = ProjectDbCoreAdapter()
    writer = ProjectDbWriteAdapter(core)
    has_store = core.has_project_store(workspace)
    snapshot: dict[str, Any] = writer.read_gate_snapshot(workspace) if has_store else {}
    active_spec_scope = _resolve_active_spec_scope(snapshot, spec_id) if has_store else "user_facing"

    ev_ok, ev_reason = validate_spec_reviewer_evidence(
        verdict,
        reviewer_role,
        evidence,
        active_spec_scope=active_spec_scope,
    )
    if not ev_ok:
        return False, ev_reason, {}

    norm_role = str(reviewer_role or "").strip().lower()
    norm_verdict = str(verdict or "").strip().upper()
    if has_store and norm_role == "spec-reviewer" and norm_verdict == "APPROVED":
        disk_modules = {str(item["path"]) for item in scan_disk_modules(workspace)}
        combined_gaps = _merge_candidate_gaps(snapshot.get("open_gaps") or [], gaps, spec_id)
        math_ok, failures = evaluate_project_math_gates(
            active_specs=snapshot.get("active_specs") or [],
            criteria=snapshot.get("criteria") or [],
            open_gaps=combined_gaps,
            disk_modules=disk_modules,
            db_modules=set(snapshot.get("db_modules") or set()),
        )
        if not math_ok:
            detail = (
                "Aprovação de spec-reviewer bloqueada pelos portões matemáticos do projeto:\n- "
                + "\n- ".join(failures)
            )
            return False, detail, {"math_failures": failures}

    if has_store:
        audit_res = writer.record_review_audit(
            workspace,
            spec_id=spec_id,
            files_digest=files_digest,
            reviewer_role=norm_role,
            reviewer_conv_id=reviewer_conv_id,
            verdict=norm_verdict,
            evidence=evidence,
            summary=summary,
            gaps=gaps,
        )
        return True, "OK", {"project_store": True, "audit": audit_res}

    return True, "OK", {"project_store": False}


def evaluate_project_stop_gate(workspace: str) -> tuple[bool, list[str]]:
    """Avalia portões matemáticos no Stop Gate; libera workspaces sem .agents/project.db/.sql."""
    core = ProjectDbCoreAdapter()
    if not core.has_project_store(workspace):
        return True, []
    writer = ProjectDbWriteAdapter(core)
    snapshot = writer.read_gate_snapshot(workspace)
    disk_modules = {str(item["path"]) for item in scan_disk_modules(workspace)}
    return evaluate_project_math_gates(
        active_specs=snapshot.get("active_specs") or [],
        criteria=snapshot.get("criteria") or [],
        open_gaps=snapshot.get("open_gaps") or [],
        disk_modules=disk_modules,
        db_modules=set(snapshot.get("db_modules") or set()),
    )

# Role: adapter
"""Revalidação transacional completa (dentro de BEGIN IMMEDIATE) de aprovações de spec-reviewer."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from suite.policies.review_evidence_policy import FOUNDATION_SCOPE, evaluate_project_math_gates
from suite.policies.review_verification_policy import (
    check_domain_scope_cohesion,
    evaluate_verification_completeness,
    validate_spec_cohesion_limit,
)

COHESION_MARKERS = (
    "cohesion_override", "oversized_spec", "excecao_coesao", "exceção_coesão",
    "override de coesão", "override de coesao", "exceção de coesão",
    "excecao de coesao", "exceção de escopo", "excecao de escopo",
)
CUT_APPROVAL_MARKERS = (
    "cut_approved", "corte_aprovado", "simplificacao_aprovada", "simplificação_aprovada",
    "aceita corte", "aceita simplificação", "aceita simplificacao",
)


def token_in_blob(token: str, blob_lower: str) -> bool:
    tok = token.strip().lower()
    return len(tok) >= 2 and re.search(rf"(?<![a-z0-9_-]){re.escape(tok)}(?![a-z0-9_-])", blob_lower) is not None


def marker_in_blob(marker: str, blob_lower: str) -> bool:
    clean = marker.strip().lower()
    if " " in clean:
        return re.search(rf"(?<![a-z0-9_-]){re.escape(clean)}(?![a-z0-9_-])", blob_lower) is not None
    return token_in_blob(clean, blob_lower)


def matches_cohesion_override(spec_id: str, row: sqlite3.Row) -> bool:
    blob = f"{row['id']} {row['title']} {row['rationale']}".lower()
    return token_in_blob(spec_id, blob) and any(marker_in_blob(marker, blob) for marker in COHESION_MARKERS)


def gap_authorizes_target(gap: dict[str, Any] | sqlite3.Row, target_id: str, expected_spec_id: str = "") -> bool:
    crit_id = str(gap["criterion_id"] or "").strip()
    vis_id = str(gap["vision_item_id"] or "").strip()
    if crit_id:
        return crit_id == target_id
    if vis_id:
        return vis_id == target_id
    gap_spec = str(gap["spec_id"] or "").strip()
    if not gap_spec or (expected_spec_id and gap_spec != expected_spec_id):
        return False
    blob = f"{gap['id'] or ''} {gap['title'] or ''} {gap['detail'] or ''} {gap['target_milestone'] or ''}".lower()
    return token_in_blob(target_id, blob)


def decision_authorizes_cut(spec_id: str, target_id: str, row: sqlite3.Row) -> bool:
    blob = f"{row['id']} {row['title'] or ''} {row['rationale'] or ''}".lower()
    return (
        token_in_blob(spec_id, blob)
        and token_in_blob(target_id, blob)
        and any(marker_in_blob(marker, blob) for marker in CUT_APPROVAL_MARKERS)
    )


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;", (table_name,)
    ).fetchone() is not None


def _merge_open_gaps(
    db_open_gaps: list[dict[str, Any]],
    incoming_gaps: list[dict[str, Any]] | None,
    default_spec_id: str | None,
    *,
    forbid_blocking_downgrade: bool = False,
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, gap in enumerate(db_open_gaps):
        gid = str(gap.get("id") or f"__db_{idx}").strip()
        merged[gid] = dict(gap)
        order.append(gid)
    for idx, gap in enumerate(incoming_gaps or []):
        if not isinstance(gap, dict):
            raise ValueError("gaps deve ser uma lista de objetos JSON.")
        gid = str(gap.get("gap_id") or gap.get("id") or f"__in_{idx}").strip()
        new_blocking = 1 if bool(gap.get("blocking", True)) else 0
        new_status = str(gap.get("status", "open")).strip().lower() or "open"
        prev = merged.get(gid)
        if forbid_blocking_downgrade and prev is not None:
            prev_open = str(prev.get("status", "open")).strip().lower() == "open"
            prev_blk = prev.get("blocking") == 1 or prev.get("blocking") is True
            if prev_open and prev_blk and (new_blocking == 0 or new_status != "open"):
                raise ValueError(f"Aprovação não pode rebaixar ou resolver lacuna bloqueante aberta ('{gid}'); resolva via project_upsert_gap antes.")
        if gid not in merged:
            order.append(gid)
        merged[gid] = {
            "id": gid, "spec_id": gap.get("spec_id", default_spec_id), "criterion_id": gap.get("criterion_id"),
            "vision_item_id": gap.get("vision_item_id"), "title": str(gap.get("title", "")).strip(),
            "detail": str(gap.get("detail", "")).strip(), "blocking": new_blocking,
            "target_milestone": str(gap.get("target_milestone", "")).strip(), "status": new_status,
        }
    return [merged[gid] for gid in order if str(merged[gid].get("status", "")).strip().lower() == "open"]


def _load_vision_links_by_spec(conn: sqlite3.Connection, spec_ids: set[str]) -> dict[str, set[str]]:
    links: dict[str, set[str]] = {sid: set() for sid in spec_ids if sid}
    if not links or not _table_exists(conn, "spec_vision_links"):
        return links
    placeholders = ", ".join("?" for _ in links)
    for row in conn.execute(
        f"SELECT spec_id, vision_item_id FROM spec_vision_links WHERE spec_id IN ({placeholders});",
        tuple(sorted(links)),
    ).fetchall():
        sid, vid = str(row["spec_id"] or "").strip(), str(row["vision_item_id"] or "").strip()
        if sid in links and vid:
            links[sid].add(vid)
    return links


def _check_target_criteria_status(
    target_row: dict[str, Any],
    target_criteria: list[dict[str, Any]],
    open_gaps: list[dict[str, Any]],
    spec_vision_links_by_spec: dict[str, set[str]],
) -> list[str]:
    """Revalida critérios da target_spec_id mesmo que ainda não esteja com status='active'."""
    if str(target_row.get("status") or "").strip().lower() == "active":
        return []
    target_sid = str(target_row.get("id") or "").strip() or None
    _, errs = evaluate_project_math_gates(
        active_specs=[{**target_row, "status": "active"}],
        criteria=target_criteria,
        open_gaps=open_gaps,
        disk_modules=set(),
        db_modules=set(),
        spec_vision_links_by_spec=spec_vision_links_by_spec,
        target_spec_id=target_sid,
    )
    return errs


def recheck_spec_approval_tx(
    conn: sqlite3.Connection,
    target_spec_id: str | None,
    verified_rows: list[dict[str, str]] | None = None,
    incoming_gaps: list[dict[str, Any]] | None = None,
) -> None:
    """Revalida specs ativas, critérios, lacunas, visão vinculada e cortes dentro de BEGIN IMMEDIATE."""
    if not target_spec_id:
        return
    target_row = conn.execute("SELECT id, scope_kind, domain_scope, rejected_alternatives, status FROM specs WHERE id = ?;", (target_spec_id,)).fetchone()
    if target_row is None:
        raise ValueError(f"Spec '{target_spec_id}' não encontrada em specs.")
    if str(target_row["status"] or "").strip().lower() == "draft":
        raise ValueError(f"Spec '{target_spec_id}' está em rascunho ('draft') e não pode ser aprovada.")
    active_specs = [dict(r) for r in conn.execute("SELECT id, scope_kind, domain_scope, rejected_alternatives, status FROM specs WHERE status = 'active' ORDER BY id;").fetchall()]
    active_ids = {str(s["id"]).strip() for s in active_specs if str(s.get("id") or "").strip()}
    if active_ids and target_spec_id not in active_ids:
        raise ValueError(f"Spec '{target_spec_id}' não está ativa; aprove uma spec ativa.")
    all_criteria = [dict(r) for r in conn.execute("SELECT id, spec_id, status, entry_point, e2e_evidence FROM acceptance_criteria ORDER BY id;").fetchall()]
    db_open_gaps = [dict(r) for r in conn.execute("SELECT id, spec_id, criterion_id, vision_item_id, title, detail, blocking, target_milestone, status FROM reachability_gaps WHERE status = 'open';").fetchall()]
    dec_rows = conn.execute("SELECT id, title, rationale FROM decisions WHERE status = 'decided' AND approved_by_human = 1;").fetchall()
    vision_links_by_spec = _load_vision_links_by_spec(conn, active_ids | {target_spec_id})
    live_open_gaps = _merge_open_gaps(db_open_gaps, incoming_gaps, target_spec_id, forbid_blocking_downgrade=True)
    _, failures = evaluate_project_math_gates(
        active_specs=active_specs, criteria=all_criteria, open_gaps=live_open_gaps,
        disk_modules=set(), db_modules=set(), spec_vision_links_by_spec=vision_links_by_spec,
        target_spec_id=target_spec_id,
    )
    counts_by_spec: dict[str, int] = {}
    for crit in all_criteria:
        if sid := str(crit.get("spec_id") or "").strip():
            counts_by_spec[sid] = counts_by_spec.get(sid, 0) + 1
    active_overrides: set[str] = set()
    checked_ids: set[str] = set()
    scoped_active_specs = [s for s in active_specs if str(s["id"]).strip() == target_spec_id]
    domain_specs: list[dict[str, Any]] = list(scoped_active_specs)
    for spec in scoped_active_specs:
        sid = str(spec["id"]).strip()
        checked_ids.add(sid)
        has_ovr = any(matches_cohesion_override(sid, d) for d in dec_rows)
        if has_ovr:
            active_overrides.add(sid)
        failures.extend(f"Spec '{sid}': {err}" for err in validate_spec_cohesion_limit(counts_by_spec.get(sid, 0), False, has_ovr))
    if target_spec_id not in checked_ids:
        target_ovr = any(matches_cohesion_override(target_spec_id, d) for d in dec_rows)
        if target_ovr:
            active_overrides.add(target_spec_id)
        failures.extend(f"Spec '{target_spec_id}': {err}" for err in validate_spec_cohesion_limit(counts_by_spec.get(target_spec_id, 0), False, target_ovr))
        domain_specs.append(dict(target_row))
    failures.extend(check_domain_scope_cohesion(domain_specs, active_overrides))
    target_criteria = [c for c in all_criteria if str(c.get("spec_id") or "").strip() == target_spec_id]
    if str(target_row["status"] or "").strip().lower() != "active":
        use_gaps = live_open_gaps if str(target_row["scope_kind"] or "").strip().lower() == FOUNDATION_SCOPE else [g for g in live_open_gaps if not (g.get("blocking") == 1 or g.get("blocking") is True)]
        failures.extend(e for e in _check_target_criteria_status(dict(target_row), target_criteria, use_gaps, vision_links_by_spec) if not e.startswith("Lacunas abertas bloqueantes"))
    criteria_ids = {str(c["id"]).strip() for c in target_criteria if str(c.get("id") or "").strip()}
    linked_vision_ids = set(vision_links_by_spec.get(target_spec_id, set()))
    rows_norm = list(verified_rows or [])
    extra_targets = {str(r.get("target_id") or "").strip() for r in rows_norm if str(r.get("target_id") or "").strip()}
    all_targets = sorted(criteria_ids | linked_vision_ids | extra_targets)
    scoped_gaps = [g for g in live_open_gaps if str(g.get("id") or "").strip() and str(g.get("spec_id") or "").strip() in ("", target_spec_id)]
    open_gaps_by_target = {tid: {str(g["id"]).strip() for g in scoped_gaps if gap_authorizes_target(g, tid, target_spec_id)} for tid in all_targets}
    cut_decisions_by_target = {tid: {str(d["id"]).strip() for d in dec_rows if decision_authorizes_cut(target_spec_id, tid, d)} for tid in all_targets}
    failures.extend(
        evaluate_verification_completeness(
            normalized_rows=rows_norm, required_criteria_ids=criteria_ids, linked_vision_ids=linked_vision_ids,
            open_gap_targets=open_gaps_by_target, human_approved_cut_ids=cut_decisions_by_target, disk_ref_errors=[],
        )
    )
    if failures:
        raise ValueError("; ".join(dict.fromkeys(failures)))

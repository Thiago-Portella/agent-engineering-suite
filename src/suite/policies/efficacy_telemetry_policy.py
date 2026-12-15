# Role: policy
"""Política pura de cálculo determinístico de telemetria de eficácia a partir do project.db."""

from __future__ import annotations

from typing import Any

from suite.policies.memory_notes_policy import normalize_path_globs

TRACKED_REVIEWERS: tuple[str, ...] = ("spec-reviewer", "security-reviewer")
BLOCK_OUTCOMES: frozenset[str] = frozenset({"blocked", "failed", "rejected"})
LOW_FIRST_PASS_THRESHOLD: float = 0.6
MIN_SPECS_FOR_RATE_REC: int = 2
HIGH_GATE_BLOCK_THRESHOLD: int = 5
TOP_GATE_BLOCKS_LIMIT: int = 5
AUTO_LEARNED_NOTE_PREFIX: str = "auto-reject-"
STATIC_AND_RIGOR_RULE_CODES: frozenset[str] = frozenset(
    {
        "code_hygiene_u7_ast",
        "static_analysis_failed",
        "smoke_failed",
        "mutants_survived",
        "diff_coverage_low",
        "untested_new_module",
    }
)


def _safe_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("+", "-")):
            return int(text) if text[1:].isdigit() else 0
        return int(text) if text.isdigit() else 0
    return 0


def _summarize_reviews(
    review_rows: list[dict[str, Any]],
) -> tuple[int, dict[str, float | None], dict[str, int], float]:
    normalized: list[tuple[str, int, str, str, str]] = []
    for row in review_rows:
        spec_id = _safe_text(row.get("spec_id"))
        if not spec_id:
            continue
        role = _safe_text(row.get("reviewer_role")).lower()
        verdict = _safe_text(row.get("verdict")).upper()
        created_at = _safe_text(row.get("created_at"))
        row_id = _safe_int(row.get("id"))
        normalized.append((created_at, row_id, spec_id, role, verdict))

    normalized.sort(key=lambda item: (item[0], item[1]))

    spec_role_counts: dict[str, dict[str, int]] = {}
    first_verdict_by_spec_role: dict[tuple[str, str], str] = {}
    for _, _, spec_id, role, verdict in normalized:
        role_counts = spec_role_counts.setdefault(spec_id, {})
        role_counts[role] = role_counts.get(role, 0) + 1
        key = (spec_id, role)
        if key not in first_verdict_by_spec_role:
            first_verdict_by_spec_role[key] = verdict

    specs_audited = len(spec_role_counts)
    first_pass_rates: dict[str, float | None] = {}
    role_spec_counts: dict[str, int] = {}
    for role in TRACKED_REVIEWERS:
        verdicts = [v for (_, r), v in first_verdict_by_spec_role.items() if r == role]
        total = len(verdicts)
        role_spec_counts[role] = total
        if total == 0:
            first_pass_rates[role] = None
        else:
            approved = sum(1 for v in verdicts if v == "APPROVED")
            first_pass_rates[role] = round(approved / total, 4)

    if specs_audited == 0:
        avg_rounds = 0.0
    else:
        total_rounds = sum(max(counts.values()) for counts in spec_role_counts.values())
        avg_rounds = round(total_rounds / specs_audited, 2)
    return specs_audited, first_pass_rates, role_spec_counts, avg_rounds


def _summarize_blocking_gaps(gap_rows: list[dict[str, Any]]) -> dict[str, int]:
    open_count = 0
    resolved_count = 0
    for row in gap_rows:
        if not bool(row.get("blocking")):
            continue
        status = _safe_text(row.get("status")).lower()
        if status == "open":
            open_count += 1
        elif status == "resolved":
            resolved_count += 1
    return {"open": open_count, "resolved": resolved_count}


def _summarize_top_gate_blocks(gate_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    totals: dict[tuple[str, str], int] = {}
    for row in gate_rows:
        outcome = _safe_text(row.get("outcome")).lower()
        if outcome not in BLOCK_OUTCOMES:
            continue
        hits = _safe_int(row.get("hit_count"))
        if hits <= 0:
            continue
        stage = _safe_text(row.get("gate_stage"))
        rule_code = _safe_text(row.get("rule_code"))
        key = (stage, rule_code)
        totals[key] = totals.get(key, 0) + hits
    ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0][0], item[0][1]))
    return [
        {"gate_stage": stage, "rule_code": rule_code, "hit_count": hits}
        for (stage, rule_code), hits in ordered[:TOP_GATE_BLOCKS_LIMIT]
    ]


def _build_recommendations(
    first_pass_rates: dict[str, float | None],
    role_spec_counts: dict[str, int],
    top_gate_blocks: list[dict[str, Any]],
    blocking_gaps: dict[str, int],
) -> list[str]:
    recommendations: list[str] = []
    for role in TRACKED_REVIEWERS:
        rate = first_pass_rates[role]
        if rate is not None and role_spec_counts[role] >= MIN_SPECS_FOR_RATE_REC and rate < LOW_FIRST_PASS_THRESHOLD:
            recommendations.append(
                f"Taxa de aprovação em 1ª passada de '{role}' está em {rate:.0%} (< 60%); "
                "reforce checklist pré-revisão e critérios E2E antes da auditoria."
            )
    if top_gate_blocks and top_gate_blocks[0]["hit_count"] >= HIGH_GATE_BLOCK_THRESHOLD:
        top = top_gate_blocks[0]
        recommendations.append(
            f"Regra '{top['rule_code']}' em {top['gate_stage']} acumulou {top['hit_count']} bloqueios; "
            "registre pitfall em knowledge_notes ou ajuste o fluxo de implementação."
        )
    if blocking_gaps["open"] > 0:
        recommendations.append(
            f"Existem {blocking_gaps['open']} lacuna(s) bloqueante(s) aberta(s) em reachability_gaps; "
            "resolva ou planeje entrega antes do próximo marco."
        )
    return recommendations


def _summarize_automation_metrics(
    note_rows: list[dict[str, Any]] | None,
    gate_rows: list[dict[str, Any]],
    auto_checkpoints_count: int | None,
) -> dict[str, int]:
    auto_learned_notes = 0
    scoped_jit_notes = 0
    for row in note_rows or []:
        if _safe_text(row.get("id")).startswith(AUTO_LEARNED_NOTE_PREFIX):
            auto_learned_notes += 1
        try:
            globs = normalize_path_globs(row.get("path_globs"))
        except ValueError:
            globs = []
        if globs:
            scoped_jit_notes += 1

    static_and_rigor_blocks = 0
    for row in gate_rows:
        outcome = _safe_text(row.get("outcome")).lower()
        if outcome not in BLOCK_OUTCOMES:
            continue
        hits = _safe_int(row.get("hit_count"))
        if hits < 1:
            continue
        if _safe_text(row.get("rule_code")) in STATIC_AND_RIGOR_RULE_CODES:
            static_and_rigor_blocks += hits

    return {
        "auto_learned_notes": auto_learned_notes,
        "scoped_jit_notes": scoped_jit_notes,
        "auto_checkpoints": max(0, _safe_int(auto_checkpoints_count)),
        "static_and_rigor_blocks": static_and_rigor_blocks,
    }


def summarize_efficacy_telemetry(
    review_rows: list[dict[str, Any]],
    gap_rows: list[dict[str, Any]],
    gate_rows: list[dict[str, Any]],
    *,
    note_rows: list[dict[str, Any]] | None = None,
    auto_checkpoints_count: int | None = None,
) -> dict[str, Any]:
    """Agrega métricas determinísticas de eficácia de governança a partir das tabelas do project.db."""
    specs_audited, first_pass_rates, role_spec_counts, avg_rounds = _summarize_reviews(review_rows)
    blocking_gaps = _summarize_blocking_gaps(gap_rows)
    top_gate_blocks = _summarize_top_gate_blocks(gate_rows)
    recommendations = _build_recommendations(first_pass_rates, role_spec_counts, top_gate_blocks, blocking_gaps)
    result: dict[str, Any] = {
        "specs_audited": specs_audited,
        "first_pass_approval_rate": first_pass_rates,
        "avg_review_rounds_per_spec": avg_rounds,
        "top_gate_blocks": top_gate_blocks,
        "blocking_gaps": blocking_gaps,
        "recommendations": recommendations,
    }
    if note_rows is not None or auto_checkpoints_count is not None:
        result["automation_metrics"] = _summarize_automation_metrics(note_rows, gate_rows, auto_checkpoints_count)
    return result

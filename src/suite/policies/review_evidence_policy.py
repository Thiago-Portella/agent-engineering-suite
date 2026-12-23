# Role: policy
"""Política pura de evidência para spec-reviewer e portões matemáticos do projeto."""

import json
from typing import Any

GENERIC_PLACEHOLDERS = frozenset(
    {
        "ok", "n/a", "na", "none", "null", "tudo ok", "tudo certo", "sim", "yes",
        "done", "feito", "checked", "verificado", "validado", "aprovado",
        "pass", "passed", "todo", "tbd", "placeholder", "-", "...",
    }
)

FOUNDATION_SCOPE = "foundation_scope"
NO_VISION_DOC_TOKEN = "no_vision_doc"
MIN_REACHABILITY_LEN = 10
MIN_VISION_LEN = 8
MIN_E2E_LEN = 10


def _clean_str(value: Any) -> str:
    """Extrai string limpa; retorna vazio para valores não-string."""
    return value.strip() if isinstance(value, str) else ""


def _is_placeholder(text: str) -> bool:
    """Detecta placeholders genéricos sem conteúdo factual verificável."""
    return " ".join(text.strip().lower().split()) in GENERIC_PLACEHOLDERS


def _validate_reachability(raw_value: Any) -> str | None:
    if not isinstance(raw_value, list) or not raw_value:
        return "reachability (lista não-vazia de caminhos reais >= 10 chars)"
    bad: list[str] = []
    for idx, item in enumerate(raw_value):
        text = _clean_str(item)
        if not text:
            bad.append(f"item[{idx}] vazio ou não-string")
        elif _is_placeholder(text):
            bad.append(f"item[{idx}] placeholder genérico ({text!r})")
        elif len(text) < MIN_REACHABILITY_LEN:
            bad.append(f"item[{idx}] < {MIN_REACHABILITY_LEN} chars")
    return f"reachability ({'; '.join(bad)})" if bad else None


def _validate_vision_alignment(raw_value: Any) -> str | None:
    text = _clean_str(raw_value)
    if not text:
        return f"vision_alignment (string >= {MIN_VISION_LEN} chars ou '{NO_VISION_DOC_TOKEN}')"
    if text.lower() == NO_VISION_DOC_TOKEN:
        return None
    if _is_placeholder(text):
        return f"vision_alignment (placeholder genérico rejeitado: {text!r})"
    if len(text) < MIN_VISION_LEN:
        return f"vision_alignment (< {MIN_VISION_LEN} chars)"
    return None


def _validate_e2e_evidence(raw_value: Any, active_spec_scope: str) -> str | None:
    text = _clean_str(raw_value)
    is_foundation = _clean_str(active_spec_scope).lower() == FOUNDATION_SCOPE
    if not text:
        if is_foundation:
            return f"e2e_evidence (justificativa explícita ou '{FOUNDATION_SCOPE}')"
        return f"e2e_evidence (string >= {MIN_E2E_LEN} chars com evidência E2E real)"
    if is_foundation and text.lower() == FOUNDATION_SCOPE:
        return None
    if _is_placeholder(text):
        return f"e2e_evidence (placeholder genérico rejeitado: {text!r})"
    if len(text) < MIN_E2E_LEN:
        return f"e2e_evidence (< {MIN_E2E_LEN} chars)"
    return None


def validate_spec_reviewer_evidence(
    verdict: str,
    reviewer_role: str,
    evidence: dict[str, Any] | None,
    *,
    active_spec_scope: str = "user_facing",
) -> tuple[bool, str]:
    """Valida evidência estruturada quando `spec-reviewer` emite `APPROVED`."""
    if _clean_str(reviewer_role).lower() != "spec-reviewer" or _clean_str(verdict).upper() != "APPROVED":
        return True, "OK"

    if not isinstance(evidence, dict) or not evidence:
        return (
            False,
            "Evidência obrigatória ausente para spec-reviewer APPROVED: "
            "reachability, orphans_checked, vision_alignment, e2e_evidence.",
        )

    errors: list[str] = []
    reach_err = _validate_reachability(evidence.get("reachability"))
    if reach_err:
        errors.append(reach_err)
    if evidence.get("orphans_checked") is not True:
        errors.append("orphans_checked (deve ser estritamente True)")
    vision_err = _validate_vision_alignment(evidence.get("vision_alignment"))
    if vision_err:
        errors.append(vision_err)
    e2e_err = _validate_e2e_evidence(evidence.get("e2e_evidence"), active_spec_scope)
    if e2e_err:
        errors.append(e2e_err)

    if errors:
        return False, "Evidência inválida para spec-reviewer APPROVED: " + "; ".join(errors)
    return True, "OK"


def _parse_rejected_alternatives(raw: Any) -> tuple[list[str], str | None]:
    """Extrai alternativas rejeitadas não-vazias de lista ou string JSON, sinalizando erro de sintaxe."""
    items: Any = raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return [], None
        try:
            items = json.loads(text)
        except json.JSONDecodeError as exc:
            return [], f"JSON malformado em rejected_alternatives ({exc.msg})"
    if not isinstance(items, list):
        return [], "rejected_alternatives deve ser uma lista JSON"
    return [cleaned for item in items if (cleaned := _clean_str(item))], None


def _extract_spec_vision_links(
    spec_id: str,
    spec: dict[str, Any],
    spec_vision_links_by_spec: dict[str, set[str] | list[str]] | None,
) -> list[str]:
    """Resolve vínculos de visão (spec_vision_links) informados via mapa ou campo da spec."""
    raw = (
        spec_vision_links_by_spec.get(spec_id)
        if spec_vision_links_by_spec is not None
        else spec.get("vision_item_ids")
    )
    if not isinstance(raw, (list, set, tuple)):
        return []
    return [cleaned for item in raw if (cleaned := _clean_str(item))]


def _has_open_gap_ref(open_gaps: list[dict[str, Any]], spec_id: str, crit_id: str) -> bool:
    for gap in open_gaps:
        if crit_id and _clean_str(gap.get("criterion_id")) == crit_id:
            return True
        if spec_id and _clean_str(gap.get("spec_id")) == spec_id:
            return True
    return False


def evaluate_project_math_gates(
    *,
    active_specs: list[dict[str, Any]],
    criteria: list[dict[str, Any]],
    open_gaps: list[dict[str, Any]],
    disk_modules: set[str],
    db_modules: set[str],
    spec_vision_links_by_spec: dict[str, set[str] | list[str]] | None = None,
    target_spec_id: str | None = None,
    allow_extra_db_modules: bool = False,
) -> tuple[bool, list[str]]:
    """Avalia lacunas bloqueantes, rigor de specs ativas, critérios e sincronia de módulos."""
    failures: list[str] = []
    clean_target = _clean_str(target_spec_id)
    live_open_gaps = [
        g for g in open_gaps
        if isinstance(g, dict)
        and _clean_str(g.get("status")).lower() == "open"
        and (not clean_target or str(g.get("spec_id") or "").strip() in ("", clean_target))
    ]
    blocking_gaps = [
        g for g in live_open_gaps
        if g.get("blocking") is True or (isinstance(g.get("blocking"), int) and g.get("blocking") == 1)
    ]
    if blocking_gaps:
        ids = [_clean_str(g.get("id") or g.get("gap_id")) or f"gap#{idx}" for idx, g in enumerate(blocking_gaps)]
        failures.append(f"Lacunas abertas bloqueantes ({len(blocking_gaps)}): {', '.join(ids)}")

    active_scope_by_id: dict[str, str] = {}
    active_specs_by_id: dict[str, dict[str, Any]] = {}
    for spec in active_specs:
        if not isinstance(spec, dict) or _clean_str(spec.get("status")).lower() != "active":
            continue
        spec_id = _clean_str(spec.get("id") or spec.get("spec_id"))
        if clean_target and spec_id != clean_target:
            continue
        if spec_id:
            active_scope_by_id[spec_id] = _clean_str(spec.get("scope_kind")).lower() or "user_facing"
            active_specs_by_id[spec_id] = spec

    criteria_count_by_spec: dict[str, int] = {sid: 0 for sid in active_scope_by_id}
    for crit in criteria:
        if not isinstance(crit, dict):
            continue
        spec_id = _clean_str(crit.get("spec_id"))
        if spec_id not in active_scope_by_id:
            continue
        criteria_count_by_spec[spec_id] += 1
        crit_id = _clean_str(crit.get("id") or crit.get("criterion_id")) or "<sem_id>"
        status, scope_kind = _clean_str(crit.get("status")).lower(), active_scope_by_id[spec_id]
        entry_point, e2e_evidence = _clean_str(crit.get("entry_point")), _clean_str(crit.get("e2e_evidence"))
        if status in {"pending", "unit_only"}:
            failures.append(f"Critério '{crit_id}' (spec '{spec_id}') bloqueado em '{status}'")
        elif status == "verified_e2e":
            if not entry_point:
                failures.append(f"Critério '{crit_id}' (spec '{spec_id}') 'verified_e2e' sem entry_point")
            if not e2e_evidence:
                failures.append(f"Critério '{crit_id}' (spec '{spec_id}') 'verified_e2e' sem e2e_evidence")
        elif scope_kind == FOUNDATION_SCOPE:
            if status == "foundation_deferred":
                if not _has_open_gap_ref(live_open_gaps, spec_id, crit_id):
                    failures.append(f"Critério '{crit_id}' (spec '{spec_id}') em 'foundation_deferred' sem lacuna aberta vinculada")
            else:
                failures.append(f"Critério '{crit_id}' (spec '{spec_id}') com status inválido '{status}'")
        else:
            failures.append(f"Critério '{crit_id}' (spec '{spec_id}') exige 'verified_e2e' (atual: '{status}')")

    for spec_id, spec in active_specs_by_id.items():
        if criteria_count_by_spec.get(spec_id, 0) < 1:
            failures.append(f"Spec ativa '{spec_id}' sem critérios cadastrados em acceptance_criteria")
        rej_items, rej_err = _parse_rejected_alternatives(spec.get("rejected_alternatives"))
        if rej_err:
            failures.append(f"Spec ativa '{spec_id}': {rej_err}")
        elif not rej_items:
            failures.append(f"Spec ativa '{spec_id}' sem alternativas rejeitadas válidas em rejected_alternatives")
        if not _extract_spec_vision_links(spec_id, spec, spec_vision_links_by_spec):
            failures.append(f"Spec ativa '{spec_id}' sem vínculo de visão cadastrado em spec_vision_links")

    missing_in_db = sorted(disk_modules - db_modules)
    stale_in_db = [] if allow_extra_db_modules else sorted(db_modules - disk_modules)
    if missing_in_db:
        failures.append(f"Módulos em disco ausentes no banco ({len(missing_in_db)}): {', '.join(missing_in_db)}")
    if stale_in_db:
        failures.append(f"Módulos obsoletos no banco ({len(stale_in_db)}): {', '.join(stale_in_db)}")
    return len(failures) == 0, failures

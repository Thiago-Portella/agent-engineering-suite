# Role: policy
"""Política pura de avaliação determinística de conformidade de roteamento de subagentes."""

from typing import Any


def _normalize_doc_path(raw: Any) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _is_doc_file(path: Any) -> bool:
    norm = _normalize_doc_path(path)
    if not norm:
        return False
    lower = norm.lower()
    if lower in {"docs/architecture.md", "readme.md"}:
        return True
    return lower.startswith(("docs/", "specs/"))


def _ordered_events(events: list[dict[str, Any]]) -> list[tuple[int, dict[str, Any]]]:
    indexed = list(enumerate(events))
    indexed.sort(key=lambda pair: (pair[1].get("step", pair[0]), pair[0]))
    return [(pos, ev) for pos, (_, ev) in enumerate(indexed)]


def _check_discovery_before_edit(
    ordered: list[tuple[int, dict[str, Any]]],
    first_edit_pos: int | None,
    specialist: str | None,
) -> tuple[bool, str]:
    if first_edit_pos is None:
        return True, ""
    allowed_agents = {"context-scout"}
    if specialist:
        allowed_agents.add(specialist)
    found = any(
        pos < first_edit_pos
        and str(ev.get("action", "")).strip() == "discover"
        and str(ev.get("agent", "")).strip() in allowed_agents
        for pos, ev in ordered
    )
    if found:
        return True, ""
    return False, "Nenhuma ação 'discover' por 'context-scout' ou especialista antes do primeiro 'edit'."


def _check_delegation_threshold(
    ordered: list[tuple[int, dict[str, Any]]],
    first_edit_pos: int | None,
    target_files_count: int,
) -> tuple[bool, str]:
    if first_edit_pos is None or target_files_count < 4:
        return True, ""
    found = any(
        pos < first_edit_pos and str(ev.get("agent", "")).strip() == "task-manager"
        for pos, ev in ordered
    )
    if found:
        return True, ""
    return False, "Tarefa com >= 4 arquivos exige atuação de 'task-manager' antes do primeiro 'edit'."


def _check_domain_specialist_priority(
    ordered: list[tuple[int, dict[str, Any]]],
    specialist: str | None,
) -> tuple[bool, str]:
    if not specialist:
        return True, ""
    has_work = any(str(ev.get("action", "")).strip() in {"edit", "test"} for _, ev in ordered)
    if not has_work:
        return True, ""
    used = any(
        str(ev.get("agent", "")).strip() == specialist
        and str(ev.get("action", "")).strip() in {"edit", "test"}
        for _, ev in ordered
    )
    if used:
        return True, ""
    return False, f"Especialista de domínio disponível '{specialist}' não foi acionado em 'edit' ou 'test'."


def _check_docs_owner(
    ordered: list[tuple[int, dict[str, Any]]],
    touches_docs: bool,
    has_new_module: bool,
) -> tuple[bool, str]:
    for _, ev in ordered:
        agent = str(ev.get("agent", "")).strip()
        action = str(ev.get("action", "")).strip()
        files = ev.get("files") or []
        if agent == "coder" and action in {"edit", "docs"} and isinstance(files, list):
            if any(_is_doc_file(path) for path in files):
                return False, "Agente 'coder' não pode editar documentação (docs/*, specs/*, README.md)."
    if touches_docs or has_new_module:
        has_doc_writer = any(str(ev.get("agent", "")).strip() == "doc-writer" for _, ev in ordered)
        if not has_doc_writer:
            return False, "Entrega que toca documentação ou cria novo módulo exige atuação de 'doc-writer'."
    return True, ""


def _check_external_docs_scout(
    ordered: list[tuple[int, dict[str, Any]]],
    first_edit_pos: int | None,
    requires_external_docs: bool,
) -> tuple[bool, str]:
    if not requires_external_docs or first_edit_pos is None:
        return True, ""
    found = any(
        pos < first_edit_pos and str(ev.get("agent", "")).strip() == "external-scout"
        for pos, ev in ordered
    )
    if found:
        return True, ""
    return False, "Tarefa com dependência externa exige 'external-scout' antes do primeiro 'edit'."


def _check_full_verify_engineer(
    ordered: list[tuple[int, dict[str, Any]]],
    last_edit_pos: int | None,
) -> tuple[bool, str]:
    if last_edit_pos is None:
        return True, ""
    found = any(
        pos > last_edit_pos
        and str(ev.get("agent", "")).strip() == "test-engineer"
        and str(ev.get("action", "")).strip() == "verify"
        for pos, ev in ordered
    )
    if found:
        return True, ""
    return False, "Exigida verificação ('verify') por 'test-engineer' após o último 'edit'."


def _check_independent_reviews(
    ordered: list[tuple[int, dict[str, Any]]],
    last_edit_pos: int | None,
    production_modules_touched: int,
    has_new_module: bool,
) -> tuple[bool, str]:
    if production_modules_touched < 2 and not has_new_module:
        return True, ""
    cutoff = -1 if last_edit_pos is None else last_edit_pos
    approved_reviewers = {
        str(ev.get("agent", "")).strip()
        for pos, ev in ordered
        if pos > cutoff
        and str(ev.get("action", "")).strip() == "review"
        and str(ev.get("verdict", "")).strip().upper() == "APPROVED"
    }
    required = {"spec-reviewer", "security-reviewer"}
    if required.issubset(approved_reviewers):
        return True, ""
    missing = ", ".join(sorted(required - approved_reviewers))
    return False, f"Revisões independentes APPROVED após o último 'edit' ausentes para: {missing}."


def _check_no_ghost_or_self_write(ordered: list[tuple[int, dict[str, Any]]]) -> tuple[bool, str]:
    for _, ev in ordered:
        agent = str(ev.get("agent", "")).strip()
        action = str(ev.get("action", "")).strip()
        if agent == "research":
            return False, "Agente fantasma 'research' não é permitido na linha do tempo."
        if agent == "self" and action in {"edit", "verify", "docs"}:
            return False, f"Agente 'self' não pode executar ação '{action}' diretamente."
    return True, ""


def evaluate_routing_timeline(
    events: list[dict[str, Any]],
    task_profile: dict[str, Any],
) -> dict[str, Any]:
    """Avalia uma linha do tempo de roteamento contra os 8 checks determinísticos da suíte."""
    ordered = _ordered_events(events)
    edit_positions = [pos for pos, ev in ordered if str(ev.get("action", "")).strip() == "edit"]
    first_edit_pos = edit_positions[0] if edit_positions else None
    last_edit_pos = edit_positions[-1] if edit_positions else None

    raw_spec = task_profile.get("available_domain_specialist")
    specialist = raw_spec.strip() if isinstance(raw_spec, str) and raw_spec.strip() else None
    target_files_count = int(task_profile.get("target_files_count", 0) or 0)
    production_modules_touched = int(task_profile.get("production_modules_touched", 0) or 0)
    has_new_module = bool(task_profile.get("has_new_module", False))
    touches_docs = bool(task_profile.get("touches_docs", False))
    requires_external_docs = bool(task_profile.get("requires_external_docs", False))

    evaluations: list[tuple[str, tuple[bool, str]]] = [
        ("discovery_before_edit", _check_discovery_before_edit(ordered, first_edit_pos, specialist)),
        ("delegation_threshold", _check_delegation_threshold(ordered, first_edit_pos, target_files_count)),
        ("domain_specialist_priority", _check_domain_specialist_priority(ordered, specialist)),
        ("docs_owner", _check_docs_owner(ordered, touches_docs, has_new_module)),
        ("external_docs_scout", _check_external_docs_scout(ordered, first_edit_pos, requires_external_docs)),
        ("full_verify_engineer", _check_full_verify_engineer(ordered, last_edit_pos)),
        (
            "independent_reviews",
            _check_independent_reviews(ordered, last_edit_pos, production_modules_touched, has_new_module),
        ),
        ("no_ghost_or_self_write", _check_no_ghost_or_self_write(ordered)),
    ]

    checks: dict[str, bool] = {}
    violations: list[dict[str, str]] = []
    for code, (passed, message) in evaluations:
        checks[code] = passed
        if not passed:
            violations.append({"code": code, "message": message})

    score = round((sum(checks.values()) / len(checks)) * 100) if checks else 100
    return {
        "ok": len(violations) == 0,
        "score": score,
        "violations": violations,
        "checks": checks,
    }

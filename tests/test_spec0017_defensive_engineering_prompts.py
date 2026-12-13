# Role: adapter
"""Contratos determinísticos (Spec 0017) de Engenharia Defensiva, higiene SQLite-first e orçamentos."""

import re
from pathlib import Path

from suite.policies.markdown_link_policy import audit_prompt_budget

ROOT = Path(__file__).resolve().parent.parent
BUDGET_LIMITS = {"rules": 85, "agents": 80, "agents/orchestrator.md": 120, "skills": 120}
LEGACY_TOKENS = ("docs/ARCHITECTURE.md", "specs/", ".agents/context/", "decisions-log.md")
STRICT_SQLITE_SKILLS = (
    "skills/code-execution/SKILL.md", "skills/test-generation/SKILL.md",
    "skills/debugger/SKILL.md", "skills/security-review/SKILL.md",
)
SPEC0017_FILES = (
    "rules/AGENTS.md", "agents/coder.md", "agents/test-engineer.md", "agents/spec-reviewer.md",
    "agents/security-reviewer.md", "agents/orchestrator.md", "agents/task-manager.md",
    *STRICT_SQLITE_SKILLS, "skills/closed-loop-engineering/SKILL.md",
)

C1_GROUPS = {
    "engenharia_defensiva": ("engenharia defensiva",), "escrita_cirurgica": ("escrita cirúrgica",),
    "non_clobber": ("non-clobber",), "ground_truth": ("ground truth",),
    "cross_layer": ("cross-layer",), "fronteira": ("fronteira",),
    "fallback_destrutivo": ("fallback destrutivo",), "or_default": ("or default",),
    "lock": (r"re:\blocks?\b",), "lock_ui_rx_thread": (r"re:\bui\b", r"re:\brx\b", "thread"),
    "observabilidade_diagnostico": ("observabilidade", "diagnóstico"), "io_externo": ("i/o externo",),
    "anti_vies_teste_verde": ("teste verde", "teste antigo"), "reachability_gaps": ("reachability_gaps",),
}
C2_COMMON_GROUPS = {
    "ground_truth": ("ground truth",), "boundary_checks": ("boundary_checks",),
    "escrita_cirurgica": ("escrita cirúrgica", "non-clobber"),
    "fallback_destrutivo": ("fallback destrutivo",), "or_default": ("0 or default", "or default"),
    "if_raw_swallow": ("if raw:",),
    "observabilidade_diagnostico": ("observabilidade", "diagnóstico", "log"), "io_externo": ("i/o externo",),
}
C2_CODER_GROUPS = {
    **C2_COMMON_GROUPS,
    "chamadores_threads": ("chamador", "thread"), "lock": (r"re:\blocks?\b",),
    "fronteira_produtor_consumidor": ("produtor", "fronteira", "cross-layer"),
}
C2_SKILL_GROUPS = {
    **C2_COMMON_GROUPS,
    "fronteira_ou_lock": ("fronteira", "cross-layer", "produtor", r"re:\blocks?\b", "thread"),
}
C2_COMBINED_GROUPS = {
    "or_default": ("0 or default", "or default"), "except_magico": (r"re:\bexcept\b", "mágico", "magic"),
    "produtor_consumidor": ("produtor", "consumidor"),
    "observabilidade_diagnostico": ("observabilidade", "log", "diagnóstico"),
    "swallow_silencioso": ("silenciando", "mascarando", "silencioso"),
}
C3_GROUPS = {
    "cross_layer": ("cross-layer",), "non_clobber": ("non-clobber",),
    "timeout_ou_clock": ("timeout", "clock"), "payload_parcial": ("parcial",), "payload_vazio": ("vazio",),
    "ruido": ("ruído",), "concorrencia": ("concorrência",),
    "borda_zero": (r"re:(?:\b0\b|0/)",), "borda_false": (r"re:\bfalse\b",), "borda_none": (r"re:\bnone\b",),
    "borda_nan": (r"re:\bnan\b",), "borda_inf": (r"re:(?:±inf|\binf\b)",),
    "anti_vies_teste_verde": ("teste verde", "teste antigo", "legado"),
}
C4_SPEC_GROUPS = {
    "outro_lado": ("outro lado",), "fronteira_produtor_consumidor": ("fronteira", "produtor", "consumidor"),
    "rotulos": ("rótulos",), "tamanhos": ("tamanhos",), "modos": ("modos",),
    "ground_truth": ("ground truth",), "sobrescritas_amplas": ("sobrescritas amplas",),
}
C4_SEC_GROUPS = {
    "lock": (r"re:\blocks?\b",), "ui_rx_thread": (r"re:\bui\b", r"re:\brx\b", "thread"),
    "cross_runtime": ("cross-runtime",), "fallback": ("fallback", "or default"),
    "silencioso_destrutivo": ("silencios", "destrutiv", r"re:\bcatch\b"), "polyglot": ("polyglot",),
    "observabilidade_diagnostico": ("observabilidade", "diagnóstic"), "io_externo": ("i/o externo",),
}
C5_ORCH_GROUPS = {
    "revisao_cega": ("revisão cega", "invocação cega"), "entrega_macro": (r"re:\bmacro\b",),
    "reachability_gaps": ("reachability_gaps",), "knowledge_notes": ("knowledge_notes",),
    "decided": ("**decided**",), "approved_by_human": ("approved_by_human=true",),
    "silo_ou_escalonamento": (r"re:\bsilo\b", "escalon"),
}
C5_TM_GROUPS = {
    "fronteira_cross_layer": ("fronteira", "cross-layer"), "non_clobber": ("non-clobber",),
    "missing_information": ("missing information",), "ground_truth": ("ground truth",),
}
C5_DBG_GROUPS = {
    "project_db": (".agents/project.db",), "ground_truth": ("ground truth",),
    "reachability_gaps": ("reachability_gaps",), "anti_vies_teste_verde": ("teste verde", "teste antigo", "anti-viés"),
}
C5_CLE_GROUPS = {
    **C5_DBG_GROUPS,
    "revisao_cega": ("revisão cega", "invocação cega"), "entrega_macro": ("entrega macro",),
    "decided": ("**decided**",), "silo": (r"re:\bsilo\b",), "escalonamento": ("escalon",),
    "approved_by_human": ("approved_by_human=true",),
}


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _body(text: str) -> str:
    return text.split("---", 2)[2] if text.startswith("---") and text.count("---") >= 2 else text


def _extract_section(text: str, heading_prefix: str) -> str:
    m = re.search(rf"(?im)^{re.escape(heading_prefix)}[^\r\n]*\r?\n(.*?)(?=\r?\n##\s|\Z)", _body(text), re.DOTALL)
    return m.group(0) if m else ""


def _has_token(low: str, tok: str) -> bool:
    return bool(re.search(tok[3:], low)) if tok.startswith("re:") else (tok in low)


def _missing(text: str, groups: dict[str, tuple[str, ...]], prefix: str) -> list[str]:
    low = _body(text).lower()
    return [f"{prefix}:{k}" for k, alts in groups.items() if not any(_has_token(low, t) for t in alts)]


def _check_c1_rules(text: str) -> list[str]:
    return _missing(_extract_section(text, "## 8. Engenharia Defensiva"), C1_GROUPS, "rules/AGENTS.md")


def _check_c2_coder_and_skill(coder_text: str, skill_text: str) -> list[str]:
    return (
        _missing(coder_text, C2_CODER_GROUPS, "agents/coder.md")
        + _missing(skill_text, C2_SKILL_GROUPS, "skills/code-execution/SKILL.md")
        + _missing(f"{_body(coder_text)}\n{_body(skill_text)}", C2_COMBINED_GROUPS, "c2_combined")
    )


def _check_c3_test_engineer_and_skill(agent_text: str, skill_text: str) -> list[str]:
    return _missing(agent_text, C3_GROUPS, "agents/test-engineer.md") + _missing(skill_text, C3_GROUPS, "skills/test-generation/SKILL.md")


def _check_c4_reviewers_and_skill(spec_rev: str, sec_rev: str, sec_skill: str) -> list[str]:
    return (
        _missing(spec_rev, C4_SPEC_GROUPS, "agents/spec-reviewer.md")
        + _missing(sec_rev, C4_SEC_GROUPS, "agents/security-reviewer.md")
        + _missing(sec_skill, C4_SEC_GROUPS, "skills/security-review/SKILL.md")
    )


def _check_c5_coordination_and_skills(orch: str, tm: str, dbg_skill: str, cle_skill: str) -> list[str]:
    return (
        _missing(orch, C5_ORCH_GROUPS, "agents/orchestrator.md")
        + _missing(tm, C5_TM_GROUPS, "agents/task-manager.md")
        + _missing(dbg_skill, C5_DBG_GROUPS, "skills/debugger/SKILL.md")
        + _missing(cle_skill, C5_CLE_GROUPS, "skills/closed-loop-engineering/SKILL.md")
    )


def _check_c6_legacy_hygiene(strict_skills: dict[str, str], closed_loop_text: str) -> list[str]:
    errs = [f"{p}:legacy:{t}" for p, c in sorted(strict_skills.items()) for t in LEGACY_TOKENS if t in c]
    for line_no, line in enumerate(closed_loop_text.splitlines(), start=1):
        if "aposentando" not in line.lower():
            errs.extend(f"skills/closed-loop-engineering/SKILL.md:L{line_no}:legacy:{t}" for t in LEGACY_TOKENS if t in line)
    return errs


def test_spec0017_c1_rules_defensive_engineering_contract() -> None:
    assert _check_c1_rules("") != []
    old_only = "## 3. Papeis\nfronteira zero I/O\n## 4. Gate\nreachability_gaps\n## 8. Engenharia Defensiva\nGround Truth lock UI\n## 9. Extra\nfronteira I/O externo reachability_gaps"
    miss_s8 = _check_c1_rules(old_only)
    assert {"rules/AGENTS.md:fronteira", "rules/AGENTS.md:io_externo", "rules/AGENTS.md:reachability_gaps", "rules/AGENTS.md:escrita_cirurgica", "rules/AGENTS.md:fallback_destrutivo"} <= set(miss_s8)
    assert "rules/AGENTS.md:lock_ui_rx_thread" in _check_c1_rules("## 8. Engenharia Defensiva\nsuíte construir incluir lock")
    violations = _check_c1_rules(_read("rules/AGENTS.md"))
    assert violations == [], f"0017-c1 ausente em rules/AGENTS.md: {violations}"


def test_spec0017_c2_coder_and_code_execution_contract() -> None:
    neg = _check_c2_coder_and_skill("coder zero I/O sem contrato", "skill escrita cirúrgica non-clobber apenas")
    assert {"agents/coder.md:boundary_checks", "agents/coder.md:io_externo", "agents/coder.md:observabilidade_diagnostico", "agents/coder.md:if_raw_swallow"} <= set(neg)
    assert {"skills/code-execution/SKILL.md:ground_truth", "skills/code-execution/SKILL.md:fallback_destrutivo", "skills/code-execution/SKILL.md:or_default", "skills/code-execution/SKILL.md:if_raw_swallow"} <= set(neg)
    violations = _check_c2_coder_and_skill(_read("agents/coder.md"), _read("skills/code-execution/SKILL.md"))
    assert violations == [], f"0017-c2 ausente em coder/code-execution: {violations}"


def test_spec0017_c3_test_engineer_and_test_generation_contract() -> None:
    neg = _check_c3_test_engineer_and_skill("---\nmainAgent: false\n---\ncross-layer 0 NaN apenas", "cross-layer non-clobber 0 False NaN")
    assert {"agents/test-engineer.md:non_clobber", "agents/test-engineer.md:borda_false"} <= set(neg)
    assert {"agents/test-engineer.md:ruido", "agents/test-engineer.md:concorrencia", "agents/test-engineer.md:borda_none", "agents/test-engineer.md:borda_inf"} <= set(neg)
    assert {"skills/test-generation/SKILL.md:anti_vies_teste_verde", "skills/test-generation/SKILL.md:ruido", "skills/test-generation/SKILL.md:concorrencia", "skills/test-generation/SKILL.md:borda_none", "skills/test-generation/SKILL.md:borda_inf"} <= set(neg)
    violations = _check_c3_test_engineer_and_skill(_read("agents/test-engineer.md"), _read("skills/test-generation/SKILL.md"))
    assert violations == [], f"0017-c3 ausente em test-engineer/test-generation: {violations}"


def test_spec0017_c4_reviewers_and_security_review_contract() -> None:
    neg = _check_c4_reviewers_and_skill("Ground Truth apenas", "segurança catch {} silencioso", "silencioso apenas")
    assert {"agents/spec-reviewer.md:outro_lado", "agents/spec-reviewer.md:rotulos", "agents/spec-reviewer.md:tamanhos", "agents/spec-reviewer.md:modos", "agents/spec-reviewer.md:sobrescritas_amplas"} <= set(neg)
    assert {"agents/security-reviewer.md:lock", "agents/security-reviewer.md:polyglot", "agents/security-reviewer.md:cross_runtime", "agents/security-reviewer.md:io_externo"} <= set(neg)
    assert {"skills/security-review/SKILL.md:fallback", "skills/security-review/SKILL.md:polyglot", "skills/security-review/SKILL.md:cross_runtime", "skills/security-review/SKILL.md:io_externo"} <= set(neg)
    violations = _check_c4_reviewers_and_skill(_read("agents/spec-reviewer.md"), _read("agents/security-reviewer.md"), _read("skills/security-review/SKILL.md"))
    assert violations == [], f"0017-c4 ausente em revisores/security-review: {violations}"


def test_spec0017_c5_orchestrator_task_manager_and_skills_contract() -> None:
    neg = _check_c5_coordination_and_skills("revisão cega", "Missing Information", "", ".agents/project.db ground truth teste verde")
    assert "agents/orchestrator.md:entrega_macro" in neg
    assert "agents/task-manager.md:non_clobber" in neg
    assert "skills/debugger/SKILL.md:ground_truth" in neg
    assert {"skills/closed-loop-engineering/SKILL.md:reachability_gaps", "skills/closed-loop-engineering/SKILL.md:revisao_cega", "skills/closed-loop-engineering/SKILL.md:entrega_macro", "skills/closed-loop-engineering/SKILL.md:decided", "skills/closed-loop-engineering/SKILL.md:silo", "skills/closed-loop-engineering/SKILL.md:approved_by_human"} <= set(neg)
    violations = _check_c5_coordination_and_skills(
        _read("agents/orchestrator.md"), _read("agents/task-manager.md"),
        _read("skills/debugger/SKILL.md"), _read("skills/closed-loop-engineering/SKILL.md"),
    )
    assert violations == [], f"0017-c5 ausente em orquestração/skills: {violations}"


def test_spec0017_c6_sqlite_first_legacy_hygiene() -> None:
    cle_ok = "README único (aposentando specs/, docs/ARCHITECTURE.md, .agents/context/*.md)."
    cle_bad = f"{cle_ok}\nConsulte specs/ e decisions-log.md."
    assert _check_c6_legacy_hygiene({"skills/x/SKILL.md": "use .agents/project.db"}, cle_ok) == []
    assert _check_c6_legacy_hygiene({"skills/x/SKILL.md": "leia docs/ARCHITECTURE.md"}, cle_bad) == [
        "skills/x/SKILL.md:legacy:docs/ARCHITECTURE.md",
        "skills/closed-loop-engineering/SKILL.md:L2:legacy:specs/",
        "skills/closed-loop-engineering/SKILL.md:L2:legacy:decisions-log.md",
    ]
    violations = _check_c6_legacy_hygiene({r: _read(r) for r in STRICT_SQLITE_SKILLS}, _read("skills/closed-loop-engineering/SKILL.md"))
    assert violations == [], f"0017-c6 referências legadas proibidas encontradas: {violations}"


def test_spec0017_prompt_line_budgets_and_exact_boundaries() -> None:
    exact_ok = audit_prompt_budget(
        {"rules/AGENTS.md": "x\n" * 85, "agents/orchestrator.md": "x\n" * 120, "agents/coder.md": "x\n" * 80, "skills/code-execution/SKILL.md": "x\n" * 120},
        BUDGET_LIMITS,
    )
    exact_over = audit_prompt_budget(
        {"rules/AGENTS.md": "x\n" * 86, "agents/orchestrator.md": "x\n" * 121, "agents/coder.md": "x\n" * 81, "skills/code-execution/SKILL.md": "x\n" * 121},
        BUDGET_LIMITS,
    )
    assert exact_ok["ok"] is True and exact_ok["violations"] == []
    assert exact_over["ok"] is False and len(exact_over["violations"]) == 4
    real_report = audit_prompt_budget({rel: _read(rel) for rel in SPEC0017_FILES}, BUDGET_LIMITS)
    assert real_report["ok"] is True, f"Orçamento de linhas violado: {real_report['violations']}"

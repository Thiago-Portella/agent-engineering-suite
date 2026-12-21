# Role: adapter
"""Contratos determinísticos da Spec 0037 (c0037-03 e c0037-04): protocolos forenses em 4 skills e 4 agentes."""

from __future__ import annotations

import re
from pathlib import Path

from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.services.task_workspace_service import audit_markdown_links

ROOT = Path(__file__).resolve().parent.parent

SKILL_SECURITY_REVIEW_GROUPS: dict[str, tuple[str, ...]] = {
    "cross_phase": ("cross-phase",),
    "fora_do_diff": ("fora do diff", "fora do `git diff`"),
    "code_intel": ("code_intel",),
    "contratos_dto_schema_enum": ("dto", "schema", "enum"),
    "produtores_consumidores": ("produtores",),
    "consumidores": ("consumidores",),
    "paridade_irmaos": ("paridade",),
    "irmaos": ("irmãos",),
    "exemplos_irmaos": ("query_*_in_bbox", "wgs84"),
    "ordem_join_streaming": ("ordem de", "join"),
    "streaming": ("streaming",),
    "tabela_gigante_ram": ("tabela gigante", "materializar"),
}

SKILL_TEST_GENERATION_GROUPS: dict[str, tuple[str, ...]] = {
    "service_replay": ("service-replay",),
    "policy_service_real": ("policy",),
    "service_real": ("service` real", "service real"),
    "sem_stub_lambda": ("lambda", "stub"),
    "nan_inf": ("nan",),
    "inf": ("±inf",),
    "unicode_nfd_nfc": ("nfd",),
    "unicode_nfc": ("nfc",),
    "bordas_wgs84": ("±90°", "±180°"),
    "borda_azimute": ("359.7°",),
    "plural_012": ("0/1/2",),
    "cache_2x": ("2 chamadas sequenciais", "2x"),
    "parametro_relaxado": ("parâmetro relaxado",),
    "streaming": ("streaming",),
    "competidores_espaciais": ("competidores espaciais",),
    "ui_privado_on": ("._on_*",),
    "ui_show": ("show()",),
    "ui_find_focus": ("findfocus()",),
    "ui_transicao_1_0": ("1->0",),
    "screen_readers_mcp": ("screen-readers-mcp",),
}

SKILL_CLOSED_LOOP_GROUPS: dict[str, tuple[str, ...]] = {
    "cross_phase": ("cross-phase",),
    "fora_do_diff": ("fora do diff",),
    "code_intel": ("code_intel",),
    "paridade": ("paridade",),
    "irmaos": ("irmãos",),
    "audit_fanout": ("audit_fanout.py",),
    "checklist": ("checklist",),
    "model_inherit": ('model="inherit"',),
    "forense_entre_fases": ("forense",),
}

SKILL_CONTEXT_DISCOVERY_GROUPS: dict[str, tuple[str, ...]] = {
    "audit_fanout_path": ("skills/context-discovery/scripts/audit_fanout.py",),
    "audit_fanout_link": ("./scripts/audit_fanout.py",),
    "checklist": ("checklist",),
    "model_inherit": ('model="inherit"',),
    "forense_multi_dominio": ("multi-domínio",),
    "particoes_resumo": ("clean_partitions",),
    "particoes_falha": ("failed_partitions",),
}

AGENT_SPEC_REVIEWER_GROUPS: dict[str, tuple[str, ...]] = {
    "cross_phase": ("cross-phase",),
    "fora_do_diff": ("fora do diff", "fora do `git diff`"),
    "code_intel": ("code_intel",),
    "dto_schema_enum": ("dto/schema/enum", "dto"),
    "produtores_consumidores": ("produtores↔consumidores",),
    "paridade": ("paridade",),
    "irmaos": ("métodos irmãos",),
}

AGENT_SECURITY_REVIEWER_GROUPS: dict[str, tuple[str, ...]] = {
    "cross_phase": ("cross-phase",),
    "fora_do_diff": ("fora do diff",),
    "code_intel": ("code_intel",),
    "paridade_clamping": ("clamping",),
    "nan_inf": ("`nan`/`±inf`", "nan"),
    "nfd": ("nfd",),
    "wgs84": ("wgs84",),
    "irmaos": ("irmãos",),
    "cache_multi_exec": ("cache multi-execução",),
    "ram_join_streaming": ("pico de ram",),
    "ordem_join_streaming": ("ordem de join",),
    "streaming": ("streaming",),
}

AGENT_TEST_ENGINEER_GROUPS: dict[str, tuple[str, ...]] = {
    "service_replay": ("service-replay",),
    "policy": ("`policy`",),
    "service_real": ("`service` real",),
    "nan_inf": ("`nan`/`±inf`",),
    "nfd": ("nfd",),
    "bordas": ("bordas",),
    "cache_2x": ("2x", "2 chamadas"),
    "ui_on_privado": ("._on_*",),
    "ui_show": ("show()",),
    "ui_find_focus": ("findfocus()",),
    "ui_1_0": ("1->0",),
}

AGENT_CODER_GROUPS: dict[str, tuple[str, ...]] = {
    "paridade": ("paridade",),
    "irmaos": ("métodos irmãos",),
    "math_isfinite": ("math.isfinite",),
    "clamp_max_zero": ("max(0.0, x)",),
    "nfc": ("`nfc`",),
    "buscas_regex": ("buscas/regex",),
    "invalida_ui_foco": ("invalide estado",),
    "foco_ui": (r"re:\bui\b",),
}


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _body(text: str) -> str:
    return text.split("---", 2)[2] if text.startswith("---") and text.count("---") >= 2 else text


def _has_token(low: str, tok: str) -> bool:
    return bool(re.search(tok[3:], low)) if tok.startswith("re:") else (tok in low)


def _missing(text: str, groups: dict[str, tuple[str, ...]], prefix: str) -> list[str]:
    low = _body(text).lower()
    return [f"{prefix}:{key}" for key, alts in groups.items() if not any(_has_token(low, tok) for tok in alts)]


def test_c0037_03_skills_forensic_protocols_and_invariants() -> None:
    # Provas negativas: conteúdo raso deve ser rejeitado pelos validadores contratuais.
    assert {
        "skills/security-review/SKILL.md:cross_phase",
        "skills/security-review/SKILL.md:code_intel",
        "skills/security-review/SKILL.md:streaming",
    } <= set(_missing("revisão simples sem protocolo", SKILL_SECURITY_REVIEW_GROUPS, "skills/security-review/SKILL.md"))
    assert {
        "skills/test-generation/SKILL.md:service_replay",
        "skills/test-generation/SKILL.md:ui_show",
        "skills/test-generation/SKILL.md:cache_2x",
    } <= set(_missing("testes unitários básicos", SKILL_TEST_GENERATION_GROUPS, "skills/test-generation/SKILL.md"))
    assert {
        "skills/closed-loop-engineering/SKILL.md:audit_fanout",
        "skills/closed-loop-engineering/SKILL.md:model_inherit",
    } <= set(_missing("loop fechado básico", SKILL_CLOSED_LOOP_GROUPS, "skills/closed-loop-engineering/SKILL.md"))
    assert {
        "skills/context-discovery/SKILL.md:audit_fanout_path",
        "skills/context-discovery/SKILL.md:checklist",
    } <= set(_missing("descoberta básica", SKILL_CONTEXT_DISCOVERY_GROUPS, "skills/context-discovery/SKILL.md"))

    checks = (
        ("skills/security-review/SKILL.md", SKILL_SECURITY_REVIEW_GROUPS),
        ("skills/test-generation/SKILL.md", SKILL_TEST_GENERATION_GROUPS),
        ("skills/closed-loop-engineering/SKILL.md", SKILL_CLOSED_LOOP_GROUPS),
        ("skills/context-discovery/SKILL.md", SKILL_CONTEXT_DISCOVERY_GROUPS),
    )
    for rel_path, groups in checks:
        content = _read(rel_path)
        assert len(content.splitlines()) <= 120, f"{rel_path} excedeu teto de 120 linhas"
        violations = _missing(content, groups, rel_path)
        assert violations == [], f"Contrato c0037-03 ausente em {rel_path}: {violations}"

    # Paridade cross-layer: script referenciado em context-discovery e closed-loop existe no disco.
    assert (ROOT / "skills" / "context-discovery" / "scripts" / "audit_fanout.py").is_file()


def test_c0037_04_agent_prompts_cross_phase_and_ui_invariants() -> None:
    # Provas negativas: prompts mínimos sem diretrizes forenses devem falhar.
    assert {
        "agents/spec-reviewer.md:cross_phase",
        "agents/spec-reviewer.md:irmaos",
    } <= set(_missing("spec reviewer mínimo", AGENT_SPEC_REVIEWER_GROUPS, "agents/spec-reviewer.md"))
    assert {
        "agents/security-reviewer.md:cache_multi_exec",
        "agents/security-reviewer.md:streaming",
    } <= set(_missing("security reviewer mínimo", AGENT_SECURITY_REVIEWER_GROUPS, "agents/security-reviewer.md"))
    assert {
        "agents/test-engineer.md:service_replay",
        "agents/test-engineer.md:ui_find_focus",
    } <= set(_missing("test engineer mínimo", AGENT_TEST_ENGINEER_GROUPS, "agents/test-engineer.md"))
    assert {
        "agents/coder.md:math_isfinite",
        "agents/coder.md:clamp_max_zero",
    } <= set(_missing("coder mínimo", AGENT_CODER_GROUPS, "agents/coder.md"))

    checks = (
        ("agents/spec-reviewer.md", AGENT_SPEC_REVIEWER_GROUPS),
        ("agents/security-reviewer.md", AGENT_SECURITY_REVIEWER_GROUPS),
        ("agents/test-engineer.md", AGENT_TEST_ENGINEER_GROUPS),
        ("agents/coder.md", AGENT_CODER_GROUPS),
    )
    for rel_path, groups in checks:
        content = _read(rel_path)
        assert len(content.splitlines()) <= 80, f"{rel_path} excedeu teto de 80 linhas"
        violations = _missing(content, groups, rel_path)
        assert violations == [], f"Contrato c0037-04 ausente em {rel_path}: {violations}"


def test_spec0037_prompt_budgets_orchestrator_ceiling_and_markdown_links() -> None:
    orch_path = ROOT / "agents" / "orchestrator.md"
    orch_raw = orch_path.read_bytes()
    orch_text = orch_raw.decode("utf-8")
    assert len(orch_text.splitlines()) <= 120
    assert len(orch_raw) <= 9216, f"agents/orchestrator.md excedeu 9216B raw: {len(orch_raw)}B"
    assert len(orch_text.encode("utf-8")) <= 9216

    agent_paths = sorted((ROOT / "agents").glob("*.md"))
    skill_paths = sorted((ROOT / "skills").glob("*/SKILL.md"))
    assert len(agent_paths) == 10
    assert len(skill_paths) == 15

    raw_agents_total = sum(len(path.read_bytes()) for path in agent_paths)
    utf8_agents_total = sum(len(path.read_text(encoding="utf-8").encode("utf-8")) for path in agent_paths)
    assert raw_agents_total <= 38000, f"Soma raw dos 10 agentes excedeu 38000B: {raw_agents_total}B"
    assert utf8_agents_total <= 38000, f"Soma UTF-8 dos 10 agentes excedeu 38000B: {utf8_agents_total}B"

    for skill_path in skill_paths:
        assert len(skill_path.read_text(encoding="utf-8").splitlines()) <= 120, (
            f"{skill_path.relative_to(ROOT).as_posix()} excedeu 120 linhas"
        )

    prompt_files: dict[str, str] = {"rules/AGENTS.md": _read("rules/AGENTS.md")}
    for path in (*agent_paths, *skill_paths):
        prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")

    budget = audit_prompt_budget(
        prompt_files,
        {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
        max_bytes_map={"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216},
        max_category_total_bytes_map={"agents": 38000},
    )
    assert budget["ok"] is True, f"Violações de orçamento de prompts: {budget['violations']}"
    assert budget["violations"] == []
    assert budget["category_bytes"]["agents"] <= 38000

    links_report = audit_markdown_links(str(ROOT))
    assert links_report["ok"] is True, f"Links Markdown quebrados: {links_report['broken_links']}"
    assert links_report["broken_links"] == []

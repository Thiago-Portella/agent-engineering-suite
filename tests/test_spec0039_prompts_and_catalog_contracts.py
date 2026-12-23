# Role: adapter
"""Contratos determinísticos da Spec 0039 (c0039-06): Sub-Orchestrator, anti-funil, spec_wave, 15 tabelas e orçamento."""

from __future__ import annotations

import re
from pathlib import Path

from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.project_schema_ddl import DUMP_TABLE_ORDER, PROJECT_DB_USER_VERSION
from suite.services.task_workspace_service import audit_markdown_links

ROOT = Path(__file__).resolve().parent.parent

RELATIVE_SUITE_CLI_CMD_RE = re.compile(
    r"(?i)(?<![/$\\A-Za-z0-9_.\}>])(?:\.[/\\])?bin[/\\]suite-cli(?:\.cmd)?\s+[a-z][a-z0-9_-]*"
)

ORCHESTRATOR_SPEC0039_GROUPS: dict[str, tuple[str, ...]] = {
    "spec_wave_script": ("skills/parallel-execution/scripts/spec_wave.py",),
    "max_parallel_specs": ("max_parallel_specs",),
    "parallel_default_2": ("padrão `2`", "default `2`", "2"),
    "parallel_cap_3": ("teto `3`", "teto rígido `3`", "3"),
    "sub_orchestrator": ("sub-orchestrator",),
    "worktree_branch": ("feat/<spec_id>",),
    "max_depth": ("max_depth=1",),
    "topo_integration": ("integração no topo",),
    "project_sql_sync": (".agents/project.sql",),
    "wiring": ("wiring",),
    "conflito": ("conflito",),
    "no_git_push": ("git push",),
}

PARALLEL_SKILL_GROUPS: dict[str, tuple[str, ...]] = {
    "anti_funil": ("anti-funil",),
    "wave1_contracts": ("onda 1",),
    "role_value": ("`value`",),
    "role_port": ("`port`",),
    "wave2_width": ("onda 2",),
    "spec_wave": ("skills/parallel-execution/scripts/spec_wave.py",),
    "max_parallel_specs": ("max_parallel_specs",),
    "spec_dependencies": ("spec_dependencies",),
    "feat_branch": ("feat/<spec_id>",),
    "central_project_db": (".agents/project.db",),
    "no_sql_conflict": (".agents/project.sql",),
    "max_depth": ("max_depth=1",),
    "two_level_integration": ("2 níveis", "dois níveis"),
}

TASK_BREAKDOWN_GROUPS: dict[str, tuple[str, ...]] = {
    "anti_funil": ("anti-funil",),
    "role_value": ("`value`",),
    "role_port": ("`port`",),
    "depends_on_specs": ("depends_on_specs",),
    "spec_dependencies": ("spec_dependencies",),
    "spec_wave": ("spec_wave.py",),
}

SMART_COMMIT_GROUPS: dict[str, tuple[str, ...]] = {
    "feat_branch": ("feat/<spec_id>",),
    "worktree_ensure": ("worktree_ensure",),
    "spec_id_param": ("spec_id",),
    "central_db": (".agents/project.db",),
    "no_sql_rewrite": (".agents/project.sql",),
    "topo_merge": ("topo",),
    "git_push_confirm": ("git push",),
}

TABLES_15_AND_WAVE_GROUPS: dict[str, tuple[str, ...]] = {
    "fifteen_tables": ("15 tabelas canônicas",),
    "spec_dependencies": ("spec_dependencies",),
    "spec_wave": ("spec_wave.py",),
    "max_depth": ("max_depth=1",),
}


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _body(text: str) -> str:
    return text.split("---", 2)[2] if text.startswith("---") and text.count("---") >= 2 else text


def _missing(text: str, groups: dict[str, tuple[str, ...]], prefix: str) -> list[str]:
    low = _body(text).lower()
    return [f"{prefix}:{k}" for k, alts in groups.items() if not any(tok in low for tok in alts)]


def test_c0039_06_orchestrator_subagent_frontmatter_and_spec_wave_contract() -> None:
    # Prova negativa: corpo mínimo sem Spec 0039 deve falhar no validador.
    shallow = set(_missing("Orchestrator básico sem ondas paralelas.", ORCHESTRATOR_SPEC0039_GROUPS, "agents/orchestrator.md"))
    assert {
        "agents/orchestrator.md:spec_wave_script",
        "agents/orchestrator.md:max_parallel_specs",
        "agents/orchestrator.md:max_depth",
        "agents/orchestrator.md:worktree_branch",
    } <= shallow

    raw = _read("agents/orchestrator.md")
    frontmatter, body = raw.split("---", 2)[1:3]
    assert "mainAgent: true" in frontmatter
    assert "subagent: true" in frontmatter
    assert "subagent: false" not in frontmatter

    desc_lines = [ln for ln in frontmatter.splitlines() if ln.strip().startswith("description:")]
    assert len(desc_lines) == 1
    assert "Use quando:" in desc_lines[0]
    assert "NÃO use para:" in desc_lines[0]

    violations = _missing(raw, ORCHESTRATOR_SPEC0039_GROUPS, "agents/orchestrator.md")
    assert violations == [], f"Contrato Spec 0039 ausente em agents/orchestrator.md: {violations}"

    body_low = body.lower()
    assert "spec_wave.py" in body
    assert "2" in body and "3" in body
    assert "nunca" in body_low and "spec_wave.py" in body
    assert "dupla revisão cega" in body_low


def test_c0039_06_skills_anti_funnel_spec_wave_worktree_and_15_tables() -> None:
    # Provas negativas: conteúdos rasos devem ser rejeitados.
    assert {
        "skills/parallel-execution/SKILL.md:anti_funil",
        "skills/parallel-execution/SKILL.md:spec_wave",
        "skills/parallel-execution/SKILL.md:two_level_integration",
    } <= set(_missing("Ondas DAG simples.", PARALLEL_SKILL_GROUPS, "skills/parallel-execution/SKILL.md"))
    assert {
        "skills/task-breakdown/SKILL.md:anti_funil",
        "skills/task-breakdown/SKILL.md:depends_on_specs",
    } <= set(_missing("DAG simples.", TASK_BREAKDOWN_GROUPS, "skills/task-breakdown/SKILL.md"))
    assert {
        "skills/smart-commit-worktrees/SKILL.md:feat_branch",
        "skills/smart-commit-worktrees/SKILL.md:central_db",
    } <= set(_missing("Commit simples.", SMART_COMMIT_GROUPS, "skills/smart-commit-worktrees/SKILL.md"))
    assert {
        "rules/AGENTS.md:fifteen_tables",
        "rules/AGENTS.md:spec_dependencies",
    } <= set(_missing("14 Tabelas Canônicas.", TABLES_15_AND_WAVE_GROUPS, "rules/AGENTS.md"))

    checks = (
        ("skills/parallel-execution/SKILL.md", PARALLEL_SKILL_GROUPS, 120),
        ("skills/task-breakdown/SKILL.md", TASK_BREAKDOWN_GROUPS, 120),
        ("skills/smart-commit-worktrees/SKILL.md", SMART_COMMIT_GROUPS, 120),
        ("skills/closed-loop-engineering/SKILL.md", TABLES_15_AND_WAVE_GROUPS, 120),
        ("rules/AGENTS.md", TABLES_15_AND_WAVE_GROUPS, 85),
    )
    for rel_path, groups, max_lines in checks:
        content = _read(rel_path)
        assert len(content.splitlines()) <= max_lines, f"{rel_path} excedeu {max_lines} linhas"
        violations = _missing(content, groups, rel_path)
        assert violations == [], f"Contrato Spec 0039 ausente em {rel_path}: {violations}"

    # Zero invocação relativa bin/suite-cli em skills/task-breakdown/SKILL.md (paridade Spec 0038).
    tb_content = _read("skills/task-breakdown/SKILL.md")
    assert RELATIVE_SUITE_CLI_CMD_RE.findall(tb_content) == []

    # Nenhum dos arquivos de regras/closed-loop pode manter "14 Tabelas Canônicas".
    for rel_path in ("rules/AGENTS.md", "skills/closed-loop-engineering/SKILL.md"):
        content = _read(rel_path)
        assert "14 Tabelas Canônicas" not in content
        assert "15 Tabelas Canônicas" in content


def test_c0039_06_catalog_10_10_15_30_cross_layer_budgets_and_links() -> None:
    agent_paths = sorted((ROOT / "agents").glob("*.md"))
    skill_paths = sorted((ROOT / "skills").glob("*/SKILL.md"))
    subagent_paths = [p for p in agent_paths if "subagent: true" in p.read_text(encoding="utf-8")]

    assert len(agent_paths) == 10
    assert len(subagent_paths) == 10
    assert len(skill_paths) == 15
    assert len(TOOLS_CATALOG) == 30

    # Paridade cross-layer: script, DDL v14 (15 tabelas) e parâmetros MCP existem no código.
    assert (ROOT / "skills" / "parallel-execution" / "scripts" / "spec_wave.py").is_file()
    assert PROJECT_DB_USER_VERSION == 14
    assert len(DUMP_TABLE_ORDER) == 15
    assert "spec_dependencies" in {tbl for tbl, _, _ in DUMP_TABLE_ORDER}

    tools_by_name = {str(t["name"]): t for t in TOOLS_CATALOG}
    assert "spec_dependencies" in str(tools_by_name["project_query"]["description"])
    assert "depends_on_specs" in tools_by_name["project_upsert_spec"]["inputSchema"]["properties"]
    wt_props = tools_by_name["workspace_checkpoint"]["inputSchema"]["properties"]
    assert {"spec_id", "branch"} <= set(wt_props)

    # Tetos rígidos de linhas e bytes (raw e UTF-8) + audit_prompt_budget + links Markdown.
    orch_raw = (ROOT / "agents" / "orchestrator.md").read_bytes()
    orch_text = orch_raw.decode("utf-8")
    assert len(orch_text.splitlines()) <= 120
    assert len(orch_raw) <= 9216, f"agents/orchestrator.md excedeu 9216B raw: {len(orch_raw)}B"
    assert len(orch_text.encode("utf-8")) <= 9216

    rules_raw = (ROOT / "rules" / "AGENTS.md").read_bytes()
    rules_text = rules_raw.decode("utf-8")
    assert len(rules_text.splitlines()) <= 85
    assert len(rules_raw) <= 8192, f"rules/AGENTS.md excedeu 8192B raw: {len(rules_raw)}B"
    assert len(rules_text.encode("utf-8")) <= 8192

    agents_raw_sum = sum(len(p.read_bytes()) for p in agent_paths)
    agents_utf8_sum = sum(len(p.read_text(encoding="utf-8").encode("utf-8")) for p in agent_paths)
    assert agents_raw_sum <= 38000, f"Soma raw dos 10 agentes excedeu 38000B: {agents_raw_sum}B"
    assert agents_utf8_sum <= 38000, f"Soma UTF-8 dos 10 agentes excedeu 38000B: {agents_utf8_sum}B"

    prompt_files: dict[str, str] = {"rules/AGENTS.md": rules_text}
    for path in (*agent_paths, *skill_paths):
        prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")

    budget = audit_prompt_budget(
        prompt_files,
        {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
        max_bytes_map={"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216},
        max_category_total_bytes_map={"agents": 38000},
    )
    assert budget["ok"] is True and budget["violations"] == []
    assert budget["files"]["agents/orchestrator.md"]["bytes"] <= 9216
    assert budget["files"]["rules/AGENTS.md"]["bytes"] <= 8192
    assert budget["category_bytes"]["agents"] <= 38000

    links = audit_markdown_links(str(ROOT))
    assert links["ok"] is True and links["broken_links"] == []

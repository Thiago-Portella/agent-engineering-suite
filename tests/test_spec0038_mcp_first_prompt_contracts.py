# Role: adapter
"""Contratos determinísticos da Spec 0038 (c0038-03): prompts/skills MCP-first sem bin/suite-cli relativo."""

from __future__ import annotations

import re
from pathlib import Path

from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.services.task_workspace_service import audit_markdown_links

ROOT = Path(__file__).resolve().parent.parent

TARGET_FILES: tuple[str, ...] = (
    "skills/code-execution/SKILL.md",
    "skills/task-breakdown/SKILL.md",
    "agents/coder.md",
    "agents/task-manager.md",
    "agents/spec-reviewer.md",
)

RELATIVE_SUITE_CLI_CMD_RE = re.compile(
    r"(?i)(?<![/$\\A-Za-z0-9_.\}>])(?:\.[/\\])?bin[/\\]suite-cli(?:\.cmd)?\s+[a-z][a-z0-9_-]*"
)

PLUGIN_LOCATION_GROUPS: dict[str, tuple[str, ...]] = {
    "mcp_first": ("mcp-first", "mcp"),
    "plugin_dir_warning": ("pasta do plugin", "diretório do plugin"),
    "target_repo_root_warning": (
        "raiz de repos-alvo",
        "raiz de projetos-alvo",
        "raiz do repo alvo",
        "raiz do projeto-alvo",
    ),
}

FILE_CONTRACT_GROUPS: dict[str, dict[str, tuple[str, ...]]] = {
    "skills/task-breakdown/SKILL.md": {
        **PLUGIN_LOCATION_GROUPS,
        "project_query": ("project_query",),
        "tasks_status": ("tasks_status",),
        "tasks_ready": ("tasks_ready",),
        "tasks_complete": ("tasks_complete",),
        "abs_plugin_cli": ("caminho absoluto do plugin", "<plugin>/bin/suite-cli", "$plugin_root/bin/suite-cli"),
    },
    "skills/code-execution/SKILL.md": {
        **PLUGIN_LOCATION_GROUPS,
        "project_query": ("project_query",),
        "code_intel": ("code_intel",),
        "check_code_gates": ("check_code_gates",),
        "verify_handoff": ("suite-cli verify",),
        "test_engineer": ("test-engineer",),
    },
    "agents/coder.md": {
        **PLUGIN_LOCATION_GROUPS,
        "project_query": ("project_query",),
        "code_intel": ("code_intel",),
        "check_code_gates": ("check_code_gates",),
        "verify_handoff": ("suite-cli verify",),
        "test_engineer": ("test-engineer",),
    },
    "agents/task-manager.md": {
        **PLUGIN_LOCATION_GROUPS,
        "project_query": ("project_query",),
        "tasks_status": ("tasks_status",),
        "tasks_ready": ("tasks_ready",),
        "tasks_complete": ("tasks_complete",),
    },
    "agents/spec-reviewer.md": {
        **PLUGIN_LOCATION_GROUPS,
        "project_query": ("project_query",),
        "code_intel": ("code_intel",),
        "check_code_gates": ("check_code_gates",),
        "gate_status": ("gate_status",),
        "record_review_verdict": ("record_review_verdict",),
        "smoke_probe": ("smoke-probe",),
    },
}


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _body(text: str) -> str:
    return text.split("---", 2)[2] if text.startswith("---") and text.count("---") >= 2 else text


def _find_relative_suite_cli_invocations(text: str) -> list[str]:
    return [match.group(0) for match in RELATIVE_SUITE_CLI_CMD_RE.finditer(text)]


def _missing(text: str, groups: dict[str, tuple[str, ...]], prefix: str) -> list[str]:
    low = _body(text).lower()
    return [f"{prefix}:{key}" for key, alts in groups.items() if not any(tok in low for tok in alts)]


def test_relative_suite_cli_detector_distinguishes_invocations_from_warnings() -> None:
    # Provas negativas: comandos relativos devem ser capturados.
    assert _find_relative_suite_cli_invocations('rode `bin/suite-cli project query --sql "SELECT 1"`') == [
        "bin/suite-cli project"
    ]
    assert _find_relative_suite_cli_invocations("valide com `./bin/suite-cli tasks ready --feature f`") == [
        "./bin/suite-cli tasks"
    ]
    assert _find_relative_suite_cli_invocations(r"use `bin\suite-cli.cmd smoke-probe --workspace .`") == [
        r"bin\suite-cli.cmd smoke-probe"
    ]
    assert _find_relative_suite_cli_invocations("execute bin/suite-cli check-gates --file-path src/a.py") == [
        "bin/suite-cli check-gates"
    ]
    assert _find_relative_suite_cli_invocations("via `bin/suite-cli code-intel --mode repo-map`") == [
        "bin/suite-cli code-intel"
    ]

    # Provas positivas: caminhos qualificados ao plugin e avisos nominais não são bloqueados.
    assert _find_relative_suite_cli_invocations("`<plugin>/bin/suite-cli smoke-probe --workspace . --json`") == []
    assert _find_relative_suite_cli_invocations("`$PLUGIN_ROOT/bin/suite-cli check-gates --file-path a.py`") == []
    assert (
        _find_relative_suite_cli_invocations(
            "`bin/suite-cli` só existe na pasta do plugin (não na raiz de repos-alvo)."
        )
        == []
    )


def test_c0038_03_no_relative_suite_cli_and_mcp_first_in_target_prompts_and_skills() -> None:
    # Provas negativas: conteúdo raso sem MCP-first ou sem aviso de localização deve falhar.
    shallow_missing = set(
        _missing(
            "Use bin/suite-cli relativo para consultar tarefas.",
            FILE_CONTRACT_GROUPS["skills/task-breakdown/SKILL.md"],
            "skills/task-breakdown/SKILL.md",
        )
    )
    assert {
        "skills/task-breakdown/SKILL.md:mcp_first",
        "skills/task-breakdown/SKILL.md:plugin_dir_warning",
        "skills/task-breakdown/SKILL.md:target_repo_root_warning",
        "skills/task-breakdown/SKILL.md:project_query",
        "skills/task-breakdown/SKILL.md:tasks_ready",
    } <= shallow_missing

    shallow_coder = set(_missing("Rode testes.", FILE_CONTRACT_GROUPS["agents/coder.md"], "agents/coder.md"))
    assert {
        "agents/coder.md:check_code_gates",
        "agents/coder.md:verify_handoff",
        "agents/coder.md:plugin_dir_warning",
    } <= shallow_coder

    for rel_path in TARGET_FILES:
        content = _read(rel_path)
        offenders = _find_relative_suite_cli_invocations(content)
        assert offenders == [], f"Invocação relativa a bin/suite-cli encontrada em {rel_path}: {offenders}"

        violations = _missing(content, FILE_CONTRACT_GROUPS[rel_path], rel_path)
        assert violations == [], f"Contrato MCP-first (c0038-03) ausente em {rel_path}: {violations}"

    # Paridade explícita no coder e na skill code-execution: sem mutation-check --fast legado.
    assert "mutation-check --fast" not in _read("agents/coder.md")
    assert "mutation-check --fast" not in _read("skills/code-execution/SKILL.md")


def test_c0038_03_prompt_budgets_orchestrator_ceiling_catalog_and_links() -> None:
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

    for rel_path in TARGET_FILES:
        limit = 120 if rel_path.startswith("skills/") else 80
        line_count = len(_read(rel_path).splitlines())
        assert line_count <= limit, f"{rel_path} excedeu teto de {limit} linhas: {line_count}L"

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

# Role: adapter
"""Harness determinístico de evals comportamentais de prompts, orçamento e integridade de links."""

from pathlib import Path

from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.services.task_workspace_service import audit_markdown_links

ROOT = Path(__file__).resolve().parent.parent


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def test_prompt_budget_across_all_agents_skills_and_rules() -> None:
    prompt_files: dict[str, str] = {"rules/AGENTS.md": _read("rules/AGENTS.md")}
    agent_files = sorted((ROOT / "agents").glob("*.md"))
    skill_files = sorted((ROOT / "skills").glob("*/SKILL.md"))

    assert len(agent_files) == 10
    assert len(skill_files) == 15

    for path in agent_files:
        prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
    for path in skill_files:
        prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")

    report = audit_prompt_budget(
        prompt_files,
        max_lines_map={"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
    )
    assert report["ok"] is True, f"Violações de orçamento de prompts: {report['violations']}"
    assert report["violations"] == []
    assert report["files"]["agents/orchestrator.md"]["max_lines"] == 120
    assert report["files"]["agents/coder.md"]["max_lines"] == 80
    assert report["total_lines"] > 0
    assert report["total_est_tokens"] > 0


def test_no_ghost_research_subagent_references_in_prompts() -> None:
    checked_paths = [
        *sorted((ROOT / "agents").glob("*.md")),
        ROOT / "rules" / "AGENTS.md",
        *sorted((ROOT / "skills").glob("*/SKILL.md")),
    ]
    assert len(checked_paths) == 26
    offenders = [p.relative_to(ROOT).as_posix() for p in checked_paths if "`research`" in p.read_text(encoding="utf-8")]
    assert offenders == [], f"Referência ao subagente fantasma `research` encontrada em: {offenders}"


def test_orchestrator_behavioral_contract() -> None:
    raw = _read("agents/orchestrator.md")
    frontmatter, body = raw.split("---", 2)[1:3]
    declared_tools = {ln.strip()[2:].strip() for ln in frontmatter.splitlines() if ln.strip().startswith("- ")}
    assert "inheritMcp: true" in frontmatter
    assert not ({"write_file", "edit_file", "run_command", "call_mcp_tool"} & declared_tools)

    for token in (
        "5 Movimentos", "task-manager", "doc-writer", "parallel-execution",
        "record_review_verdict", "security-reviewer", "spec-reviewer",
        "define_subagent", "EnableMCPTools", "context-scout", "debugger",
        "ERRADO:", "CERTO:", "Approach", "session", "smart-commit-worktrees",
    ):
        assert token in body, f"Contrato do orchestrator sem token obrigatório: {token}"

    body_lower = body.lower()
    assert "especialistas" in body_lower and "mcp" in body_lower
    assert "sem mvi" in body_lower and "context-scout" in body_lower
    assert "tasks ready" in body and "task-manager" in body
    assert ("update" in body_lower or "tmp clean" in body_lower) and ("coder" in body and "test-engineer" in body)
    assert "tmp clean" in body
    assert "`research`" not in body
    assert "context-manager" not in body
    assert "project_init" in body and ("context-setup" in body or "silencios" in body_lower)
    assert "git push" in body_lower and ("pergunte" in body_lower or "confirma" in body_lower or "aprova" in body_lower)
    assert "workspace_doctor" in body or "tasks_ready" in body
    assert ".tmp/sessions/" in body and "hook" in body_lower


def test_subagent_boundaries_and_non_overlapping_responsibilities() -> None:
    # context-scout cobre MVI e exploração read-only sem MVI (sem depender de research)
    context_scout = _read("agents/context-scout.md")
    assert "`research`" not in context_scout
    assert "sem mvi" in context_scout.lower() or "exploração" in context_scout.lower()
    assert "somente-leitura" in context_scout.lower() or "read-only" in context_scout.lower()

    # external-scout declara inheritMcp: true para poder usar Context7 via MCP
    external_scout_fm = _read("agents/external-scout.md").split("---", 2)[1]
    assert "inheritMcp: true" in external_scout_fm

    # coder sinaliza módulos para doc-writer em vez de editar ARCHITECTURE.md e deixa verify ao test-engineer
    coder_body = _read("agents/coder.md").split("---", 2)[2]
    assert "Atualize `docs/ARCHITECTURE.md`" not in coder_body
    assert "doc-writer" in coder_body
    assert "test-engineer" in coder_body
    assert "suite-cli verify" in coder_body

    # rules/AGENTS.md prioriza especialistas externos de domínio/MCP e context-scout para exploração sem MVI
    rules_md = _read("rules/AGENTS.md")
    rules_lower = rules_md.lower()
    assert "especialistas" in rules_lower and "mcp" in rules_lower
    assert "sem mvi" in rules_lower and "context-scout" in rules_lower
    assert "`research`" not in rules_md

    # skills deixam explícito quem o orchestrator delega para comandos CLI da suíte
    parallel_skill = _read("skills/parallel-execution/SKILL.md")
    assert "orchestrator" in parallel_skill.lower()
    assert "task-manager" in parallel_skill
    assert "tasks ready" in parallel_skill and "tasks complete" in parallel_skill

    update_skill = _read("skills/update-plugin/SKILL.md")
    assert "orchestrator" in update_skill.lower()
    assert "coder" in update_skill and "test-engineer" in update_skill


def test_doc_writer_behavioral_contract() -> None:
    raw = _read("agents/doc-writer.md")
    frontmatter, body = raw.split("---", 2)[1:3]
    assert "name: doc-writer" in frontmatter
    for token in ("Mermaid", "lista numerada", "Onde vive", "**Decided**", "link Markdown"):
        assert token in body, f"Contrato do doc-writer sem token obrigatório: {token}"


def test_context_manager_and_setup_skill_contract() -> None:
    assert not (ROOT / "agents" / "context-manager.md").exists()
    skill_txt = _read("skills/context-setup/SKILL.md")
    assert len(skill_txt.splitlines()) <= 120
    for token in ("init", "harvest", "compress", "project_init", "project_upsert_note", "project_record_decision", "project_sync_modules", "project_migrate_legacy", ".agents/project.db"):
        assert token in skill_txt, f"context-setup/SKILL.md deve conter '{token}'"
    assert "< 200" in skill_txt or "200` linhas" in skill_txt or "200 linhas" in skill_txt
    for forbidden in ("context-manager", "decisions-log.md", "living-notes.md", "project-intelligence.md", "<!-- Context:"):
        assert forbidden not in skill_txt, f"context-setup/SKILL.md não deve conter legado '{forbidden}'"


def test_external_scout_and_research_skill_contract() -> None:
    agent_txt = _read("agents/external-scout.md")
    skill_txt = _read("skills/external-research/SKILL.md")
    for name, content in (("external-scout.md", agent_txt), ("external-research/SKILL.md", skill_txt)):
        for token in ("Context7", "search_web", ".metadata.json", "7"):
            assert token in content, f"{name} deve conter '{token}'"
        assert "opcional" in content.lower()


def test_parallel_execution_skill_contract() -> None:
    skill_txt = _read("skills/parallel-execution/SKILL.md")
    for token in ("tasks ready", 'Workspace="share"', "disjuntos", "Barreira de Sincronização", "tasks complete", "Certificação Unificada", "suite-cli verify"):
        assert token in skill_txt, f"parallel-execution/SKILL.md deve conter '{token}'"


def test_reviewers_readonly_and_verdict_contract() -> None:
    for role_name in ("spec-reviewer", "security-reviewer"):
        raw = _read(f"agents/{role_name}.md")
        frontmatter, body = raw.split("---", 2)[1:3]
        declared_tools = {ln.strip()[2:].strip() for ln in frontmatter.splitlines() if ln.strip().startswith("- ")}
        assert not ({"write_file", "edit_file"} & declared_tools)
        assert "inheritMcp: true" in frontmatter
        assert "Somente-Leitura" in body or "somente-leitura" in body
        assert "record_review_verdict" in body
        assert "review-verdict" in body


def test_skills_and_behaviour_spec_cli_flags_literal_parity() -> None:
    forbidden_flags = ("--workspace-root", "--subtask-id", "--note", "--max-age-days")
    checked_files = (
        "skills/parallel-execution/SKILL.md",
        "skills/task-breakdown/SKILL.md",
        "skills/external-research/SKILL.md",
        "skills/closed-loop-engineering/SKILL.md",
    )
    for rel_path in checked_files:
        content = _read(rel_path)
        for flag in forbidden_flags:
            assert flag not in content, f"Flag legada/inválida '{flag}' encontrada em {rel_path}"


def test_repository_markdown_links_are_all_valid() -> None:
    report = audit_markdown_links(str(ROOT))
    assert report["ok"] is True, f"Links Markdown quebrados no repositório: {report['broken_links']}"
    assert report["broken_links"] == []


def test_oac_v2_prompt_patterns_subagent_boundaries_and_templates() -> None:
    subagents = [p for p in sorted((ROOT / "agents").glob("*.md")) if "subagent: true" in p.read_text(encoding="utf-8")]
    assert len(subagents) == 10
    for path in subagents:
        frontmatter = path.read_text(encoding="utf-8").split("---", 2)[1]
        desc_lines = [ln for ln in frontmatter.splitlines() if ln.strip().startswith("description:")]
        assert len(desc_lines) == 1, f"{path.name} deve declarar description no frontmatter"
        assert "Use quando:" in desc_lines[0], f"{path.name} sem 'Use quando:' em description"
        assert "NÃO use para:" in desc_lines[0], f"{path.name} sem 'NÃO use para:' em description"

    orch_raw = _read("agents/orchestrator.md")
    assert len(orch_raw.splitlines()) <= 120
    assert "Red Flags" in orch_raw

    scout_raw = _read("agents/context-scout.md")
    assert len(scout_raw.splitlines()) <= 80
    assert "ExternalScout Recommendation" in scout_raw
    assert "Pattern Matrix" in scout_raw

    tm_raw = _read("agents/task-manager.md")
    for token in ("Missing Information", "Suggested Prompt", "suggested_agent", "agent_id", "lines"):
        assert token in tm_raw, f"task-manager.md deve conter '{token}'"


def test_smart_commit_worktrees_skill_contract() -> None:
    skill_path = ROOT / "skills" / "smart-commit-worktrees" / "SKILL.md"
    assert skill_path.is_file()
    raw = skill_path.read_text(encoding="utf-8")
    assert len(raw.splitlines()) <= 120
    frontmatter, body = raw.split("---", 2)[1:3]
    assert "name: smart-commit-worktrees" in frontmatter
    assert "description:" in frontmatter
    for token in ("Conventional Commit", "git worktree", "verify", "git push"):
        assert token in body, f"smart-commit-worktrees/SKILL.md deve conter '{token}'"
    body_lower = body.lower()
    assert "automátic" in body_lower and ("confirma" in body_lower or "pergunte" in body_lower or "aprova" in body_lower)

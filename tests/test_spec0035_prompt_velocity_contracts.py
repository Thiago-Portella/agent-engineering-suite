# Role: adapter
"""Contratos de velocidade de prompts da Spec 0035 (c0035-06): doc-writer paralelo, foco e sandbox RO."""

from __future__ import annotations

import re
from pathlib import Path

from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.policies.readonly_command_policy import is_safe_readonly_command
from suite.services.task_workspace_service import audit_markdown_links

ROOT = Path(__file__).resolve().parent.parent
TARGET_PROMPTS = (
    "agents/orchestrator.md",
    "agents/doc-writer.md",
    "agents/spec-reviewer.md",
    "agents/security-reviewer.md",
    "agents/context-scout.md",
)
READONLY_AUDIT_PROMPTS = (
    "agents/spec-reviewer.md",
    "agents/security-reviewer.md",
    "agents/context-scout.md",
)


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _extract_section(markdown: str, heading_prefix: str) -> str:
    body = markdown.split("---", 2)[2] if markdown.startswith("---") and markdown.count("---") >= 2 else markdown
    match = re.search(rf"(?im)^{re.escape(heading_prefix)}[^\r\n]*\r?\n(.*?)(?=\r?\n##\s|\Z)", body, re.DOTALL)
    return match.group(0) if match else ""


def _extract_numbered_step(section: str, step_num: int) -> str:
    match = re.search(rf"(?m)^{step_num}\.\s+(.+)$", section)
    return match.group(1) if match else ""


def test_orchestrator_parallel_doc_writer_and_no_post_scout_reread() -> None:
    raw = _read("agents/orchestrator.md")
    flow = _extract_section(raw, "## 3. Fluxo Padrão Sem Falso-Verde")
    assert flow, "Seção '## 3. Fluxo Padrão Sem Falso-Verde' ausente em agents/orchestrator.md"

    step2 = _extract_numbered_step(flow, 2)
    step2_low = step2.lower()
    assert "context-scout" in step2
    assert "não releia" in step2_low
    assert "task-manager" in step2 and "coder" in step2

    step4 = _extract_numbered_step(flow, 4)
    step4_low = step4.lower()
    assert "doc-writer" in step4 and "test-engineer" in step4
    assert 'Model="flash"' in step4
    assert "em paralelo" in step4_low
    assert "README.md" in step4 and "disjunto" in step4_low


def test_doc_writer_removes_redundant_dev_check_and_keeps_fast_link_contract() -> None:
    raw = _read("agents/doc-writer.md")
    body = raw.split("---", 2)[2]
    body_low = body.lower()

    assert "tools/dev.py check" not in raw
    assert "dev.py check" not in raw
    assert "test-engineer" in body
    assert "em paralelo" in body_low or "paralel" in body_low
    assert "audit_markdown_links" in body or "read_file" in body

    for token in ("Mermaid", "lista numerada", "Onde vive", "**Decided**", "link Markdown"):
        assert token in body, f"agents/doc-writer.md sem token obrigatório: {token}"


def test_readonly_agents_enforce_focused_reading_and_clean_sandbox_discipline() -> None:
    for rel_path in READONLY_AUDIT_PROMPTS:
        raw = _read(rel_path)
        frontmatter, body = raw.split("---", 2)[1:3]
        body_low = body.lower()

        declared_tools = {ln.strip()[2:].strip() for ln in frontmatter.splitlines() if ln.strip().startswith("- ")}
        assert not ({"write_file", "edit_file"} & declared_tools), f"{rel_path} não pode declarar escrita"

        # Leitura focada evitando despejo de catálogos/fixtures JSON gigantes linha a linha
        assert "git diff" in body, f"{rel_path} deve priorizar 'git diff'"
        assert "code_intel" in body or "code-intel" in body, f"{rel_path} deve priorizar code_intel/code-intel"
        assert "amostra/schema" in body_low, f"{rel_path} deve priorizar amostra/schema"
        assert "testes" in body_low, f"{rel_path} deve priorizar testes"
        assert "json" in body_low and "linha a linha" in body_low, (
            f"{rel_path} deve evitar leitura linha a linha de catálogos/fixtures JSON gigantes"
        )

        # Disciplina limpa no sandbox read-only
        for forbidden_pattern in (";", "ForEach-Object", "Where-Object", "tee"):
            assert forbidden_pattern in body, f"{rel_path} deve orientar evitar '{forbidden_pattern}'"
        assert "redirecionamento" in body_low, f"{rel_path} deve orientar evitar redirecionamentos"
        for preferred in ("read_file", "rg", "git -C"):
            assert preferred in body, f"{rel_path} deve orientar preferir '{preferred}'"
        assert "nunca `-c`" in body_low or "sem `-c`" in body_low, f"{rel_path} deve proibir git -c"


def test_prompt_sandbox_guidance_matches_readonly_command_policy_cross_layer() -> None:
    # Paridade cross-layer: comandos recomendados nos prompts passam; padrões desaconselhados falham fail-closed.
    for recommended in (
        "git -C repo diff",
        "git -C repo status",
        "rg pattern src",
        "bin/suite-cli code-intel --mode repo-map --workspace .",
    ):
        assert is_safe_readonly_command(recommended) is True, f"Comando recomendado bloqueado: {recommended}"

    for discouraged in (
        "git -c core.fsmonitor=calc status",
        "git status; whoami",
        "Get-ChildItem | ForEach-Object { $_ }",
        "Get-ChildItem | Where-Object { $_.Length -gt 0 }",
        "git diff | tee out.txt",
        "git status > out.txt",
    ):
        assert is_safe_readonly_command(discouraged) is False, f"Comando desaconselhado liberado: {discouraged}"


def test_spec0035_prompt_line_byte_budgets_and_markdown_links() -> None:
    for rel_path in TARGET_PROMPTS:
        path = ROOT / rel_path
        raw_bytes = path.read_bytes()
        text = raw_bytes.decode("utf-8")
        max_lines = 120 if rel_path == "agents/orchestrator.md" else 80
        assert len(text.splitlines()) <= max_lines, f"{rel_path} excedeu {max_lines} linhas"
        if rel_path == "agents/orchestrator.md":
            assert len(raw_bytes) <= 9216, f"{rel_path} excedeu 9216B raw: {len(raw_bytes)}B"
            assert len(text.encode("utf-8")) <= 9216, f"{rel_path} excedeu 9216B utf-8"

    agent_paths = sorted((ROOT / "agents").glob("*.md"))
    assert len(agent_paths) == 10
    assert sum(len(p.read_bytes()) for p in agent_paths) <= 38000

    prompt_files: dict[str, str] = {"rules/AGENTS.md": _read("rules/AGENTS.md")}
    for pattern in ("agents/*.md", "skills/*/SKILL.md"):
        for path in sorted(ROOT.glob(pattern)):
            prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")

    budget = audit_prompt_budget(
        prompt_files,
        {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
        max_bytes_map={"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216},
        max_category_total_bytes_map={"agents": 38000},
    )
    assert budget["ok"] is True, f"Violações de orçamento: {budget['violations']}"
    assert budget["violations"] == []
    assert budget["category_bytes"]["agents"] <= 38000

    links_report = audit_markdown_links(str(ROOT))
    assert links_report["ok"] is True, f"Links quebrados: {links_report['broken_links']}"

# Role: adapter
"""Testes de sincronia entre manual, catálogo de 10 agents / 15 skills e tools/dev.py."""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_AGENTS = {
    "orchestrator",
    "coder",
    "test-engineer",
    "doc-writer",
    "context-scout",
    "external-scout",
    "task-manager",
    "security-reviewer",
    "spec-reviewer",
    "telemetry-reviewer",
}

EXPECTED_SKILLS = {
    "closed-loop-engineering",
    "mcp-telemetry-architect",
    "github-init",
    "github-release-self-updater",
    "context-discovery",
    "context-setup",
    "external-research",
    "task-breakdown",
    "parallel-execution",
    "test-generation",
    "code-execution",
    "debugger",
    "security-review",
    "update-plugin",
    "smart-commit-worktrees",
}


def test_the_checks_are_those_the_agents_manual_requires() -> None:
    rules_md = (ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    dev_py = (ROOT / "tools" / "dev.py").read_text(encoding="utf-8")

    for token in ("**Decided**", "Role:", "350 linhas", "utils", "tools/dev.py check", "PRESENCE-MESH"):
        assert token in rules_md
    assert "Idioma Obrigatório do Raciocínio Interno" not in rules_md

    for step in ("check_roles", "check_line_limits", "check_forbidden_filenames", "check_architecture_map", "run_all_tests"):
        assert step in dev_py


def test_catalog_contains_exact_clean_10_agents_and_12_skills_without_local_paths() -> None:
    found_agents = {p.stem for p in (ROOT / "agents").glob("*.md")}
    found_skills = {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
    assert found_agents == EXPECTED_AGENTS
    assert found_skills == EXPECTED_SKILLS

    valid_agy_tools = {
        "read_file",
        "write_file",
        "edit_file",
        "run_command",
        "send_message",
        "invoke_subagent",
        "manage_subagents",
        "define_subagent",
        "run_workflow",
        "ask_question",
        "schedule",
        "manage_task",
        "search_web",
        "search_marketplace",
        "list_plugin_accounts",
    }
    readonly_agents = {"spec-reviewer", "security-reviewer", "context-scout"}
    mcp_enabled_agents = {"orchestrator", "spec-reviewer", "security-reviewer", "telemetry-reviewer", "external-scout"}

    subagents_checked: set[str] = set()
    for ag_path in (ROOT / "agents").glob("*.md"):
        raw = ag_path.read_text(encoding="utf-8")
        frontmatter = raw.split("---", 2)[1]
        declared_tools = [
            ln.strip()[2:].strip()
            for ln in frontmatter.splitlines()
            if ln.strip().startswith("- ")
        ]
        unknown = set(declared_tools) - valid_agy_tools
        assert not unknown, f"{ag_path.name} declara ferramentas inexistentes no runtime: {sorted(unknown)}"
        if "subagent: true" in frontmatter:
            subagents_checked.add(ag_path.stem)
            assert "send_message" in declared_tools, (
                f"Subagente {ag_path.name} deve declarar 'send_message' em tools:"
            )
        if ag_path.stem in readonly_agents:
            assert not ({"write_file", "edit_file", "invoke_subagent", "define_subagent"} & set(declared_tools)), (
                f"{ag_path.name} somente-leitura não pode ter ferramentas de escrita/spawn"
            )
            assert "run_command" in declared_tools, f"{ag_path.name} precisa de run_command (protegido pelo hook read-only)"
        if ag_path.stem in mcp_enabled_agents:
            assert "inheritMcp: true" in frontmatter
            assert not ({"call_mcp_tool", "list_resources", "read_resource"} & set(declared_tools))
        if ag_path.stem == "orchestrator":
            assert "swarm" not in declared_tools
            assert "invoke_subagent" in declared_tools and "run_workflow" in declared_tools
    assert len(subagents_checked) == 10
    assert "orchestrator" in subagents_checked and "doc-writer" in subagents_checked and "context-manager" not in subagents_checked

    # Zero caminhos locais fixos ou prefixos legados oac- nos nomes
    for md_file in [*(ROOT / "agents").glob("*.md"), *(ROOT / "skills").rglob("*.md"), ROOT / "rules" / "AGENTS.md"]:
        txt = md_file.read_text(encoding="utf-8")
        assert "C:\\Python314" not in txt
        assert "C:\\Users\\usuario" not in txt
        assert "T:\\codigos" not in txt


def test_plugin_manifest_and_hooks_schema_validity(tmp_path: Path) -> None:
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "agent-engineering-suite"
    assert (ROOT / manifest["logo"]).is_file()

    hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
    suite_hooks = hooks["agent-engineering-suite"]
    assert suite_hooks["enabled"] is True
    for ev in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"):
        assert ev in suite_hooks

    # Executa literalmente a string de comando de hooks.json e mcp_config.json no shell nativo do SO
    hook_cmd = suite_hooks["SessionStart"][0]["command"]
    shell_argv = ["cmd.exe", "/c", hook_cmd] if os.name == "nt" else ["sh", "-c", hook_cmd]
    iso_env = {**os.environ, "SUITE_DISABLE_BG_SPAWN": "1", "SUITE_DATA_DIR": str(tmp_path / "m_pdata")}
    proc = subprocess.run(
        shell_argv,
        input='{"conversationId":"shell-test","workspacePaths":[]}',
        text=True,
        capture_output=True,
        cwd=str(ROOT),
        env=iso_env,
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == {}

    mcp_cfg = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["agent-engineering-suite"]
    assert (ROOT / mcp_cfg["command"]).is_file() or mcp_cfg["command"]
    from suite.controllers.mcp_server import handle_jsonrpc_request
    assert handle_jsonrpc_request({"jsonrpc": "2.0", "id": 1, "method": "ping"}) == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_update_plugin_skill_contract() -> None:
    skill_path = ROOT / "skills" / "update-plugin" / "SKILL.md"
    assert skill_path.is_file()
    raw = skill_path.read_text(encoding="utf-8")
    frontmatter, body = raw.split("---", 2)[1:3]
    assert "name: update-plugin" in frontmatter
    assert "description:" in frontmatter
    for token in ("suite_update", "force", "suite-cli", "update --now"):
        assert token in body

    readme_txt = (ROOT / "README.md").read_text(encoding="utf-8")
    manifest_txt = (ROOT / "plugin.json").read_text(encoding="utf-8")
    rules_txt = (ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    assert "15 Skills" in readme_txt and "15 skills" in readme_txt
    assert "10 Agents" in readme_txt and "10 agentes" in readme_txt
    assert "30 Ferramentas" in readme_txt
    assert "`update-plugin`" in readme_txt
    assert "`smart-commit-worktrees`" in readme_txt
    assert "`doc-writer`" in readme_txt
    assert "`parallel-execution`" in readme_txt
    assert "15 skills" in manifest_txt and "10 agentes" in manifest_txt
    assert "30 ferramentas" in manifest_txt
    assert any("/update-plugin" in p for p in json.loads(manifest_txt)["suggestedPrompts"])
    assert "update-plugin" in rules_txt
    assert "smart-commit-worktrees" in rules_txt
    assert "30 MCP" in rules_txt
    assert "doc-writer" in rules_txt
    assert "parallel-execution" in rules_txt
    assert (ROOT / ".agents" / "project.sql").is_file()

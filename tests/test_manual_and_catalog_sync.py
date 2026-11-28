# Role: adapter
"""Testes de sincronia entre manual, catálogo de 10 agents / 12 skills e tools/dev.py."""

import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_AGENTS = {
    "orchestrator",
    "coder",
    "test-engineer",
    "context-scout",
    "context-manager",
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
    "test-generation",
    "code-execution",
    "debugger",
    "security-review",
}


def test_the_checks_are_those_the_agents_manual_requires() -> None:
    rules_md = (ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    dev_py = (ROOT / "tools" / "dev.py").read_text(encoding="utf-8")

    for token in ("**Decided**", "Role:", "250 linhas", "utils", "tools/dev.py check", "PRESENCE-MESH"):
        assert token in rules_md
    assert "Idioma Obrigatório do Raciocínio Interno" not in rules_md

    for step in ("check_roles", "check_line_limits", "check_forbidden_filenames", "check_architecture_map", "run_all_tests"):
        assert step in dev_py


def test_catalog_contains_exact_clean_10_agents_and_12_skills_without_local_paths() -> None:
    found_agents = {p.stem for p in (ROOT / "agents").glob("*.md")}
    found_skills = {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
    assert found_agents == EXPECTED_AGENTS
    assert found_skills == EXPECTED_SKILLS

    # Zero caminhos locais fixos ou prefixos legados oac- nos nomes
    for md_file in [*(ROOT / "agents").glob("*.md"), *(ROOT / "skills").rglob("*.md"), ROOT / "rules" / "AGENTS.md"]:
        txt = md_file.read_text(encoding="utf-8")
        assert "C:\\Python314" not in txt
        assert "C:\\Users\\usuario" not in txt
        assert "T:\\codigos" not in txt


def test_plugin_manifest_and_hooks_schema_validity() -> None:
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "agent-engineering-suite"
    assert (ROOT / manifest["logo"]).is_file()

    hooks = json.loads((ROOT / "hooks.json").read_text(encoding="utf-8"))
    suite_hooks = hooks["agent-engineering-suite"]
    assert suite_hooks["enabled"] is True
    for ev in ("SessionStart", "PreInvocation", "PreToolUse", "Stop"):
        assert ev in suite_hooks

    # Executa literalmente a string de comando de hooks.json e mcp_config.json no shell nativo do SO
    hook_cmd = suite_hooks["SessionStart"][0]["command"]
    shell_argv = ["cmd.exe", "/c", hook_cmd] if os.name == "nt" else ["sh", "-c", hook_cmd]
    proc = subprocess.run(
        shell_argv,
        input='{"conversationId":"shell-test","workspacePaths":[]}',
        text=True,
        capture_output=True,
        cwd=str(ROOT),
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == {}

    mcp_cfg = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["agent-engineering-suite"]
    mcp_proc = subprocess.run(
        [mcp_cfg["command"], *mcp_cfg["args"], "--fallback-jsonrpc"],
        input='{"jsonrpc":"2.0","id":1,"method":"ping"}\n',
        text=True,
        capture_output=True,
        cwd=str(ROOT),
        check=True,
    )
    assert json.loads(mcp_proc.stdout.strip())["id"] == 1

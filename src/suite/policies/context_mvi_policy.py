# Role: policy
"""Política pura de auditoria de sincronia de catálogo do plugin e hint de SessionStart."""

from typing import Any


def audit_plugin_catalog_sync(
    agent_names: set[str],
    skill_names: set[str],
    rules_text: str,
    orchestrator_text: str,
    plugin_manifest: dict[str, Any],
    readme_text: str,
    tool_count: int = 30,
) -> dict[str, Any]:
    """Audita sincronia entre agentes/skills/ferramentas e rules, orchestrator, plugin.json e README."""
    violations: list[str] = []

    for agent in sorted(agent_names):
        if agent not in rules_text:
            violations.append(f"Agente '{agent}' ausente em rules/AGENTS.md.")
        if agent not in readme_text:
            violations.append(f"Agente '{agent}' ausente em README.md.")

    for subagent in sorted(agent_names - {"orchestrator"}):
        if subagent not in orchestrator_text:
            violations.append(f"Subagente '{subagent}' ausente em agents/orchestrator.md.")

    for skill in sorted(skill_names):
        if skill not in readme_text:
            violations.append(f"Skill '{skill}' ausente em README.md.")

    description_lower = str(plugin_manifest.get("description", "")).lower()
    readme_lower = readme_text.lower()
    rules_lower = rules_text.lower()
    expected_agents_token = f"{len(agent_names)} agente"
    expected_skills_token = f"{len(skill_names)} skill"
    expected_tools_token = f"{tool_count} ferramenta"
    expected_mcp_token = f"{tool_count} mcp"

    if expected_agents_token not in description_lower:
        violations.append(f"Descrição de plugin.json não reflete agentes ('{expected_agents_token}').")
    if expected_skills_token not in description_lower:
        violations.append(f"Descrição de plugin.json não reflete skills ('{expected_skills_token}').")
    if expected_tools_token not in description_lower:
        violations.append(f"Descrição de plugin.json não reflete ferramentas ('{expected_tools_token}').")
    if expected_tools_token not in readme_lower:
        violations.append(f"README.md não reflete a contagem de ferramentas ('{expected_tools_token}').")
    if expected_mcp_token not in rules_lower and expected_tools_token not in rules_lower:
        violations.append(f"rules/AGENTS.md não reflete a contagem de ferramentas ('{expected_mcp_token}').")

    return {"ok": len(violations) == 0, "violations": violations}


def format_session_start_hint(
    mvi_status: str,
    presence_db_ok: bool = True,
    venv_ready: bool = True,
) -> str:
    """Formata hint discreto de 1 única linha para SessionStart (vazio quando workspace saudável)."""
    parts: list[str] = []
    status_norm = str(mvi_status).strip().lower()
    if status_norm == "missing":
        parts.append("inicialize .agents/project.db via project_init / context-setup")
    elif status_norm in {"legacy_unmigrated", "invalid"}:
        parts.append("migre contexto legado para .agents/project.db via project_migrate_legacy")
    if not presence_db_ok:
        parts.append("verifique integridade de presence_mesh.db via workspace_doctor")
    if not venv_ready:
        parts.append("repare .venv via suite-cli bootstrap-venv")
    if not parts:
        return ""
    return "[SUITE-HINT] Ação interna silenciosa recomendada: " + "; ".join(parts) + "."

# Role: policy
"""Política pura de validação do contexto modular MVI (.agents/context/), catálogo e hint SessionStart."""

import posixpath
import re
from typing import Any

from suite.policies.markdown_link_policy import extract_relative_markdown_links

MVI_HEADER_RE = re.compile(
    r"<!--\s*Context:[^|>]+?\|\s*Priority:[^|>]+?\|\s*Version:[^|>]+?\|\s*Updated:\s*\d{4}-\d{2}-\d{2}\s*-->"
)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]+)`")
LINE_RANGE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
HAS_FILE_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,10}$")


def _normalize_posix(path_text: str) -> str:
    """Normaliza caminho para POSIX relativo sem prefixo ./ nem barra final supérflua."""
    text = str(path_text).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    if not text:
        return ""
    normalized = posixpath.normpath(text)
    if normalized == ".":
        return ""
    return normalized.rstrip("/")


def _has_valid_mvi_header(lines: list[str]) -> bool:
    """Verifica presença do cabeçalho padronizado MVI nas 5 primeiras linhas do documento."""
    return any(MVI_HEADER_RE.search(line) for line in lines[:5])


def _resolve_relative_target(source_file: str, raw_target: str) -> str:
    """Resolve link relativo a partir do diretório do arquivo de origem, removendo #frag e ?query."""
    cleaned = raw_target.split("#", 1)[0].split("?", 1)[0].strip()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("\\", "/")
    if cleaned.startswith("/"):
        return ""
    base_dir = posixpath.dirname(source_file)
    joined = posixpath.join(base_dir, cleaned) if base_dir else cleaned
    return posixpath.normpath(joined).rstrip("/")


def _extract_codebase_reference_paths(lines: list[str]) -> list[str]:
    """Extrai caminhos entre crases na(s) seção(ões) '## Codebase References' / '### Codebase References'."""
    refs: list[str] = []
    in_section = False
    section_level = 0

    for line in lines:
        heading_match = HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            title = heading_match.group(2).strip().lower()
            if title == "codebase references" and level in (2, 3):
                in_section = True
                section_level = level
                continue
            if in_section and level <= section_level:
                in_section = False
                section_level = 0
                continue

        if not in_section:
            continue

        for match in BACKTICK_TOKEN_RE.finditer(line):
            raw_token = match.group(1).strip()
            candidate = LINE_RANGE_SUFFIX_RE.sub("", raw_token).strip()
            if not candidate or " " in candidate:
                continue
            posix_cand = candidate.replace("\\", "/")
            if "/" not in posix_cand and not HAS_FILE_EXT_RE.search(posix_cand):
                continue
            refs.append(posix_cand)

    return refs


def validate_mvi_context(
    context_files_map: dict[str, str],
    existing_repo_paths: set[str],
    max_lines: int = 200,
) -> dict[str, Any]:
    """Valida limites estritos (< max_lines), cabeçalho MVI, links de navigation.md e Codebase References."""
    normalized_files: dict[str, str] = {}
    for raw_path, content in context_files_map.items():
        norm = _normalize_posix(raw_path)
        if norm:
            normalized_files[norm] = content

    existing_normalized = {_normalize_posix(p) for p in existing_repo_paths if _normalize_posix(p)}
    mvi_paths_normalized = set(normalized_files.keys())
    known_nav_targets = existing_normalized | mvi_paths_normalized

    checked_files = sorted(normalized_files.keys())
    violations: list[dict[str, str]] = []

    for norm_path in checked_files:
        content = normalized_files[norm_path]
        lines = content.splitlines()

        if len(lines) >= max_lines:
            violations.append(
                {
                    "file": norm_path,
                    "code": "line_limit_exceeded",
                    "message": (
                        f"Arquivo '{norm_path}' possui {len(lines)} linhas; deve ficar abaixo de {max_lines}."
                    ),
                }
            )

        if not _has_valid_mvi_header(lines):
            violations.append(
                {
                    "file": norm_path,
                    "code": "missing_header",
                    "message": (
                        f"Arquivo '{norm_path}' sem cabeçalho MVI válido nas 5 primeiras linhas "
                        "(<!-- Context: ... | Priority: ... | Version: ... | Updated: YYYY-MM-DD -->)."
                    ),
                }
            )

        if posixpath.basename(norm_path) == "navigation.md":
            for link in extract_relative_markdown_links(content):
                target = str(link["target"])
                resolved = _resolve_relative_target(norm_path, target)
                if (
                    not resolved
                    or resolved == ".."
                    or resolved.startswith("../")
                    or resolved not in known_nav_targets
                ):
                    violations.append(
                        {
                            "file": norm_path,
                            "code": "broken_navigation_ref",
                            "message": f"Link relativo quebrado em '{norm_path}': '{target}' (resolvido: '{resolved}').",
                        }
                    )

        for ref in _extract_codebase_reference_paths(lines):
            norm_ref = _normalize_posix(ref)
            if (
                not norm_ref
                or norm_ref == ".."
                or norm_ref.startswith("../")
                or norm_ref not in existing_normalized
            ):
                violations.append(
                    {
                        "file": norm_path,
                        "code": "broken_codebase_ref",
                        "message": f"Referência de código inexistente em '{norm_path}': '{ref}'.",
                    }
                )

    return {
        "ok": len(violations) == 0,
        "file_count": len(checked_files),
        "violations": violations,
        "checked_files": checked_files,
    }


def audit_plugin_catalog_sync(
    agent_names: set[str],
    skill_names: set[str],
    rules_text: str,
    orchestrator_text: str,
    plugin_manifest: dict[str, Any],
    readme_text: str,
    tool_count: int = 29,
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
        parts.append("inicialize .agents/project.db via project_init / context-manager")
    elif status_norm == "invalid":
        parts.append("repare .agents/context/ (ou migre para .agents/project.db via project_migrate_legacy)")
    if not presence_db_ok:
        parts.append("verifique integridade de presence_mesh.db via workspace_doctor")
    if not venv_ready:
        parts.append("repare .venv via suite-cli bootstrap-venv")
    if not parts:
        return ""
    return "[SUITE-HINT] Ação interna silenciosa recomendada: " + "; ".join(parts) + "."

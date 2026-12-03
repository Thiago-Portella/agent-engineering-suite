# Role: policy
"""Política pura para guarda MCP do orchestrator, detecção de perfil e guardrail único de MVI."""

from typing import Any

from suite.policies.mcp_tools_catalog import TOOLS_CATALOG

SUITE_MCP_SERVER_NAMES: frozenset[str] = frozenset(
    {
        "agent-engineering-suite",
        "agent-engineering-suite_agent-engineering-suite",
    }
)

ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS: frozenset[str] = frozenset(
    str(item["name"]) for item in TOOLS_CATALOG if str(item["name"]) != "record_review_verdict"
)

_ORDERED_SUITE_MCP_PREFIXES: tuple[str, ...] = tuple(
    sorted((f"mcp_{name}_" for name in SUITE_MCP_SERVER_NAMES), key=len, reverse=True)
)


def is_suite_mcp_server(server_name: str) -> bool:
    """Retorna True se o nome normalizado pertence ao servidor MCP oficial da suíte."""
    return str(server_name or "").strip().lower() in SUITE_MCP_SERVER_NAMES


def extract_mcp_server_and_tool(tool_name: str, args: dict[str, Any]) -> tuple[str, str] | None:
    """Extrai (server_name, mcp_tool_name) de chamadas MCP, list_resources, read_resource ou prefixo mcp_."""
    cleaned_name = str(tool_name or "").strip()
    lower_name = cleaned_name.lower()
    if not lower_name:
        return None

    low_args = {str(k).lower(): v for k, v in args.items()} if isinstance(args, dict) else {}

    if lower_name == "call_mcp_tool":
        server = str(
            low_args.get("servername") or low_args.get("server_name") or low_args.get("server") or ""
        ).strip()
        tool = str(
            low_args.get("toolname") or low_args.get("tool_name") or low_args.get("name") or ""
        ).strip()
        return (server, tool)

    if lower_name in {"list_resources", "read_resource"}:
        server = str(
            low_args.get("servername") or low_args.get("server_name") or low_args.get("server") or ""
        ).strip()
        return (server, lower_name)

    if not lower_name.startswith("mcp_"):
        return None

    # Reconhece primeiro os prefixos canônicos da suíte (inclusive alias composto com underscore).
    for prefix in _ORDERED_SUITE_MCP_PREFIXES:
        if lower_name.startswith(prefix):
            server = prefix[len("mcp_") : -1]
            tool = cleaned_name[len(prefix) :].strip()
            return (server, tool)

    remainder = cleaned_name[4:]
    if "_" not in remainder:
        return (remainder.strip(), "")
    server_part, tool_part = remainder.split("_", 1)
    return (server_part.strip(), tool_part.strip())


def has_explicit_orchestrator_identity(payload: dict[str, Any]) -> bool:
    """Retorna True quando o payload declara explicitamente o papel orchestrator."""
    if not isinstance(payload, dict):
        return False
    for key in ("agentName", "agentRole", "agent"):
        if str(payload.get(key) or "").strip().lower() == "orchestrator":
            return True
    return False


def detect_orchestrator_session(
    payload: dict[str, Any],
    stored_role: str,
    has_spawned_subagent: bool,
    has_direct_root_edit: bool,
) -> bool:
    """Resolve de forma determinística se a sessão opera sob o perfil restrito orchestrator."""
    role = str(stored_role or "").strip().lower()
    if role == "orchestrator":
        return True
    if has_explicit_orchestrator_identity(payload):
        return True
    return role == "main" and bool(has_spawned_subagent) and (not bool(has_direct_root_edit))


def evaluate_orchestrator_mcp_access(
    is_orchestrator: bool,
    server_name: str,
    tool_name: str,
) -> dict[str, Any]:
    """Aplica allowlist física de 17/18 ferramentas MCP apenas para sessões orchestrator."""
    if not is_orchestrator:
        return {"decision": "allow"}

    if not is_suite_mcp_server(server_name):
        return {
            "decision": "deny",
            "reason": (
                f"ORCHESTRATOR MCP GUARD: servidor MCP externo '{server_name}' bloqueado no orchestrator; "
                "delegue a um especialista externo (1º Degrau) ou via define_subagent(EnableMCPTools=true) (3º Degrau)."
            ),
        }

    clean_tool = str(tool_name or "").strip().lower()
    if clean_tool == "record_review_verdict":
        return {
            "decision": "deny",
            "reason": "ORCHESTRATOR MCP GUARD: 'record_review_verdict' é exclusiva de spec-reviewer e security-reviewer.",
        }

    if clean_tool not in ORCHESTRATOR_ALLOWED_SUITE_MCP_TOOLS:
        return {
            "decision": "deny",
            "reason": (
                f"ORCHESTRATOR MCP GUARD: ferramenta MCP '{tool_name}' não está na allowlist de governança do orchestrator."
            ),
        }

    return {"decision": "allow"}


def should_trigger_mvi_stop_guard(
    is_git_repo: bool,
    has_mvi_context: bool,
    already_prompted: bool,
    has_code_edits: bool,
) -> bool:
    """Dispara o guardrail único de contexto MVI apenas em repo Git com edição real e sem aviso prévio."""
    return bool(is_git_repo and has_code_edits and (not has_mvi_context) and (not already_prompted))


def format_commit_reminder(has_pending_git_changes: bool) -> str:
    """Retorna lembrete discreto e não-bloqueante de commit quando houver alterações pendentes no Git."""
    if not has_pending_git_changes:
        return ""
    return (
        "[SUITE-COMMIT] Alterações certificadas pendentes no Git: finalize com Conventional Commit "
        "(smart-commit-worktrees) quando apropriado e confirme com o usuário antes de git push."
    )

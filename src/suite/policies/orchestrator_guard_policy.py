# Role: policy
"""Política pura para guarda MCP do orchestrator, detecção de perfil e guardrail único de MVI."""

import json
import re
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
_SUBAGENT_ROLE_KEYS: tuple[str, ...] = (
    "typename",
    "type_name",
    "subagenttype",
    "subagent_type",
    "agent_role",
    "agentrole",
    "agentname",
    "agent",
    "subagent",
    "role",
    "name",
)
_NESTED_ROLE_KEYS: frozenset[str] = frozenset({*_SUBAGENT_ROLE_KEYS, "suggested_agent", "suggestedagent", "type"})
_SWARM_LIST_ROLE_KEYS: frozenset[str] = frozenset(
    {"agents", "subagents", "roles", "types", "type_names", "typenames", "workers", "members"}
)
_WORKFLOW_SCRIPT_PATH_KEYS: tuple[str, ...] = ("scriptpath", "script_path", "path", "file")
_WORKFLOW_NESTED_ARG_KEYS: tuple[str, ...] = ("args", "arguments", "input", "tool_input")
_EXPLICIT_ORCHESTRATOR_KEYS: tuple[str, ...] = (
    "agentName",
    "agentRole",
    "agent",
    "agent_role",
    "subagentType",
    "subagent_type",
    "typeName",
    "type_name",
)
_INLINE_SPEC_WAVE_RE = re.compile(r"\bspec_wave\b", re.IGNORECASE)
_INLINE_ORCH_SPAWN_RE = re.compile(
    r"""(?:\b(?:type_?name|subagent_?type|agent_?role|agent_?name|suggested_?agent|subagent|agent|role|name)\s*[:=]\s*["']\s*orchestrator\s*["']|\bagent\s*\(\s*["']\s*orchestrator\s*["'])""",
    re.IGNORECASE,
)


def _has_orchestrator_in_nested_args(value: Any, *, key_hint: str = "", depth: int = 0) -> bool:
    """Inspeciona recursivamente argumentos de swarm/run_workflow em busca de papel/tipo 'orchestrator'."""
    if depth > 10 or value is None:
        return False
    if isinstance(value, dict):
        for raw_k, raw_v in value.items():
            lk = str(raw_k).strip().lower()
            if lk in _NESTED_ROLE_KEYS and isinstance(raw_v, str) and raw_v.strip().lower() == "orchestrator":
                return True
            if lk in _WORKFLOW_SCRIPT_PATH_KEYS and isinstance(raw_v, str):
                if raw_v.strip().replace("\\", "/").lower().rsplit("/", 1)[-1] == "spec_wave.py":
                    return True
            if _has_orchestrator_in_nested_args(raw_v, key_hint=lk, depth=depth + 1):
                return True
        return False
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and key_hint in _SWARM_LIST_ROLE_KEYS and item.strip().lower() == "orchestrator":
                return True
            if _has_orchestrator_in_nested_args(item, key_hint=key_hint, depth=depth + 1):
                return True
        return False
    if isinstance(value, str):
        stripped = value.strip()
        if key_hint in _NESTED_ROLE_KEYS and stripped.lower() == "orchestrator":
            return True
        if len(stripped) >= 2 and ((stripped[0] == "{" and stripped[-1] == "}") or (stripped[0] == "[" and stripped[-1] == "]")):
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return _has_orchestrator_in_nested_args(parsed, key_hint=key_hint, depth=depth + 1)
    return False


def is_spec_wave_workflow_call(tool_name: str, tool_input: dict[str, Any] | None = None) -> bool:
    """Retorna True se run_workflow referenciar spec_wave.py ou spawn inline/args de orchestrator."""
    if str(tool_name or "").strip().lower() != "run_workflow":
        return False
    args = tool_input if isinstance(tool_input, dict) else {}
    low_args = {str(k).strip().lower(): v for k, v in args.items()}
    for key in _WORKFLOW_SCRIPT_PATH_KEYS:
        raw_path = low_args.get(key)
        if isinstance(raw_path, str):
            norm_path = raw_path.strip().replace("\\", "/").lower()
            if norm_path.split("/")[-1] == "spec_wave.py":
                return True
    raw_script = low_args.get("script")
    if isinstance(raw_script, str) and (
        _INLINE_SPEC_WAVE_RE.search(raw_script) or _INLINE_ORCH_SPAWN_RE.search(raw_script)
    ):
        return True
    for nested_key in _WORKFLOW_NESTED_ARG_KEYS:
        if nested_key in low_args and _has_orchestrator_in_nested_args(low_args.get(nested_key)):
            return True
    return False


def evaluate_sub_orchestrator_recursion_guard(
    parent_root_id: str,
    tool_name: str,
    tool_input: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Trava física PreToolUse (max_depth=1): proíbe Sub-Orchestrator de invocar orchestrator, swarm ou spec_wave.py."""
    if not str(parent_root_id or "").strip():
        return True, ""
    clean_tool = str(tool_name or "").strip().lower()
    args = tool_input if isinstance(tool_input, dict) else {}
    if clean_tool == "invoke_subagent":
        low_args = {str(k).strip().lower(): v for k, v in args.items()}
        for key in _SUBAGENT_ROLE_KEYS:
            val = low_args.get(key)
            if isinstance(val, str) and val.strip().lower() == "orchestrator":
                return (
                    False,
                    "SUB-ORCHESTRATOR RECURSION GUARD (max_depth=1): Sub-Orchestrator em profundidade 1 "
                    "não pode invocar outro 'orchestrator' via invoke_subagent.",
                )
        return True, ""
    if clean_tool == "swarm":
        if _has_orchestrator_in_nested_args(args):
            return (
                False,
                "SUB-ORCHESTRATOR RECURSION GUARD (max_depth=1): Sub-Orchestrator em profundidade 1 "
                "não pode lançar 'orchestrator' via swarm.",
            )
        return True, ""
    if is_spec_wave_workflow_call(clean_tool, args):
        return (
            False,
            "SUB-ORCHESTRATOR RECURSION GUARD (max_depth=1): Sub-Orchestrator em profundidade 1 "
            "não pode executar 'spec_wave.py' ou lançar 'orchestrator' via run_workflow.",
        )
    return True, ""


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
    for key in _EXPLICIT_ORCHESTRATOR_KEYS:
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
    """Aplica allowlist física de 29/30 ferramentas MCP apenas para sessões orchestrator."""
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

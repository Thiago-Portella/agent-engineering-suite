# Role: policy
"""Política pura de acoplamento entre agentes, impacto escalonado, sandbox read-only, anti-spoofing e SHA-256."""

import hashlib
from collections.abc import Mapping
from typing import Any

from suite.policies.change_impact_policy import exceeds_substantial_change_threshold, is_critical_runtime_config, is_reviewable_entrypoint_or_tool
from suite.policies.code_hygiene_policy import is_production_code_file
from suite.policies.readonly_command_policy import (
    BACKTICK_OR_SUBSHELL_RE as BACKTICK_OR_SUBSHELL_RE,
    FORBIDDEN_UNQUOTED_TOKEN_RE as FORBIDDEN_UNQUOTED_TOKEN_RE,
    SAFE_GIT_READONLY_SUBCOMMANDS as SAFE_GIT_READONLY_SUBCOMMANDS,
    SAFE_READONLY_PREFIXES as SAFE_READONLY_PREFIXES,
    SAFE_SUITE_CLI_SUBCOMMANDS as SAFE_SUITE_CLI_SUBCOMMANDS,
    SHELL_CHAIN_OR_INLINE_RE as SHELL_CHAIN_OR_INLINE_RE,
    _parse_suite_or_python_head as _parse_suite_or_python_head,
    diagnose_readonly_command_block as diagnose_readonly_command_block,
    is_safe_readonly_command as is_safe_readonly_command,
    is_smoke_probe_command as is_smoke_probe_command,
)
from suite.policies.sensitive_path_policy import is_sensitive_production_path

READONLY_AGENT_ROLES, REQUIRED_REVIEWER_ROLES = frozenset({"spec-reviewer", "security-reviewer", "context-scout"}), ("spec-reviewer", "security-reviewer")
TOP_LEVEL_AGENT_ROLES, GENERIC_SPAWN_ROLES = frozenset({"main", "orchestrator"}), frozenset({"", "main", "subagent", "run_workflow", "swarm", "self"})
ELASTIC_WORKFLOW_MIN_SLOTS = 32
SAFE_READONLY_MCP_TOOLS = frozenset({"suite_status", "presence_status", "check_code_gates", "gate_status", "telemetry_scan", "project_query", "record_review_verdict", "code_intel"})

def normalize_agent_role(raw_role: str) -> str:
    """Normaliza o identificador do papel do subagente em kebab-case minúsculo."""
    return clean if (clean := (raw_role or "").strip().lower()) else "main"
def is_top_level_agent_role(role: str) -> bool:
    """Retorna True se o papel explícito pertence a uma sessão coordenadora de topo."""
    return (role or "").strip().lower() in TOP_LEVEL_AGENT_ROLES
def compute_spawn_pool_params(tool_name: str, args: dict[str, Any]) -> tuple[str, int]:
    """Calcula (agent_role, remaining_slots) elástico para workflows e spawns tipados."""
    clean_tool, safe_args = tool_name.strip().lower() if isinstance(tool_name, str) else "", args if isinstance(args, dict) else {}
    is_workflow_pool = clean_tool in {"run_workflow", "swarm"}
    candidates: list[int] = [ELASTIC_WORKFLOW_MIN_SLOTS if is_workflow_pool else 1]
    for src in (safe_args, safe_args.get("Args"), safe_args.get("args")):
        if isinstance(src, dict):
            if type(raw_n := src.get("n")) is int: candidates.append(raw_n)
            candidates.extend(len(seq) for key in ("tasks", "items", "partitions") if isinstance(seq := src.get(key), (list, tuple)))
    slots = max(candidates)
    if is_workflow_pool: return "subagent", slots
    for key in ("TypeName", "name"):
        if isinstance(val := safe_args.get(key), str) and (clean_val := val.strip()): return normalize_agent_role(clean_val), slots
    return "subagent", slots
def resolve_preserved_role(existing_role: str, candidate_role: str) -> str:
    """Preserva papel específico já atribuído, impedindo rebaixamento para papel genérico."""
    norm_existing = existing_role.strip().lower() if isinstance(existing_role, str) else ""
    norm_candidate = candidate_role.strip().lower() if isinstance(candidate_role, str) else ""
    if norm_candidate not in GENERIC_SPAWN_ROLES: return norm_candidate
    if norm_existing not in GENERIC_SPAWN_ROLES: return norm_existing
    return normalize_agent_role(norm_existing if norm_existing else norm_candidate)
def is_readonly_agent_role(agent_role: str) -> bool:
    """Retorna True se a sessão pertence a um batedor ou revisor estritamente somente-leitura."""
    return normalize_agent_role(agent_role) in READONLY_AGENT_ROLES
def is_safe_readonly_mcp_tool(tool_name: str) -> bool:
    """Permite apenas ferramentas MCP somente-leitura (mais record_review_verdict) para revisores/scouts."""
    return (tool_name or "").strip().lower() in SAFE_READONLY_MCP_TOOLS

def _is_impact_file(path: str) -> bool: return is_production_code_file(path) or is_critical_runtime_config(path) or is_reviewable_entrypoint_or_tool(path)

def requires_independent_reviews(touched_files: list[str], new_prod_files: list[str], *, sensitive_paths: list[str] | tuple[str, ...] | None = None, changed_lines_by_file: Mapping[str, int] | None = None) -> bool:
    """Gate Escalonado: módulo novo, >=2 arquivos, sensível, config crítica, entrypoint/tool ou >=30 linhas."""
    if any(_is_impact_file(p) for p in new_prod_files) or len({p for p in touched_files if _is_impact_file(p)}) >= 2: return True
    if any(is_sensitive_production_path(p, sensitive_paths) or is_critical_runtime_config(p) or is_reviewable_entrypoint_or_tool(p) for p in touched_files): return True
    return bool(changed_lines_by_file) and exceeds_substantial_change_threshold(changed_lines_by_file)

def compute_files_snapshot_digest(file_entries: list[tuple[str, str]]) -> str:
    """Calcula um digest SHA-256 determinístico ordenando pares (caminho_relativo, sha256_conteudo)."""
    canonical = sorted((path.replace("\\", "/").strip(), content_hash) for path, content_hash in file_entries)
    return hashlib.sha256("\n".join(f"{p}:{h}" for p, h in canonical).encode("utf-8")).hexdigest()

def validate_review_verdict_submission(conv_id: str, root_session_id: str, actual_session_role: str, claimed_reviewer_role: str, verdict: str) -> str | None:
    """Retorna mensagem de erro se houver tentativa de falsificação de revisão, ou None se legítima."""
    norm_claimed = normalize_agent_role(claimed_reviewer_role)
    if norm_claimed not in REQUIRED_REVIEWER_ROLES: return f"Papel de revisor inválido: '{claimed_reviewer_role}'. Use {REQUIRED_REVIEWER_ROLES}."
    if not conv_id or conv_id == root_session_id:
        return (
            "Anti-Spoofing: a sessão coordenadora raiz não pode auto-aprovar código; "
            "passe o seu próprio Conversation ID (subagente revisor), não o da sessão raiz, "
            f"ou invoque o subagente '{norm_claimed}'."
        )
    norm_actual = normalize_agent_role(actual_session_role)
    if norm_actual not in REQUIRED_REVIEWER_ROLES: return f"Anti-Spoofing: a sessão '{conv_id}' possui papel '{norm_actual}' e não pertence ao corpo de revisores independentes."
    if norm_actual != norm_claimed: return f"Anti-Spoofing: a sessão '{conv_id}' possui papel real '{norm_actual}' e não pode assinar veredito como '{norm_claimed}'."
    if verdict.strip().upper() not in {"APPROVED", "REJECTED"}: return "Veredito inválido: use 'APPROVED' ou 'REJECTED'."
    return None

def missing_or_stale_reviews(
    verdicts_by_role: dict[str, dict[str, Any]],
    current_digest: str,
    *,
    current_prod_digest: str | None = None,
) -> list[str]:
    """Retorna quais revisores independentes faltam aprovar ou estão com SHA-256 expirado."""
    pending: list[str] = []
    for req_role in REQUIRED_REVIEWER_ROLES:
        rec = verdicts_by_role.get(req_role)
        if not rec:
            pending.append(f"{req_role} (pendente)")
        elif str(rec.get("verdict") or "").upper() != "APPROVED":
            pending.append(f"{req_role} (veredito: {rec.get('verdict', 'REJECTED')})")
        elif rec.get("files_digest") != current_digest:
            prod_ok = (
                req_role == "security-reviewer"
                and bool(current_prod_digest)
                and rec.get("prod_files_digest") == current_prod_digest
            )
            if not prod_ok:
                pending.append(f"{req_role} (expirado por edição posterior ao laudo)")
    return pending


def should_require_reviews_after_integration(
    requires_reviews: bool,
    pending_reviews: list[str] | tuple[str, ...],
    integration_assessment: Mapping[str, Any] | None,
) -> tuple[bool, list[str], str]:
    """Aplica certificação em 2 níveis fail-closed: dispensa revisão duplicada só em merge limpo certificado."""
    pending_list = list(pending_reviews)
    if (
        requires_reviews
        and pending_list
        and isinstance(integration_assessment, Mapping)
        and integration_assessment.get("skip_topo_reviews") is True
    ):
        return False, [], str(integration_assessment.get("reason") or "clean_merge_of_approved_sub_orchestrators")
    return bool(requires_reviews), pending_list, ""


_WF_RESULT_KEYS = ("toolResult", "tool_result", "toolResponse", "tool_response", "toolOutput", "tool_output", "response", "result", "output", "content", "text")
_WF_SUB_ENVELOPE_KEYS = ("task", "workflow", "result", "output", "response")
_BG_WORKFLOW_STATUSES = frozenset({"running", "background", "queued"})
_TERMINAL_WORKFLOW_STATUSES = frozenset({"completed", "complete", "succeeded", "success", "failed", "error", "done", "cancelled", "canceled", "finished", "ok"})
_MAX_BG_LAUNCH_BANNER_CHARS = 400
_BG_WORKFLOW_MARKERS = ("running as a background task", "background task with task id")
_WF_CHILD_STR_KEYS = ("workflowId", "workflow_id", "parentConversationId", "parent_conversation_id")
_WF_CHILD_BOOL_KEYS = ("isWorkflowAgent", "is_workflow_agent")
_WF_CHILD_FINISH_SUFFIX = "When you are done, call the finish tool with your result."

def _is_terminal_or_sync_dict(mapping: dict[str, Any]) -> bool:
    return mapping.get("async") is False or mapping.get("background") is False or str(mapping.get("status") or "").strip().lower() in _TERMINAL_WORKFLOW_STATUSES

def _is_bg_launch_banner(text: str) -> bool:
    clean = text.strip()
    return bool(clean) and len(clean) <= _MAX_BG_LAUNCH_BANNER_CHARS and any(m in clean.lower() for m in _BG_WORKFLOW_MARKERS)

def _inspect_content_blocks(blocks: list[Any] | tuple[Any, ...]) -> bool:
    for blk in blocks:
        if isinstance(blk, str) and _is_bg_launch_banner(blk): return True
        if isinstance(blk, dict) and str(blk.get("type") or "").strip().lower() in {"", "text"} and isinstance(txt := blk.get("text"), str) and _is_bg_launch_banner(txt): return True
    return False

def _inspect_envelope_dict(env: dict[str, Any], depth: int = 0) -> bool | None:
    if _is_terminal_or_sync_dict(env): return False
    if env.get("async") is True or env.get("background") is True or str(env.get("status") or "").strip().lower() in _BG_WORKFLOW_STATUSES: return True
    if depth >= 2: return None
    sub_results = [_inspect_envelope_dict(sub, depth + 1) for key in _WF_SUB_ENVELOPE_KEYS if isinstance(sub := env.get(key), dict)]
    if False in sub_results: return False
    if True in sub_results: return True
    if isinstance(txt := env.get("text"), str) and _is_bg_launch_banner(txt): return True
    content = env.get("content")
    if (isinstance(content, str) and _is_bg_launch_banner(content)) or (isinstance(content, (list, tuple)) and _inspect_content_blocks(content)): return True
    return None

def is_background_workflow_launch(payload: dict[str, Any]) -> bool:
    """Retorna True se PostToolUse indicar execução assíncrona/background de run_workflow ou swarm."""
    if not isinstance(payload, dict): return False
    containers = [payload, *(tc for k in ("toolCall", "tool_call") if isinstance(tc := payload.get(k), dict))]
    if any(_is_terminal_or_sync_dict(c) for c in containers): return False
    envelopes = [container[k] for container in containers for k in _WF_RESULT_KEYS if k in container]
    dict_results = [_inspect_envelope_dict(val, 0) for val in envelopes if isinstance(val, dict)]
    if False in dict_results: return False
    if payload.get("async") is True or payload.get("background") is True or True in dict_results: return True
    for val in envelopes:
        if isinstance(val, str) and _is_bg_launch_banner(val): return True
        if isinstance(val, (list, tuple)) and _inspect_content_blocks(val): return True
    return False


def _strip_trailing_metadata(text: str) -> str:
    cleaned = text.strip()
    close_tag = "</ADDITIONAL_METADATA>"
    if cleaned.endswith(close_tag):
        body = cleaned[: -len(close_tag)]
        start = body.rfind("<ADDITIONAL_METADATA>")
        if start != -1 and close_tag not in body[start:]:
            return body[:start].strip()
    return cleaned


def is_workflow_child_payload(payload: dict[str, Any]) -> bool:
    """Identifica filho de workflow por metadado explícito ou sufixo estrito de finish tool."""
    if not isinstance(payload, dict):
        return False
    if any(isinstance(val := payload.get(k), str) and val.strip() for k in _WF_CHILD_STR_KEYS):
        return True
    if any(payload.get(k) is True for k in _WF_CHILD_BOOL_KEYS):
        return True
    text = _strip_trailing_metadata(str(payload.get("lastUserInput") or ""))
    if text.startswith("<USER_REQUEST>"):
        text = text[len("<USER_REQUEST>") :].strip()
    if text.endswith("</USER_REQUEST>"):
        text = _strip_trailing_metadata(text[: -len("</USER_REQUEST>")])
    return text.endswith(_WF_CHILD_FINISH_SUFFIX)

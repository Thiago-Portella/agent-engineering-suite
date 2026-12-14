# Role: policy
"""
Política pura de acoplamento entre agentes, impacto escalonado de revisão,
sandbox somente-leitura anti-chaining, anti-spoofing de vereditos e digest SHA-256.
"""

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from suite.policies.change_impact_policy import exceeds_substantial_change_threshold, is_critical_runtime_config, is_reviewable_entrypoint_or_tool
from suite.policies.code_hygiene_policy import is_production_code_file
from suite.policies.sensitive_path_policy import is_sensitive_production_path

READONLY_AGENT_ROLES = frozenset({"spec-reviewer", "security-reviewer", "context-scout"})
REQUIRED_REVIEWER_ROLES = ("spec-reviewer", "security-reviewer")
TOP_LEVEL_AGENT_ROLES: frozenset[str] = frozenset({"main", "orchestrator"})
GENERIC_SPAWN_ROLES = frozenset({"", "main", "subagent", "run_workflow", "swarm", "self"})
ELASTIC_WORKFLOW_MIN_SLOTS = 32

SAFE_READONLY_MCP_TOOLS = frozenset({
    "suite_status", "presence_status", "check_code_gates", "gate_status",
    "telemetry_scan", "project_query", "record_review_verdict", "code_intel",
})

QUOTED_STRING_RE = re.compile(r"""(?:'[^']*'|"[^"]*")""")
TOKEN_SPLIT_RE = re.compile(r"""[^\s"']+|"[^"]*"|'[^']*'""")
BACKTICK_OR_SUBSHELL_RE = re.compile(r"(?:`|\$\()")
FORBIDDEN_UNQUOTED_TOKEN_RE = re.compile(
    r"^(?:-(?:c|e|command|encodedcommand|delete|exec|execdir|ok)|--(?:pre|pre-glob|config-env)|"
    r"rm|del|erase|rmdir|mv|cp|tee|curl|wget|invoke-webrequest|"
    r"remove-item|set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|clear-content|set-item)$"
    r"|fsmonitor",
    re.IGNORECASE,
)

SHELL_CHAIN_OR_INLINE_RE = re.compile(
    r"(?:"
    r"[;|&]|"
    r">>|>|<|"
    r"(?:^|\s)-(?:c|e|command|encodedcommand)(?:\s|['\"]|$)|"
    r"\b(?:rm|del|erase|rmdir|mv|cp|tee|curl|wget|invoke-webrequest)\b|"
    r"\b(?:remove-item|set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|clear-content|set-item)\b|"
    r"\bgit\s+(?:checkout|reset|clean|commit|merge|rebase|cherry-pick|stash|apply|am|push|pull)\b"
    r")",
    re.IGNORECASE,
)

SAFE_SUITE_CLI_SUBCOMMANDS = (
    "status", "presence status", "check-gates", "gate-status",
    "review-verdict", "telemetry scan", "project query", "code-intel",
)

SAFE_READONLY_PREFIXES = (
    "git status", "git diff", "git log", "git show", "git rev-parse",
    "rg ", "grep ", "ls", "dir", "get-childitem", "get-content", "select-string",
    "type ", "cat ", "head ", "tail ", "wc ", "pytest",
    "cargo test", "cargo check", "go test", "dotnet test", "npm test", "npx vitest",
)


def normalize_agent_role(raw_role: str) -> str:
    """Normaliza o identificador do papel do subagente em kebab-case minúsculo."""
    clean = (raw_role or "").strip().lower()
    return clean if clean else "main"


def is_top_level_agent_role(role: str) -> bool:
    """Retorna True se o papel explícito pertence a uma sessão coordenadora de topo."""
    return (role or "").strip().lower() in TOP_LEVEL_AGENT_ROLES


def compute_spawn_pool_params(tool_name: str, args: dict[str, Any]) -> tuple[str, int]:
    """Calcula (agent_role, remaining_slots) elástico para workflows e spawns tipados."""
    clean_tool = tool_name.strip().lower() if isinstance(tool_name, str) else ""
    safe_args = args if isinstance(args, dict) else {}
    is_workflow_pool = clean_tool in {"run_workflow", "swarm"}
    candidates: list[int] = [ELASTIC_WORKFLOW_MIN_SLOTS if is_workflow_pool else 1]
    for src in (safe_args, safe_args.get("Args"), safe_args.get("args")):
        if isinstance(src, dict):
            raw_n = src.get("n")
            if type(raw_n) is int:
                candidates.append(raw_n)
            for key in ("tasks", "items", "partitions"):
                seq = src.get(key)
                if isinstance(seq, (list, tuple)):
                    candidates.append(len(seq))
    slots = max(candidates)
    if is_workflow_pool:
        return "subagent", slots
    for key in ("TypeName", "name"):
        val = safe_args.get(key)
        if isinstance(val, str):
            clean_val = val.strip()
            if clean_val:
                return normalize_agent_role(clean_val), slots
    return "subagent", slots


def resolve_preserved_role(existing_role: str, candidate_role: str) -> str:
    """Preserva papel específico já atribuído, impedindo rebaixamento para papel genérico."""
    norm_existing = existing_role.strip().lower() if isinstance(existing_role, str) else ""
    norm_candidate = candidate_role.strip().lower() if isinstance(candidate_role, str) else ""
    if norm_candidate not in GENERIC_SPAWN_ROLES:
        return norm_candidate
    if norm_existing not in GENERIC_SPAWN_ROLES:
        return norm_existing
    return normalize_agent_role(norm_existing if norm_existing else norm_candidate)


def is_readonly_agent_role(agent_role: str) -> bool:
    """Retorna True se a sessão pertence a um batedor ou revisor estritamente somente-leitura."""
    return normalize_agent_role(agent_role) in READONLY_AGENT_ROLES


def is_safe_readonly_mcp_tool(tool_name: str) -> bool:
    """Permite apenas ferramentas MCP somente-leitura (mais record_review_verdict) para revisores/scouts."""
    clean = (tool_name or "").strip().lower()
    return clean in SAFE_READONLY_MCP_TOOLS


def _has_forbidden_unquoted_token(tokens: list[str], allow_summary_arg: bool) -> bool:
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        low_tok = tok.lower()
        if allow_summary_arg and low_tok == "--summary":
            skip_next = True
            continue
        if FORBIDDEN_UNQUOTED_TOKEN_RE.search(tok) or (
            low_tok.startswith("-c") and not low_tok.startswith("--color") and not low_tok.startswith("-color")
        ):
            return True
    return False


def is_safe_readonly_command(cmd_line: str) -> bool:
    """Valida de forma pura se um comando único sem encadeamento é seguro para agentes somente-leitura."""
    norm = " ".join((cmd_line or "").strip().split())
    if not norm:
        return True
    if BACKTICK_OR_SUBSHELL_RE.search(norm):
        return False
    unquoted = QUOTED_STRING_RE.sub('""', norm)
    if SHELL_CHAIN_OR_INLINE_RE.search(unquoted):
        return False
    dequoted_tokens = [tok for tok in (re.sub(r"""^['"]|['"]$""", "", t) for t in TOKEN_SPLIT_RE.findall(norm)) if tok]
    clean_low = " ".join(dequoted_tokens).lower().lstrip("& ")

    for marker in ("suite-cli.cmd ", "suite-cli ", "suite_cli.py "):
        if marker in clean_low:
            tail = clean_low.split(marker, 1)[1].strip()
            valid_sub = any(tail == sub or tail.startswith(sub + " ") for sub in SAFE_SUITE_CLI_SUBCOMMANDS)
            return valid_sub and not _has_forbidden_unquoted_token(dequoted_tokens, allow_summary_arg=tail.startswith("review-verdict"))

    if _has_forbidden_unquoted_token(dequoted_tokens, allow_summary_arg=False):
        return False

    for dev_marker in ("tools/dev.py ", "tools\\dev.py "):
        if dev_marker in clean_low:
            tail = clean_low.split(dev_marker, 1)[1].strip()
            return tail in {"check", "doctor"}

    if any(clean_low == pref.strip() or clean_low.startswith(pref) for pref in SAFE_READONLY_PREFIXES):
        return True
    if re.search(r"^(?:\S*python[0-9.]*(?:\.exe)?|py(?:\.exe)?)\s+(?:-b\s+)?-m\s+pytest\b", clean_low):
        return True
    return False


def _is_impact_file(path: str) -> bool:
    return is_production_code_file(path) or is_critical_runtime_config(path) or is_reviewable_entrypoint_or_tool(path)


def requires_independent_reviews(
    touched_files: list[str],
    new_prod_files: list[str],
    *,
    sensitive_paths: list[str] | tuple[str, ...] | None = None,
    changed_lines_by_file: Mapping[str, int] | None = None,
) -> bool:
    """Gate Escalonado: módulo novo, >=2 arquivos, sensível, config crítica, entrypoint/tool ou >=30 linhas."""
    if any(_is_impact_file(p) for p in new_prod_files) or len({p for p in touched_files if _is_impact_file(p)}) >= 2:
        return True
    if any(is_sensitive_production_path(p, sensitive_paths) or is_critical_runtime_config(p) or is_reviewable_entrypoint_or_tool(p) for p in touched_files):
        return True
    return bool(changed_lines_by_file) and exceeds_substantial_change_threshold(changed_lines_by_file)


def compute_files_snapshot_digest(file_entries: list[tuple[str, str]]) -> str:
    """Calcula um digest SHA-256 determinístico ordenando pares (caminho_relativo, sha256_conteudo)."""
    canonical = sorted((path.replace("\\", "/").strip(), content_hash) for path, content_hash in file_entries)
    payload = "\n".join(f"{p}:{h}" for p, h in canonical)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_review_verdict_submission(
    conv_id: str,
    root_session_id: str,
    actual_session_role: str,
    claimed_reviewer_role: str,
    verdict: str,
) -> str | None:
    """Retorna mensagem de erro se houver tentativa de falsificação de revisão, ou None se legítima."""
    norm_claimed = normalize_agent_role(claimed_reviewer_role)
    if norm_claimed not in REQUIRED_REVIEWER_ROLES:
        return f"Papel de revisor inválido: '{claimed_reviewer_role}'. Use {REQUIRED_REVIEWER_ROLES}."
    if not conv_id or conv_id == root_session_id:
        return (
            "Anti-Spoofing: a sessão coordenadora raiz não pode auto-aprovar código; "
            f"invoque o subagente '{norm_claimed}'."
        )
    norm_actual = normalize_agent_role(actual_session_role)
    if norm_actual not in REQUIRED_REVIEWER_ROLES:
        return (
            f"Anti-Spoofing: a sessão '{conv_id}' possui papel '{norm_actual}' e não pertence "
            "ao corpo de revisores independentes."
        )
    if norm_actual != norm_claimed:
        return (
            f"Anti-Spoofing: a sessão '{conv_id}' possui papel real '{norm_actual}' e não pode "
            f"assinar veredito como '{norm_claimed}'."
        )
    if verdict.strip().upper() not in {"APPROVED", "REJECTED"}:
        return "Veredito inválido: use 'APPROVED' ou 'REJECTED'."
    return None


def missing_or_stale_reviews(
    verdicts_by_role: dict[str, dict[str, str]],
    current_digest: str,
) -> list[str]:
    """Retorna quais revisores independentes faltam aprovar ou estão com SHA-256 expirado."""
    pending: list[str] = []
    for req_role in REQUIRED_REVIEWER_ROLES:
        rec = verdicts_by_role.get(req_role)
        if not rec:
            pending.append(f"{req_role} (pendente)")
        elif rec.get("verdict", "").upper() != "APPROVED":
            pending.append(f"{req_role} (veredito: {rec.get('verdict', 'REJECTED')})")
        elif rec.get("files_digest") != current_digest:
            pending.append(f"{req_role} (expirado por edição posterior ao laudo)")
    return pending

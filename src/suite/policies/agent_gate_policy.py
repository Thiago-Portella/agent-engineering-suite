# Role: policy
"""Política pura de acoplamento entre agentes, impacto escalonado, sandbox read-only, anti-spoofing e SHA-256."""

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from suite.policies.change_impact_policy import exceeds_substantial_change_threshold, is_critical_runtime_config, is_reviewable_entrypoint_or_tool
from suite.policies.code_hygiene_policy import is_production_code_file
from suite.policies.sensitive_path_policy import is_sensitive_production_path
from suite.policies.smoke_execution_policy import SAFE_PY_INIT_FLAGS, tokenize_smoke_cmd, validate_pytest_readonly_args, validate_smoke_cmd_tokens

READONLY_AGENT_ROLES, REQUIRED_REVIEWER_ROLES = frozenset({"spec-reviewer", "security-reviewer", "context-scout"}), ("spec-reviewer", "security-reviewer")
TOP_LEVEL_AGENT_ROLES, GENERIC_SPAWN_ROLES = frozenset({"main", "orchestrator"}), frozenset({"", "main", "subagent", "run_workflow", "swarm", "self"})
ELASTIC_WORKFLOW_MIN_SLOTS = 32
SAFE_READONLY_MCP_TOOLS = frozenset({"suite_status", "presence_status", "check_code_gates", "gate_status", "telemetry_scan", "project_query", "record_review_verdict", "code_intel"})

_FLAG_EQ_PREFIX_RE, _FLAG_EQ_UNSAFE_RE, _UNQUOTED_META_RE = re.compile(r"^--[A-Za-z0-9_-]+=$"), re.compile(r"""[\s;|&<>(){}$`"']"""), re.compile(r"[;|&(){}<>]")
BACKTICK_OR_SUBSHELL_RE = re.compile(r"(?:`|\$\(|@\()")
_UNSAFE_UNICODE_PUNCT = frozenset("\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f\u2013\u2014\u2015")
_MUT_CMDS = r"rm|del|erase|rmdir|mv|cp|tee|curl|wget|invoke-webrequest|remove-item|set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|clear-content|set-item|iex|ni|sc|ac|ri|mi|cpi|rni|clc|si|iwr|irm|saps|start-process|invoke-expression|invoke-restmethod"
_BATCH_BACKED_NAMES, _DQ_ANGLE_FLAGS = frozenset({"suite-cli", "npm", "npx", "pnpm", "yarn"}), {"project query": "--sql", "review-verdict": "--summary"}
_RV_JSON_FLAGS, _SQ_DQ_META_RE = (" --evidence-json", " --gaps-json", " --verifications-json"), re.compile(r"[&|<>%!^()]")
_BATCH_ANY_META_RE, _BATCH_AMP_PIPE_RE, _BATCH_ANGLE_RE, _BATCH_PAREN_RE = re.compile(r"[%!^]"), re.compile(r"[&|]"), re.compile(r"[<>]"), re.compile(r"[()]")
FORBIDDEN_UNQUOTED_TOKEN_RE = re.compile(rf"^(?:-(?:c|e|command|encodedcommand|delete|exec|execdir|ok)(?:[=:].*)?|--(?:exec|pre|pre-glob|config-env|output)(?:[=:].*)?|{_MUT_CMDS})$|fsmonitor", re.IGNORECASE)
SHELL_CHAIN_OR_INLINE_RE = re.compile(rf"(?:[;|&(){{}}]|>>|>|<|(?:^|\s)-(?:c|e|command|encodedcommand)(?:\s|['\"]|$)|\b(?:{_MUT_CMDS})\b|\bgit\s+(?:checkout|reset|clean|commit|merge|rebase|cherry-pick|stash|apply|am|push|pull)\b)", re.IGNORECASE)
SAFE_SUITE_CLI_SUBCOMMANDS = ("status", "presence status", "check-gates", "gate-status", "review-verdict", "telemetry scan", "project query", "code-intel", "smoke-probe")
SAFE_READONLY_PREFIXES = ("git status", "git diff", "git log", "git show", "git rev-parse", "rg ", "grep ", "ls", "dir", "get-childitem", "get-content", "select-string", "type ", "cat ", "head ", "tail ", "wc ")
_CARGO_RO = (frozenset({"--locked", "--offline", "--lib", "--bins", "--tests", "--all-targets", "--workspace", "--quiet", "-q", "--verbose", "-v", "--no-fail-fast", "--nocapture", "--"}), frozenset({"--package", "-p", "--bin", "--test", "--features"}))
_JS_RO = (frozenset({"run", "--run", "--silent", "--bail", "--passWithNoTests", "--no-color", "--"}), frozenset({"--reporter", "-t", "--testNamePattern"}))
_RUNNER_ALLOWLIST = {("go", "test"): (frozenset({"-v", "-race", "-short", "-json", "-failfast"}), frozenset({"-run", "-count", "-timeout", "-tags", "-parallel", "-mod"})), ("cargo", "check"): _CARGO_RO, ("cargo", "test"): _CARGO_RO, ("dotnet", "test"): (frozenset({"--no-build", "--no-restore", "--nologo"}), frozenset({"--filter", "--verbosity", "-v", "--configuration"})), ("npx", "vitest"): _JS_RO, ("npm", "test"): _JS_RO}
_SAFE_REPORTERS = frozenset({"default", "basic", "verbose", "dot", "json", "junit", "tap", "tap-flat", "tree", "summary", "spec"})
_RUNNER_VALS = {("go", "-mod"): frozenset({"readonly"}), ("npx", "--reporter"): _SAFE_REPORTERS, ("npm", "--reporter"): _SAFE_REPORTERS}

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
def _has_forbidden_unquoted_token(tokens: list[str], allow_summary_arg: bool) -> bool:
    skip_next = False
    for tok in tokens:
        if skip_next: skip_next = False; continue
        low_tok = tok.lower()
        if allow_summary_arg and low_tok == "--summary": skip_next = True; continue
        if FORBIDDEN_UNQUOTED_TOKEN_RE.search(tok) or (low_tok.startswith("-c") and not low_tok.startswith(("--color", "-color"))): return True
    return False
_SMOKE_PROBE_VALUE_FLAGS = frozenset({"--workspace", "--cmd", "--timeout"})
_PY_EXEC_RE, _SAFE_WS_RE, _SAFE_TIMEOUT_RE = re.compile(r"^(?:python[0-9.]*|py)(?:\.exe)?$", re.IGNORECASE), re.compile(r"^(?:\.|[A-Za-z0-9._-]+(?:[/\\][A-Za-z0-9._-]+)*)$"), re.compile(r"\A(?:0*[1-9]\d*(?:\.\d+)?|0+\.0*[1-9]\d*)\Z")
_ABS_PATH_RE, _SUITE_CLI_PATHS, _SUITE_PY_PATHS = re.compile(r"^(?:[a-z]:/|/(?!/))"), frozenset({"suite-cli", "suite-cli.cmd", "bin/suite-cli", "./bin/suite-cli", "bin/suite-cli.cmd", "./bin/suite-cli.cmd"}), frozenset({"src/suite/controllers/suite_cli.py", "./src/suite/controllers/suite_cli.py"})
def _is_safe_rel_workspace(val: str) -> bool: return bool(_SAFE_WS_RE.fullmatch(val)) and ".." not in val.replace("\\", "/").split("/")

def _parse_suite_or_python_head(tokens: list[str]) -> tuple[str, list[str], int]:
    idx = 1 if (tokens and tokens[0].startswith("PYTHONPATH=") and _is_safe_rel_workspace(tokens[0][11:])) else 0
    if not tokens[idx:]: return "", [], 0
    h_norm = tokens[idx].replace("\\", "/").lower()
    if any(seg.strip() == ".." for seg in h_norm.split("/")): return "", [], 0
    if h_norm in _SUITE_CLI_PATHS or (_ABS_PATH_RE.match(h_norm) and h_norm.endswith(("/bin/suite-cli", "/bin/suite-cli.cmd"))): return "suite-cli", tokens[idx + 1 :], 0
    if not (not any(c in h_norm for c in "/:") or _ABS_PATH_RE.match(h_norm)): return "", [], 0
    if not _PY_EXEC_RE.fullmatch(h_norm.rsplit("/", 1)[-1]): return "", [], 0
    j = idx + 1
    while j < len(tokens) and tokens[j] in SAFE_PY_INIT_FLAGS: j += 1
    if not tokens[j:]: return "", [], 0
    tok_j, rest = tokens[j], tokens[j + 1 :]
    if tok_j == "-m":
        mod = rest[0].lower() if rest else ""
        return ("suite-cli", rest[1:], j) if mod == "suite.controllers.suite_cli" else (("pytest", rest[1:], j) if mod == "pytest" else ("", [], 0))
    s_norm = tok_j.replace("\\", "/").lower()
    if any(seg.strip() == ".." for seg in s_norm.split("/")): return "", [], 0
    if s_norm in _SUITE_PY_PATHS or (_ABS_PATH_RE.match(s_norm) and s_norm.endswith("/src/suite/controllers/suite_cli.py")): return "suite-cli", rest, j
    if s_norm in {"tools/dev.py", "./tools/dev.py"}: return "dev-py", rest, j
    return "", [], 0

def _smoke_probe_cmd_safe(args: list[str]) -> bool:
    i = 0
    while i < len(args):
        flag, eq, inline_val = args[i].partition("="); low_flag = flag.lower()
        if low_flag == "--json":
            if eq: return False
            i += 1; continue
        if low_flag not in _SMOKE_PROBE_VALUE_FLAGS: return False
        has_inline = bool(eq); val = inline_val if has_inline else (args[i + 1] if i + 1 < len(args) else ""); i += 1 if has_inline else 2
        if not val or i > len(args) or (not has_inline and val.startswith("--")) or (low_flag == "--workspace" and not _is_safe_rel_workspace(val)): return False
        if low_flag == "--timeout" and not _SAFE_TIMEOUT_RE.fullmatch(val): return False
        if low_flag == "--cmd" and not ((ct := tokenize_smoke_cmd(val)) and validate_smoke_cmd_tokens(ct)[0]): return False
    return True

def _scan_readonly_cmd(norm: str) -> tuple[list[tuple[str, bool]], list[tuple[str, str, int]]] | None:
    tokens: list[tuple[str, bool]] = []; cur: list[str] = []; quoted_literals: list[tuple[str, str, int]] = []
    n, i = len(norm), 0
    while i < n:
        ch = norm[i]
        if ch in "'\"":
            prefix = "".join(cur); flag_eq_mode = bool(_FLAG_EQ_PREFIX_RE.fullmatch(prefix))
            if prefix and not flag_eq_mode: return None
            close_idx = norm.find(ch, i + 1)
            if close_idx == -1: return None
            inner, nxt = norm[i + 1 : close_idx], close_idx + 1
            if nxt < n and not norm[nxt].isspace(): return None
            if flag_eq_mode and _FLAG_EQ_UNSAFE_RE.search(inner): return None
            tokens.append((prefix + inner, True)); quoted_literals.append((ch, inner, i)); cur, i = [], nxt
        elif ch.isspace():
            if cur: tokens.append(("".join(cur), False)); cur = []
            i += 1
        else: cur.append(ch); i += 1
    if cur: tokens.append(("".join(cur), False))
    if not tokens or any(not is_quoted and _UNQUOTED_META_RE.search(tok) for tok, is_quoted in tokens): return None
    return tokens, quoted_literals
def _is_unsafe_batch_cmd(head_tok: str, norm: str, quoted_literals: list[tuple[str, str, int]], suite_sub: str = "") -> bool:
    base = head_tok.replace("\\", "/").rsplit("/", 1)[-1]
    if not any((head_tok.endswith((".cmd", ".bat")), base.rsplit(".", 1)[0] in _BATCH_BACKED_NAMES)): return False
    if _BATCH_ANY_META_RE.search(norm) or "''" in norm: return True
    angle_flag = _DQ_ANGLE_FLAGS.get(suite_sub, "")
    for q, inner, open_idx in quoted_literals:
        if q == '"' and not inner: return True
        if not any(ch.isspace() for ch in inner) and _BATCH_PAREN_RE.search(inner): return True
        if _BATCH_AMP_PIPE_RE.search(inner) or (_BATCH_ANGLE_RE.search(inner) and (q == "'" or not (angle_flag and " " in inner and norm[:open_idx].rstrip().lower().endswith(f" {angle_flag}")))): return True
    return False
def is_smoke_probe_command(cmd_line: str) -> bool:
    """Detecta invocação de smoke-probe inclusive sob aspas segmentadas (ex.: smoke\"-\"probe), fail-closed."""
    tokens = tokenize_smoke_cmd(" ".join((cmd_line or "").strip().split()), allow_nested_quotes=True)
    if not tokens: return False
    rem = tokens[1:] if tokens[0].startswith("PYTHONPATH=") else tokens
    if not rem: return False
    base, rest = rem[0].replace("\\", "/").rsplit("/", 1)[-1].lower(), rem[1:]
    if base in {"suite-cli", "suite-cli.cmd"}: return [t.lower() for t in rest[:1]] == ["smoke-probe"]
    if not _PY_EXEC_RE.fullmatch(base): return False
    it = iter(rest)
    for tok in it:
        if tok == "-m": return [t.lower() for t in (next(it, ""), next(it, ""))] == ["suite.controllers.suite_cli", "smoke-probe"]
        if tok in {"-W", "-X", "--check-hash-based-pycs"}: next(it, "")
        elif not tok.startswith("-"): return tok.replace("\\", "/").rsplit("/", 1)[-1].lower() == "suite_cli.py" and next(it, "").lower() == "smoke-probe"
    return False
def _is_safe_runner_arg(tok: str, *, forbid_sep: bool = False) -> bool:
    if not tok or tok != tok.strip() or tok.startswith(("-", "/", "\\", "@")) or ":" in tok or '"' in tok or "'" in tok: return False
    return not (forbid_sep and ("/" in tok or "\\" in tok)) and not any(seg.strip() == ".." for seg in tok.replace("\\", "/").split("/"))

def _validate_runner_readonly_args(head_pair: tuple[str, str], rest: list[str]) -> bool:
    bool_flags, val_flags = _RUNNER_ALLOWLIST[head_pair]
    runner, it, has_run, after_sep = head_pair[0], iter(rest), False, False
    for tok in it:
        if tok == "--" and tok in bool_flags: after_sep = True; continue
        if tok in bool_flags: has_run = has_run or (not after_sep and tok in {"run", "--run"}); continue
        if tok.startswith("-"):
            flag, eq, inline_val = tok.partition("=")
            if flag not in val_flags: return False
            val = inline_val if eq else next(it, "")
            allowed = _RUNNER_VALS.get((runner, flag))
            if not _is_safe_runner_arg(val) or (allowed is not None and val not in allowed): return False
        elif (runner in {"npx", "npm"} and tok.lower() in {"init", "watch", "dev"}) or not _is_safe_runner_arg(tok, forbid_sep=(runner == "cargo")): return False
    return head_pair != ("npx", "vitest") or has_run

def _strip_py_init_e(pairs: list[tuple[str, bool]], end: int) -> list[tuple[str, bool]]: return [*[p for p in pairs[:end] if p != ("-E", False)], *pairs[end:]]

def is_safe_readonly_command(cmd_line: str) -> bool:
    """Valida de forma pura se um comando único sem encadeamento é seguro para agentes somente-leitura."""
    raw = cmd_line or ""
    if '\\"' in raw or "\\'" in raw or any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or (c.isspace() and c != " ") or c in _UNSAFE_UNICODE_PUNCT for c in raw): return False
    norm = " ".join(p for p in raw.strip(" ").split(" ") if p)
    if not norm: return True
    scanned = _scan_readonly_cmd(norm)
    if scanned is None: return False
    token_pairs, quoted_literals = scanned
    tokens = [t for t, _ in token_pairs]
    if not tokens[0].strip(): return False
    if tokens[0] != tokens[0].strip(): return False
    head_kind, head_tail, py_init_end = _parse_suite_or_python_head(tokens)
    stripped_pairs = _strip_py_init_e(token_pairs, py_init_end)
    unquoted_check = " ".join(t for t, q in stripped_pairs if not q)
    if BACKTICK_OR_SUBSHELL_RE.search(norm) or SHELL_CHAIN_OR_INLINE_RE.search(unquoted_check): return False
    head_tok = next(iter(tokens[1:] if tokens[0].startswith("PYTHONPATH=") else tokens), "").rstrip(". ").lower()
    sub_lows = [t.lower() for t in head_tail] if head_kind == "suite-cli" else []
    matched = next((s for s in SAFE_SUITE_CLI_SUBCOMMANDS if (p := s.split()) and sub_lows[: len(p)] == p), "") if head_kind == "suite-cli" else ""
    if any(q == "'" and '"' in v and not (matched == "review-verdict" and norm[:o].rstrip(" ").endswith(_RV_JSON_FLAGS) and " " not in v and v.count('"') % 2 == 0 and not _SQ_DQ_META_RE.search(v)) for q, v, o in quoted_literals): return False
    if _is_unsafe_batch_cmd(head_tok, norm, quoted_literals, matched): return False
    safe_tokens = [t for t, _ in stripped_pairs]
    if head_kind == "suite-cli":
        if not matched or (matched == "smoke-probe" and not _smoke_probe_cmd_safe(head_tail[1:])): return False
        return not _has_forbidden_unquoted_token(safe_tokens, allow_summary_arg=(matched == "review-verdict"))
    if len(tokens) >= 2 and (pair := (tokens[0].lower(), tokens[1].lower())) in _RUNNER_ALLOWLIST: return _validate_runner_readonly_args(pair, tokens[2:])
    if _has_forbidden_unquoted_token(safe_tokens, allow_summary_arg=False): return False
    if head_kind == "dev-py": return [t.lower() for t in head_tail] in (["check"], ["doctor"])
    if head_kind == "pytest": return validate_pytest_readonly_args(head_tail)[0]
    if tokens[0].lower() in {"pytest", "pytest.exe"}: return validate_pytest_readonly_args(tokens[1:])[0]
    clean_low = " ".join(tok for tok in tokens if tok).lower()
    return any(clean_low == pref.strip() or clean_low.startswith(pref.rstrip() + " ") for pref in SAFE_READONLY_PREFIXES)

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
    if not conv_id or conv_id == root_session_id: return f"Anti-Spoofing: a sessão coordenadora raiz não pode auto-aprovar código; invoque o subagente '{norm_claimed}'."
    norm_actual = normalize_agent_role(actual_session_role)
    if norm_actual not in REQUIRED_REVIEWER_ROLES: return f"Anti-Spoofing: a sessão '{conv_id}' possui papel '{norm_actual}' e não pertence ao corpo de revisores independentes."
    if norm_actual != norm_claimed: return f"Anti-Spoofing: a sessão '{conv_id}' possui papel real '{norm_actual}' e não pode assinar veredito como '{norm_claimed}'."
    if verdict.strip().upper() not in {"APPROVED", "REJECTED"}: return "Veredito inválido: use 'APPROVED' ou 'REJECTED'."
    return None

def missing_or_stale_reviews(verdicts_by_role: dict[str, dict[str, str]], current_digest: str) -> list[str]:
    """Retorna quais revisores independentes faltam aprovar ou estão com SHA-256 expirado."""
    pending: list[str] = []
    for req_role in REQUIRED_REVIEWER_ROLES:
        rec = verdicts_by_role.get(req_role)
        if not rec: pending.append(f"{req_role} (pendente)")
        elif rec.get("verdict", "").upper() != "APPROVED": pending.append(f"{req_role} (veredito: {rec.get('verdict', 'REJECTED')})")
        elif rec.get("files_digest") != current_digest: pending.append(f"{req_role} (expirado por edição posterior ao laudo)")
    return pending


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

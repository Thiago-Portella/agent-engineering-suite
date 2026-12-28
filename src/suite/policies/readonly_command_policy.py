# Role: policy
"""Política pura de validação fail-closed para comandos read-only de revisores e scouts."""

from __future__ import annotations

import re
from collections.abc import Collection

from suite.policies.smoke_execution_policy import SAFE_PY_INIT_FLAGS, tokenize_smoke_cmd, validate_pytest_readonly_args, validate_smoke_cmd_tokens
from suite.policies.workspace_path_scope_policy import (
    WIN_DRIVE_PREFIX_RE as _WIN_DRIVE_PREFIX_RE,
    is_safe_rel_workspace as _is_safe_rel_workspace,
    is_safe_smoke_workspace as _is_safe_smoke_workspace,
    normalize_abs_workspace_path,
    resolve_smoke_cmd_scope,
)

_norm_abs_workspace = normalize_abs_workspace_path

_FLAG_EQ_PREFIX_RE, _FLAG_EQ_UNSAFE_RE, _UNQUOTED_META_RE = re.compile(r"^--[A-Za-z0-9_-]+=$"), re.compile(r"""[\s;|&<>(){}$`"']"""), re.compile(r"[;|&(){}<>]")
_SAFE_FLAG_EQ_PREFIXES = frozenset({"--format=", "--pretty=", "--regexp=", "--grep=", "--glob="})
_SAFE_FLAG_EQ_UNSAFE_RE = re.compile(r"""[;&<>{}$`"']""")
BACKTICK_OR_SUBSHELL_RE = re.compile(r"(?:`|\$\(|@\()")
_UNSAFE_UNICODE_PUNCT = frozenset("\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f\u2013\u2014\u2015")
_MUT_CMDS = r"rm|del|erase|rmdir|mv|cp|tee|curl|wget|invoke-webrequest|remove-item|set-content|add-content|out-file|new-item|copy-item|move-item|rename-item|clear-content|set-item|iex|ni|sc|ac|ri|mi|cpi|rni|clc|si|iwr|irm|saps|start-process|invoke-expression|invoke-restmethod"
_BATCH_BACKED_NAMES, _DQ_ANGLE_FLAGS = frozenset({"suite-cli", "npm", "npx", "pnpm", "yarn"}), {"project query": "--sql", "review-verdict": "--summary"}
_RV_JSON_FLAGS, _SQ_DQ_META_RE = (" --evidence-json", " --gaps-json", " --verifications-json"), re.compile(r"[&|<>%!^()]")
_BATCH_ANY_META_RE, _BATCH_AMP_PIPE_RE, _BATCH_ANGLE_RE, _BATCH_PAREN_RE = re.compile(r"[%!^]"), re.compile(r"[&|]"), re.compile(r"[<>]"), re.compile(r"[()]")
_BATCH_HINT_META_RE = re.compile(r"[%!^&|<>]")
_BATCH_BLOCK_HINT = " Dica: no Windows .cmd, use 'b64:<base64_utf8>' em --sql/--summary/--*-json ou invoque via 'python -m suite.controllers.suite_cli ...'."
_FORBIDDEN_FLAG_TOKEN_RE = re.compile(r"^(?:-(?:c|e|command|encodedcommand|delete|exec|execdir|ok)(?:[=:].*)?|--(?:exec|pre|pre-glob|config-env|output|exclude-from|exclude-per-directory)(?:[=:].*)?)$|fsmonitor", re.IGNORECASE)
FORBIDDEN_UNQUOTED_TOKEN_RE = re.compile(rf"^(?:-(?:c|e|command|encodedcommand|delete|exec|execdir|ok)(?:[=:].*)?|--(?:exec|pre|pre-glob|config-env|output|exclude-from|exclude-per-directory)(?:[=:].*)?|{_MUT_CMDS})$|fsmonitor", re.IGNORECASE)
SHELL_CHAIN_OR_INLINE_RE = re.compile(rf"(?:[;|&(){{}}]|>>|>|<|(?:^|\s)-(?:c|e|command|encodedcommand)(?:\s|['\"]|$)|\b(?:{_MUT_CMDS})\b|\bgit\s+(?:checkout|reset|clean|commit|merge|rebase|cherry-pick|stash|apply|am|push|pull)\b)", re.IGNORECASE)
SAFE_GIT_READONLY_SUBCOMMANDS = frozenset({"status", "diff", "log", "show", "rev-parse", "ls-files"})
SAFE_SUITE_CLI_SUBCOMMANDS = ("status", "doctor", "presence status", "check-gates", "gate-status", "review-verdict", "telemetry scan", "project query", "code-intel", "smoke-probe")
SAFE_READONLY_PREFIXES = ("git status", "git diff", "git log", "git show", "git rev-parse", "git ls-files", "rg ", "rg.exe ", "grep ", "ls", "dir", "get-childitem", "get-item", "get-content", "select-string", "type ", "cat ", "head ", "tail ", "wc ")
SAFE_PS_PIPE_STAGES = frozenset({"select-object", "format-table", "measure-object", "sort-object"})
_PS_PIPE_STAGE_FORBIDDEN_RE = re.compile(r"[;|&<>(){}$@`]")
_SAFE_PS_PIPE_ARG_RE = re.compile(r"^[A-Za-z0-9_.,*]+$")
_SAFE_PS_PIPE_FLAGS = frozenset({
    "-property", "-first", "-last", "-skip", "-skiplast", "-unique", "-expandproperty", "-excludeproperty", "-index",
    "-autosize", "-wrap", "-hidetableheaders", "-groupby", "-repeatheader", "-view",
    "-line", "-word", "-character", "-sum", "-average", "-maximum", "-minimum", "-allstats", "-ignorewhitespace", "-standarddeviation",
    "-descending", "-casesensitive", "-top", "-bottom", "-stable", "-culture",
})
_DATA_ARG_FLAGS, _GIT_DIR_META_RE = frozenset({"--summary", "--sql"}), re.compile(r"""[;|&<>(){}$`"'\x00]""")
_CARGO_RO = (frozenset({"--locked", "--offline", "--lib", "--bins", "--tests", "--all-targets", "--workspace", "--quiet", "-q", "--verbose", "-v", "--no-fail-fast", "--nocapture", "--"}), frozenset({"--package", "-p", "--bin", "--test", "--features"}))
_JS_RO = (frozenset({"run", "--run", "--silent", "--bail", "--passWithNoTests", "--no-color", "--"}), frozenset({"--reporter", "-t", "--testNamePattern"}))
_RUNNER_ALLOWLIST = {("go", "test"): (frozenset({"-v", "-race", "-short", "-json", "-failfast"}), frozenset({"-run", "-count", "-timeout", "-tags", "-parallel", "-mod"})), ("cargo", "check"): _CARGO_RO, ("cargo", "test"): _CARGO_RO, ("dotnet", "test"): (frozenset({"--no-build", "--no-restore", "--nologo"}), frozenset({"--filter", "--verbosity", "-v", "--configuration"})), ("npx", "vitest"): _JS_RO, ("npm", "test"): _JS_RO}
_SAFE_REPORTERS = frozenset({"default", "basic", "verbose", "dot", "json", "junit", "tap", "tap-flat", "tree", "summary", "spec"})
_RUNNER_VALS = {("go", "-mod"): frozenset({"readonly"}), ("npx", "--reporter"): _SAFE_REPORTERS, ("npm", "--reporter"): _SAFE_REPORTERS}
_SMOKE_PROBE_VALUE_FLAGS = frozenset({"--workspace", "--cmd", "--timeout"})
_PY_EXEC_RE, _SAFE_TIMEOUT_RE = re.compile(r"^(?:python[0-9.]*|py)(?:\.exe)?$", re.IGNORECASE), re.compile(r"\A(?:0*[1-9]\d*(?:\.\d+)?|0+\.0*[1-9]\d*)\Z")
_ABS_PATH_RE, _SUITE_CLI_PATHS, _SUITE_PY_PATHS = re.compile(r"^(?:[a-z]:/|/(?!/))"), frozenset({"suite-cli", "suite-cli.cmd", "bin/suite-cli", "./bin/suite-cli", "bin/suite-cli.cmd", "./bin/suite-cli.cmd"}), frozenset({"src/suite/controllers/suite_cli.py", "./src/suite/controllers/suite_cli.py"})


def _has_forbidden_unquoted_token(
    tokens: list[tuple[str, bool]] | list[str], allow_data_args: bool = False, *, allow_quoted_literals: bool = True,
) -> bool:
    skip_next = False
    for idx, item in enumerate(tokens):
        tok, is_quoted = item if isinstance(item, tuple) else (item, False)
        if skip_next: skip_next = False; continue
        low_tok = tok.lower()
        if allow_data_args and low_tok in _DATA_ARG_FLAGS: skip_next = True; continue
        if _FORBIDDEN_FLAG_TOKEN_RE.search(tok) or (low_tok.startswith("-c") and not low_tok.startswith(("--color", "-color"))): return True
        if (idx == 0 or not is_quoted or not allow_quoted_literals) and FORBIDDEN_UNQUOTED_TOKEN_RE.search(tok): return True
    return False


def _is_safe_git_dir_arg(dir_arg: str) -> bool:
    """Valida diretório para 'git -C <dir>' bloqueando flags, traversal, UNC, ADS e metacaracteres."""
    if not dir_arg or dir_arg != dir_arg.strip() or dir_arg.startswith("-") or _GIT_DIR_META_RE.search(dir_arg): return False
    norm = dir_arg.replace("\\", "/")
    if norm.startswith("//") or any(seg.strip() == ".." for seg in norm.split("/")): return False
    return not (":" in dir_arg and (dir_arg.count(":") != 1 or not _WIN_DRIVE_PREFIX_RE.match(dir_arg)))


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


def _smoke_probe_cmd_safe(args: list[str], allowed_workspaces: tuple[str, ...] = ()) -> bool:
    i, ws_vals, cmd_vals = 0, [], []
    while i < len(args):
        flag, eq, inline_val = args[i].partition("="); low_flag = flag.lower()
        if low_flag == "--json":
            if eq: return False
            i += 1; continue
        if low_flag not in _SMOKE_PROBE_VALUE_FLAGS: return False
        has_inline = bool(eq); val = inline_val if has_inline else (args[i + 1] if i + 1 < len(args) else ""); i += 1 if has_inline else 2
        if not val or i > len(args) or (not has_inline and val.startswith("--")): return False
        if low_flag == "--workspace":
            if not _is_safe_smoke_workspace(val, allowed_workspaces): return False
            ws_vals.append(val)
        elif low_flag == "--timeout":
            if not _SAFE_TIMEOUT_RE.fullmatch(val): return False
        elif low_flag == "--cmd":
            cmd_vals.append(val)
    if len(ws_vals) > 1: return False
    cmd_scope = resolve_smoke_cmd_scope(ws_vals[0] if ws_vals else "", allowed_workspaces)
    return all((ct := tokenize_smoke_cmd(cv)) and validate_smoke_cmd_tokens(ct, allowed_workspaces=cmd_scope)[0] for cv in cmd_vals)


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
            unsafe_re = _SAFE_FLAG_EQ_UNSAFE_RE if prefix.lower() in _SAFE_FLAG_EQ_PREFIXES else _FLAG_EQ_UNSAFE_RE
            if flag_eq_mode and unsafe_re.search(inner): return None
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


def _strip_py_init_e(pairs: list[tuple[str, bool]], end: int) -> list[tuple[str, bool]]:
    return [*[p for p in pairs[:end] if p != ("-E", False)], *pairs[end:]]


def _split_unquoted_pipe_stages(norm: str) -> list[str] | None:
    stages: list[str] = []; cur: list[str] = []; quote = ""
    for ch in norm:
        if quote:
            cur.append(ch)
            if ch == quote: quote = ""
        elif ch in "'\"": quote = ch; cur.append(ch)
        elif ch == "|":
            stage = "".join(cur).strip(" ")
            if not stage: return None
            stages.append(stage); cur = []
        else: cur.append(ch)
    if quote: return None
    tail = "".join(cur).strip(" ")
    if not tail: return None
    stages.append(tail)
    return stages


def _is_safe_ps_pipe_stage(stage: str) -> bool:
    if not stage or _PS_PIPE_STAGE_FORBIDDEN_RE.search(stage): return False
    scanned = _scan_readonly_cmd(stage)
    if scanned is None: return False
    token_pairs, quoted_literals = scanned
    if any(q == "'" and '"' in v for q, v, _ in quoted_literals): return False
    head_tok, head_quoted = token_pairs[0]
    if head_quoted or head_tok.lower() not in SAFE_PS_PIPE_STAGES: return False
    for tok, is_quoted in token_pairs[1:]:
        if tok.startswith("-"):
            if is_quoted or tok.lower() not in _SAFE_PS_PIPE_FLAGS: return False
        elif not _SAFE_PS_PIPE_ARG_RE.fullmatch(tok) or (not is_quoted and FORBIDDEN_UNQUOTED_TOKEN_RE.search(tok)):
            return False
    return True


def _has_unsafe_git_ls_files_arg(args: list[tuple[str, bool]]) -> bool:
    """Bloqueia -X (incl. flags agrupadas), abreviações --exclude-f/--exclude-p e traversal '..' em git ls-files."""
    opts_done = False
    for tok, _ in args:
        if ".." in tok.replace("\\", "/").split("/"):
            return True
        if opts_done:
            continue
        if tok == "--":
            opts_done = True
            continue
        if tok.startswith("-") and not tok.startswith("--") and "X" in tok[1:]:
            return True
        if tok.lower().startswith(("--exclude-f", "--exclude-p")):
            return True
    return False


def _strip_safe_rg_context_flags(token_pairs: list[tuple[str, bool]]) -> list[tuple[str, bool]] | None:
    """Remove flags de contexto -C <N>/-C<N>/-C=<N> e contagem -c (--count) exclusivas de rg/rg.exe (fail-closed)."""
    if not token_pairs or token_pairs[0][1] or token_pairs[0][0].lower() not in {"rg", "rg.exe"}: return token_pairs
    out: list[tuple[str, bool]] = [token_pairs[0]]
    i, n, opts_done = 1, len(token_pairs), False
    while i < n:
        tok, is_quoted = token_pairs[i]
        if not opts_done and not is_quoted:
            if tok == "--": opts_done = True
            elif tok == "-C":
                if i + 1 >= n or token_pairs[i + 1][1] or not (token_pairs[i + 1][0].isascii() and token_pairs[i + 1][0].isdigit()): return None
                i += 2; continue
            elif tok.startswith("-C"):
                rest = tok[3:] if tok.startswith("-C=") else tok[2:]
                if not (rest.isascii() and rest.isdigit()): return None
                i += 1; continue
            elif tok == "-c":
                i += 1; continue
        out.append((tok, is_quoted)); i += 1
    return out


def _is_safe_single_readonly_command(norm: str, allowed_workspaces: tuple[str, ...] = ()) -> bool:
    scanned = _scan_readonly_cmd(norm)
    if scanned is None: return False
    token_pairs, quoted_literals = scanned
    tokens = [t for t, _ in token_pairs]
    if not tokens[0].strip() or tokens[0] != tokens[0].strip(): return False
    head_kind, head_tail, py_init_end = _parse_suite_or_python_head(tokens)
    is_git_c_head = len(token_pairs) >= 4 and tokens[0].lower() in {"git", "git.exe"} and token_pairs[1] == ("-C", False)
    if is_git_c_head and (not _is_safe_git_dir_arg(tokens[2]) or tokens[3].lower() not in SAFE_GIT_READONLY_SUBCOMMANDS): return False
    stripped_pairs = [token_pairs[0], *token_pairs[3:]] if is_git_c_head else _strip_py_init_e(token_pairs, py_init_end)
    if not is_git_c_head:
        rg_stripped = _strip_safe_rg_context_flags(stripped_pairs)
        if rg_stripped is None: return False
        stripped_pairs = rg_stripped
    unquoted_check = " ".join(t for t, q in stripped_pairs if not q)
    if SHELL_CHAIN_OR_INLINE_RE.search(unquoted_check): return False
    head_tok = next(iter(tokens[1:] if tokens[0].startswith("PYTHONPATH=") else tokens), "").rstrip(". ").lower()
    sub_lows = [t.lower() for t in head_tail] if head_kind == "suite-cli" else []
    matched = next((s for s in SAFE_SUITE_CLI_SUBCOMMANDS if (p := s.split()) and sub_lows[: len(p)] == p), "") if head_kind == "suite-cli" else ""
    if any(q == "'" and '"' in v and not (matched == "review-verdict" and norm[:o].rstrip(" ").endswith(_RV_JSON_FLAGS) and " " not in v and v.count('"') % 2 == 0 and not _SQ_DQ_META_RE.search(v)) for q, v, o in quoted_literals): return False
    if _is_unsafe_batch_cmd(head_tok, norm, quoted_literals, matched): return False
    if stripped_pairs[2:] and stripped_pairs[0][0].lower() in {"git", "git.exe"} and stripped_pairs[1][0].lower() == "ls-files" and _has_unsafe_git_ls_files_arg(stripped_pairs[2:]):
        return False
    if is_git_c_head: return not _has_forbidden_unquoted_token(token_pairs[3:], allow_data_args=False, allow_quoted_literals=True)
    if head_kind == "suite-cli":
        if not matched or (matched == "smoke-probe" and not _smoke_probe_cmd_safe(head_tail[1:], allowed_workspaces)): return False
        return not _has_forbidden_unquoted_token(stripped_pairs, allow_data_args=(matched in {"review-verdict", "project query"}), allow_quoted_literals=False)
    if len(tokens) >= 2 and (pair := (tokens[0].lower(), tokens[1].lower())) in _RUNNER_ALLOWLIST: return _validate_runner_readonly_args(pair, tokens[2:])
    if _has_forbidden_unquoted_token(stripped_pairs, allow_data_args=False, allow_quoted_literals=True): return False
    if head_kind == "dev-py": return [t.lower() for t in head_tail] in (["check"], ["doctor"])
    if head_kind == "pytest": return validate_pytest_readonly_args(head_tail)[0]
    if tokens[0].lower() in {"pytest", "pytest.exe"}: return validate_pytest_readonly_args(tokens[1:])[0]
    clean_low = " ".join(tok for tok in tokens if tok).lower()
    return any(clean_low == pref.strip() or clean_low.startswith(pref.rstrip() + " ") for pref in SAFE_READONLY_PREFIXES)


def is_safe_readonly_command(cmd_line: str, *, allowed_workspaces: Collection[str] | None = None) -> bool:
    """Valida de forma pura se um comando (ou pipeline PowerShell RO estrito) é seguro para agentes somente-leitura."""
    raw = cmd_line or ""
    if '\\"' in raw or "\\'" in raw or any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or (c.isspace() and c != " ") or c in _UNSAFE_UNICODE_PUNCT for c in raw): return False
    norm = " ".join(p for p in raw.strip(" ").split(" ") if p)
    if not norm: return True
    if BACKTICK_OR_SUBSHELL_RE.search(norm): return False
    stages = _split_unquoted_pipe_stages(norm)
    if stages is None: return False
    ws_tuple = tuple(str(w) for w in (allowed_workspaces or ()) if str(w).strip())
    if not _is_safe_single_readonly_command(stages[0], ws_tuple): return False
    return all(_is_safe_ps_pipe_stage(st) for st in stages[1:])


def _extract_head_token(norm: str) -> str:
    rem = norm
    for _ in range(2):
        if not rem: return ""
        if rem[0] in "'\"":
            end = rem.find(rem[0], 1)
            if end == -1: return ""
            tok, rem = rem[1:end], rem[end + 1 :].lstrip(" ")
        else:
            tok, _, rest = rem.partition(" ")
            rem = rest.lstrip(" ")
        if not tok.startswith("PYTHONPATH="): return tok
    return ""


def diagnose_readonly_command_block(cmd_line: str, *, allowed_workspaces: Collection[str] | None = None) -> str:
    """Retorna dica acionável curta quando comando bloqueado usa launcher .cmd/.bat do suite-cli com meta batch."""
    raw = cmd_line or ""
    norm = " ".join(raw.strip().split())
    if not norm or is_safe_readonly_command(raw, allowed_workspaces=allowed_workspaces): return ""
    head = _extract_head_token(norm)
    base = head.replace("\\", "/").rsplit("/", 1)[-1].rstrip(". ").lower()
    return _BATCH_BLOCK_HINT if base in {"suite-cli.cmd", "suite-cli.bat"} and _BATCH_HINT_META_RE.search(norm) else ""

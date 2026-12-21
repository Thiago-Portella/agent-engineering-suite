# Role: policy
"""Política pura para validar comandos de smoke (read-only/não-destrutivos) e planejar auto-detecção."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from suite.policies.verify_command_policy import _BLOCKED_SHELL_EXECUTABLES, _SHELL_METACHAR_SUBSTRINGS, _is_forbidden_inline_flag, _normalize_runner_basename, validate_verify_cmd_tokens
from suite.policies.workspace_path_scope_policy import has_path_traversal, is_abs_path_candidate, is_path_within_allowed_workspaces

_SMOKE_ALLOWED_RUNNERS = frozenset({"python", "python3", "py", "node", "cargo", "go", "nvgt", "suite-cli", "pytest"})
_PYTHON_RUNNERS = frozenset({"python", "python3", "py"})
SAFE_PY_INIT_FLAGS = frozenset({"-B", "-u", "-s", "-S", "-I", "-E", "-O", "-OO", "-q"})
_SUITE_CLI_RO_SINGLE = frozenset({"status", "doctor", "gate-status", "check-gates", "code-intel"})
_SUITE_CLI_RO_PAIRS = frozenset({("presence", "status"), ("project", "query")})
_SAFE_PY_SMOKE_MODULES = frozenset({"pytest", "suite.controllers.suite_cli"})
_SAFE_PROJECT_CLI_SUBMODULES: frozenset[str] = frozenset({"cli", "main", "__main__", "app", "smoke", "doctor", "check"})
_FORBIDDEN_PY_SMOKE_ROOT_MODULES: frozenset[str] = frozenset({
    "pip", "ensurepip", "venv", "virtualenv", "py_compile", "compileall", "json", "http", "ftplib", "smtplib",
    "urllib", "socketserver", "webbrowser", "shutil", "subprocess", "os", "sys", "ctypes", "pdb", "code", "idlelib",
    "zipapp", "tarfile", "zipfile", "sqlite3", "runpy", "site", "sysconfig", "distutils", "setuptools", "wheel",
    "build", "twine", "uv", "poetry", "conda", "unittest", "doctest", "timeit", "cprofile", "profile", "trace",
    "antigravity", "this", "base64", "gzip", "bz2", "lzma", "pickle", "shelve", "dbm", "tempfile", "pathlib",
    "glob", "io", "logging", "multiprocessing", "threading", "asyncio", "concurrent", "ssl", "socket", "xml",
    "html", "email", "csv", "configparser", "tomllib", "re", "ast", "inspect", "importlib", "pkgutil",
    "modulefinder", "encodings", "codecs", "tkinter", "turtle", "curses", "readline", "rlcompleter", "pydoc",
    "pydoc_data", "lib2to3", "test", "pytest", "suite",
})
_FORBIDDEN_PROJECT_CLI_FLAGS: frozenset[str] = frozenset({
    "--output", "--out", "-o", "--write", "-w", "--save", "--delete", "--rm", "--remove", "--install",
    "--fix", "--in-place", "-i", "--force", "-f", "--exec", "--eval", "--config", "-c", "--cache-dir", "--basetemp",
})
_FORBIDDEN_PROJECT_CLI_CHARS = frozenset("'\":@$%;|&<>(){}`\n\r\x00")
_SAFE_PY_MOD_SEG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PYTEST_BOOL_FLAGS = frozenset({
    "-q", "--quiet", "-v", "--verbose", "-x", "--exitfirst", "-s", "-l", "--showlocals", "--no-header", "--no-summary",
    "--disable-warnings", "--strict-markers", "--strict-config", "--co", "--collect-only", "--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--full-trace",
})
PYTEST_VALUE_FLAGS = frozenset({"-k", "-m", "--tb", "--maxfail", "--durations", "--durations-min", "--color", "--capture", "--show-capture"})
_PYTEST_SHORT_BOOL_RE, _PYTEST_R_FLAG_RE, _PYTEST_SAFE_VAL_RE = re.compile(r"^-[qvxsl]+$"), re.compile(r"^-r[fEsxXpwaAN]+$"), re.compile(r'^[^-@:"\'][^:"\']*$')
_BLOCKED_SMOKE_FLAGS_OR_SUBCMDS = frozenset({
    "--fix", "--fix-only", "--write", "--delete", "--in-place", "--cache-dir", "--unsafe", "--unsafe-fixes", "--output",
    "-i", "format", "compileall", "pip", "venv", "ensurepip", "install", "uninstall", "publish", "push", "reset", "checkout", "clean", "rm", "remove", "add", "migrate", "exec", "run",
})
_BLOCKED_SMOKE_PREFIXES = ("--fix=", "--write=", "--cache-dir=", "--output=", "-o=")
_CARGO_CHECK_FLAGS = frozenset({"--manifest-path", "--locked", "--offline", "--all-targets", "--workspace", "--package", "--bin", "--lib", "--bins", "--tests", "--quiet", "-q", "--verbose", "-v", "--color", "--message-format"})
_CARGO_CHECK_VAL_FLAGS = frozenset({"--manifest-path", "--package", "--bin", "--color", "--message-format"})
_GO_BUILD_FLAGS = frozenset({"-C", "-o", "-v", "-n", "-trimpath", "-race", "-mod=readonly", "-tags"})
_GO_BUILD_BOOL_FLAGS = frozenset({"-v", "-n", "-trimpath", "-race", "-mod=readonly"})
_CARGO_SAFE_VAL_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.,-]*$")
_GO_TAGS_RE = re.compile(r"^[A-Za-z0-9_]+(?:,[A-Za-z0-9_]+)*$")
_GO_PKG_RE = re.compile(r"^\./(?:\.\.\.|(?:(?!\.\.)[^/\\:\s])+)(?:/(?:\.\.\.|(?:(?!\.\.)[^/\\:\s])+))*$")
_PYTEST_NODEID_RE = re.compile(r"^(?:(?!\.\.(?:[/\\]|$))[^/\\:\s]+[/\\])*test_[^/\\:\s]+\.py::(?:[^:\s$]+::)*test_[^:\s$]+$")
_ENV_OR_ADS_RE = re.compile(r"\$|%[^%\s]+%")
_SAFE_NODE_INIT_FLAGS = frozenset({"--no-warnings", "--check", "--enable-source-maps"})
_DIST_EXE_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DIST_ALLOWED_EXTS = frozenset({"", ".exe", ".bin"})


def is_safe_dist_executable_token(raw_exe: str) -> bool:
    """Valida caminho relativo de executável local estritamente sob dist/ (sem .., absoluto, shell ou meta)."""
    if not isinstance(raw_exe, str): return False
    norm = raw_exe.replace("\\", "/")
    if norm.startswith("./"): norm = norm[2:]
    parts = norm.split("/")
    if len(parts) < 2 or parts[0] != "dist": return False
    if any(seg in {".", ".."} or seg.endswith(".") or not _DIST_EXE_SEG_RE.fullmatch(seg) for seg in parts[1:]): return False
    fname = parts[-1]
    if fname.startswith(".") or _normalize_runner_basename(fname) in _BLOCKED_SHELL_EXECUTABLES: return False
    suffix = "" if "." not in fname else "." + fname.rsplit(".", 1)[1].lower()
    return suffix in _DIST_ALLOWED_EXTS


def tokenize_smoke_cmd(raw: str, *, allow_nested_quotes: bool = False) -> list[str] | None:
    """Tokeniza comando removendo aspas externas e rejeitando aspas abertas (e aninhadas por padrão)."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text: return None
    tokens: list[str] = []
    cur: list[str] = []
    quote, in_token = "", False
    for ch in text:
        if quote:
            if ch == quote: quote = ""
            elif not allow_nested_quotes and ch in "'\"": return None
            else: cur.append(ch)
        elif ch in "'\"": quote, in_token = ch, True
        elif ch.isspace():
            if in_token:
                tokens.append("".join(cur))
                cur, in_token = [], False
        else:
            cur.append(ch)
            in_token = True
    if quote: return None
    if in_token: tokens.append("".join(cur))
    return tokens or None


def _is_suite_cli_script_token(tok: str) -> bool:
    base = tok.strip().replace("\\", "/").rsplit("/", 1)[-1].lower().split(":", 1)[0].rstrip(". ")
    return base == "suite_cli.py"
def _is_suite_cli_readonly(cli_args: list[str]) -> bool:
    return bool(cli_args) and (cli_args[0] in _SUITE_CLI_RO_SINGLE or (len(cli_args) >= 2 and (cli_args[0], cli_args[1]) in _SUITE_CLI_RO_PAIRS))
def _is_unsafe_rel_path(tok: str) -> bool:
    return tok.lstrip().startswith(("/", "\\", "@")) or any(seg.strip() == ".." for seg in re.split(r"[/\\]", tok.partition("::")[0]))
def _is_unsafe_arg_part(part: str, allowed_workspaces: tuple[str, ...]) -> bool:
    if is_abs_path_candidate(part): return not is_path_within_allowed_workspaces(part, allowed_workspaces)
    return ":" in part or _is_unsafe_rel_path(part)
def _has_unsafe_smoke_args(args: list[str], allowed_workspaces: tuple[str, ...] = ()) -> bool:
    for t in args:
        if '"' in t or "'" in t: return True
        if t.startswith("-"):
            flag, eq, val = t.partition("=")
            if any(s in flag for s in ("..", "/", "\\", "@", ":")) or (allowed_workspaces and flag.lower() in _FORBIDDEN_PROJECT_CLI_FLAGS): return True
            if eq and _is_unsafe_arg_part(val, allowed_workspaces): return True
        elif _is_unsafe_arg_part(t, allowed_workspaces) or ("=" in t and _is_unsafe_arg_part(t.partition("=")[2], allowed_workspaces)): return True
    return False


def _validate_suite_cli_args(cli_args: list[str]) -> tuple[bool, str]:
    if _has_unsafe_smoke_args(cli_args): return False, "smoke_cmd rejeitado: caminho inseguro, ':' ou aspas não permitidas em argumentos suite-cli."
    if _is_suite_cli_readonly(cli_args): return True, ""
    sub_label = " ".join(cli_args[:2]) if cli_args else "(vazio)"
    return False, f"smoke_cmd rejeitado: subcomando suite-cli '{sub_label}' não é somente-leitura."


def validate_pytest_readonly_args(args: list[str]) -> tuple[bool, str]:
    """Valida argumentos de pytest por allowlist estrita somente-leitura (bloqueia abreviações argparse e escrita)."""
    it = iter(args)
    for raw_tok in it:
        tok = raw_tok.strip()
        if tok.startswith("-"):
            flag, eq, val = tok.partition("=")
            if flag == "-p":
                if (val if eq else next(it, "").strip()) != "no:cacheprovider": return False, f"smoke_cmd rejeitado: flag pytest '{raw_tok}' exige exclusivamente 'no:cacheprovider'."
            elif flag in PYTEST_VALUE_FLAGS:
                val_clean = (val if eq else next(it, "")).strip()
                if not _PYTEST_SAFE_VAL_RE.fullmatch(val_clean) or _is_unsafe_rel_path(val_clean): return False, f"smoke_cmd rejeitado: valor inválido para flag pytest '{raw_tok}'."
            elif not (tok in _PYTEST_BOOL_FLAGS or _PYTEST_SHORT_BOOL_RE.fullmatch(tok) or _PYTEST_R_FLAG_RE.fullmatch(tok)):
                return False, f"smoke_cmd rejeitado: flag pytest '{raw_tok}' fora da allowlist somente-leitura."
        elif _is_unsafe_rel_path(tok):
            return False, f"smoke_cmd rejeitado: alvo pytest fora do workspace ('{raw_tok}')."
        elif ":" in tok and not _PYTEST_NODEID_RE.fullmatch(tok):
            return False, f"smoke_cmd rejeitado: ':' / NTFS ADS inválido em argumento pytest '{raw_tok}'."
    return True, ""


def _is_safe_cargo_val(flag: str, val: str) -> bool:
    if flag == "--manifest-path":
        return val.replace("\\", "/") in {"Cargo.toml", "./Cargo.toml"}
    return bool(val) and ".." not in val and bool(_CARGO_SAFE_VAL_RE.fullmatch(val))


def _validate_cargo_args(args: list[str]) -> tuple[bool, str]:
    if [a.lower() for a in args] == ["--help"]: return True, ""
    if args[:1] != ["check"]: return False, "smoke_cmd rejeitado: cargo exige exclusivamente 'cargo check ... --locked' ou 'cargo --help'."
    has_locked, it = False, iter(args[1:])
    for tok in it:
        flag, eq, val = tok.partition("=")
        if eq:
            if flag not in _CARGO_CHECK_VAL_FLAGS or not _is_safe_cargo_val(flag, val): return False, f"smoke_cmd rejeitado: flag cargo '{tok}' não é permitida."
        elif tok not in _CARGO_CHECK_FLAGS: return False, f"smoke_cmd rejeitado: argumento cargo '{tok}' fora da allowlist de cargo check."
        elif tok in _CARGO_CHECK_VAL_FLAGS:
            if not _is_safe_cargo_val(tok, next(it, "")): return False, f"smoke_cmd rejeitado: valor inválido para flag cargo '{tok}'."
        elif tok == "--locked": has_locked = True
    return (True, "") if has_locked else (False, "smoke_cmd rejeitado: cargo check exige a flag '--locked'.")


def _validate_go_args(args: list[str]) -> tuple[bool, str]:
    if [a.lower() for a in args] in (["version"], ["help"]): return True, ""
    if args[:1] != ["build"]: return False, "smoke_cmd rejeitado: go exige exclusivamente 'go build ...', 'go version' ou 'go help'."
    seen_pkg, it = False, iter(enumerate(args[1:], start=1))
    for idx, tok in it:
        if tok.startswith("--"): return False, f"smoke_cmd rejeitado: flag '--' em go build ('{tok}') não é permitida."
        if tok.startswith("-"):
            if seen_pkg: return False, f"smoke_cmd rejeitado: flag go build '{tok}' após pacote não é permitida."
            base_flag, eq, inline_val = tok.partition("=")
            if tok in _GO_BUILD_BOOL_FLAGS: continue
            if base_flag not in _GO_BUILD_FLAGS: return False, f"smoke_cmd rejeitado: flag go build '{tok}' fora da allowlist."
            if tok == "-C":
                if idx != 1 or next(it, (0, ""))[1] != ".": return False, "smoke_cmd rejeitado: '-C' em go build deve ser a primeira flag com valor '.'."
            elif tok == "-o":
                if next(it, (0, ""))[1] != "smoke_out": return False, "smoke_cmd rejeitado: '-o' em go build exige valor 'smoke_out'."
            elif base_flag == "-tags":
                val = inline_val if eq else next(it, (0, ""))[1]
                if not _GO_TAGS_RE.fullmatch(val): return False, f"smoke_cmd rejeitado: valor inválido para '-tags' ('{val}')."
            else: return False, f"smoke_cmd rejeitado: flag go build '{tok}' fora da allowlist."
        elif not _GO_PKG_RE.fullmatch(tok): return False, f"smoke_cmd rejeitado: alvo go build '{tok}' deve ser pacote relativo iniciando com './'."
        else: seen_pkg = True
    return True, ""


def _validate_node_smoke_args(args: list[str]) -> tuple[bool, str]:
    it = iter(args)
    for tok in it:
        if not tok.startswith("-"):
            if not tok or any(ch.isspace() for ch in tok) or _has_unsafe_smoke_args([tok]):
                return False, f"smoke_cmd rejeitado: script Node '{tok}' deve ser caminho relativo seguro."
            rest = list(it)
            if any(_is_forbidden_inline_flag(t, "node") for t in rest): return False, "smoke_cmd rejeitado: flag Node de execução/preload/inspector não é permitida."
            if _has_unsafe_smoke_args(rest): return False, "smoke_cmd rejeitado: caminho inseguro, ':' ou aspas não permitidas em argumentos Node."
            return True, ""
        if tok not in _SAFE_NODE_INIT_FLAGS: return False, f"smoke_cmd rejeitado: flag Node '{tok}' antes do script não é permitida."
    return False, "smoke_cmd rejeitado: Node exige script-alvo relativo seguro."


def _is_safe_project_cli_module(mod_name: str) -> bool:
    parts = mod_name.split(".")
    return (
        len(parts) >= 2
        and all(bool(_SAFE_PY_MOD_SEG_RE.fullmatch(seg)) for seg in parts)
        and parts[0].lower() not in _FORBIDDEN_PY_SMOKE_ROOT_MODULES
        and parts[-1].lower() in _SAFE_PROJECT_CLI_SUBMODULES
    )


def _validate_project_cli_val(val: str, tok: str, allowed_workspaces: tuple[str, ...]) -> tuple[bool, str]:
    if any(ch != ":" and ch in _FORBIDDEN_PROJECT_CLI_CHARS for ch in val): return False, f"smoke_cmd rejeitado: caractere inseguro em argumento CLI '{tok}'."
    if is_abs_path_candidate(val): return (True, "") if is_path_within_allowed_workspaces(val, allowed_workspaces) else (False, f"smoke_cmd rejeitado: caminho absoluto fora do workspace ou inseguro em '{tok}'.")
    if ":" in val: return False, f"smoke_cmd rejeitado: caractere inseguro em argumento CLI '{tok}'."
    if has_path_traversal(val): return False, f"smoke_cmd rejeitado: caminho absoluto ou traversal '..' proibido em '{tok}'."
    return True, ""

def _validate_project_cli_args(rest: list[str], allowed_workspaces: tuple[str, ...] = ()) -> tuple[bool, str]:
    for tok in rest:
        if not tok or tok != tok.strip(): return False, "smoke_cmd rejeitado: argumento vazio ou com espaços externos em CLI Python."
        if tok.startswith("-"):
            flag, eq, val = tok.partition("=")
            if flag.lower() in _FORBIDDEN_PROJECT_CLI_FLAGS: return False, f"smoke_cmd rejeitado: flag mutável '{flag.lower()}' proibida em smoke-probe."
            if any(ch in _FORBIDDEN_PROJECT_CLI_CHARS for ch in flag) or any(s in flag for s in ("..", "/", "\\")): return False, f"smoke_cmd rejeitado: flag inválida em argumento CLI '{tok}'."
            if eq:
                ok, reason = _validate_project_cli_val(val, tok, allowed_workspaces)
                if not ok: return False, reason
        else:
            ok, reason = _validate_project_cli_val(tok, tok, allowed_workspaces)
            if not ok: return False, reason
            if "=" in tok and not is_abs_path_candidate(tok):
                ok_rhs, reason_rhs = _validate_project_cli_val(tok.split("=", 1)[1], tok, allowed_workspaces)
                if not ok_rhs: return False, reason_rhs
    return True, ""

def _validate_python_smoke_args(normalized: list[str], allowed_workspaces: tuple[str, ...] = ()) -> tuple[bool, str]:
    raw_args = list(normalized[1:])
    args, idx = [t.strip() for t in raw_args], 0
    while idx < len(args) and args[idx].startswith("-"):
        tok = args[idx]
        if tok == "-m":
            raw_mod = raw_args[idx + 1] if idx + 1 < len(raw_args) else ""
            mod = args[idx + 1].lower() if idx + 1 < len(args) else ""
            mod_args = args[idx + 2 :]
            if mod in _SAFE_PY_SMOKE_MODULES: return validate_pytest_readonly_args(mod_args) if mod == "pytest" else _validate_suite_cli_args([t.lower() for t in mod_args])
            if _is_safe_project_cli_module(raw_mod): return _validate_project_cli_args(raw_args[idx + 2 :], allowed_workspaces)
            return False, f"smoke_cmd rejeitado: módulo Python '{mod or '(vazio)'}' fora da allowlist segura."
        if tok not in SAFE_PY_INIT_FLAGS: return False, f"smoke_cmd rejeitado: flag Python '{tok}' antes do script/módulo não é permitida."
        idx += 1
    if idx >= len(args): return False, "smoke_cmd rejeitado: Python exige script ou módulo permitido."
    target, rest = args[idx], args[idx + 1 :]
    if _has_unsafe_smoke_args([target]): return False, f"smoke_cmd rejeitado: script Python '{target}' deve ser caminho relativo seguro."
    if _has_unsafe_smoke_args(rest, allowed_workspaces): return False, "smoke_cmd rejeitado: caminho inseguro, ':' ou aspas não permitidas em argumentos Python."
    if any(_is_suite_cli_script_token(t) for t in rest): return False, "smoke_cmd rejeitado: referência ambígua a 'suite_cli.py' nos argumentos Python."
    return _validate_suite_cli_args([t.lower() for t in rest]) if _is_suite_cli_script_token(target) else (True, "")

def _validate_runner_allowlist(normalized: list[str], runner_base: str, allowed_workspaces: tuple[str, ...] = ()) -> tuple[bool, str]:
    args = [t.strip() for t in normalized[1:]]
    args_low = [a.lower() for a in args]
    if runner_base == "pytest": return validate_pytest_readonly_args(args)
    if runner_base in _PYTHON_RUNNERS: return _validate_python_smoke_args(normalized, allowed_workspaces)
    if runner_base == "cargo": return _validate_cargo_args(args)
    if runner_base == "go": return _validate_go_args(args)
    if any(":" in a for a in args): return False, f"smoke_cmd rejeitado: ':' / NTFS ADS não é permitido em argumentos de '{runner_base}'."
    if runner_base == "suite-cli": return _validate_suite_cli_args(args_low)
    if runner_base == "nvgt":
        fname = args_low[1].replace("\\", "/").rsplit("/", 1)[-1] if len(args) == 2 else ""
        if args_low == ["--help"] or (len(args) == 2 and args[0] == "-c" and not _has_unsafe_smoke_args([args[1]]) and fname.endswith(".nvgt") and fname != ".nvgt"): return True, ""
        return False, "smoke_cmd rejeitado: nvgt exige exclusivamente 'nvgt -c <arquivo.nvgt>' ou 'nvgt --help'."
    if runner_base == "node": return _validate_node_smoke_args(args)
    return False, f"runner de smoke nao suportado: {runner_base}"

def _validate_dist_smoke_tokens(normalized: list[str], allowed_workspaces: tuple[str, ...] = ()) -> tuple[bool, str]:
    for idx, raw_tok in enumerate(normalized[1:], start=1):
        if not isinstance(raw_tok, str): return False, f"smoke_cmd rejeitado: argumento não-string na posição {idx}."
        low = raw_tok.strip().lower()
        if any(m in raw_tok for m in _SHELL_METACHAR_SUBSTRINGS) or (not is_path_within_allowed_workspaces(raw_tok, allowed_workspaces) and _is_forbidden_inline_flag(raw_tok, "")):
            return False, f"smoke_cmd rejeitado: argumento inseguro '{raw_tok}' para executável em dist/."
        if low in _BLOCKED_SMOKE_FLAGS_OR_SUBCMDS or low.startswith(_BLOCKED_SMOKE_PREFIXES): return False, f"smoke_cmd rejeitado: flag/subcomando mutável '{raw_tok}' não é permitido."
    return _validate_project_cli_args(normalized[1:], allowed_workspaces)

def validate_smoke_cmd_tokens(tokens: Sequence[str], allowed_workspaces: tuple[str, ...] = ()) -> tuple[bool, str]:
    """Valida tokens de smoke_cmd contra execução inline/shell, runners/subcomandos mutáveis e flags destrutivas."""
    normalized: Any = [] if isinstance(tokens, (str, bytes)) else (list(tokens) if isinstance(tokens, Sequence) else tokens)
    if isinstance(normalized, list) and normalized and isinstance(normalized[0], str) and is_safe_dist_executable_token(normalized[0]):
        return _validate_dist_smoke_tokens(normalized, allowed_workspaces)
    verify_tokens = [normalized[0], *("__ws_abs_path__" if isinstance(t, str) and is_path_within_allowed_workspaces(t, allowed_workspaces) else t for t in normalized[1:])] if isinstance(normalized, list) and len(normalized) > 1 and allowed_workspaces else normalized
    ok, reason = validate_verify_cmd_tokens(verify_tokens)
    if not ok: return False, reason
    head_raw = normalized[0].strip()
    if any(sep in head_raw for sep in ("/", "\\", ":", "..")): return False, f"smoke_cmd rejeitado: executável '{normalized[0]}' deve ser nome nu sem caminho."
    runner_base = _normalize_runner_basename(head_raw)
    if runner_base not in _SMOKE_ALLOWED_RUNNERS: return False, f"smoke_cmd rejeitado: runner '{normalized[0]}' não é permitido no modo smoke somente-leitura."
    in_py_init = runner_base in _PYTHON_RUNNERS
    for idx, raw_tok in enumerate(normalized[1:], start=1):
        tok = raw_tok.strip()
        low = tok.lower()
        if _ENV_OR_ADS_RE.search(raw_tok): return False, f"smoke_cmd rejeitado: expansão de ambiente ou NTFS ADS ('{raw_tok}') não é permitida."
        is_py_init_flag = in_py_init and tok in SAFE_PY_INIT_FLAGS
        if not is_py_init_flag: in_py_init = False
        if not is_py_init_flag and (low in _BLOCKED_SMOKE_FLAGS_OR_SUBCMDS or low.startswith(_BLOCKED_SMOKE_PREFIXES)): return False, f"smoke_cmd rejeitado: flag/subcomando mutável '{raw_tok}' não é permitido."
        if not is_py_init_flag and low == "-o":
            nxt = normalized[idx + 1].strip() if idx + 1 < len(normalized) else ""
            if tok != "-o" or runner_base != "go" or nxt != "smoke_out": return False, f"smoke_cmd rejeitado: flag de saída '{raw_tok}' não é permitida."
    return _validate_runner_allowlist(normalized, runner_base, allowed_workspaces)


def plan_auto_smoke_command(
    stack_id: str, *, has_suite_cli: bool = False, python_cli_script: str = "",
    has_dev_py: bool = False, has_cargo_lock: bool = False, node_cli_script: str = "",
) -> list[str] | None:
    """Infere comando seguro de smoke real fora de mocks conforme artefatos presentes no projeto."""
    stack = stack_id.strip().lower() if isinstance(stack_id, str) else ""
    if has_suite_cli: return ["python", "src/suite/controllers/suite_cli.py", "status"]
    script = python_cli_script.strip() if isinstance(python_cli_script, str) else ""
    if script: return ["python", script, "--help"]
    if has_dev_py: return ["python", "tools/dev.py", "doctor"]
    if stack == "rust": return ["cargo", "check", "--manifest-path", "Cargo.toml", "--locked"] if has_cargo_lock is True else None
    if stack == "go": return ["go", "build", "-C", ".", "-o", "smoke_out", "./..."]
    if stack == "node":
        node_script = node_cli_script.strip() if isinstance(node_cli_script, str) else ""
        return ["node", node_script, "--help"] if node_script else None
    return None

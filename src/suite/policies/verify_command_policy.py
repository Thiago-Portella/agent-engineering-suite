# Role: policy
"""Política pura para validar tokens de project_meta.verify_cmd e detectar falsos-verdes com zero testes."""

from __future__ import annotations

import re

_SHELL_METACHAR_TOKENS = frozenset({";", "&&", "||", "|", ">", "<", ">>", "<<", "2>&1", "&"})
_SHELL_METACHAR_SUBSTRINGS = (";", "&", "^", "%", "!", "\x00", "|", "`", "$(", ">", "<", "\n", "\r")
_BLOCKED_SHELL_EXECUTABLES = frozenset(
    {
        "sh",
        "bash",
        "zsh",
        "fish",
        "dash",
        "ksh",
        "cmd",
        "powershell",
        "pwsh",
        "wscript",
        "cscript",
        "true",
        "false",
        "echo",
        "printf",
    }
)
_ALLOWED_RUNNERS = frozenset(
    {
        "python",
        "python3",
        "py",
        "pytest",
        "unittest",
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "bun",
        "vitest",
        "jest",
        "mocha",
        "node",
        "cargo",
        "go",
        "dotnet",
        "make",
        "just",
        "tox",
        "nox",
        "gradle",
        "gradlew",
        "mvn",
        "mvnw",
        "ctest",
        "nvgt",
        "suite-cli",
        "ruff",
        "mypy",
        "pyright",
        "eslint",
        "tsc",
        "biome",
        "golangci-lint",
        "flake8",
        "pylint",
        "clippy",
    }
)
_INTERPRETER_RUNNERS = frozenset({"python", "python3", "py", "node", "bun"})
_JS_EVAL_RUNNERS = frozenset({"node", "bun"})
_JS_PRELOAD_FLAGS = frozenset(
    {
        "--import",
        "--loader",
        "--experimental-loader",
        "--require",
        "-r",
        "--preload",
        "--run",
        "--test-reporter",
        "--test-global-setup",
        "--env-file",
        "--env-file-if-exists",
    }
)
_NPM_CALL_RUNNERS = frozenset({"npm", "npx"})
_ALLOWED_RUNNER_INLINE_EXCEPTIONS = frozenset({("nvgt", "-c"), ("go", "-C"), ("python", "-E"), ("python3", "-E"), ("py", "-E")})
_VERSION_ONLY_FLAGS = frozenset({"-v", "--version"})
_INLINE_EXEC_FLAGS = frozenset(
    {
        "-c",
        "-e",
        "/c",
        "/k",
        "--eval",
        "--print",
        "-command",
        "-enc",
        "-encodedcommand",
        "-ec",
        "-ep",
    }
)
_INLINE_EXEC_EQ_PREFIXES = (
    "-c=",
    "-e=",
    "--eval=",
    "--print=",
    "-command=",
    "-enc=",
    "-encodedcommand=",
    "-ec=",
    "-ep=",
)
_SHORT_LEADING_LETTERS_RE = re.compile(r"^-([A-Za-z]+)")

_POSITIVE_PASSED_RE = re.compile(r"\b[1-9]\d*\s+passed\b", re.IGNORECASE)
_CARGO_POSITIVE_RUNNING_RE = re.compile(r"\brunning\s+[1-9]\d*\s+tests?\b", re.IGNORECASE)
_CARGO_ZERO_RUNNING_RE = re.compile(r"\brunning\s+0\s+tests?\b", re.IGNORECASE)
_GO_POSITIVE_RE = re.compile(r"(?:---\s+PASS:|^\s*ok\s+\S+(?!.*\[no test files\]))", re.IGNORECASE | re.MULTILINE)
_GO_ZERO_RE = re.compile(r"\[no test files\]|testing:\s*warning:\s*no tests to run", re.IGNORECASE)

_ALWAYS_ZERO_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bcollected\s+0\s+items?\b", re.IGNORECASE), "pytest coletou 0 itens ('collected 0 items')"),
    (re.compile(r"\bno\s+tests\s+ran\b", re.IGNORECASE), "pytest não executou testes ('no tests ran')"),
    (re.compile(r"\bran\s+0\s+tests?\b", re.IGNORECASE), "unittest executou 0 testes ('Ran 0 tests')"),
    (re.compile(r"\bno\s+tests\s+found\b", re.IGNORECASE), "runner não encontrou testes ('No tests found')"),
    (re.compile(r"\btests\s*:\s*0\s+total\b", re.IGNORECASE), "runner relatou 0 testes ('Tests: 0 total')"),
    (re.compile(r"\btotal\s+tests\s*:\s*0\b", re.IGNORECASE), "dotnet test relatou 0 testes ('Total tests: 0')"),
    (re.compile(r"\bno\s+test\s+is\s+available\b", re.IGNORECASE), "dotnet test sem testes disponíveis ('No test is available')"),
)
_ZERO_PASSED_RE = re.compile(r"(?<!\d)\b0\s+passed\b", re.IGNORECASE)


def _normalize_runner_basename(raw_executable: str) -> str:
    """Extrai o basename minúsculo sem extensão .exe/.cmd/.bat sem usar I/O ou módulos de SO."""
    trimmed = raw_executable.strip().replace("\\", "/")
    base = trimmed.rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat"):
        if base.endswith(ext) and len(base) > len(ext):
            return base[: -len(ext)]
    return base


def _is_forbidden_inline_flag(raw_token: str, runner_base: str) -> bool:
    """Detecta flags de execução inline exatas, com '=', prefixo /c /k ou combinadas em flags curtas."""
    tok = raw_token.strip()
    low = tok.lower()
    if (runner_base, tok) in _ALLOWED_RUNNER_INLINE_EXCEPTIONS:
        return False
    if low in _INLINE_EXEC_FLAGS or any(low.startswith(pref) for pref in _INLINE_EXEC_EQ_PREFIXES):
        return True
    if low.startswith(("/c", "/k")):
        return True
    if runner_base in _NPM_CALL_RUNNERS and low.partition("=")[0] == "--call":
        return True
    # Bloqueia payloads colados diretamente em -c... ou -e... (ex.: -c"...", -e1+1).
    if len(low) > 2 and low[0] == "-" and low[1] in ("c", "e"):
        return True
    # Em node/bun, -p/-r, flags de preload/env/inspector/test-global-setup e URIs data: abrem execução arbitrária ou debugger.
    if runner_base in _JS_EVAL_RUNNERS:
        flag_base = low.partition("=")[0]
        flag_norm = flag_base.replace("_", "-") if flag_base.startswith("--") else flag_base
        if low.startswith(("-p", "-r")) or flag_norm in _JS_PRELOAD_FLAGS or flag_norm.startswith("--inspect") or "data:" in low:
            return True
    # Em interpretadores Python/Node/Bun, rejeita flags curtas combinadas contendo c/e (e p/r apenas em node/bun).
    if runner_base in _INTERPRETER_RUNNERS:
        cluster = _SHORT_LEADING_LETTERS_RE.match(tok)
        if cluster:
            letters = cluster.group(1).lower()
            forbidden_letters = ("c", "e", "p", "r") if runner_base in _JS_EVAL_RUNNERS else ("c", "e")
            if any(ch in letters for ch in forbidden_letters):
                return True
    return False


def validate_verify_cmd_tokens(tokens: list[str] | tuple[str, ...]) -> tuple[bool, str]:
    """Valida tokens de verify_cmd contra shells, runners não permitidos, metacaracteres e execução inline."""
    if not isinstance(tokens, (list, tuple)) or len(tokens) == 0:
        return False, "verify_cmd vazio: informe executável e argumentos."

    for idx, raw_token in enumerate(tokens):
        if not isinstance(raw_token, str) or not raw_token.strip():
            return False, f"verify_cmd contém token vazio ou em branco na posição {idx}."
        if raw_token in _SHELL_METACHAR_TOKENS:
            return False, f"verify_cmd rejeitado: operador de shell '{raw_token}' não é permitido."
        for forbidden in _SHELL_METACHAR_SUBSTRINGS:
            if forbidden in raw_token:
                shown = repr(forbidden) if forbidden in ("\n", "\r", "\x00") else f"'{forbidden}'"
                return False, f"verify_cmd rejeitado: metacaractere de shell {shown} não é permitido."

    runner_base = _normalize_runner_basename(tokens[0])
    if runner_base in _BLOCKED_SHELL_EXECUTABLES:
        return False, f"verify_cmd rejeitado: executável de shell/no-op '{tokens[0]}' não é permitido."
    if runner_base not in _ALLOWED_RUNNERS:
        return False, f"verify_cmd rejeitado: runner '{tokens[0]}' não está na allowlist permitida."

    args = [t.strip() for t in tokens[1:]]
    if runner_base in _INTERPRETER_RUNNERS:
        if not args:
            return False, f"verify_cmd rejeitado: interpretador '{tokens[0]}' exige script ou módulo de teste."
        if all(a.lower() in _VERSION_ONLY_FLAGS for a in args):
            return False, f"verify_cmd rejeitado: comando no-op de versão '{' '.join(tokens)}' não executa testes."

    for raw_token in tokens[1:]:
        if _is_forbidden_inline_flag(raw_token, runner_base):
            return False, f"verify_cmd rejeitado: flag de execução inline '{raw_token}' não é permitida."

    return True, ""


def validate_static_cmd_tokens(tokens: list[str] | tuple[str, ...]) -> tuple[bool, str]:
    """Valida tokens de static_check_cmd reaproveitando a allowlist anti-shell e exigindo executável nu."""
    ok, reason = validate_verify_cmd_tokens(tokens)
    if not ok:
        return False, reason
    if any(sep in tokens[0].strip() for sep in ("/", "\\", ":", "..")):
        return False, f"static_check_cmd rejeitado: executável '{tokens[0]}' deve ser nome nu sem caminho."
    return True, ""


def detect_zero_test_pass(stdout: str, stderr: str = "") -> str | None:
    """Detecta falso-verde (exit 0 com zero testes executados) em saídas de runners suportados."""
    combined = f"{stdout or ''}\n{stderr or ''}"
    if not combined.strip():
        return None

    for pattern, label in _ALWAYS_ZERO_PATTERNS:
        if pattern.search(combined):
            return f"Falso-verde bloqueado (zero testes executados): {label}."

    has_positive_passed = bool(_POSITIVE_PASSED_RE.search(combined))

    if _CARGO_ZERO_RUNNING_RE.search(combined) and not _CARGO_POSITIVE_RUNNING_RE.search(combined):
        return "Falso-verde bloqueado (zero testes executados): cargo test relatou 'running 0 tests' sem nenhum teste positivo."

    if _GO_ZERO_RE.search(combined) and not _GO_POSITIVE_RE.search(combined):
        return "Falso-verde bloqueado (zero testes executados): go test não encontrou arquivos ou funções de teste."

    if _ZERO_PASSED_RE.search(combined) and not has_positive_passed:
        return "Falso-verde bloqueado (zero testes executados): saída relatou '0 passed' sem nenhum teste positivo."

    return None

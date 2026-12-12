# Role: policy
"""Política pura de reconhecimento ancorado de suítes completas multi-stack (anti-echo e anti-chaining)."""

import re

PARTIAL_FILTER_PATTERNS = (
    re.compile(r"(?:^|\s)-k\s+\S+"),
    re.compile(r"::test_"),
    re.compile(r"(?:^|\s)--testNamePattern\b"),
    re.compile(r"(?:^|\s)-t\s+\S+"),
    re.compile(r"(?:^|\s)--filter\b"),
    re.compile(r"(?:^|\s)-run\s+\S+"),
)

COMPOUND_OR_FAKE_RE = re.compile(
    r"(?:[;|`]|&&|\|\||^\s*(?:echo|printf|write-output|write-host|cat|type)\b|(?:^|\s)-(?:c|e|command)\b)",
    re.IGNORECASE,
)


NVGT_CMD_RE = re.compile(
    r'^(?:"[^"]*[/\\]?nvgt(?:\.exe)?"|\'[^\']*[/\\]?nvgt(?:\.exe)?\'|(?:[^\s"\']*[/\\])?nvgt(?:\.exe)?)\s+(.+)$'
)
NVGT_SUITE_SCRIPT_RE = re.compile(
    r'(?:^|[\s"\'/\\])(?:(?:run_all_tests|test_suite)\.nvgt|tests[/\\][^"\'\s]*\.nvgt)(?:["\'\s]|$)'
)
NVGT_HEADLESS_RE = re.compile(r"(?:^|\s)--headless(?:\s|$)")


def _has_partial_filter(cmd_low: str) -> bool:
    return any(pat.search(cmd_low) for pat in PARTIAL_FILTER_PATTERNS)


def _is_nvgt_headless_suite(cmd_low: str) -> bool:
    match = NVGT_CMD_RE.match(cmd_low)
    if not match:
        return False
    tail = match.group(1)
    return bool(NVGT_HEADLESS_RE.search(tail) and NVGT_SUITE_SCRIPT_RE.search(tail))


def is_full_verification_command(cmd_line: str) -> bool:
    """Retorna True apenas para comandos únicos e ancorados de verificação completa sem filtro parcial."""
    low = " ".join((cmd_line or "").strip().lower().split())
    if not low or COMPOUND_OR_FAKE_RE.search(low):
        return False

    if re.search(r"tools[/\\]dev\.py[\"']?\s+check(?:\s|$)", low):
        return True
    if re.search(r"(?:suite-cli(?:\.cmd)?|suite_cli\.py)[\"']?\s+verify(?:\s|$)", low):
        return True
    if low in {"make check", "make test", "just check", "just test"}:
        return True

    if _has_partial_filter(low):
        return False

    # Python: pytest / unittest sem apontar para arquivo .py individual de teste
    if re.search(r"(?:^|\s)(?:pytest|unittest)\b", low):
        py_targets = [
            tok.strip("\"'")
            for tok in low.split()
            if tok.strip("\"'").endswith(".py")
            and not tok.strip("\"'").endswith(("python.py", "dev.py", "suite_cli.py"))
        ]
        return len(py_targets) == 0

    # Node / TypeScript
    if any(low.startswith(tok) for tok in ("npm test", "npm run test", "pnpm test", "yarn test", "bun test", "npx vitest run")):
        return ".test." not in low and ".spec." not in low

    # Rust: 'cargo test' sem argumento posicional de filtro de teste
    if low.startswith("cargo test"):
        tail = low.split("cargo test", 1)[1].strip()
        tokens = [t for t in tail.split() if not t.startswith("-")]
        return len(tokens) == 0

    # Go: exige pacote recursivo ./...
    if low.startswith("go test"):
        return "./..." in low

    # .NET
    if low.startswith("dotnet test"):
        return True

    # NVGT: executável nvgt/nvgt.exe rodando suíte de teste com --headless
    if _is_nvgt_headless_suite(low):
        return True

    return False


def suggest_verification_command(stack_id: str, has_dev_py: bool = False, dev_py_rel: str = "tools/dev.py") -> str:
    """Retorna o comando canônico completo sugerido para a stack detectada."""
    if has_dev_py:
        return f'python "{dev_py_rel}" check'
    mapping = {
        "python": "python -m pytest",
        "node": "npm test",
        "rust": "cargo test",
        "go": "go test ./...",
        "dotnet": "dotnet test",
        "nvgt": "nvgt tests/run_all_tests.nvgt --headless",
    }
    return mapping.get(stack_id.lower(), "python -m pytest")

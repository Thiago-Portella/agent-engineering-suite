# Role: policy
"""Política pura de reconhecimento de suítes completas multi-stack e sugestão de verificador."""

import re

PARTIAL_FILTER_PATTERNS = (
    re.compile(r"(?:^|\s)-k\s+\S+"),
    re.compile(r"::test_"),
    re.compile(r"(?:^|\s)--testNamePattern\b"),
    re.compile(r"(?:^|\s)-t\s+\S+"),
    re.compile(r"(?:^|\s)--filter\b"),
    re.compile(r"(?:^|\s)-run\s+\S+"),
)


def _has_partial_filter(cmd_low: str) -> bool:
    return any(pat.search(cmd_low) for pat in PARTIAL_FILTER_PATTERNS)


def is_full_verification_command(cmd_line: str) -> bool:
    """Retorna True apenas para comandos de verificação completa sem filtro parcial."""
    low = " ".join((cmd_line or "").strip().lower().split())
    if not low:
        return False

    if "tools/dev.py check" in low or "tools\\dev.py check" in low:
        return True
    if low in {"make check", "make test", "just check", "just test"}:
        return True

    if _has_partial_filter(low):
        return False

    # Python: pytest / unittest sem apontar para um único test_foo.py solto
    if "pytest" in low or "unittest" in low:
        has_single_file = ("test_" in low and ".py" in low and "tests/" not in low and "tests\\" not in low)
        return not has_single_file

    # Node / TypeScript
    if any(tok in low for tok in ("npm test", "npm run test", "pnpm test", "yarn test", "bun test", "npx vitest run")):
        if ".test." in low or ".spec." in low:
            return False
        return True

    # Rust: 'cargo test' sem argumento posicional de filtro de teste
    if "cargo test" in low:
        tail = low.split("cargo test", 1)[1].strip()
        tokens = [t for t in tail.split() if not t.startswith("-")]
        return len(tokens) == 0

    # Go: exige pacote recursivo ./...
    if "go test" in low:
        return "./..." in low

    # .NET
    if "dotnet test" in low:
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
    }
    return mapping.get(stack_id.lower(), "python -m pytest")

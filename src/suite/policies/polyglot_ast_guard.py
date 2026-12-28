# Role: policy
"""
Política pura de inspeção multi-linguagem (TypeScript/JavaScript, Rust, Go, C#):
avalia primariamente os fatos da árvore sintática real do tree-sitter (quando fornecida
pelo adaptador) com fallback determinístico de padrões quando a .venv ainda não estiver ativa.
"""

import re
from typing import Any

from suite.policies.path_identity_policy import extract_stem_and_suffix
from suite.policies.polyglot_test_lock_policy import validate_polyglot_tests
from suite.policies.ts_hygiene_policy import audit_ts_hygiene_and_tests

POLYGLOT_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".cs"})
PURE_ROLES = frozenset({"policy", "value"})
ROLE_RE = re.compile(r"^\s*(?://|#|--|/\*+|\*+)\s*Role:\s*([a-zA-Z_]+)", re.IGNORECASE)

SKIP_PATTERNS: dict[str, re.Pattern[str]] = {
    "js_ts": re.compile(r"\b(?:it|test|describe)\.skip\s*\(|\bxit\s*\(|\bxtest\s*\("),
    "rust": re.compile(r"#\s*\[\s*ignore\b"),
    "go": re.compile(r"\bt\.Skip(?:f|Now)?\s*\("),
    "csharp": re.compile(r"\[\s*(?:Fact|Theory)\s*\([^)]*Skip\s*="),
}

EMPTY_CATCH_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}", re.MULTILINE)

FORBIDDEN_IO_MODULES: dict[str, frozenset[str]] = {
    "js_ts": frozenset({"fs", "node:fs", "child_process", "node:child_process", "net", "node:net", "http", "node:http", "https", "node:https", "dgram", "sqlite", "node:sqlite"}),
    "rust": frozenset({"std::fs", "std::net", "std::process", "std::io"}),
    "go": frozenset({"os", "os/exec", "net", "net/http", "database/sql"}),
    "csharp": frozenset({"System.IO", "System.Net", "System.Diagnostics", "System.Data.SqlClient"}),
}

IO_IMPORT_PATTERNS: dict[str, re.Pattern[str]] = {
    "js_ts": re.compile(
        r"""(?:from\s+['"](?:node:)?(?:fs|child_process|net|http|https|dgram|sqlite)['"]|require\(\s*['"](?:node:)?(?:fs|child_process|net|http|https)['"]\s*\))"""
    ),
    "rust": re.compile(r"\buse\s+std::(?:fs|net|process|io)\b"),
    "go": re.compile(r'"(?:os|os/exec|net|net/http|database/sql)"'),
    "csharp": re.compile(r"\busing\s+System\.(?:IO|Net|Diagnostics|Data\.SqlClient)\b"),
}


def _lang_family(suffix: str) -> str:
    if suffix in {".ts", ".tsx", ".js", ".jsx"}:
        return "js_ts"
    if suffix == ".rs":
        return "rust"
    if suffix == ".go":
        return "go"
    if suffix == ".cs":
        return "csharp"
    return ""


def _is_polyglot_test_file(stem: str, parts: list[str]) -> bool:
    lower_parts = {p.lower() for p in parts}
    s = stem.lower()
    return (
        "tests" in lower_parts
        or "test" in lower_parts
        or "__tests__" in lower_parts
        or s.endswith(".test")
        or s.endswith(".spec")
        or s.endswith("_test")
        or s.endswith("tests")
    )


def _declared_role(content: str) -> str | None:
    for line in content.splitlines()[:5]:
        m = ROLE_RE.search(line)
        if m:
            return m.group(1).lower()
    return None


def validate_polyglot_guard(
    file_path: str,
    content: str,
    syntax_summary: dict[str, Any] | None = None,
    existing_content: str = "",
    existing_syntax_summary: dict[str, Any] | None = None,
) -> list[str]:
    """Valida regras anti-trapaça e pureza de Role em TS/JS, Rust, Go e C#."""
    stem, suffix, parts = extract_stem_and_suffix(file_path)
    if suffix not in POLYGLOT_SUFFIXES:
        return []

    fam = _lang_family(suffix)
    file_name = parts[-1]
    violations: list[str] = []

    if syntax_summary and syntax_summary.get("has_syntax_error"):
        line_no = syntax_summary.get("error_line", 1)
        violations.append(f"Erro de sintaxe detectado via AST na linha {line_no} de '{file_name}'.")

    # Catch vazio é proibido tanto em arquivos de produção quanto em arquivos de teste
    has_ast_catch = bool(syntax_summary and syntax_summary.get("has_empty_catch"))
    has_rx_catch = fam in {"js_ts", "csharp"} and bool(EMPTY_CATCH_RE.search(content))
    if has_ast_catch or has_rx_catch:
        violations.append(f"Proibido bloco 'catch' vazio engolindo exceções em '{file_name}'.")

    if _is_polyglot_test_file(stem, parts):
        ast_skips = list(syntax_summary.get("skipped_tests") or []) if syntax_summary else []
        if ast_skips:
            violations.append(
                f"Proibido pular/ignorar testes via '{ast_skips[0]}' em '{file_name}' (AST anti-reward-hacking)."
            )
        else:
            skip_re = SKIP_PATTERNS.get(fam)
            found_skip = skip_re.search(content) if skip_re else None
            if found_skip:
                violations.append(
                    f"Proibido pular/ignorar testes via '{found_skip.group(0).strip()}' em '{file_name}' (anti-reward-hacking)."
                )
        violations.extend(
            validate_polyglot_tests(
                file_path,
                content,
                fam,
                existing_content=existing_content,
                syntax_summary=syntax_summary,
                existing_syntax_summary=existing_syntax_summary,
            )
        )
        return violations

    role = _declared_role(content)
    if role in PURE_ROLES:
        forbidden_set = FORBIDDEN_IO_MODULES.get(fam, frozenset())
        ast_imports = list(syntax_summary.get("imports") or []) if syntax_summary else []
        bad_ast_imp = [imp for imp in ast_imports if any(imp == f or imp.startswith(f + "/") or imp.startswith(f + "::") or imp.startswith(f + ".") for f in forbidden_set)]
        io_re = IO_IMPORT_PATTERNS.get(fam)
        if bad_ast_imp or (io_re and io_re.search(content)):
            violations.append(
                f"Módulo com 'Role: {role}' em '{file_name}' é proibido de importar bibliotecas de I/O."
            )
    if fam == "js_ts":
        violations.extend(audit_ts_hygiene_and_tests(content, is_test=False))
    return violations

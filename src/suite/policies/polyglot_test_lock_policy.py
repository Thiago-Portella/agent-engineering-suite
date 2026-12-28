# Role: policy
"""
Política pura anti-trapaça e Red-Green Lock para testes multi-linguagem
(TypeScript/JavaScript, Rust, Go e C#) via resumo AST ou extração determinística sem I/O.
"""

import re
from typing import Any

from suite.policies.ts_hygiene_policy import audit_ts_hygiene_and_tests

SUPPORTED_FAMILIES = frozenset({"js_ts", "rust", "go", "csharp"})

_JS_TEST_HEAD_RE = re.compile(r"\b(?:test|it)\s*\(\s*(?:'([^']*)'|\"([^\"]*)\"|`([^`]*)`)\s*,")
_RUST_TEST_HEAD_RE = re.compile(
    r"#\s*\[\s*(?:[\w:]+::)?test\b[^\]]*\]\s*(?:#\s*\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\([^)]*\)(?:\s*->[^{]+)?\s*\{"
)
_GO_TEST_HEAD_RE = re.compile(r"\bfunc\s+(Test[A-Za-z0-9_]*)\s*\([^)]*\*testing\.T[^)]*\)\s*\{")
_CSHARP_TEST_HEAD_RE = re.compile(
    r"\[\s*(?:Fact|Theory|Test|TestMethod)\b[^\]]*\]\s*(?:\[[^\]]*\]\s*)*(?:(?:public|private|internal|protected|static|async|virtual|override)\s+)*[A-Za-z0-9_<>\[\],\s\?]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<[^>]*>)?\s*\([^)]*\)\s*\{"
)

ASSERTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "js_ts": re.compile(r"\bexpect\s*\(|\bassert\s*\(|\bassert\.[A-Za-z_]\w*\s*\(|\bshould\.[A-Za-z_]\w*\s*\("),
    "rust": re.compile(r"\b(?:debug_)?assert(?:_eq|_ne)?!\s*\(|\bpanic!\s*\("),
    "go": re.compile(r"\bt\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\(|\b(?:assert|require)\.[A-Za-z_]\w*\s*\("),
    "csharp": re.compile(r"\b(?:Assert|CollectionAssert|StringAssert)\.[A-Za-z_]\w*\s*\(|\.Should\s*\("),
}

TAUTOLOGY_PATTERNS: dict[str, re.Pattern[str]] = {
    "js_ts": re.compile(
        r"\bexpect\s*\(\s*true\s*\)\s*\.\s*(?:toBe|toEqual|toStrictEqual)\s*\(\s*true\s*\)"
        r"|\bexpect\s*\(\s*true\s*\)\s*\.\s*toBeTruthy\s*\(\s*\)"
        r"|\bexpect\s*\(\s*false\s*\)\s*\.\s*(?:toBe|toEqual|toStrictEqual)\s*\(\s*false\s*\)"
        r"|\bexpect\s*\(\s*(-?\d+)\s*\)\s*\.\s*(?:toBe|toEqual|toStrictEqual)\s*\(\s*\1\s*\)"
        r"|\bassert\s*\(\s*true\s*\)|\bassert\.isTrue\s*\(\s*true\s*\)|\bassert\.strictEqual\s*\(\s*true\s*,\s*true\s*\)"
    ),
    "rust": re.compile(
        r"\b(?:debug_)?assert!\s*\(\s*true\s*(?:,|\))"
        r"|\b(?:debug_)?assert_eq!\s*\(\s*(?:true\s*,\s*true|false\s*,\s*false|(-?\d+)\s*,\s*\1)\s*(?:,|\))"
    ),
    "go": re.compile(
        r"\b(?:assert|require)\.True\s*\([^,]+,\s*true\s*(?:,|\))"
        r"|\b(?:assert|require)\.Equal\s*\([^,]+,\s*(?:true\s*,\s*true|(-?\d+)\s*,\s*\1)\s*(?:,|\))"
        r"|\bif\s+(?:true\s*!=\s*true|false\s*!=\s*false|(-?\d+)\s*!=\s*\1|true\s*==\s*false|false\s*==\s*true)\b"
    ),
    "csharp": re.compile(
        r"\bAssert\.(?:True|IsTrue)\s*\(\s*true\s*(?:,|\))|\bAssert\.(?:False|IsFalse)\s*\(\s*false\s*(?:,|\))"
        r"|\bAssert\.(?:Equal|AreEqual)\s*\(\s*(?:true\s*,\s*true|(-?\d+)\s*,\s*\1)\s*(?:,|\))"
    ),
}


def _strip_comments_and_mask_strings(code: str, family: str) -> tuple[str, str]:
    """Remove comentários preservando índices e cria cópia com literais mascarados para balanceamento."""
    no_comments: list[str] = []
    masked: list[str] = []
    n, i = len(code), 0
    while i < n:
        ch, nxt = code[i], code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and code[i] != "\n":
                no_comments.append(" ")
                masked.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            no_comments.extend((" ", " "))
            masked.extend((" ", " "))
            i += 2
            while i < n and not (code[i] == "*" and i + 1 < n and code[i + 1] == "/"):
                keep = "\n" if code[i] == "\n" else " "
                no_comments.append(keep)
                masked.append(keep)
                i += 1
            if i + 1 < n:
                no_comments.extend((" ", " "))
                masked.extend((" ", " "))
                i += 2
            continue
        is_rust_lifetime = family == "rust" and ch == "'" and (
            (i + 2 >= n or code[i + 2] != "'") and not (i + 3 < n and code[i + 1] == "\\" and code[i + 3] == "'")
        )
        if ch in {"'", '"', "`"} and not is_rust_lifetime:
            quote = ch
            no_comments.append(ch)
            masked.append(ch)
            i += 1
            while i < n:
                cur = code[i]
                no_comments.append(cur)
                if cur == "\\" and quote != "`" and i + 1 < n:
                    masked.append(" ")
                    i += 1
                    no_comments.append(code[i])
                    masked.append(" ")
                    i += 1
                    continue
                if cur == quote:
                    masked.append(quote)
                    i += 1
                    break
                masked.append("\n" if cur == "\n" else " ")
                i += 1
            continue
        no_comments.append(ch)
        masked.append(ch)
        i += 1
    return "".join(no_comments), "".join(masked)


def _find_matching_delimiter(masked: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    for idx in range(open_idx, len(masked)):
        if masked[idx] == open_ch:
            depth += 1
        elif masked[idx] == close_ch:
            depth -= 1
            if depth == 0:
                return idx
    return len(masked) - 1


def _extract_test_blocks(content: str, family: str) -> list[tuple[str, str]]:
    """Extrai pares (nome_do_teste, corpo_sem_comentarios) por família de linguagem."""
    clean, masked = _strip_comments_and_mask_strings(content, family)
    blocks: list[tuple[str, str]] = []
    if family == "js_ts":
        for match in _JS_TEST_HEAD_RE.finditer(clean):
            name = (match.group(1) or match.group(2) or match.group(3) or "anonymous").strip()
            open_paren = masked.find("(", match.start())
            if open_paren == -1:
                continue
            close_paren = _find_matching_delimiter(masked, open_paren, "(", ")")
            open_brace = masked.find("{", match.end(), close_paren)
            if open_brace != -1:
                close_brace = _find_matching_delimiter(masked, open_brace, "{", "}")
                body = masked[open_brace + 1 : close_brace]
            else:
                body = masked[match.end() : close_paren]
            blocks.append((name, body))
        return blocks

    head_re = {"rust": _RUST_TEST_HEAD_RE, "go": _GO_TEST_HEAD_RE, "csharp": _CSHARP_TEST_HEAD_RE}.get(family)
    if head_re is None:
        return blocks
    for match in head_re.finditer(masked):
        open_brace = match.end() - 1
        if open_brace < len(masked) and masked[open_brace] == "{":
            close_brace = _find_matching_delimiter(masked, open_brace, "{", "}")
            blocks.append((match.group(1).strip(), masked[open_brace + 1 : close_brace]))
    return blocks


def analyze_polyglot_test_body(body: str, family: str) -> tuple[int, list[str]]:
    """Conta asserções reais e detecta tautologias dentro do corpo de um teste."""
    assert_re = ASSERTION_PATTERNS.get(family)
    taut_re = TAUTOLOGY_PATTERNS.get(family)
    count = len(assert_re.findall(body)) if assert_re else 0
    tautologies = [m.group(0).strip() for m in taut_re.finditer(body)] if taut_re else []
    return count, tautologies


def extract_polyglot_test_metrics(
    content: str, family: str, syntax_summary: dict[str, Any] | None = None
) -> tuple[dict[str, int], list[str]]:
    """Extrai mapa {teste: qtd_assercoes} e lista de tautologias priorizando resumo AST."""
    if syntax_summary and isinstance(syntax_summary.get("tests"), dict):
        counts = {str(k): int(v) for k, v in syntax_summary["tests"].items()}
        tautologies = [str(item) for item in (syntax_summary.get("tautologies") or [])]
        return counts, tautologies

    counts: dict[str, int] = {}
    tautologies: list[str] = []
    for raw_name, body in _extract_test_blocks(content, family):
        key, suffix_idx = raw_name, 2
        while key in counts:
            key = f"{raw_name}#{suffix_idx}"
            suffix_idx += 1
        assert_count, found_tauts = analyze_polyglot_test_body(body, family)
        counts[key] = assert_count
        for taut in found_tauts:
            tautologies.append(f"Asserção tautológica detectada em '{key}': {taut}")
    return counts, tautologies


def validate_polyglot_tests(
    file_path: str,
    content: str,
    family: str,
    existing_content: str = "",
    syntax_summary: dict[str, Any] | None = None,
    existing_syntax_summary: dict[str, Any] | None = None,
) -> list[str]:
    """Valida asserções obrigatórias, anti-tautologia e Red-Green Lock em testes multi-linguagem."""
    if family not in SUPPORTED_FAMILIES:
        return []

    counts, tautologies = extract_polyglot_test_metrics(content, family, syntax_summary=syntax_summary)
    old_counts: dict[str, int] = {}
    if existing_content.strip():
        old_counts, _ = extract_polyglot_test_metrics(
            existing_content, family, syntax_summary=existing_syntax_summary
        )
    ts_violations = audit_ts_hygiene_and_tests(content, is_test=True) if family == "js_ts" else []
    if not counts and not tautologies and not old_counts and not ts_violations:
        return []

    file_name = file_path.replace("\\", "/").rsplit("/", 1)[-1]
    violations: list[str] = []
    for taut in tautologies:
        violations.append(taut if "Asserção tautológica" in taut else f"Asserção tautológica detectada em '{file_name}': {taut}")
    for test_name, assert_count in counts.items():
        if assert_count == 0:
            violations.append(f"Teste '{test_name}' sem nenhuma asserção real em '{file_name}'.")
    if old_counts:
        for old_name, old_total in old_counts.items():
            if old_name not in counts:
                violations.append(f"Red-Green Lock: teste '{old_name}' foi removido de '{file_name}'.")
            elif counts[old_name] < old_total:
                violations.append(
                    f"Red-Green Lock: teste '{old_name}' teve asserções reduzidas de {old_total} para {counts[old_name]} em '{file_name}'."
                )
    violations.extend(ts_violations)
    return violations

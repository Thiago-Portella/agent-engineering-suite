# Role: policy
"""Política pura de mutação AST TypeScript/JS: tabelas de operadores, seleção diff-scoped e filtro de testes."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from suite.policies.path_identity_policy import extract_stem_and_suffix, is_test_module_path, normalize_posix_path

TS_CODE_SUFFIXES: frozenset[str] = frozenset({".ts", ".tsx", ".js", ".jsx"})

TS_MUTATION_ROLE_RE = re.compile(
    r"^\s*(?://|/\*+)\s*Role:\s*(policy|value|entity|service|controller|adapter)\b",
    re.IGNORECASE | re.MULTILINE,
)

TS_PURE_ROLE_RE = re.compile(
    r"^\s*(?://|/\*+)\s*Role:\s*(policy|value)\b",
    re.IGNORECASE | re.MULTILINE,
)

TS_BINARY_OP_SWAPS: dict[str, str] = {
    "===": "!==",
    "!==": "===",
    "==": "!=",
    "!=": "==",
    "&&": "||",
    "||": "&&",
    "<": "<=",
    "<=": "<",
    ">": ">=",
    ">=": ">",
    "+": "-",
    "-": "+",
    "*": "/",
    "/": "*",
}

TS_BOOLEAN_SWAPS: dict[str, str] = {
    "true": "false",
    "false": "true",
}

TS_SKIP_AST_NODE_TYPES: frozenset[str] = frozenset(
    {
        "ERROR",
        "comment",
        "string",
        "template_string",
        "regex",
        "type_annotation",
        "opting_type_annotation",
        "type_alias_declaration",
        "interface_declaration",
        "import_statement",
        "export_clause",
        "literal_type",
        "type_arguments",
        "type_parameters",
        "implements_clause",
        "extends_type_clause",
        "type_predicate",
        "type_query",
        "ambient_declaration",
        "union_type",
        "intersection_type",
        "object_type",
        "tuple_type",
        "array_type",
        "generic_type",
        "function_type",
        "conditional_type",
    }
)

_C_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_TS_TEST_BASENAME_RE = re.compile(r"\.(?:test|spec)\.[tj]sx?$", re.IGNORECASE)
_TS_IMPORT_SPEC_RE = re.compile(
    r"""(?:from\s+|import\s*\(\s*|require\s*\(\s*)['"]([^'"]+)['"]""",
    re.IGNORECASE,
)


def has_mutable_ts_role(source_text: str) -> bool:
    """Retorna True se as primeiras 5 linhas declararem Role mutável em TS/JS."""
    header = "\n".join((source_text or "").splitlines()[:5])
    return bool(TS_MUTATION_ROLE_RE.search(header))


def is_pure_ts_role(source_text: str) -> bool:
    """Retorna True se as primeiras 5 linhas declararem Role puro (policy|value) em TS/JS."""
    header = "\n".join((source_text or "").splitlines()[:5])
    return bool(TS_PURE_ROLE_RE.search(header))


def is_ts_test_file(file_path: str) -> bool:
    """Retorna True se o caminho representar arquivo de teste TypeScript/JS."""
    norm = normalize_posix_path(file_path)
    if not norm:
        return False
    _, suffix, parts = extract_stem_and_suffix(norm)
    if suffix not in TS_CODE_SUFFIXES or not parts:
        return False
    if _TS_TEST_BASENAME_RE.search(parts[-1]):
        return True
    return is_test_module_path(norm, include_conftest=False)


def select_ts_mutation_candidates(
    candidates: list[dict[str, Any]],
    diff_lines: set[int] | Iterable[int] | None,
    max_mutants: int = 4,
) -> list[dict[str, Any]]:
    """Filtra candidatos por diff_lines, ordena determinísticamente por (line, start_byte) e limita a max_mutants."""
    if not candidates or max_mutants <= 0:
        return []
    allowed_lines: set[int] | None = None
    if diff_lines is not None:
        allowed_lines = {
            int(ln) for ln in diff_lines if isinstance(ln, int) and not isinstance(ln, bool) and ln > 0
        }
        if not allowed_lines:
            return []

    filtered: list[dict[str, Any]] = []
    seen: set[tuple[int, int, int, str]] = set()
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        line = cand.get("line")
        start_byte = cand.get("start_byte")
        end_byte = cand.get("end_byte")
        if (
            not isinstance(line, int)
            or isinstance(line, bool)
            or not isinstance(start_byte, int)
            or isinstance(start_byte, bool)
            or not isinstance(end_byte, int)
            or isinstance(end_byte, bool)
            or line <= 0
            or start_byte < 0
            or end_byte <= start_byte
        ):
            continue
        if allowed_lines is not None and line not in allowed_lines:
            continue
        replacement = str(cand.get("replacement", ""))
        dedup_key = (line, start_byte, end_byte, replacement)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        filtered.append(cand)

    filtered.sort(key=lambda item: (int(item["line"]), int(item["start_byte"]), int(item["end_byte"])))
    return filtered[: int(max_mutants)]


def apply_byte_span_mutation(
    source_bytes: bytes,
    start_byte: int,
    end_byte: int,
    replacement: bytes,
) -> bytes:
    """Aplica substituição exata por byte-span validando estritamente 0 <= start < end <= len."""
    if not isinstance(source_bytes, (bytes, bytearray)):
        raise TypeError("source_bytes deve ser bytes ou bytearray.")
    if not isinstance(replacement, (bytes, bytearray)):
        raise TypeError("replacement deve ser bytes ou bytearray.")
    if (
        not isinstance(start_byte, int)
        or isinstance(start_byte, bool)
        or not isinstance(end_byte, int)
        or isinstance(end_byte, bool)
    ):
        raise ValueError("start_byte e end_byte devem ser inteiros válidos.")
    total_len = len(source_bytes)
    if not (0 <= start_byte < end_byte <= total_len):
        raise ValueError(f"Span de mutação fora dos limites: [{start_byte}:{end_byte}] para tamanho {total_len}.")
    return bytes(source_bytes[:start_byte]) + bytes(replacement) + bytes(source_bytes[end_byte:])


def _strip_ts_extension(path_text: str) -> str:
    low = path_text.lower()
    for ext in (".tsx", ".jsx", ".ts", ".js", ".mts", ".cts", ".mjs", ".cjs"):
        if low.endswith(ext) and len(path_text) > len(ext):
            return path_text[: -len(ext)]
    return path_text


def _extract_target_stem_tokens(target_rel_posix: str) -> tuple[str, set[str]]:
    norm = normalize_posix_path(target_rel_posix)
    while norm.startswith("./"):
        norm = norm[2:]
    stem, _, parts = extract_stem_and_suffix(norm)
    if not stem:
        return "", set()
    effective_stem = parts[-2] if (stem.lower() == "index" and len(parts) >= 2) else stem
    spec_tokens = {effective_stem.lower()}
    if stem.lower() != effective_stem.lower():
        spec_tokens.add(f"{effective_stem.lower()}/index")
    if len(parts) >= 2:
        no_ext = _strip_ts_extension(norm).lower()
        tail_parts = [p for p in no_ext.split("/") if p]
        if len(tail_parts) >= 2:
            spec_tokens.add("/".join(tail_parts[-2:]))
    return effective_stem, spec_tokens


def _import_matches_target(specifier: str, effective_stem: str, spec_tokens: set[str]) -> bool:
    clean = _strip_ts_extension(normalize_posix_path(specifier)).strip("/").lower()
    if not clean:
        return False
    segs = [s for s in clean.split("/") if s and s not in {".", ".."}]
    if not segs:
        return False
    if segs[-1] == effective_stem.lower():
        return True
    if segs[-1] == "index" and len(segs) >= 2 and segs[-2] == effective_stem.lower():
        return True
    joined_tail = "/".join(segs[-2:]) if len(segs) >= 2 else segs[-1]
    return joined_tail in spec_tokens


def find_ts_referencing_tests(
    target_rel_posix: str,
    rel_test_sources: Mapping[str, str],
) -> list[str]:
    """Seleciona testes TS/JS (.test/.spec) que importam ou referenciam o stem do módulo alvo."""
    if not rel_test_sources or not target_rel_posix:
        return []
    effective_stem, spec_tokens = _extract_target_stem_tokens(target_rel_posix)
    if not effective_stem:
        return []

    word_re = re.compile(rf"\b{re.escape(effective_stem)}\b")
    import_matches: list[str] = []
    ref_matches: list[str] = []

    for raw_rel in sorted(rel_test_sources):
        if not is_ts_test_file(raw_rel):
            continue
        cleaned_src = _C_COMMENT_RE.sub("", rel_test_sources.get(raw_rel) or "")
        specs = _TS_IMPORT_SPEC_RE.findall(cleaned_src)
        if any(_import_matches_target(spec, effective_stem, spec_tokens) for spec in specs):
            import_matches.append(raw_rel)
            continue
        if word_re.search(cleaned_src):
            ref_matches.append(raw_rel)

    return import_matches if import_matches else ref_matches


__all__ = [
    "TS_BINARY_OP_SWAPS",
    "TS_BOOLEAN_SWAPS",
    "TS_CODE_SUFFIXES",
    "TS_MUTATION_ROLE_RE",
    "TS_PURE_ROLE_RE",
    "TS_SKIP_AST_NODE_TYPES",
    "apply_byte_span_mutation",
    "find_ts_referencing_tests",
    "has_mutable_ts_role",
    "is_pure_ts_role",
    "is_ts_test_file",
    "select_ts_mutation_candidates",
]

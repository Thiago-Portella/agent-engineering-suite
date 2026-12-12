# Role: adapter
"""Adaptador AST real via tree-sitter-language-pack extraindo erros, catch vazio, imports e skips."""

import importlib.util
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.policies.polyglot_test_lock_policy import extract_polyglot_test_metrics

SUFFIX_TO_TS_LANG = {
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".rs": "rust",
    ".go": "go",
    ".cs": "csharp",
}
TS_LANG_TO_FAMILY = {
    "typescript": "js_ts",
    "tsx": "js_ts",
    "javascript": "js_ts",
    "rust": "rust",
    "go": "go",
    "csharp": "csharp",
}

_TS_AVAILABLE: bool | None = None
_PARSER_CACHE: dict[str, Any] = {}


def is_tree_sitter_available() -> bool:
    """Verifica disponibilidade do pacote tree-sitter-language-pack com cache em processo."""
    global _TS_AVAILABLE
    if _TS_AVAILABLE is None:
        _TS_AVAILABLE = importlib.util.find_spec("tree_sitter_language_pack") is not None
    return _TS_AVAILABLE


def _node_text(source_bytes: bytes, node: Any) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")


def summarize_polyglot_syntax(file_path: str, content: str) -> dict[str, Any] | None:
    """Extrai fatos sintáticos reais (erros, catch vazio, imports e skips) da AST tree-sitter."""
    suffix = Path(file_path).suffix.lower()
    lang_name = SUFFIX_TO_TS_LANG.get(suffix)
    if not lang_name or not is_tree_sitter_available():
        return None
    try:
        parser = _PARSER_CACHE.get(lang_name)
        if parser is None:
            from tree_sitter_language_pack import get_parser

            parser = get_parser(lang_name)
            _PARSER_CACHE[lang_name] = parser
        src_bytes = content.encode("utf-8")
        tree = parser.parse(src_bytes)
    except Exception as exc:
        append_diagnostic_log("tree_sitter", f"Falha ao analisar {file_path}: {exc}")
        return None

    root = tree.root_node
    has_error = bool(root.has_error)
    error_line = 1
    has_empty_catch = False
    imports: list[str] = []
    skipped_tests: list[str] = []

    stack = [root]
    while stack:
        node = stack.pop()
        ntype = node.type
        if ntype == "ERROR" and error_line == 1:
            error_line = node.start_point[0] + 1
        if ntype in {"catch_clause", "catch_declaration"}:
            for child in node.children:
                if "block" in child.type or child.type == "statement_block":
                    named = [c for c in child.named_children if "comment" not in c.type]
                    if len(named) == 0:
                        has_empty_catch = True
        if ntype in {"import_statement", "use_declaration", "import_spec", "using_directive"}:
            txt = _node_text(src_bytes, node).strip()
            for quote in ("'", '"'):
                if quote in txt:
                    segs = txt.split(quote)
                    if len(segs) >= 2:
                        imports.append(segs[1])
            if txt.startswith("use "):
                imports.append(txt[4:].rstrip(";").strip())
            elif txt.startswith("using "):
                imports.append(txt[6:].rstrip(";").strip())
        if ntype in {"call_expression", "attribute_item", "attribute_list"}:
            txt = _node_text(src_bytes, node).strip()
            if any(tok in txt for tok in ("it.skip(", "test.skip(", "describe.skip(", "xit(", "xtest(", "t.Skip", "#[ignore", "Skip =")):
                skipped_tests.append(txt[:40])
        stack.extend(node.children)

    family = TS_LANG_TO_FAMILY.get(lang_name, "")
    tests, tautologies = extract_polyglot_test_metrics(content, family) if family else ({}, [])

    return {
        "language": lang_name,
        "has_syntax_error": has_error,
        "error_line": error_line,
        "has_empty_catch": has_empty_catch,
        "imports": imports,
        "skipped_tests": skipped_tests,
        "tests": tests,
        "tautologies": tautologies,
    }

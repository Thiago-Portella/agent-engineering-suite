# Role: adapter
"""Adaptador multi-stack de extração de símbolos e referências (Python AST, tree-sitter, NVGT e fallback regex)."""

from __future__ import annotations

import ast
import re
import threading
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.policies.code_intel_policy import extract_nvgt_symbols_and_refs

PYTHON_SUFFIXES = frozenset({".py"})
NVGT_SUFFIXES = frozenset({".nvgt"})
CONFIG_SUFFIXES = frozenset({".json", ".xml", ".yaml", ".yml", ".toml"})
TS_SUFFIX_TO_LANG: dict[str, str] = {
    ".ts": "typescript", ".tsx": "tsx", ".js": "javascript", ".jsx": "javascript",
    ".kt": "kotlin", ".kts": "kotlin", ".java": "java", ".rs": "rust",
    ".go": "go", ".cs": "csharp", ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp",
}
CODE_SUFFIXES = PYTHON_SUFFIXES | NVGT_SUFFIXES | frozenset(TS_SUFFIX_TO_LANG.keys())

_TS_CLASS_NODES = frozenset({
    "class_declaration", "interface_declaration", "enum_declaration", "enum_item",
    "enum_specifier", "struct_item", "trait_item", "type_spec",
    "class_specifier", "struct_specifier", "object_declaration", "type_alias_declaration",
})
_TS_FUNC_NODES = frozenset({
    "function_declaration", "method_definition", "method_declaration", "function_item", "function_definition",
})
_JS_TS_LANGS = frozenset({"typescript", "tsx", "javascript"})
_TS_FUNC_EXPR_NODES = frozenset({"arrow_function", "function_expression"})
_TS_NAME_NODES = frozenset({"identifier", "simple_identifier", "type_identifier", "property_identifier", "field_identifier"})
_TS_STRING_NODES = frozenset({"string_content", "string_fragment", "string_literal", "interpreted_string_literal", "raw_string_literal"})
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{1,127}$")
_FALLBACK_CLASS_RE = re.compile(r"^\s*(?:export\s+|public\s+|private\s+|internal\s+|data\s+|sealed\s+|abstract\s+)*(?:class|interface|struct|enum|trait|object)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_FALLBACK_FUNC_RE = re.compile(r"^\s*(?:export\s+|async\s+|public\s+|private\s+|protected\s+|internal\s+|override\s+|suspend\s+|static\s+)*(?:function|fun|fn|func|def)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_FALLBACK_WORD_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{1,127})\b")

_PARSER_TLS = threading.local()
_FAILED_LANGS: set[str] = set()
_FAILED_LANGS_LOCK = threading.Lock()


def is_code_file(rel_path: str) -> bool:
    """Retorna True se o caminho possui extensão de código suportada para parsing estrutural."""
    return Path(rel_path).suffix.lower() in CODE_SUFFIXES


def is_config_file(rel_path: str) -> bool:
    """Retorna True se o caminho é arquivo de configuração rastreável em blast_radius."""
    return Path(rel_path).suffix.lower() in CONFIG_SUFFIXES


def _node_text(src_bytes: bytes, node: Any) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="ignore")


def _extract_regex_fallback(content: str) -> dict[str, list[dict[str, Any]]]:
    """Extrator regex determinístico acionado somente se AST/tree-sitter estiver indisponível offline."""
    symbols: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    seen_refs: set[tuple[str, int]] = set()
    for lineno, line in enumerate(content.splitlines(), start=1):
        cls_m = _FALLBACK_CLASS_RE.match(line)
        if cls_m:
            symbols.append({"name": cls_m.group(1), "kind": "class", "line": lineno})
        fn_m = _FALLBACK_FUNC_RE.match(line)
        if fn_m:
            symbols.append({"name": fn_m.group(1), "kind": "function", "line": lineno})
        for tok_m in _FALLBACK_WORD_RE.finditer(line):
            name = tok_m.group(1)
            key = (name, lineno)
            if key not in seen_refs:
                seen_refs.add(key)
                references.append({"name": name, "line": lineno})
    return {"symbols": symbols, "references": references}


def _extract_python_ast(rel_path: str, content: str) -> dict[str, list[dict[str, Any]]]:
    """Extrai símbolos e referências de módulos Python usando a biblioteca padrão ast."""
    try:
        tree = ast.parse(content)
    except SyntaxError as exc:
        append_diagnostic_log("code_intel_parser", f"SyntaxError Python em {rel_path}:{exc.lineno}: {exc.msg}")
        return _extract_regex_fallback(content)

    symbols: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    seen_refs: set[tuple[str, int]] = set()

    def _add_ref(name: str, lineno: int) -> None:
        if _IDENT_RE.fullmatch(name):
            key = (name, lineno)
            if key not in seen_refs:
                seen_refs.add(key)
                references.append({"name": name, "line": lineno})

    def _walk(node: ast.AST, in_class: bool = False) -> None:
        if isinstance(node, ast.ClassDef):
            symbols.append({"name": node.name, "kind": "class", "line": node.lineno})
            for child in ast.iter_child_nodes(node):
                _walk(child, in_class=True)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = "method" if in_class else "function"
            symbols.append({"name": node.name, "kind": kind, "line": node.lineno})
            for child in ast.iter_child_nodes(node):
                _walk(child, in_class=False)
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            _add_ref(node.id, node.lineno)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            _add_ref(node.attr, node.lineno)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            cleaned = node.value.strip()
            if _IDENT_RE.fullmatch(cleaned):
                _add_ref(cleaned, getattr(node, "lineno", 1))
        for child in ast.iter_child_nodes(node):
            _walk(child, in_class=in_class)

    _walk(tree)
    return {"symbols": symbols, "references": references}


def _get_thread_parser_cache() -> dict[str, Any]:
    cache = getattr(_PARSER_TLS, "parsers", None)
    if cache is None:
        cache = {}
        _PARSER_TLS.parsers = cache
    return cache


def _get_ts_parser(lang_name: str, rel_path: str) -> Any | None:
    cache = _get_thread_parser_cache()
    if lang_name in cache:
        return cache[lang_name]
    with _FAILED_LANGS_LOCK:
        if lang_name in _FAILED_LANGS:
            return None
    try:
        from tree_sitter_language_pack import get_parser

        parser = get_parser(lang_name)
        cache[lang_name] = parser
        return parser
    except Exception as exc:
        with _FAILED_LANGS_LOCK:
            _FAILED_LANGS.add(lang_name)
        append_diagnostic_log("code_intel_parser", f"tree-sitter indisponível para {lang_name} ({rel_path}): {exc}")
        return None


def _extract_ts_decl_name(src_bytes: bytes, node: Any) -> str:
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text(src_bytes, name_node).strip()
    declarator = node.child_by_field_name("declarator")
    if declarator is not None:
        for child in declarator.children:
            if child.type in _TS_NAME_NODES:
                return _node_text(src_bytes, child).strip()
    for child in node.children:
        if child.type in _TS_NAME_NODES:
            return _node_text(src_bytes, child).strip()
    return ""


def _extract_ts_var_func_name(src_bytes: bytes, node: Any) -> str:
    val_node = node.child_by_field_name("value")
    if val_node is None or val_node.type not in _TS_FUNC_EXPR_NODES:
        return ""
    name_node = node.child_by_field_name("name")
    if name_node is None or name_node.type not in _TS_NAME_NODES:
        return ""
    return _node_text(src_bytes, name_node).strip()


def _extract_tree_sitter(rel_path: str, lang_name: str, content: str) -> dict[str, list[dict[str, Any]]]:
    parser = _get_ts_parser(lang_name, rel_path)
    if parser is None:
        return _extract_regex_fallback(content)
    try:
        src_bytes = content.encode("utf-8")
        tree = parser.parse(src_bytes)
    except Exception as exc:
        append_diagnostic_log("code_intel_parser", f"Falha parse tree-sitter ({lang_name}) em {rel_path}: {exc}")
        return _extract_regex_fallback(content)

    symbols: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    seen_syms: set[tuple[str, str, int]] = set()
    seen_refs: set[tuple[str, int]] = set()

    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        ntype = node.type
        line = int(node.start_point[0]) + 1
        if ntype in _TS_CLASS_NODES or ntype in _TS_FUNC_NODES or (
            ntype == "variable_declarator" and lang_name in _JS_TS_LANGS
        ):
            if ntype == "variable_declarator":
                kind, decl_name = "function", _extract_ts_var_func_name(src_bytes, node)
            else:
                kind = "class" if ntype in _TS_CLASS_NODES else "function"
                decl_name = _extract_ts_decl_name(src_bytes, node)
            if _IDENT_RE.fullmatch(decl_name):
                skey = (decl_name, kind, line)
                if skey not in seen_syms:
                    seen_syms.add(skey)
                    symbols.append({"name": decl_name, "kind": kind, "line": line})
        elif ntype in _TS_NAME_NODES:
            ident = _node_text(src_bytes, node).strip()
            if _IDENT_RE.fullmatch(ident):
                rkey = (ident, line)
                if rkey not in seen_refs:
                    seen_refs.add(rkey)
                    references.append({"name": ident, "line": line})
        elif ntype in _TS_STRING_NODES:
            cleaned = _node_text(src_bytes, node).strip().strip("\"'`")
            if _IDENT_RE.fullmatch(cleaned):
                rkey = (cleaned, line)
                if rkey not in seen_refs:
                    seen_refs.add(rkey)
                    references.append({"name": cleaned, "line": line})
        stack.extend(reversed(node.children))

    return {"symbols": symbols, "references": references}


def parse_code_file(rel_path: str, content: str) -> dict[str, Any]:
    """Extrai estrutura (symbols e references) de um arquivo de código conforme sua linguagem."""
    suffix = Path(rel_path).suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        extracted = _extract_python_ast(rel_path, content)
        lang = "python"
    elif suffix in NVGT_SUFFIXES:
        extracted = extract_nvgt_symbols_and_refs(content)
        lang = "nvgt"
    elif suffix in TS_SUFFIX_TO_LANG:
        lang = TS_SUFFIX_TO_LANG[suffix]
        extracted = _extract_tree_sitter(rel_path, lang, content)
    else:
        return {"path": rel_path, "language": "unknown", "symbols": [], "references": []}
    return {
        "path": rel_path,
        "language": lang,
        "symbols": extracted["symbols"],
        "references": extracted["references"],
    }

# Role: policy
"""Política pura de inteligência estrutural: extração .nvgt, ranking de repo_map e blast_radius cross-boundary."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

_NVGT_CLASS_RE = re.compile(r"^\s*(?:shared\s+|abstract\s+|final\s+)*(?:class|interface|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_NVGT_FUNC_RE = re.compile(
    r"^\s*(?:(?:shared|private|protected|external|override|final|const)\s+)*"
    r"[A-Za-z_][A-Za-z0-9_:<>,@&\s\[\]]*?\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;{}]*\)\s*(?:const\s*)?(?:\{|$)"
)
_NVGT_CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_NVGT_KEYWORDS = frozenset(
    {
        "if", "else", "for", "while", "switch", "case", "return", "catch",
        "try", "do", "class", "interface", "enum", "funcdef", "cast",
        "sizeof", "new", "delete", "namespace",
    }
)
_GENERIC_JIT_NOISE_SYMBOLS: frozenset[str] = frozenset(
    {
        "start", "stop", "close", "open", "run", "read", "write", "get", "set",
        "update", "reset", "clear", "load", "save", "init", "setup", "teardown",
        "handle", "execute", "render", "format", "parse", "validate", "check",
        "build", "create", "delete", "remove", "add", "append", "items", "keys",
        "values", "copy", "clone", "to_dict", "from_dict",
    }
)


def extract_nvgt_symbols_and_refs(content: str) -> dict[str, list[dict[str, Any]]]:
    """Extrai declarações (classes, interfaces, enums, funções/métodos) e chamadas em código .nvgt."""
    if not content:
        return {"symbols": [], "references": []}
    symbols: list[dict[str, Any]] = []
    references: list[dict[str, Any]] = []
    seen_refs: set[tuple[str, int]] = set()

    for lineno, raw_line in enumerate(content.splitlines(), start=1):
        code_line = raw_line.split("//", 1)[0]
        if not code_line.strip():
            continue
        cls_match = _NVGT_CLASS_RE.match(code_line)
        if cls_match:
            symbols.append({"name": cls_match.group(1), "kind": "class", "line": lineno})
            continue
        fn_match = _NVGT_FUNC_RE.match(code_line)
        skip_names: frozenset[str] | set[str] = _NVGT_KEYWORDS
        if fn_match and fn_match.group(1) not in _NVGT_KEYWORDS:
            defined_name = fn_match.group(1)
            symbols.append({"name": defined_name, "kind": "function", "line": lineno})
            skip_names = _NVGT_KEYWORDS | {defined_name}
        for call_match in _NVGT_CALL_RE.finditer(code_line):
            callee = call_match.group(1)
            if callee in skip_names:
                continue
            key = (callee, lineno)
            if key not in seen_refs:
                seen_refs.add(key)
                references.append({"name": callee, "line": lineno})
    return {"symbols": symbols, "references": references}


def _compile_config_pattern(symbols: list[str]) -> re.Pattern[str] | None:
    tokens = sorted({tok.strip() for tok in symbols if tok.strip()}, key=len, reverse=True)
    if not tokens:
        return None
    joined = "|".join(re.escape(tok) for tok in tokens)
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{joined})(?![A-Za-z0-9_])")


def _find_config_pattern_hits(
    file_path: str,
    content: str,
    pattern: re.Pattern[str],
) -> list[dict[str, Any]]:
    if not pattern.search(content):
        return []
    hits: list[dict[str, Any]] = []
    for lineno, line in enumerate(content.splitlines(), start=1):
        if pattern.search(line):
            hits.append(
                {
                    "file": file_path,
                    "line": lineno,
                    "location": f"{file_path}:{lineno}",
                    "snippet": line.strip()[:120],
                }
            )
    return hits


def extract_config_references(file_path: str, content: str, symbol: str) -> list[dict[str, Any]]:
    """Localiza ocorrências reais (1-based) de um símbolo em arquivos de configuração (JSON/XML/YAML/TOML)."""
    pattern = _compile_config_pattern([symbol])
    if pattern is None:
        return []
    return _find_config_pattern_hits(file_path, content, pattern)


def rank_and_format_repo_map(
    file_specs: list[dict[str, Any]],
    focus_paths: list[str] | None = None,
    max_lines: int = 120,
) -> dict[str, Any]:
    """Ranqueia arquivos por focus_paths e centralidade de referências e formata mapa dentro de max_lines."""
    focus_set = {
        str(p).replace("\\", "/").strip("/")
        for p in (focus_paths or ())
        if str(p).strip()
    }
    ref_freq = Counter(
        rname
        for spec in file_specs
        for ref in spec.get("references", ())
        if (rname := str(ref.get("name", "")).strip())
    )

    ranked_rows: list[tuple[int, int, str, list[dict[str, Any]]]] = []
    for spec in file_specs:
        norm_path = str(spec.get("path", "")).replace("\\", "/").strip("/")
        if not norm_path:
            continue
        dedup_syms = sorted(
            {
                (int(s.get("line", 1)), str(s.get("name", "")).strip(), str(s.get("kind", "symbol")).strip())
                for s in spec.get("symbols", ())
                if str(s.get("name", "")).strip()
            }
        )
        if not dedup_syms:
            continue
        path_prefix = f"{norm_path}/"
        is_focus = any(path_prefix.startswith(f"{fp}/") for fp in focus_set)
        centrality = sum(ref_freq[name] for _, name, _ in dedup_syms)
        syms_clean = [{"line": ln, "name": nm, "kind": kd} for ln, nm, kd in dedup_syms]
        ranked_rows.append((0 if is_focus else 1, -centrality, norm_path, syms_clean))

    ranked_rows.sort(key=lambda item: (item[0], item[1], item[2]))

    selected = ranked_rows[:max(0, max_lines)]
    lines: list[str] = []
    included_files: list[str] = []
    for _, _, norm_path, syms_clean in selected:
        rendered_syms = ", ".join(f"{s['kind']} {s['name']}:{s['line']}" for s in syms_clean)
        lines.append(f"{norm_path}: {rendered_syms}")
        included_files.append(norm_path)

    text = "\n".join(lines)
    return {"text": text, "line_count": len(lines), "included_files": included_files}


def _norm_rel_path(path: str) -> str:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def compute_blast_radius(
    symbol: str,
    entries: list[dict[str, Any]],
    config_files: list[dict[str, Any]] | None = None,
    *,
    file_path: str = "",
    max_refs: int | None = None,
    max_symbols: int | None = None,
    exclude_private_symbols: bool = False,
) -> dict[str, Any]:
    """Calcula definidores, referências em código e referências cross-boundary em configs."""
    target = symbol.strip()
    norm_file = _norm_rel_path(file_path)
    if not target and not norm_file:
        return {
            "symbol": "",
            "file_path": "",
            "definitions": [],
            "code_references": [],
            "config_references": [],
            "total_hits": 0,
            "truncated": False,
        }

    norm_entries = [(_norm_rel_path(str(entry.get("path", ""))), entry) for entry in entries]
    def_entries = [(fp, e) for fp, e in norm_entries if fp in {norm_file}] if norm_file else norm_entries

    if target:
        target_symbols = [target]
    else:
        found_syms = sorted(
            {
                sname
                for _, entry in def_entries
                for sym in entry.get("symbols", ())
                if (sname := str(sym.get("name", "")).strip())
            },
            key=lambda name: (1 if name.startswith("_") else 0, name),
        )
        if found_syms:
            if exclude_private_symbols:
                target_symbols = [
                    name
                    for name in found_syms
                    if not name.startswith("_") and name.lower() not in _GENERIC_JIT_NOISE_SYMBOLS
                ]
            else:
                target_symbols = found_syms
        else:
            base_name = norm_file.rsplit("/", 1)[-1]
            stem = base_name.rsplit(".", 1)[0] if "." in base_name else base_name
            target_symbols = list(dict.fromkeys(tok for tok in (norm_file, base_name, stem) if tok))

    if max_symbols is not None:
        target_symbols = target_symbols[: max(0, int(max_symbols))]

    target_set = set(target_symbols)
    def_keys: set[tuple[str, int]] = set()
    definitions: list[dict[str, Any]] = []
    for fpath, entry in def_entries:
        for sym in entry.get("symbols", ()):
            sname = str(sym.get("name", ""))
            if sname in target_set:
                line = int(sym.get("line", 1))
                key = (fpath, line)
                if key not in def_keys:
                    def_keys.add(key)
                    definitions.append(
                        {
                            "file": fpath,
                            "line": line,
                            "kind": str(sym.get("kind", "symbol")),
                            "symbol": sname,
                            "location": f"{fpath}:{line}",
                        }
                    )

    seen_locations: set[tuple[str, int]] = set(def_keys)
    code_references: list[dict[str, Any]] = []
    for fpath, entry in norm_entries:
        for ref in entry.get("references", ()):
            rname = str(ref.get("name", ""))
            if rname in target_set:
                line = int(ref.get("line", 1))
                key = (fpath, line)
                if key not in seen_locations:
                    seen_locations.add(key)
                    code_references.append({"file": fpath, "line": line, "symbol": rname, "location": f"{fpath}:{line}"})

    skip_cfg = set() if target else {norm_file}
    seen_cfg: set[tuple[str, int]] = set()
    config_references: list[dict[str, Any]] = []
    cfg_pattern = _compile_config_pattern(target_symbols)
    if cfg_pattern is not None:
        for cfg in config_files or ():
            cpath = _norm_rel_path(str(cfg.get("path", "")))
            if cpath in skip_cfg:
                continue
            ccontent = str(cfg.get("content", ""))
            for hit in _find_config_pattern_hits(cpath, ccontent, cfg_pattern):
                ckey = (hit["file"], hit["line"])
                if ckey not in seen_cfg:
                    seen_cfg.add(ckey)
                    config_references.append(hit)

    definitions.sort(key=lambda item: (item["file"], item["line"]))
    code_references.sort(key=lambda item: (item["file"], item["line"]))
    config_references.sort(key=lambda item: (item["file"], item["line"]))

    total_hits = sum((len(definitions), len(code_references), len(config_references)))
    truncated = False
    if max_refs is not None:
        limit = max(0, int(max_refs))
        truncated = any((code_references[limit:], config_references[limit:]))
        code_references = code_references[:limit]
        config_references = config_references[:limit]

    return {
        "symbol": target,
        "file_path": norm_file,
        "definitions": definitions,
        "code_references": code_references,
        "config_references": config_references,
        "total_hits": total_hits,
        "truncated": truncated,
    }

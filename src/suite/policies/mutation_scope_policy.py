# Role: policy
"""Política pura de escopo AST, autoload de plugins e chave de cache SHA-256 para mutação."""

import ast
import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence

TestReferenceIndex = dict[str, tuple[frozenset[str], frozenset[str], str]]

_PLUGIN_MARKERS = (
    "@given",
    "hypothesis",
    "RuleBasedStateMachine",
    "settings(",
    "pytest_asyncio",
    "pytest_mock",
    "mocker",
    "pytest_cov",
    "benchmark",
)


def _normalize_target_candidates(target_rel_path: str) -> tuple[set[str], str]:
    """Deriva nomes de módulo candidatos e stem a partir de um caminho relativo ou absoluto."""
    norm = (target_rel_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.lower().endswith(".py"):
        norm = norm[:-3]
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts:
        return set(), ""
    if parts[-1] == "__init__" and len(parts) > 1:
        parts = parts[:-1]
    stem = parts[-1]
    candidates: set[str] = {stem}
    # Gera sufixos de pacote progressivos (inclui caminhos sem prefixo src/ naturalmente)
    for idx in range(len(parts)):
        candidates.add(".".join(parts[idx:]))
    return candidates, stem


def _module_matches_candidates(mod_name: str, candidates: set[str]) -> bool:
    """Verifica se um módulo importado casa exatamente ou por sufixo qualificado."""
    clean = (mod_name or "").strip(".")
    if not clean:
        return False
    if clean in candidates:
        return True
    for cand in candidates:
        if clean.endswith("." + cand) or cand.endswith("." + clean):
            return True
    return False


def _parse_ast_or_reason(source: str) -> tuple[ast.Module | None, str]:
    """Tenta analisar o código em AST, retornando o motivo textual em caso de SyntaxError."""
    try:
        return ast.parse(source), ""
    except SyntaxError as exc:
        reason = f"{exc.msg}:{exc.lineno}"
        return None, reason


def _is_import_module_call(node: ast.Call) -> bool:
    """Reconhece chamadas diretas a import_module(...) ou <mod>.import_module(...)."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "import_module"
    return isinstance(func, ast.Attribute) and func.attr == "import_module"


def _extract_import_module_name(node: ast.Call) -> str:
    """Extrai o alvo de import_module suportando kwargs name=/package= e imports relativos."""
    arg0 = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "name"), None)
    if not (isinstance(arg0, ast.Constant) and isinstance(arg0.value, str)):
        return ""
    mod = arg0.value.strip()
    if mod.startswith("."):
        pkg = node.args[1] if node.args[1:2] else next((k.value for k in node.keywords if k.arg == "package"), None)
        if isinstance(pkg, ast.Constant) and isinstance(pkg.value, str):
            return f"{pkg.value.strip().rstrip('.')}.{mod.lstrip('.')}"
    return mod


def _extract_ast_import_refs(source: str) -> tuple[frozenset[str], frozenset[str]]:
    """Extrai módulos importados (diretos/import_module e relativos sem base) via AST."""
    tree, _ = _parse_ast_or_reason(source)
    if tree is None:
        return frozenset(), frozenset()
    direct: set[str] = set()
    relative: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                direct.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = (node.module or "").strip(".")
            if base:
                direct.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                if base:
                    direct.add(f"{base}.{alias.name}")
                else:
                    relative.add(alias.name)
        elif isinstance(node, ast.Call) and _is_import_module_call(node):
            mod = _extract_import_module_name(node)
            if mod:
                direct.add(mod)
    return frozenset(direct), frozenset(relative)


def _refs_match_target(
    refs: tuple[frozenset[str], frozenset[str]],
    candidates: set[str],
    stem: str,
) -> bool:
    direct, relative = refs
    if stem in relative:
        return True
    return any(_module_matches_candidates(mod, candidates) for mod in direct)


def _ast_references_target(source: str, candidates: set[str], stem: str) -> bool:
    """Inspeciona nós ast.Import, ast.ImportFrom e importlib.import_module sem casar strings soltas."""
    return _refs_match_target(_extract_ast_import_refs(source), candidates, stem)


def find_untested_modules_ast(
    target_paths: Iterable[str],
    test_sources: Mapping[str, str] | Iterable[str],
) -> list[str]:
    """Retorna módulos alvo que nenhum teste importa via AST (Import/ImportFrom/import_module)."""
    targets = [str(p) for p in target_paths]
    if not targets:
        return []
    sources = test_sources.values() if isinstance(test_sources, Mapping) else test_sources
    # Parseia cada arquivo de teste uma única vez para auditar múltiplos módulos em O(T + M).
    extracted = [_extract_ast_import_refs(src or "") for src in sources]
    untested: list[str] = []
    for path_str in targets:
        basename = path_str.replace("\\", "/").strip().rsplit("/", 1)[-1].lower()
        if basename in {"__init__.py", "__init__"}:
            continue
        candidates, stem = _normalize_target_candidates(path_str)
        if not stem:
            continue
        if not any(_refs_match_target(refs, candidates, stem) for refs in extracted):
            untested.append(path_str)
    return untested


def build_test_reference_index(test_sources: Mapping[str, str]) -> TestReferenceIndex:
    """Pré-indexa imports AST e texto dos testes em O(T) para consultas repetidas sem re-parse."""
    if not test_sources:
        return {}
    return {
        str(path): (*_extract_ast_import_refs(text), text)
        for path, src in test_sources.items()
        for text in (src or "",)
    }


def find_referencing_test_files_indexed(
    target_rel_path: str,
    test_index: Mapping[str, tuple[frozenset[str], frozenset[str], str]],
    ordered_keys: Sequence[str] | None = None,
) -> list[str]:
    """Seleciona testes referenciadores usando índice AST pré-computado sem re-parsear arquivos."""
    if not test_index:
        return []
    keys = (
        [k for k in ordered_keys if k in test_index]
        if ordered_keys is not None
        else sorted(test_index.keys())
    )
    if not keys:
        return []
    candidates, stem = _normalize_target_candidates(target_rel_path)
    if not stem:
        return keys

    ast_matches = [
        path
        for path in keys
        if _refs_match_target((test_index[path][0], test_index[path][1]), candidates, stem)
    ]
    if ast_matches:
        return ast_matches

    word_re = re.compile(rf"\b{re.escape(stem)}\b")
    word_matches = [path for path in keys if word_re.search(test_index[path][2])]
    return word_matches if word_matches else keys


def find_referencing_test_files(target_rel_path: str, test_sources: Mapping[str, str]) -> list[str]:
    """Seleciona testes que importam o módulo alvo via AST, com fallback determinístico."""
    if not test_sources:
        return []
    index = build_test_reference_index(test_sources)
    return find_referencing_test_files_indexed(target_rel_path, index, sorted(index.keys()))


def _normalize_rel_posix(path_str: str) -> str:
    """Normaliza caminho relativo para POSIX sem prefixo './' nem '/' à direita."""
    norm = str(path_str or "").replace("\\", "/").strip()
    if not norm:
        return ""
    had_dot = norm in {".", "./"} or norm.startswith("./")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm:
        return "." if had_dot else ""
    return norm


def _extract_dir_target(rel_path: str, *, top_level: bool) -> str:
    """Extrai diretório raiz de topo ou diretório pai de um caminho relativo de teste."""
    norm = _normalize_rel_posix(rel_path).strip("/")
    if "/" not in norm:
        return norm
    return norm.split("/", 1)[0] if top_level else norm.rsplit("/", 1)[0]


def filter_test_sources_covered_by_targets(
    compact_targets: Sequence[str],
    all_test_sources: Mapping[str, str],
) -> dict[str, str]:
    """Retorna submapa determinístico de testes e conftest.py cobertos pelos alvos (incluindo diretórios)."""
    if not all_test_sources:
        return {}
    norm_targets = {
        tgt
        for raw_t in compact_targets
        if (tgt := _normalize_rel_posix(str(raw_t).split("::", 1)[0]))
    }
    include_all = "." in norm_targets
    dir_prefixes = tuple(f"{tgt}/" for tgt in sorted(norm_targets) if tgt != ".")
    covered: dict[str, str] = {}
    for raw_rel in sorted(all_test_sources, key=lambda k: (_normalize_rel_posix(str(k)), str(k))):
        rel_posix = _normalize_rel_posix(str(raw_rel))
        if not rel_posix:
            continue
        rel_low = rel_posix.lower()
        is_conftest = rel_low == "conftest.py" or (
            rel_low.endswith("/conftest.py") and "src" not in rel_low.split("/")[:-1]
        )
        if (
            is_conftest
            or include_all
            or rel_posix in norm_targets
            or any(rel_posix.startswith(pref) for pref in dir_prefixes)
        ):
            covered[str(raw_rel)] = all_test_sources[raw_rel] or ""
    return covered


def collect_sources_covered_by_targets(
    compact_targets: Sequence[str],
    all_test_sources: Mapping[str, str],
) -> list[str]:
    """Retorna os fontes de todos os testes e conftest.py cobertos pelos alvos compactados."""
    return list(filter_test_sources_covered_by_targets(compact_targets, all_test_sources).values())


def select_pytest_argv_targets(
    selected_rel_paths: Sequence[str],
    all_test_rel_paths: Sequence[str],
    *,
    max_explicit_files: int = 40,
    max_argv_chars: int = 6000,
) -> list[str]:
    """Compacta alvos pytest para diretórios quando argv excederia o limite seguro (anti-WinError 206)."""
    selected = [str(p) for p in selected_rel_paths if str(p).strip()]
    if not selected:
        return []
    limit_files = max(1, int(max_explicit_files))
    limit_chars = max(1, int(max_argv_chars))
    total_chars = sum(len(p) for p in selected)
    if len(selected) <= limit_files and total_chars <= limit_chars:
        return selected
    covers_all = len(all_test_rel_paths) > 0 and len(selected) >= len(all_test_rel_paths)
    if not covers_all:
        parent_targets = list(
            dict.fromkeys(tgt for p in selected if (tgt := _extract_dir_target(p, top_level=False)))
        )
        if len(parent_targets) <= limit_files and sum(len(p) for p in parent_targets) <= limit_chars:
            return parent_targets
    return list(
        dict.fromkeys(tgt for p in selected if (tgt := _extract_dir_target(p, top_level=True)))
    )


def should_disable_pytest_autoload(
    selected_test_sources: Mapping[str, str] | Iterable[str],
) -> bool:
    """Retorna True quando nenhum teste selecionado depende de Hypothesis ou plugins pytest."""
    sources = (
        selected_test_sources.values()
        if isinstance(selected_test_sources, Mapping)
        else selected_test_sources
    )
    for src in sources:
        text = src or ""
        for marker in _PLUGIN_MARKERS:
            if marker in text:
                return False
    return True


def compute_mutation_cache_key(
    target_sha256: str,
    test_entries: Iterable[tuple[str, str]],
    max_mutants: int,
    cmd_signature: str,
    *,
    target_lines: Iterable[int] | None = None,
) -> str:
    """Calcula chave SHA-256 determinística sensível ao alvo, linhas, testes, limite e comando."""
    hasher = hashlib.sha256()
    hasher.update(b"v2|target:")
    hasher.update((target_sha256 or "").encode("utf-8"))
    hasher.update(b"|max:")
    hasher.update(str(int(max_mutants)).encode("utf-8"))
    hasher.update(b"|cmd:")
    hasher.update((cmd_signature or "").encode("utf-8"))
    if target_lines is not None:
        norm_lines = ",".join(str(n) for n in sorted({int(x) for x in target_lines}))
        hasher.update(b"|lines:")
        hasher.update(norm_lines.encode("utf-8"))
    hasher.update(b"|tests:")
    for rel_path, digest in sorted((str(p), str(h)) for p, h in test_entries):
        hasher.update(rel_path.encode("utf-8"))
        hasher.update(b"=")
        hasher.update(digest.encode("utf-8"))
        hasher.update(b";")
    return hasher.hexdigest()

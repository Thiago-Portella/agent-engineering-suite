# Role: policy
"""Política pura de escopo AST, autoload de plugins e chave de cache SHA-256 para mutação."""

import ast
import hashlib
import re
from typing import Iterable, Mapping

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


def _ast_references_target(source: str, candidates: set[str], stem: str) -> bool:
    """Inspeciona apenas nós ast.Import e ast.ImportFrom para evitar falsos positivos em strings."""
    tree, _ = _parse_ast_or_reason(source)
    if tree is None:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _module_matches_candidates(alias.name, candidates):
                    return True
        elif isinstance(node, ast.ImportFrom):
            base = (node.module or "").strip(".")
            if base and _module_matches_candidates(base, candidates):
                return True
            for alias in node.names:
                if alias.name == "*":
                    continue
                if alias.name == stem:
                    if not base:
                        return True
                    full = f"{base}.{alias.name}"
                    if _module_matches_candidates(full, candidates):
                        return True
                elif base:
                    full = f"{base}.{alias.name}"
                    if _module_matches_candidates(full, candidates):
                        return True
    return False


def find_referencing_test_files(target_rel_path: str, test_sources: Mapping[str, str]) -> list[str]:
    """Seleciona testes que importam o módulo alvo via AST, com fallback determinístico."""
    if not test_sources:
        return []
    candidates, stem = _normalize_target_candidates(target_rel_path)
    ordered_keys = sorted(test_sources.keys())
    if not stem:
        return ordered_keys

    ast_matches = [
        path for path in ordered_keys if _ast_references_target(test_sources[path] or "", candidates, stem)
    ]
    if ast_matches:
        return ast_matches

    word_re = re.compile(rf"\b{re.escape(stem)}\b")
    word_matches = [path for path in ordered_keys if word_re.search(test_sources[path] or "")]
    return word_matches if word_matches else ordered_keys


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
) -> str:
    """Calcula chave SHA-256 determinística sensível ao alvo, testes, limite e comando."""
    hasher = hashlib.sha256()
    hasher.update(b"v1|target:")
    hasher.update((target_sha256 or "").encode("utf-8"))
    hasher.update(b"|max:")
    hasher.update(str(int(max_mutants)).encode("utf-8"))
    hasher.update(b"|cmd:")
    hasher.update((cmd_signature or "").encode("utf-8"))
    hasher.update(b"|tests:")
    for rel_path, digest in sorted((str(p), str(h)) for p, h in test_entries):
        hasher.update(rel_path.encode("utf-8"))
        hasher.update(b"=")
        hasher.update(digest.encode("utf-8"))
        hasher.update(b";")
    return hasher.hexdigest()

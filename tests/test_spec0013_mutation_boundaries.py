# Role: adapter
"""Testes de fronteira e anti-mutação para `mutation_scope_policy` (Spec 0013)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, strategies as st

from suite.adapters.hook_ipc_adapter import hook_ipc_descriptor_path
from suite.adapters.mutation_runner_adapter import derive_target_module_names, parse_safe_test_argv
from suite.policies.mutation_scope_policy import (
    _ast_references_target,
    _module_matches_candidates,
    _normalize_target_candidates,
    _parse_ast_or_reason,
    compute_mutation_cache_key,
    find_referencing_test_files,
    should_disable_pytest_autoload,
)


def test_normalize_target_candidates_boundaries() -> None:
    # Vazio e apenas pontos
    assert _normalize_target_candidates("") == (set(), "")
    assert _normalize_target_candidates("   ") == (set(), "")
    assert _normalize_target_candidates("././.py") == (set(), "")

    # Segmento vazio (//) e segmento "." interno NÃO podem entrar nos candidatos (mata linha 29)
    cands_dots, stem_dots = _normalize_target_candidates("./src//./pkg/./rules.py")
    assert stem_dots == "rules"
    assert "" not in cands_dots
    assert "." not in cands_dots
    assert "pkg.rules" in cands_dots
    assert all(".." not in c and not c.startswith(".") and not c.endswith(".") for c in cands_dots)

    # __init__.py com pacote pai remove __init__; __init__.py solitário preserva stem (mata linha 32 Gt->GtE)
    cands_pkg, stem_pkg = _normalize_target_candidates("src/pkg/__init__.py")
    assert stem_pkg == "pkg"
    assert "pkg" in cands_pkg

    cands_solo, stem_solo = _normalize_target_candidates("__init__.py")
    assert stem_solo == "__init__"
    assert "__init__" in cands_solo

    # Caminho Windows com contrabarras e extensão maiúscula
    cands_win, stem_win = _normalize_target_candidates(r".\src\suite\policies\alpha.PY")
    assert stem_win == "alpha"
    assert "suite.policies.alpha" in cands_win


def test_module_matches_candidates_exact_suffix_and_negative() -> None:
    cands = {"alpha", "pkg.alpha", "suite.pkg.alpha"}

    # Nulo, vazio e apenas pontos retornam False (mata linhas 48 e 50)
    none_val: Any = None
    assert _module_matches_candidates("", cands) is False
    assert _module_matches_candidates("...", cands) is False
    assert _module_matches_candidates(none_val, cands) is False

    # Casamento exato (mata linha 52)
    assert _module_matches_candidates("pkg.alpha", {"pkg.alpha"}) is True
    assert _module_matches_candidates(".pkg.alpha.", {"pkg.alpha"}) is True

    # Casamento por sufixo: clean termina com "." + cand (mata ramo esquerdo linha 54 e linha 55)
    assert _module_matches_candidates("root.pkg.alpha", {"pkg.alpha"}) is True
    assert _module_matches_candidates("xpkg.alpha", {"pkg.alpha"}) is False

    # Casamento por sufixo: cand termina com "." + clean (mata ramo direito linha 54 e linha 55)
    assert _module_matches_candidates("alpha", {"pkg.alpha"}) is True
    assert _module_matches_candidates("lpha", {"pkg.alpha"}) is False

    # Negativo puro
    assert _module_matches_candidates("other.beta", cands) is False


def test_parse_ast_and_ast_references_target_all_branches() -> None:
    cands, stem = _normalize_target_candidates("src/suite/policies/alpha.py")

    # Erro de sintaxe retorna False mesmo se o nome do módulo aparecer no texto (mata linha 72)
    tree_bad, err_bad = _parse_ast_or_reason("def broken(:\n    import alpha\n")
    assert tree_bad is None and err_bad != ""
    assert _ast_references_target("def broken(:\n    import alpha\n", cands, stem) is False

    # Apenas string literal contendo o nome do módulo NÃO casa na AST
    assert _ast_references_target('x = "suite.policies.alpha"\n', cands, stem) is False

    # ast.Import direto (mata linha 77)
    assert _ast_references_target("import suite.policies.alpha\n", cands, stem) is True
    assert _ast_references_target("import other.module\n", cands, stem) is False

    # ast.ImportFrom onde base casa diretamente com candidato (mata linha 81)
    assert _ast_references_target("from suite.policies.alpha import helper\n", cands, stem) is True

    # ast.ImportFrom sem base (relativo) com "*" ignorado (mata linhas 79 e 83)
    assert _ast_references_target("from . import *\n", cands, stem) is False
    assert _ast_references_target("from .other import *\n", cands, stem) is False

    # ast.ImportFrom relativo sem base onde alias == stem (mata linhas 85 e 87)
    assert _ast_references_target("from . import alpha\n", cands, stem) is True
    assert _ast_references_target("from . import beta\n", cands, stem) is False

    # ast.ImportFrom com base + alias == stem formando caminho qualificado (mata linha 90)
    assert _ast_references_target("from suite.policies import alpha\n", {"suite.policies.alpha"}, "alpha") is True
    assert _ast_references_target("from unrelated.pkg import alpha\n", {"suite.policies.alpha"}, "alpha") is False

    # ast.ImportFrom com base + alias != stem formando subpacote/módulo qualificado (mata linhas 85 e 94)
    pkg_cands = {"suite.policies.sub"}
    assert _ast_references_target("from suite.policies import sub\n", pkg_cands, "other_stem") is True
    assert _ast_references_target("from other.pkg import sub\n", pkg_cands, "other_stem") is False


def test_find_referencing_test_files_boundaries_and_fallbacks() -> None:
    # Mapeamento vazio retorna lista vazia
    assert find_referencing_test_files("src/pkg/alpha.py", {}) == []

    # Caminho alvo sem stem retorna todas as chaves ordenadas
    sources = {"tests/b.py": "import x\n", "tests/a.py": "import y\n"}
    assert find_referencing_test_files("", sources) == ["tests/a.py", "tests/b.py"]

    # Fonte vazia/nula em um arquivo não quebra nem gera falso positivo (mata linha 108)
    none_val: Any = None
    mixed: dict[str, Any] = {
        "tests/t_empty.py": "",
        "tests/t_none.py": none_val,
        "tests/t_hit.py": "import pkg.alpha\n",
    }
    assert find_referencing_test_files("src/pkg/alpha.py", mixed) == ["tests/t_hit.py"]

    # Fallback lexical por palavra inteira quando AST não encontra import
    word_sources: dict[str, Any] = {
        "tests/t_partial.py": 'x = "alpha_extended"\n',
        "tests/t_word.py": 'x = "call alpha now"\n',
        "tests/t_none.py": none_val,
    }
    assert find_referencing_test_files("src/pkg/alpha.py", word_sources) == ["tests/t_word.py"]

    # Fallback final para todas as chaves ordenadas quando nem AST nem palavra casam
    assert find_referencing_test_files("src/pkg/ghost.py", word_sources) == sorted(word_sources.keys())


def test_should_disable_pytest_autoload_iterable_and_markers() -> None:
    none_items: list[Any] = [None]
    assert should_disable_pytest_autoload(["def test_a(): assert 1 == 1\n", ""]) is True
    assert should_disable_pytest_autoload(none_items) is True
    assert should_disable_pytest_autoload(["def test_m(mocker): pass\n"]) is False
    assert should_disable_pytest_autoload({"t.py": "import pytest_asyncio\n"}) is False


@given(
    items=st.lists(
        st.tuples(
            st.text(alphabet="abcde/_.", min_size=1, max_size=16),
            st.text(alphabet="0123456789abcdef", min_size=4, max_size=16),
        ),
        min_size=1,
        max_size=5,
    )
)
def test_mutation_cache_key_order_invariant_property(items: list[tuple[str, str]]) -> None:
    k_fwd = compute_mutation_cache_key("abc", items, 5, "pytest")
    k_rev = compute_mutation_cache_key("abc", list(reversed(items)), 5, "pytest")
    assert k_fwd == k_rev
    assert len(k_fwd) == 64


def test_hook_ipc_and_mutation_runner_adapters_direct_smoke(tmp_path: Path) -> None:
    desc = hook_ipc_descriptor_path()
    assert desc.name == "hook_ipc.json"

    argv = parse_safe_test_argv("pytest tests/test_ok.py")
    assert argv == ["pytest", "tests/test_ok.py"]
    with pytest.raises(ValueError):
        parse_safe_test_argv("python -c 'print(1)'")
    with pytest.raises(ValueError):
        parse_safe_test_argv("bash -lc ls")

    target = tmp_path / "src" / "pkg" / "rules.py"
    target.parent.mkdir(parents=True)
    target.write_text("# Role: policy\n", encoding="utf-8")
    names = derive_target_module_names(target, tmp_path)
    assert "pkg.rules" in names and "rules" in names


# Role: adapter
"""Testes TDD da Spec 0025 (c2, c3, c4): rigor AST, imports AST reais, mutação diff-scoped e propriedades."""

from __future__ import annotations

import ast

from hypothesis import given, settings
from hypothesis import strategies as st

from suite.policies.mutation_policy import audit_test_suite_rigor, count_mutation_sites, generate_single_ast_mutants
from suite.policies.mutation_scope_policy import (
    _is_import_module_call,
    compute_mutation_cache_key,
    find_untested_modules_ast as scope_find_untested,
)
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.test_rigor_policy import (
    audit_python_test_rigor,
    evaluate_diff_coverage,
    extract_executable_lines,
    find_untested_modules_ast,
    parse_git_diff_added_lines,
)


def _rigor(src: str) -> list[str]:
    return audit_python_test_rigor(ast.parse(src))


def test_c2_tautologies_blocked_and_legitimate_assertions_allowed() -> None:
    tautologies = (
        "def test_t1():\n    assert True\n", "def test_t2():\n    assert not False\n",
        "def test_t3():\n    assert 1\n", "def test_t4():\n    assert 'ok'\n",
        "def test_t5():\n    assert [1]\n", "def test_t6():\n    assert {'k': 1}\n",
        "def test_t7():\n    assert not 0\n", "def test_t8():\n    assert not []\n",
        "def test_t9():\n    assert not {}\n", "def test_t10():\n    assert 1 == 1\n",
        "def test_t11(x):\n    assert x == x\n", "def test_t12(x):\n    assert x is x\n",
        "def test_t13(x):\n    assert x <= x\n", "def test_t14(x):\n    assert len(x) >= 0\n",
        "def test_t15(x):\n    assert 0 <= len(x)\n", "def test_t16(x):\n    assert x == 2 and True\n",
    )
    for snippet in tautologies:
        errs = _rigor(snippet)
        assert any("tautológica" in e for e in errs), snippet
        assert any("tautológica" in e for e in validate_python_ast_guard("tests/test_t.py", snippet))

    valid_cases = (
        "def test_ok1(f):\n    assert f() == f()\n",
        "def test_ok2(x):\n    assert len(x) >= 1\n",
        "def test_ok3(x):\n    assert x is None\n",
        "def test_ok4(xs):\n    assert [*xs] == [1]\n",
        "def test_ok5(d):\n    assert {**d} == {'a': 1}\n",
    )
    for snippet in valid_cases:
        assert _rigor(snippet) == [], snippet


def test_c2_shallow_only_tests_blocked_and_strong_or_regex_allowed() -> None:
    shallow_cases = (
        "def test_s1(res):\n    assert res\n", "def test_s2(res):\n    assert res is not None\n",
        "def test_s3(res):\n    assert None is not res\n", "def test_s4(x):\n    assert isinstance(x, dict)\n",
        "def test_s5(x):\n    assert hasattr(x, 'k')\n", "def test_s6(fn):\n    assert callable(fn)\n",
        "def test_s7(x):\n    assert bool(x)\n",
        "def test_s8(x):\n    assert x is not None and isinstance(x, dict)\n",
        "async def test_s9(x):\n    assert x is not None\n",
        "def test_s10(svc):\n    res = svc.fetch()\n    assert res is not None\n",
    )
    for snippet in shallow_cases:
        assert any("rasas" in e for e in _rigor(snippet)), snippet

    legit_cases = (
        "import re\ndef test_re(s):\n    assert re.search('abc', s) is not None\n",
        "def check_val(v):\n    assert v == 42\ndef test_helper(v):\n    check_val(v)\n    assert v is not None\n",
        "import pytest\ndef test_raises():\n    with pytest.raises(ValueError):\n        int('x')\n",
        "import pytest\ndef test_warns():\n    with pytest.warns(UserWarning):\n        pass\n",
        "class T:\n    def test_unit(self):\n        self.assertEqual(1 + 1, 2)\n        assert self is not None\n",
        "def test_mixed(res):\n    assert res is not None\n    assert res['status'] == 'ok'\n",
    )
    for snippet in legit_cases:
        assert _rigor(snippet) == [], snippet


def test_c2_over_mocking_mock_meta_only_and_self_canceling_sut() -> None:
    over_mock = (
        "from unittest.mock import Mock, MagicMock, patch\n"
        "def test_over():\n"
        "    a, b, c, d = Mock(), MagicMock(), patch('a.b'), mocker.patch('c.d')\n"
        "    assert a.x == 1\n"
    )
    assert any("over-mocking" in e for e in _rigor(over_mock))

    three_ok = (
        "from unittest.mock import Mock, MagicMock, patch\n"
        "def test_three():\n"
        "    a, b, c = Mock(), MagicMock(), patch('a.b')\n"
        "    assert a.x == 1 and b.y == 2 and c is not None\n"
    )
    assert _rigor(three_ok) == []

    meta_1 = "from unittest.mock import Mock\ndef test_m1():\n    m = Mock()\n    m(1)\n    m.assert_called_once()\n"
    meta_2 = "from unittest.mock import Mock\ndef test_m2():\n    m = Mock()\n    m(1)\n    assert m.called and m.call_count == 1\n"
    meta_ok = "from unittest.mock import Mock\ndef test_mok():\n    m = Mock(return_value=5)\n    out = m(1)\n    assert m.called and out == 5\n"
    assert any("metadados de mock" in e for e in _rigor(meta_1))
    assert any("metadados de mock" in e for e in _rigor(meta_2))
    assert _rigor(meta_ok) == []

    self_cancels = (
        "def test_sc1(monkeypatch, mod):\n    monkeypatch.setattr(mod, 'fn', lambda: 7)\n    assert mod.fn() == 7\n",
        "def test_sc2(monkeypatch):\n    monkeypatch.setattr('pkg.mod.fn', lambda: 9)\n    assert fn() == 9\n",
        "from unittest.mock import patch\ndef test_sc3(mod):\n    with patch.object(mod, 'fn', return_value=3):\n        assert mod.fn() == 3\n",
    )
    for sc in self_cancels:
        assert any("self-canceling" in e for e in _rigor(sc)), sc

    boundary_ok = (
        "def test_boundary(monkeypatch, mod, real_service):\n"
        "    monkeypatch.setattr(mod, 'io_call', lambda: 'stub')\n"
        "    assert real_service.compute() == 'stub-ok'\n"
    )
    assert _rigor(boundary_ok) == []


@settings(max_examples=20, deadline=None)
@given(
    start=st.integers(min_value=1, max_value=80),
    count=st.integers(min_value=0, max_value=15),
    covered_k=st.integers(min_value=0, max_value=15),
)
def test_c2_property_diff_parser_executable_lines_and_diff_coverage(start: int, count: int, covered_k: int) -> None:
    diff_txt = f"diff --git a/src/m.py b/src/m.py\n+++ b/src/m.py\n@@ -1,0 +{start},{count} @@\n"
    parsed = parse_git_diff_added_lines(diff_txt, target_paths={"./src/m.py"})
    expected = set(range(start, start + count)) if count > 0 else set()
    assert parsed.get("src/m.py", set()) == expected

    if count == 0:
        cov_empty = evaluate_diff_coverage({"src/m.py": set()}, {}, min_ratio=0.80)
        assert cov_empty["ok"] is True and cov_empty["available"] is False and cov_empty["total_lines"] == 0
    else:
        hits = set(range(start, start + min(count, covered_k)))
        cov = evaluate_diff_coverage({"./src/m.py": expected}, {"SRC/M.PY": hits}, min_ratio=0.80)
        assert cov["available"] is True and cov["total_lines"] == count and cov["covered_lines"] == len(hits)
        assert cov["ok"] is (((len(hits) / count) + 1e-9) >= 0.80)
        assert cov["uncovered_by_file"].get("src/m.py", []) == sorted(expected - hits)


def test_c2_diff_coverage_exact_80_boundary_and_extract_executable_lines() -> None:
    exact_80 = evaluate_diff_coverage({"src/a.py": {1, 2, 3, 4, 5}}, {"src/a.py": {1, 2, 3, 4}}, min_ratio=0.80)
    below_80 = evaluate_diff_coverage({"src/a.py": {1, 2, 3, 4, 5}}, {"src/a.py": {1, 2, 3}}, min_ratio=0.80)
    assert exact_80["ok"] is True and exact_80["ratio"] == 0.8 and exact_80["uncovered_by_file"] == {"src/a.py": [5]}
    assert below_80["ok"] is False and below_80["uncovered_by_file"] == {"src/a.py": [4, 5]}

    src = (
        '"""Doc."""\nfrom typing import TYPE_CHECKING\n__all__ = ["fn"]\nx: int\n'
        "if TYPE_CHECKING:\n    y = 1\nelse:\n    z = 2\n"
        "def fn(v: int) -> int:\n    ...\n    pass\n    try:\n        return v + z\n"
        "    except ValueError:\n        return 0\n    finally:\n        _k = 1\n"
    )
    el = extract_executable_lines(src)
    assert not ({1, 2, 3, 4, 6, 10, 11} & el)
    assert {8, 9, 13, 14, 15, 17}.issubset(el)
    assert extract_executable_lines("def broken(:") == set()
    assert parse_git_diff_added_lines("+++ /dev/null\n@@ -1,2 +0,0 @@\n+++ b/src/x.py\n@@ -1 +4 @@\n") == {"src/x.py": {4}}
    assert exact_80["covered_lines"] == 4


def test_c3_ast_import_coverage_polyglot_comments_and_suite_rigor() -> None:
    comment_only = {"tests/t1.py": "# foo_policy\nVAL = 'foo_policy'\ndef test_x():\n    x = 1\n    assert x == 1\n"}
    assert find_untested_modules_ast(["src/pkg/foo_policy.py", "src/pkg/__init__.py"], comment_only) == ["foo_policy.py"]

    for ok_src in (
        "import pkg.foo_policy\n",
        "from pkg.foo_policy import calc\n",
        "import importlib\nimportlib.import_module('pkg.foo_policy')\n",
        "from importlib import import_module\nimport_module(name='.foo_policy', package='pkg')\n",
    ):
        assert find_untested_modules_ast(["src/pkg/foo_policy.py"], {"tests/t.py": ok_src}) == [], ok_src

    assert find_untested_modules_ast(["src/order.ts", "src/calc.rs", "Makefile"], {"tests/t.ts": "// order\n/* calc */\n"}) == [
        "Makefile", "calc.rs", "order.ts",
    ]
    assert find_untested_modules_ast(
        ["src/order.ts", "src/calc.rs", "Makefile"],
        {"tests/t.ts": "import { x } from './order';\nuse crate::calc;\n// Makefile\nconst m = Makefile;\n"},
    ) == []

    prod = {
        "src/p_policy.py": "# Role: policy\ndef p(x: int) -> int:\n    return x + 1\n",
        "src/io_adapter.py": "# Role: adapter\ndef io() -> int:\n    return 1\n",
    }
    t_comment = "@given(x=st.integers())\ndef test_p(x):\n    # io_adapter\n    assert x + 1 > x\n"
    t_import = "import io_adapter\n@given(x=st.integers())\ndef test_p(x):\n    assert io_adapter.io() == 1\n"
    assert any("io_adapter.py" in w for w in audit_test_suite_rigor({"tests/t.py": t_comment}, prod))
    assert audit_test_suite_rigor({"tests/t.py": t_import}, prod) == []


def test_c4_mutation_policy_new_operators_target_lines_and_scope_policy() -> None:
    sample = (
        "# Role: policy\ndef check(a: object, items: list[int], flag: bool) -> bool:\n"
        "    x = 1 in items\n    y = 2 not in items\n    z = a is None\n    w = a is not None\n"
        "    return not flag and (x or y or z or w)\n"
    )
    descs = [m["description"] for m in generate_single_ast_mutants(sample, max_mutants=20)]
    for expected in ("In -> NotIn", "NotIn -> In", "Is -> IsNot", "IsNot -> Is", "Not -> identity"):
        assert expected in descs

    assert count_mutation_sites(sample, target_lines=set()) == 0
    assert generate_single_ast_mutants(sample, target_lines=set()) == []
    line3 = generate_single_ast_mutants(sample, max_mutants=10, target_lines={3})
    assert len(line3) == 1 and line3[0]["line"] == 3 and line3[0]["description"] == "In -> NotIn"
    assert "1 not in items" in line3[0]["mutated_code"] and "2 not in items" in line3[0]["mutated_code"] and "a is None" in line3[0]["mutated_code"]
    assert count_mutation_sites(sample, target_lines={3, 5}) == 2

    c_ok = ast.parse("import_module('pkg.a')").body[0].value  # type: ignore[attr-defined] -- Expr.value em AST de teste
    c_bad = ast.parse("other_fn('pkg.a')").body[0].value  # type: ignore[attr-defined] -- Expr.value em AST de teste
    c_empty = ast.parse("import_module()").body[0].value  # type: ignore[attr-defined] -- Expr.value em AST de teste
    assert isinstance(c_ok, ast.Call) and _is_import_module_call(c_ok) is True
    assert isinstance(c_bad, ast.Call) and _is_import_module_call(c_bad) is False
    assert isinstance(c_empty, ast.Call) and _is_import_module_call(c_empty) is True
    assert scope_find_untested(["src/pkg/a.py"], {"t.py": "import_module('pkg.a')"}) == []
    assert scope_find_untested(["src/pkg/foo.py"], {"t.py": "import_module(name='.foo', package='pkg')"}) == []
    assert find_untested_modules_ast(["src/pkg/foo.py"], {"t.py": "import_module(name='.foo', package='pkg')"}) == []
    assert scope_find_untested(["src/pkg/a.py"], {"t.py": "import_module()"}) == ["src/pkg/a.py"]
    assert scope_find_untested(["src/pkg/a.py"], {"t.py": "other_fn('pkg.a')"}) == ["src/pkg/a.py"]
    assert scope_find_untested([""], {"t.py": "import a"}) == []
    assert scope_find_untested(["src/a.py", "src/__init__.py"], {"t1.py": "", "t2.py": "import a"}) == []
    assert scope_find_untested(["src/a.py"], {"t1.py": "# a\n'a'\n"}) == ["src/a.py"]

    k_none = compute_mutation_cache_key("sha", [("t.py", "h")], 4, "pytest", target_lines=None)
    k_13 = compute_mutation_cache_key("sha", [("t.py", "h")], 4, "pytest", target_lines={1, 3})
    k_31 = compute_mutation_cache_key("sha", [("t.py", "h")], 4, "pytest", target_lines=[3, 1, 3])
    k_2 = compute_mutation_cache_key("sha", [("t.py", "h")], 4, "pytest", target_lines={2})
    assert k_13 == k_31 and k_13 != k_none and k_13 != k_2
    assert isinstance(k_13, str) and len(k_13) == 64

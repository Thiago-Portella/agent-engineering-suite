# Role: adapter
"""Testes TDD da Spec 0038 (c0038-01): filtro conservador IEEE-754 epsilon (<= 1e-9) em mutation_policy."""

from __future__ import annotations

import ast
import math

from hypothesis import given, settings
from hypothesis import strategies as st

from suite.policies.mutation_policy import (
    _is_tiny_float_epsilon_node,
    count_mutation_sites,
    generate_single_ast_mutants,
)


def _descs(src: str, *, target_lines: set[int] | None = None) -> list[str]:
    mutants = generate_single_ast_mutants(src, max_mutants=100, target_lines=target_lines)
    assert len(mutants) == count_mutation_sites(src, target_lines=target_lines)
    return [m["description"] for m in mutants]


def test_c0038_01_suppresses_order_ops_with_tiny_float_epsilon_literals() -> None:
    suppressed_cases = (
        "def f(cos_lat):\n    return abs(cos_lat) < 1e-12\n",
        "def f(diff):\n    return 1e-12 > diff\n",
        "def f(x):\n    return x <= 1e-9\n",
        "def f(x):\n    return x >= -1e-12\n",
        "def f(x):\n    return x < +1e-10\n",
        "def f(x):\n    return -1e-9 <= x\n",
        "def f(x):\n    return +1e-9 > x\n",
        "def f(x):\n    return x >= +1e-15\n",
        "def f(x):\n    return x <= -1e-9\n",
        "def f():\n    return 1e-12 < 1e-11\n",
        "def f(x):\n    return x < 5e-324\n",
    )
    for snippet in suppressed_cases:
        assert count_mutation_sites(snippet) == 0, snippet
        assert generate_single_ast_mutants(snippet, max_mutants=20) == [], snippet

    # Sub-expressao interna (a - b) continua mutada; apenas '< 1e-12' e suprimido.
    inner_binop = "def f(a, b):\n    return abs(a - b) < 1e-12\n"
    assert _descs(inner_binop) == ["Sub -> Add"]


def test_c0038_01_chained_comparisons_suppress_only_epsilon_pairs() -> None:
    src_right = "def f(x):\n    return 0.0 < x <= 1e-12\n"
    muts_right = generate_single_ast_mutants(src_right, max_mutants=20)
    assert count_mutation_sites(src_right) == 1
    assert [m["description"] for m in muts_right] == ["Lt -> LtE"]
    assert "0.0 <= x <= 1e-12" in muts_right[0]["mutated_code"]

    src_left = "def f(x):\n    return -1e-12 <= x < 1.0\n"
    muts_left = generate_single_ast_mutants(src_left, max_mutants=20)
    assert count_mutation_sites(src_left) == 1
    assert [m["description"] for m in muts_left] == ["Lt -> LtE"]
    assert "-1e-12 <= x <= 1.0" in muts_left[0]["mutated_code"]

    src_three = "def f(x, y):\n    return 0.0 < x < y <= 1e-12\n"
    muts_three = generate_single_ast_mutants(src_three, max_mutants=20)
    assert count_mutation_sites(src_three) == 2
    assert [m["description"] for m in muts_three] == ["Lt -> LtE", "Lt -> LtE"]
    assert "0.0 <= x < y <= 1e-12" in muts_three[0]["mutated_code"]
    assert "0.0 < x <= y <= 1e-12" in muts_three[1]["mutated_code"]

    src_both_eps = "def f(x):\n    return -1e-9 < x <= 1e-9\n"
    assert _descs(src_both_eps) == []

    src_eq_and_lt = "def f(x):\n    return 1e-12 == x < 1e-12\n"
    muts_eq = generate_single_ast_mutants(src_eq_and_lt, max_mutants=20)
    assert count_mutation_sites(src_eq_and_lt) == 1
    assert [m["description"] for m in muts_eq] == ["Eq -> NotEq"]
    assert "1e-12 != x < 1e-12" in muts_eq[0]["mutated_code"]


def test_c0038_01_preserves_zero_ints_larger_floats_bool_nan_inf_and_non_literals() -> None:
    above_eps = repr(math.nextafter(1e-9, math.inf))
    preserved_cases = (
        ("def f(x):\n    return x < 0\n", "Lt -> LtE"),
        ("def f(x):\n    return x <= 0.0\n", "LtE -> Lt"),
        ("def f(x):\n    return x >= -0.0\n", "GtE -> Gt"),
        ("def f(x):\n    return +0.0 < x\n", "Lt -> LtE"),
        ("def f(x):\n    return x < 1\n", "Lt -> LtE"),
        ("def f(x):\n    return x <= 10\n", "LtE -> Lt"),
        ("def f(x):\n    return x >= -1\n", "GtE -> Gt"),
        ("def f(x):\n    return x < 1e-8\n", "Lt -> LtE"),
        ("def f(x):\n    return x <= -1e-8\n", "LtE -> Lt"),
        ("def f(x):\n    return x < 1e-6\n", "Lt -> LtE"),
        ("def f(x):\n    return x < 0.001\n", "Lt -> LtE"),
        ("def f(x):\n    return x < 0.5\n", "Lt -> LtE"),
        ("def f(x):\n    return x <= 1.0\n", "LtE -> Lt"),
        (f"def f(x):\n    return x <= {above_eps}\n", "LtE -> Lt"),
        ("def f(x):\n    return x < True\n", "Lt -> LtE"),
        ("def f(x):\n    return x > False\n", "Gt -> GtE"),
        ("def f(x):\n    return x < -True\n", "Lt -> LtE"),
        ("def f(x):\n    return x < float('nan')\n", "Lt -> LtE"),
        ("def f(x):\n    return x < float('inf')\n", "Lt -> LtE"),
        ("def f(x):\n    return x > float('-inf')\n", "Gt -> GtE"),
        ("def f(x):\n    return x < 1e309\n", "Lt -> LtE"),
        ("def f(x):\n    return x > -1e309\n", "Gt -> GtE"),
        ("def f(x, eps):\n    return x < eps\n", "Lt -> LtE"),
        ("def f(x, eps):\n    return x < -eps\n", "Lt -> LtE"),
        ("def f(x, get_eps):\n    return x < get_eps()\n", "Lt -> LtE"),
        ("def f(x):\n    return x < (not 1e-12)\n", "Lt -> LtE"),
        ("def f(x):\n    return x < ~1\n", "Lt -> LtE"),
    )
    for snippet, expected_desc in preserved_cases:
        descs = _descs(snippet)
        assert expected_desc in descs, (snippet, descs)


def test_c0038_01_preserves_non_order_operators_even_with_epsilon_literal() -> None:
    non_order_cases = (
        ("def f(x):\n    return x == 1e-12\n", "Eq -> NotEq"),
        ("def f(x):\n    return 1e-12 != x\n", "NotEq -> Eq"),
        ("def f(vals):\n    return 1e-12 in vals\n", "In -> NotIn"),
        ("def f(vals):\n    return -1e-12 not in vals\n", "NotIn -> In"),
        ("def f(x):\n    return x is 1e-12\n", "Is -> IsNot"),
        ("def f(x):\n    return 1e-12 is not x\n", "IsNot -> Is"),
    )
    for snippet, expected_desc in non_order_cases:
        assert _descs(snippet) == [expected_desc], snippet


def test_c0038_01_direct_ast_helper_handles_nan_inf_types_and_unary_ops() -> None:
    assert _is_tiny_float_epsilon_node(ast.Constant(value=1e-12)) is True
    assert _is_tiny_float_epsilon_node(ast.Constant(value=1e-9)) is True
    assert _is_tiny_float_epsilon_node(ast.Constant(value=-1e-9)) is True
    assert _is_tiny_float_epsilon_node(ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=1e-12))) is True
    assert _is_tiny_float_epsilon_node(ast.UnaryOp(op=ast.UAdd(), operand=ast.Constant(value=1e-10))) is True

    assert _is_tiny_float_epsilon_node(ast.Constant(value=0.0)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=-0.0)) is False
    assert _is_tiny_float_epsilon_node(ast.UnaryOp(op=ast.USub(), operand=ast.Constant(value=0.0))) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=0)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=1)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=True)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=False)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=1e-8)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=1.0)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=float("nan"))) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=float("inf"))) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=float("-inf"))) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value="1e-12")) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=None)) is False
    assert _is_tiny_float_epsilon_node(ast.Constant(value=1e-12j)) is False
    assert _is_tiny_float_epsilon_node(ast.UnaryOp(op=ast.Not(), operand=ast.Constant(value=1e-12))) is False
    assert _is_tiny_float_epsilon_node(ast.UnaryOp(op=ast.USub(), operand=ast.Name(id="eps", ctx=ast.Load()))) is False


def test_c0038_01_count_and_generate_consistency_with_target_lines() -> None:
    module_src = (
        "# Role: policy\n"
        "def geo_guard(cos_lat: float, x: float) -> bool:\n"
        "    if abs(cos_lat) < 1e-12:\n"
        "        return False\n"
        "    if 0.0 < x <= 1e-12:\n"
        "        return x == 1e-12\n"
        "    return x < 1e-8\n"
    )
    assert count_mutation_sites(module_src) == 4
    mutants = generate_single_ast_mutants(module_src, max_mutants=20)
    assert len(mutants) == 4
    assert [(m["line"], m["description"]) for m in mutants] == [
        (4, "return False -> return True"),
        (5, "Lt -> LtE"),
        (6, "Eq -> NotEq"),
        (7, "Lt -> LtE"),
    ]
    assert count_mutation_sites(module_src, target_lines={3}) == 0
    assert generate_single_ast_mutants(module_src, max_mutants=20, target_lines={3}) == []
    assert _descs(module_src, target_lines={5, 6}) == ["Lt -> LtE", "Eq -> NotEq"]


@settings(max_examples=40, deadline=None)
@given(
    val=st.floats(allow_nan=True, allow_infinity=True),
    op=st.sampled_from(["<", "<=", ">", ">=", "==", "!="]),
    literal_on_left=st.booleans(),
)
def test_c0038_01_property_epsilon_filter_and_count_consistency(
    val: float,
    op: str,
    literal_on_left: bool,
) -> None:
    if not math.isfinite(val):
        lit = "1e309" if (math.isinf(val) and val > 0) else ("-1e309" if math.isinf(val) else "float('nan')")
    else:
        lit = repr(val)
    expr = f"{lit} {op} x" if literal_on_left else f"x {op} {lit}"
    src = f"def check(x):\n    return {expr}\n"

    expected_suppressed = (
        op in {"<", "<=", ">", ">="}
        and math.isfinite(val)
        and 0.0 < abs(val) <= 1e-9
    )
    expected_count = 0 if expected_suppressed else 1
    assert count_mutation_sites(src) == expected_count
    mutants = generate_single_ast_mutants(src, max_mutants=10)
    assert len(mutants) == expected_count

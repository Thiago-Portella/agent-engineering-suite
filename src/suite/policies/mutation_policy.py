# Role: policy
"""Política pura de geração incremental de mutantes AST e auditoria de rigor de testes."""

import ast
import math
import re
from typing import Any, Iterable

from suite.policies.mutation_scope_policy import find_untested_modules_ast
from suite.policies.path_identity_policy import extract_stem_and_suffix

ADAPTER_ROLE_RE = re.compile(r"^\s*#\s*Role:\s*adapter\b", re.IGNORECASE)

BINOP_SWAPS: dict[type[ast.operator], type[ast.operator]] = {
    ast.Add: ast.Sub,
    ast.Sub: ast.Add,
    ast.Mult: ast.FloorDiv,
}

CMPOP_SWAPS: dict[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
}

BOOLOP_SWAPS: dict[type[ast.boolop], type[ast.boolop]] = {
    ast.And: ast.Or,
    ast.Or: ast.And,
}

EPSILON_MAX_ABS: float = 1e-9

EPSILON_ORDER_OPS: frozenset[type[ast.cmpop]] = frozenset({ast.Lt, ast.LtE, ast.Gt, ast.GtE})


def _is_tiny_float_epsilon_node(node: ast.AST) -> bool:
    """Retorna True se o nó AST for literal float finito (com +/- opcional) em (0.0, 1e-9]."""
    val: Any
    if isinstance(node, ast.Constant):
        val = node.value
    elif (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.UAdd, ast.USub))
        and isinstance(node.operand, ast.Constant)
    ):
        val = node.operand.value
    else:
        return False
    return type(val) is float and math.isfinite(val) and 0.0 < abs(val) <= EPSILON_MAX_ABS


class _SingleMutantInjector(ast.NodeTransformer):
    def __init__(self, target_index: int, target_lines: frozenset[int] | None = None) -> None:
        self.target_index = target_index
        self.target_lines = target_lines
        self.current_index = -1
        self.applied_line = 0
        self.applied_desc = ""

    def _hit(self, lineno: int, desc: str) -> bool:
        if self.target_lines is not None and lineno not in self.target_lines:
            return False
        self.current_index += 1
        if self.current_index == self.target_index:
            self.applied_line = lineno
            self.applied_desc = desc
            return True
        return False

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        op_type = type(node.op)
        if op_type in BINOP_SWAPS and self._hit(node.lineno, f"{op_type.__name__} -> {BINOP_SWAPS[op_type].__name__}"):
            node.op = BINOP_SWAPS[op_type]()
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        for idx, op in enumerate(node.ops):
            op_type = type(op)
            if op_type not in CMPOP_SWAPS:
                continue
            lhs = node.left if idx == 0 else node.comparators[idx - 1]
            rhs = node.comparators[idx]
            if op_type in EPSILON_ORDER_OPS and (
                _is_tiny_float_epsilon_node(lhs) or _is_tiny_float_epsilon_node(rhs)
            ):
                continue
            if self._hit(node.lineno, f"{op_type.__name__} -> {CMPOP_SWAPS[op_type].__name__}"):
                node.ops[idx] = CMPOP_SWAPS[op_type]()
                break
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        self.generic_visit(node)
        op_type = type(node.op)
        if op_type in BOOLOP_SWAPS and self._hit(
            node.lineno, f"{op_type.__name__} -> {BOOLOP_SWAPS[op_type].__name__}"
        ):
            node.op = BOOLOP_SWAPS[op_type]()
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, bool):
            new_val = not node.value.value
            if self._hit(node.lineno, f"return {node.value.value} -> return {new_val}"):
                node.value = ast.Constant(value=new_val)
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.op, ast.Not) and self._hit(node.lineno, "Not -> identity"):
            return node.operand
        return node


def _normalize_target_lines(target_lines: Iterable[int] | None) -> frozenset[int] | None:
    if target_lines is None:
        return None
    return frozenset(int(x) for x in target_lines)


def count_mutation_sites(
    source_code: str,
    *,
    target_lines: Iterable[int] | None = None,
) -> int:
    """Conta quantos pontos de mutação determinísticos existem no código Python."""
    norm_lines = _normalize_target_lines(target_lines)
    if norm_lines is not None and not norm_lines:
        return 0
    tree = ast.parse(source_code)
    probe = _SingleMutantInjector(target_index=-1, target_lines=norm_lines)
    probe.visit(tree)
    return probe.current_index + 1


def generate_single_ast_mutants(
    source_code: str,
    max_mutants: int = 12,
    *,
    target_lines: Iterable[int] | None = None,
) -> list[dict[str, Any]]:
    """Gera mutantes cirúrgicos de alteração única preservando o cabeçalho '# Role:' original."""
    norm_lines = _normalize_target_lines(target_lines)
    if norm_lines is not None and not norm_lines:
        return []
    total_sites = count_mutation_sites(source_code, target_lines=norm_lines)
    if total_sites == 0 or max_mutants <= 0:
        return []
    header_comments = [ln for ln in source_code.splitlines()[:5] if ln.lstrip().startswith("#")]
    prefix = ("\n".join(header_comments) + "\n") if header_comments else ""
    step = max(1, total_sites // max_mutants)
    indices = list(range(0, total_sites, step))[:max_mutants]
    mutants: list[dict[str, Any]] = []
    for idx in indices:
        fresh_tree = ast.parse(source_code)
        injector = _SingleMutantInjector(target_index=idx, target_lines=norm_lines)
        mutated_tree = injector.visit(fresh_tree)
        ast.fix_missing_locations(mutated_tree)
        if injector.applied_line > 0:
            mutants.append(
                {
                    "line": injector.applied_line,
                    "description": injector.applied_desc,
                    "mutated_code": prefix + ast.unparse(mutated_tree) + "\n",
                }
            )
    return mutants


def audit_test_suite_rigor(
    test_files_content: dict[str, str],
    prod_files_content: dict[str, str],
) -> list[str]:
    """Audita cobertura baseada em propriedades (@given) e testes de fumaça de adaptadores."""
    warnings: list[str] = []
    has_pure = any(("# Role: policy" in t or "# Role: value" in t) for t in prod_files_content.values())
    if not has_pure:
        return warnings
    combined_tests = "\n".join(test_files_content.values())
    if "@given" not in combined_tests and "RuleBasedStateMachine" not in combined_tests:
        warnings.append("Suíte sem testes de propriedades (@given / RuleBasedStateMachine) para módulos puros.")
    adapter_paths: list[str] = []
    for path, content in prod_files_content.items():
        stem, suffix, _ = extract_stem_and_suffix(path)
        if suffix == ".py" and stem != "__init__":
            if any(ADAPTER_ROLE_RE.match(ln) for ln in content.splitlines()[:5]):
                adapter_paths.append(path)
    for untested_path in find_untested_modules_ast(adapter_paths, test_files_content):
        stem, _, _ = extract_stem_and_suffix(untested_path)
        warnings.append(f"Adaptador '{stem}.py' sem referência em testes de fumaça.")
    return warnings

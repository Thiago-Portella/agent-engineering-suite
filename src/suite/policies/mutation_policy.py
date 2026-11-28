# Role: policy
"""Política pura de geração incremental de mutantes AST e auditoria de rigor de testes."""

import ast
import re
from typing import Any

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
}

BOOLOP_SWAPS: dict[type[ast.boolop], type[ast.boolop]] = {
    ast.And: ast.Or,
    ast.Or: ast.And,
}


class _SingleMutantInjector(ast.NodeTransformer):
    def __init__(self, target_index: int) -> None:
        self.target_index = target_index
        self.current_index = -1
        self.applied_line = 0
        self.applied_desc = ""

    def _hit(self, lineno: int, desc: str) -> bool:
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
            if op_type in CMPOP_SWAPS and self._hit(
                node.lineno, f"{op_type.__name__} -> {CMPOP_SWAPS[op_type].__name__}"
            ):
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


def count_mutation_sites(source_code: str) -> int:
    """Conta quantos pontos de mutação determinísticos existem no código Python."""
    tree = ast.parse(source_code)
    probe = _SingleMutantInjector(target_index=-1)
    probe.visit(tree)
    return probe.current_index + 1


def generate_single_ast_mutants(source_code: str, max_mutants: int = 12) -> list[dict[str, Any]]:
    """Gera mutantes cirúrgicos de alteração única preservando o cabeçalho '# Role:' original."""
    total_sites = count_mutation_sites(source_code)
    if total_sites == 0 or max_mutants <= 0:
        return []
    header_comments = [ln for ln in source_code.splitlines()[:5] if ln.lstrip().startswith("#")]
    prefix = ("\n".join(header_comments) + "\n") if header_comments else ""
    step = max(1, total_sites // max_mutants)
    indices = list(range(0, total_sites, step))[:max_mutants]
    mutants: list[dict[str, Any]] = []
    for idx in indices:
        fresh_tree = ast.parse(source_code)
        injector = _SingleMutantInjector(target_index=idx)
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
    for path, content in prod_files_content.items():
        stem, suffix, _ = extract_stem_and_suffix(path)
        if suffix == ".py" and stem != "__init__":
            is_adapter = any(ADAPTER_ROLE_RE.match(ln) for ln in content.splitlines()[:5])
            if is_adapter and not any(stem in t_text for t_text in test_files_content.values()):
                warnings.append(f"Adaptador '{stem}.py' sem referência em testes de fumaça.")
    return warnings

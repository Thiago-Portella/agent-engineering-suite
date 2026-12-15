# Role: policy
"""Política pura de velocidade de suítes de teste: auditoria AST de anti-padrões e orçamento --durations."""

import ast
import re

DURATION_LINE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)s\s+(?:call|setup|teardown)\s+(\S+)")
SUMMARY_TIME_RE = re.compile(r"\bin\s+([0-9]+(?:\.[0-9]+)?)s\b")


def _check_test_fn_speed(fname: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    violations: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.List):
            str_elts = [
                elt.value.lower()
                for elt in child.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            if "-m" in str_elts and "venv" in str_elts:
                violations.append(
                    f"{fname}:{child.lineno} ({node.name}): proibido criar '-m venv' dentro de teste; "
                    "use injeção de runner ou fixture scope='session'."
                )
            if "pip" in str_elts and "install" in str_elts:
                violations.append(
                    f"{fname}:{child.lineno} ({node.name}): proibido rodar 'pip install' dentro de teste."
                )
        elif isinstance(child, ast.Call):
            fn_name = ast.unparse(child.func)
            if fn_name in {"time.sleep", "sleep"} and child.args:
                arg0 = child.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, (int, float)) and float(arg0.value) >= 0.5:
                    violations.append(
                        f"{fname}:{child.lineno} ({node.name}): proibido sleep({arg0.value}) >= 0.5s em teste."
                    )
    return violations


def audit_test_speed_antipatterns(test_files_content: dict[str, str]) -> list[str]:
    """Detecta anti-padrões que tornam suítes lentas (venv/pip/sleep >= 0.5s dentro de def test_*)."""
    violations: list[str] = []
    for path, content in sorted(test_files_content.items()):
        fname = path.replace("\\", "/").rsplit("/", 1)[-1]
        try:
            tree = ast.parse(content)
        except SyntaxError as exc:
            violations.append(
                f"{fname}:{exc.lineno or 1}: erro de sintaxe impede auditoria de velocidade ({exc.msg})."
            )
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                violations.extend(_check_test_fn_speed(fname, node))
    return violations


def evaluate_pytest_durations_output(
    stdout_text: str,
    max_single_test_sec: float = 4.0,
    max_total_suite_sec: float = 15.0,
    elapsed_sec: float = 0.0,
) -> list[str]:
    """Avalia a saída --durations do pytest e o tempo total contra os tetos do orçamento."""
    errors: list[str] = []
    reported_matches = SUMMARY_TIME_RE.findall(stdout_text or "")
    effective_total = float(reported_matches[-1]) if reported_matches else elapsed_sec
    if effective_total > max_total_suite_sec:
        errors.append(
            f"[SPEED BUDGET FAIL] Suíte completa levou {effective_total:.2f}s, excedendo o teto de {max_total_suite_sec:.1f}s."
        )
    for line in (stdout_text or "").splitlines():
        match = DURATION_LINE_RE.match(line)
        if not match:
            continue
        sec = float(match.group(1))
        test_id = match.group(2)
        if sec > max_single_test_sec:
            errors.append(
                f"[SPEED BUDGET FAIL] Teste '{test_id}' levou {sec:.2f}s (limite: {max_single_test_sec:.1f}s)."
            )
    return errors

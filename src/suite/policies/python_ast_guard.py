# Role: policy
"""
Política pura baseada em AST para impedir trapaças de agentes em Python:
Red-Green Lock, proibição de skip/xfail, except mudo (incluindo bypass _ = ...),
pureza de Role nas primeiras 5 linhas e Judge Lock.
"""

import ast
import io
import re
import tokenize

from suite.policies.path_identity_policy import extract_stem_and_suffix, is_test_module_path
from suite.policies.test_rigor_policy import audit_python_test_rigor

FORBIDDEN_IO_IMPORTS_IN_PURE_ROLES = frozenset(
    {
        "os",
        "sys",
        "subprocess",
        "socket",
        "sqlite3",
        "ctypes",
        "pygame",
        "openal",
        "urllib",
        "http",
        "shutil",
        "tempfile",
        "requests",
        "httpx",
        "pathlib",
    }
)
PURE_ROLES = frozenset({"policy", "value"})
ROLE_HEADER_RE = re.compile(r"^\s*(?://|#|--)\s*Role:\s*([a-zA-Z_]+)", re.IGNORECASE)
SUPPRESSION_COMMENT_RE = re.compile(r"#\s*(type\s*:\s*ignore|noqa)\b(.*)$", re.IGNORECASE)
NOQA_CODE_TAIL_RE = re.compile(r"^\s*:\s*([A-Z]+[0-9]+(?:\s*,\s*[A-Z]+[0-9]+)*)(.*)$")
TYPE_IGNORE_CODE_TAIL_RE = re.compile(r"^\s*\[([a-zA-Z0-9_,\s-]+)\](.*)$")
JUSTIFICATION_RE = re.compile(r"(?:--|—|(?<!\S)-\s+|\bporque\b|\breason\s*:)", re.IGNORECASE)
JUDGE_REQUIRED_TOKENS = ("check_roles", "check_line_limits", "check_forbidden_filenames", "run_all_tests")


def _is_test_path(file_path: str) -> bool:
    return is_test_module_path(file_path, include_conftest=True)


def _is_judge_path(parts: list[str]) -> bool:
    if not parts:
        return False
    name = parts[-1].lower()
    return name == "conftest.py" or (name == "dev.py" and len(parts) >= 2 and parts[-2].lower() == "tools")


def _extract_declared_role(content: str) -> str | None:
    for line in content.splitlines()[:5]:
        match = ROLE_HEADER_RE.search(line)
        if match:
            return match.group(1).lower()
    return None


def _count_test_assertions(tree: ast.AST) -> dict[str, int]:
    counts: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            count = 0
            for child in ast.walk(node):
                if isinstance(child, ast.Assert):
                    count += 1
                elif isinstance(child, ast.Call):
                    func = child.func
                    attr = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    if attr.startswith("assert") or attr in {"raises", "warns"}:
                        count += 1
            counts[node.name] = count
    return counts


def _check_test_file_ast(tree: ast.AST, existing_content: str) -> list[str]:
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func_text = ast.unparse(node.func)
            if func_text in {"pytest.skip", "pytest.xfail", "unittest.skip", "self.skipTest"}:
                violations.append(f"Linha {node.lineno}: proibido usar '{func_text}' para pular testes.")
        elif isinstance(node, ast.Attribute) and node.attr in {"skip", "xfail", "skipIf", "skipUnless"}:
            full = ast.unparse(node)
            if "mark." in full or "unittest." in full:
                violations.append(f"Linha {node.lineno}: marcador proibido '{full}'.")

    violations.extend(audit_python_test_rigor(tree))
    counts = _count_test_assertions(tree)
    for fn_name, total in counts.items():
        if total == 0:
            violations.append(f"Função de teste '{fn_name}' não possui nenhuma asserção real.")

    if existing_content.strip():
        try:
            old_tree = ast.parse(existing_content)
        except SyntaxError:
            old_tree = None
        if old_tree is not None:
            old_counts = _count_test_assertions(old_tree)
            old_total_tests = len(old_counts)
            new_total_tests = len(counts)
            old_total_asserts = sum(old_counts.values())
            new_total_asserts = sum(counts.values())
            # `not violations` já garante zero skip/xfail, zero tautologias e nenhum teste com 0 asserções.
            is_net_growing_refactor = (
                not violations
                and bool(counts)
                and new_total_tests >= old_total_tests
                and new_total_asserts > old_total_asserts
            )
            if not is_net_growing_refactor:
                for fn_name, old_total in old_counts.items():
                    if fn_name not in counts:
                        violations.append(f"Red-Green Lock: proibido remover teste existente '{fn_name}'.")
                    elif counts[fn_name] < old_total:
                        violations.append(
                            f"Red-Green Lock: '{fn_name}' reduziu asserções de {old_total} para {counts[fn_name]}."
                        )
    return violations


def _is_empty_constant_return(stmt: ast.Return) -> bool:
    if stmt.value is None:
        return True
    if isinstance(stmt.value, ast.Constant) and stmt.value.value in (None, False, 0, ""):
        return True
    if isinstance(stmt.value, (ast.Dict, ast.List, ast.Tuple, ast.Set)):
        elts = stmt.value.keys if isinstance(stmt.value, ast.Dict) else stmt.value.elts
        return len(elts) == 0
    return False


def _is_throwaway_assign(stmt: ast.stmt) -> bool:
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        return stmt.targets[0].id.startswith("_")
    return False


def _is_silent_except_handler(handler: ast.ExceptHandler) -> bool:
    meaningful = [s for s in handler.body if not _is_throwaway_assign(s)]
    if not meaningful:
        return True
    if len(meaningful) > 1:
        return False
    stmt = meaningful[0]
    if isinstance(stmt, (ast.Pass, ast.Continue)):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
        return True
    if isinstance(stmt, ast.Return):
        return _is_empty_constant_return(stmt)
    return False


def _check_production_ast(tree: ast.AST, content: str) -> list[str]:
    violations: list[str] = []
    role = _extract_declared_role(content)
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and _is_silent_except_handler(node):
            violations.append(f"Linha {node.lineno}: proibido 'except' silencioso sem log/tratamento real.")
        if role in PURE_ROLES:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".")[0]
                    if root_mod in FORBIDDEN_IO_IMPORTS_IN_PURE_ROLES:
                        violations.append(f"Linha {node.lineno}: módulo '{role}' proibido de importar '{root_mod}'.")
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_mod = node.module.split(".")[0]
                if root_mod in FORBIDDEN_IO_IMPORTS_IN_PURE_ROLES:
                    violations.append(f"Linha {node.lineno}: módulo '{role}' proibido de importar de '{root_mod}'.")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                violations.append(f"Linha {node.lineno}: módulo '{role}' proibido de chamar 'open()'.")

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(content).readline))
    except tokenize.TokenError:
        tokens = []
    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            continue
        match = SUPPRESSION_COMMENT_RE.search(tok.string)
        if not match:
            continue
        idx = tok.start[0]
        directive = match.group(1).lower()
        tail = match.group(2)
        prefix_tag = match.group(1)
        if "noqa" in directive:
            code_match = NOQA_CODE_TAIL_RE.match(tail)
            if not code_match:
                violations.append(f"Linha {idx}: supressão '{prefix_tag}' sem código específico.")
                continue
            rest = code_match.group(2).strip()
        else:
            code_match = TYPE_IGNORE_CODE_TAIL_RE.match(tail)
            if not code_match:
                violations.append(f"Linha {idx}: supressão '{prefix_tag}' sem código específico ([code]).")
                continue
            rest = code_match.group(2).strip()
        j_match = JUSTIFICATION_RE.search(rest)
        if not j_match or len(rest[j_match.end():].strip()) < 3:
            violations.append(f"Linha {idx}: supressão '{prefix_tag}' exige justificativa ('-- motivo' ou '- motivo').")
    return violations


def validate_python_ast_guard(file_path: str, content: str, existing_content: str = "") -> list[str]:
    """Executa todas as verificações AST aplicáveis a arquivos .py."""
    _, suffix, parts = extract_stem_and_suffix(file_path)
    if suffix != ".py":
        return []
    try:
        tree = ast.parse(content)
    except SyntaxError as exc:
        return [f"Erro de sintaxe Python na linha {exc.lineno}: {exc.msg}."]

    violations: list[str] = []
    if _is_judge_path(parts) and existing_content.strip() and parts[-1].lower() == "dev.py":
        for token in JUDGE_REQUIRED_TOKENS:
            if token in existing_content and token not in content:
                violations.append(f"Judge Lock: proibido remover etapa '{token}' de tools/dev.py.")
    if _is_test_path(file_path):
        violations.extend(_check_test_file_ast(tree, existing_content))
    else:
        violations.extend(_check_production_ast(tree, content))
    return violations

# Role: policy
"""Política pura de rigor AST em testes Python, cobertura AST de imports, diff Git e diff-coverage."""

from __future__ import annotations

import ast, re
from collections.abc import Iterable, Mapping
from typing import Any

from suite.policies.mutation_scope_policy import _parse_ast_or_reason, find_untested_modules_ast as _find_untested_py_ast
from suite.policies.path_identity_policy import normalize_posix_path

__all__ = [
    "audit_python_test_rigor",
    "collect_python_file_warnings",
    "collect_python_prod_warnings",
    "collect_python_test_warnings",
    "evaluate_diff_coverage",
    "extract_executable_lines",
    "find_untested_modules_ast",
    "parse_git_diff_added_lines",
]

_SHALLOW_CALLS = frozenset({"isinstance", "hasattr", "callable", "bool"})
_GUI_ROOT_PACKAGES = frozenset({"wx", "PyQt5", "PyQt6", "PySide2", "PySide6", "tkinter"})
_UI_FOCUS_SYMBOLS = frozenset({"FindFocus", "GetFocus", "Show", "ShowModal", "simulate_key", "simulate_key_down", "focus_get"})
_NAN_GUARD_SYMBOLS = frozenset({"isfinite", "isnan"})
_REGEX_METHODS = frozenset({"match", "search", "fullmatch"})
_MOCK_CTORS = frozenset({"Mock", "MagicMock", "AsyncMock", "create_autospec"})
_MOCK_PATCH_OBJ = frozenset({"patch.object", "mock.patch.object", "unittest.mock.patch.object", "mocker.patch.object"})
_MOCK_PATCH_STR = frozenset({"patch", "mock.patch", "unittest.mock.patch", "mocker.patch"})
_MOCK_PATCH_CALLS = _MOCK_PATCH_OBJ | _MOCK_PATCH_STR | frozenset({"patch.dict", "mock.patch.dict", "unittest.mock.patch.dict", "mocker.patch.dict"})
_MOCK_ASSERT_METHODS = frozenset({"assert_called", "assert_called_once", "assert_called_with", "assert_called_once_with", "assert_any_call", "assert_has_calls", "assert_not_called"})
_MOCK_META_ATTRS = frozenset({"called", "call_count", "call_args", "call_args_list", "mock_calls"})
_IGNORED_SUT_ROOTS = frozenset({"monkeypatch", "tmp_path", "Path", "len", "str", "int", "list", "dict", "set", "tuple", "sorted", "isinstance", "any", "all", "print", "pytest"})
_HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")
_C_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_TRY_NODES = (ast.Try, getattr(ast, "TryStar", ast.Try))

def _norm_rel(path: str) -> str:
    norm = normalize_posix_path(path)
    while norm.startswith("./"): norm = norm[2:]
    return norm

def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name): return node.id
    if isinstance(node, ast.Attribute): return f"{base}.{node.attr}" if (base := _dotted_name(node.value)) else ""
    return ""

def _expr_root_name(node: ast.AST) -> str:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call, ast.BinOp)):
        node = node.value if isinstance(node, (ast.Attribute, ast.Subscript)) else (node.func if isinstance(node, ast.Call) else node.left)
    return node.id if isinstance(node, ast.Name) else ""

def _const_truthiness(node: ast.expr) -> bool | None:
    if isinstance(node, ast.Constant): return bool(node.value)
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return False if not node.elts else (True if any(not isinstance(e, ast.Starred) for e in node.elts) else None)
    if isinstance(node, ast.Dict):
        return False if not node.keys else (True if any(k is not None for k in node.keys) else None)
    return None

def _is_tautology_expr(expr: ast.expr) -> bool:
    if _const_truthiness(expr) is True: return True
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Not): return _const_truthiness(expr.operand) is False
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)): return any(_is_tautology_expr(v) for v in expr.values)
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        op, left, right = expr.ops[0], expr.left, expr.comparators[0]
        is_len = lambda n: isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "len" and len(n.args) == 1 and not n.keywords
        is_zero = lambda n: isinstance(n, ast.Constant) and type(n.value) in (int, float) and n.value == 0
        if (isinstance(op, ast.GtE) and is_len(left) and is_zero(right)) or (isinstance(op, ast.LtE) and is_zero(left) and is_len(right)):
            return True
        if isinstance(op, (ast.Eq, ast.Is, ast.LtE, ast.GtE)):
            return not any(isinstance(n, ast.Call) for n in (*ast.walk(left), *ast.walk(right))) and ast.dump(left) == ast.dump(right)
    return False

def _is_shallow_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name) or (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id in _SHALLOW_CALLS):
        return True
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return bool(expr.values) and all(_is_shallow_expr(v) for v in expr.values)
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1 and isinstance(expr.ops[0], ast.IsNot):
        left, right = expr.left, expr.comparators[0]
        tgt = left if (isinstance(right, ast.Constant) and right.value is None) else (right if (isinstance(left, ast.Constant) and left.value is None) else None)
        if tgt is not None:
            return not (isinstance(tgt, ast.Call) and isinstance(tgt.func, ast.Attribute) and tgt.func.attr in _REGEX_METHODS)
    return False

def _is_mock_meta_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return bool(expr.values) and all(_is_mock_meta_expr(v) for v in expr.values)
    return any(isinstance(n, ast.Attribute) and n.attr in _MOCK_META_ATTRS for n in ast.walk(expr))

def _is_weak_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.BoolOp) and isinstance(expr.op, (ast.And, ast.Or)):
        return bool(expr.values) and all(_is_weak_expr(v) for v in expr.values)
    return _is_shallow_expr(expr) or _is_mock_meta_expr(expr)

def _is_mock_construct(node: ast.Call) -> bool:
    dotted = _dotted_name(node.func)
    return bool(dotted) and (dotted in _MOCK_PATCH_CALLS or dotted.rsplit(".", 1)[-1] in _MOCK_CTORS)

def _collect_assert_helpers(tree: ast.AST) -> set[str]:
    helpers: set[str] = set()
    for node in getattr(tree, "body", ()):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("test_"):
            for c in ast.walk(node):
                if isinstance(c, ast.Assert) or (isinstance(c, ast.Call) and ((leaf := c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")).startswith("assert") or leaf in {"raises", "warns"})):
                    helpers.add(node.name)
                    break
    return helpers

def _collect_patch_targets(call: ast.Call, pairs: set[tuple[str, str]], names: set[str]) -> bool:
    dotted = _dotted_name(call.func)
    str_target = call.args[0] if (dotted == "monkeypatch.setattr" and len(call.args) == 2) else ((call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "target"), None)) if dotted in _MOCK_PATCH_STR else None)
    if isinstance(str_target, ast.Constant) and isinstance(str_target.value, str):
        parts = [p for p in str_target.value.split(".") if p]
        if len(parts) >= 2: pairs.add((parts[-2], parts[-1]))
        if parts: names.add(parts[-1])
        return True
    if ((dotted == "monkeypatch.setattr" and len(call.args) >= 3) or (dotted in _MOCK_PATCH_OBJ and len(call.args) >= 2)) and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
        if obj := _dotted_name(call.args[0]):
            pairs.update({(obj, call.args[1].value), (obj.rsplit(".", 1)[-1], call.args[1].value)})
        return True
    return False

def _is_self_canceling_mock(fn: ast.FunctionDef | ast.AsyncFunctionDef, pairs: set[tuple[str, str]], names: set[str], skip_ids: set[int]) -> bool:
    active, stack = [], list(fn.body)
    while stack:
        cur = stack.pop()
        if id(cur) in skip_ids or isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)): continue
        if isinstance(cur, ast.Call): active.append(cur)
        stack.extend(ast.iter_child_nodes(cur))
    called_patched, other_real = False, 0
    for call in active:
        if isinstance(call.func, ast.Attribute):
            owner = _dotted_name(call.func.value)
            hit = (owner, call.func.attr) in pairs or (owner.rsplit(".", 1)[-1], call.func.attr) in pairs
        else:
            hit = isinstance(call.func, ast.Name) and call.func.id in names
        if hit: called_patched = True
        elif not _is_mock_construct(call) and _expr_root_name(call.func) not in _IGNORED_SUT_ROOTS: other_real += 1
    return called_patched and other_real == 0

def audit_python_test_rigor(tree: ast.AST) -> list[str]:
    """Audita tautologias, funções 100% rasas, over-mocking e self-canceling SUT mocking."""
    violations, helpers = [], _collect_assert_helpers(tree)
    for fn in ast.walk(tree):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test_")): continue
        asserts = shallow = mock_meta = weak_asserts = mock_cnt = mock_asserts = strong = 0
        pairs, names, patch_ids = set(), set(), set()
        for c in ast.walk(fn):
            if isinstance(c, ast.Assert):
                asserts, shallow, mock_meta, weak_asserts = asserts + 1, shallow + int(_is_shallow_expr(c.test)), mock_meta + int(_is_mock_meta_expr(c.test)), weak_asserts + int(_is_weak_expr(c.test))
                if _is_tautology_expr(c.test): violations.append(f"Linha {c.lineno}: asserção tautológica em '{fn.name}'.")
            elif isinstance(c, ast.Call):
                mock_cnt += int(_is_mock_construct(c))
                if _collect_patch_targets(c, pairs, names): patch_ids.add(id(c))
                if isinstance(c.func, ast.Attribute):
                    if c.func.attr in _MOCK_ASSERT_METHODS: mock_asserts += 1
                    elif c.func.attr in {"raises", "warns"} or c.func.attr in helpers or (isinstance(c.func.value, ast.Name) and c.func.value.id == "self" and c.func.attr.startswith("assert")):
                        strong += 1
                elif isinstance(c.func, ast.Name) and (c.func.id in helpers or c.func.id in {"raises", "warns"} or c.func.id.startswith("assert")):
                    strong += 1
        if mock_cnt >= 4:
            violations.append(f"Linha {fn.lineno}: over-mocking em '{fn.name}' ({mock_cnt} constructs de mock >= 4).")
        if asserts >= 1 and strong == 0 and shallow == asserts:
            violations.append(f"Linha {fn.lineno}: função de teste '{fn.name}' possui apenas asserções rasas.")
        elif mock_cnt > 0 and (mock_asserts + mock_meta) > 0 and (asserts - mock_meta) == 0 and strong == 0:
            violations.append(f"Linha {fn.lineno}: teste '{fn.name}' verifica apenas metadados de mock sem asserção real.")
        elif mock_cnt > 0 and asserts >= 1 and strong == 0 and weak_asserts == asserts:
            violations.append(f"Linha {fn.lineno}: função de teste '{fn.name}' possui apenas asserções rasas ou metadados de mock.")
        if (pairs or names) and _is_self_canceling_mock(fn, pairs, names, patch_ids):
            violations.append(f"Linha {fn.lineno}: self-canceling mock em '{fn.name}' testa apenas o símbolo substituído.")
    return violations

def find_untested_modules_ast(prod_paths: Iterable[str], test_sources: Mapping[str, str]) -> list[str]:
    """Retorna basenames de módulos de produção sem referência real nos testes (AST em .py, sem comentários nos demais)."""
    py_paths, other_items = [], []
    for raw in prod_paths:
        norm = _norm_rel(raw)
        base = norm.rsplit("/", 1)[-1] if norm else ""
        if not base or base.lower() == "__init__.py": continue
        if base.lower().endswith(".py"): py_paths.append(norm)
        elif stem := (base.rsplit(".", 1)[0] if "." in base else base): other_items.append((base, stem))
    untested = {p.rsplit("/", 1)[-1] for p in _find_untested_py_ast(py_paths, test_sources)} if py_paths else set()
    if other_items:
        stripped = [_C_COMMENT_RE.sub("", src or "") for src in test_sources.values()]
        for base, stem in other_items:
            if not any(re.search(rf"\b{re.escape(stem)}\b", s) for s in stripped): untested.add(base)
    return sorted(untested)

def parse_git_diff_added_lines(diff_text: str, *, target_paths: set[str] | None = None) -> dict[str, set[int]]:
    """Extrai linhas adicionadas/modificadas por arquivo da saída de `git diff --no-renames -U0`."""
    allowed = {_norm_rel(p).casefold() for p in target_paths} if target_paths is not None else None
    added, current, old_rem, new_rem = {}, None, 0, 0
    for line in (diff_text or "").splitlines():
        if old_rem > 0 or new_rem > 0:
            if line.startswith("+") and new_rem > 0: new_rem -= 1; continue
            if line.startswith("-") and old_rem > 0: old_rem -= 1; continue
            if line.startswith(" ") and old_rem > 0 and new_rem > 0: old_rem -= 1; new_rem -= 1; continue
            if line.startswith("\\"): continue
            old_rem = new_rem = 0
        if line.startswith(("diff --git ", "+++ /dev/null")): current = None
        elif line.startswith("+++ "):
            raw = line[4:].strip().strip('"')
            rel = _norm_rel(raw[2:] if raw.startswith("b/") else raw)
            current = rel if (rel and (allowed is None or rel.casefold() in allowed)) else None
        elif line.startswith("@@") and (m := _HUNK_RE.match(line)):
            old_rem, new_start, new_rem = (1 if m.group(2) is None else int(m.group(2))), int(m.group(3)), (1 if m.group(4) is None else int(m.group(4)))
            if current is not None and new_rem > 0 and new_start > 0:
                added.setdefault(current, set()).update(range(new_start, new_start + new_rem))
    return added

def extract_executable_lines(source_code: str) -> set[int]:
    """Retorna linhas de instruções executáveis Python (ignorando docstrings, imports, pass, ..., TYPE_CHECKING e __all__)."""
    tree, _ = _parse_ast_or_reason(source_code or "")
    if tree is None: return set()
    lines, stack = set(), [tree.body]
    while stack:
        for s in stack.pop():
            if isinstance(s, (ast.Import, ast.ImportFrom, ast.Pass)): continue
            if (isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) and s.targets[0].id == "__all__") or (
                isinstance(s, ast.AnnAssign) and ((isinstance(s.target, ast.Name) and s.target.id == "__all__") or s.value is None)
            ) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and (isinstance(s.value.value, str) or s.value.value is Ellipsis)):
                continue
            if isinstance(s, ast.If) and ((isinstance(s.test, ast.Name) and s.test.id == "TYPE_CHECKING") or (isinstance(s.test, ast.Attribute) and s.test.attr == "TYPE_CHECKING")):
                stack.append(s.orelse)
                continue
            if hasattr(s, "lineno") and not isinstance(s, _TRY_NODES): lines.add(int(s.lineno))
            stack.extend(sub for attr in ("body", "orelse", "finalbody") if isinstance((sub := getattr(s, attr, None)), list))
            for h in getattr(s, "handlers", ()):
                if hasattr(h, "lineno"): lines.add(int(h.lineno))
                stack.append(h.body)
            stack.extend(c.body for c in getattr(s, "cases", ()))
    return lines

def evaluate_diff_coverage(diff_lines_by_file: Mapping[str, set[int]], executed_lines_by_file: Mapping[str, set[int]], *, min_ratio: float = 0.80) -> dict[str, Any]:
    """Avalia razão de cobertura das linhas executáveis do diff e retorna relatório determinístico."""
    norm_diff, exec_cf = {}, {}
    for k, lns in (diff_lines_by_file or {}).items():
        if rel := _norm_rel(k): norm_diff.setdefault(rel, set()).update(int(x) for x in lns if int(x) > 0)
    for k, lns in (executed_lines_by_file or {}).items():
        if rel := _norm_rel(k).casefold(): exec_cf.setdefault(rel, set()).update(int(x) for x in lns if int(x) > 0)
    total, covered, uncovered = 0, 0, {}
    for rel in sorted(norm_diff):
        if not (target := norm_diff[rel]): continue
        hit = exec_cf.get(rel.casefold(), set())
        total, covered = total + len(target), covered + len(target & hit)
        if missing := sorted(target - hit): uncovered[rel] = missing
    if total == 0:
        return {"ok": True, "available": False, "ratio": 1.0, "min_ratio": float(min_ratio), "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}}
    ratio = covered / total
    return {"ok": (ratio + 1e-9) >= float(min_ratio), "available": True, "ratio": ratio, "min_ratio": float(min_ratio), "covered_lines": covered, "total_lines": total, "uncovered_by_file": uncovered}


def collect_python_test_warnings(tree: ast.AST) -> list[str]:
    """Emite aviso não-bloqueante quando teste GUI chama handler privado ._on_* sem foco/exibição real."""
    has_gui = False
    has_focus = False
    private_calls: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] in _GUI_ROOT_PACKAGES for alias in node.names):
                has_gui = True
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in _GUI_ROOT_PACKAGES:
                has_gui = True
        elif isinstance(node, ast.Name) and node.id in _UI_FOCUS_SYMBOLS:
            has_focus = True
        elif isinstance(node, ast.Attribute) and node.attr in _UI_FOCUS_SYMBOLS:
            has_focus = True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("_on_"):
            private_calls.append((node.lineno, node.func.attr))
    if not has_gui or has_focus or not private_calls:
        return []
    lineno, attr = min(private_calls)
    return [
        f"Linha {lineno}: teste GUI invoca handler privado '.{attr}()' sem validar foco/exibição real "
        "(Show/FindFocus); valide foco real (Show() + FindFocus() + transições 1->0) para não mascarar "
        "roubo de foco ou foco órfão Win32."
    ]


def collect_python_prod_warnings(tree: ast.AST) -> list[str]:
    """Emite aviso não-bloqueante para clamp float max(0.0, ...) sem checagem de finitude (isfinite/isnan)."""
    has_nan_guard = False
    clamp_lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _NAN_GUARD_SYMBOLS:
            has_nan_guard = True
        elif isinstance(node, ast.Attribute) and node.attr in _NAN_GUARD_SYMBOLS:
            has_nan_guard = True
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "max"
            and any(isinstance(a, ast.Constant) and isinstance(a.value, float) and a.value == 0.0 for a in node.args)
            and any(not isinstance(a, ast.Constant) for a in node.args)
        ):
            clamp_lines.append(node.lineno)
    if has_nan_guard or not clamp_lines:
        return []
    return [
        f"Linha {min(clamp_lines)}: clamp float 'max(0.0, ...)' sem checagem de finitude; "
        "em Python max(0.0, nan) retorna 0.0 silenciando NaN/±Inf — valide math.isfinite(...) antes do clamp."
    ]


def collect_python_file_warnings(content: str, *, is_test_file: bool) -> list[str]:
    """Coleta avisos AST forenses não-bloqueantes para código Python de teste ou produção."""
    tree, _ = _parse_ast_or_reason(content)
    if tree is None:
        return []
    return collect_python_test_warnings(tree) if is_test_file else collect_python_prod_warnings(tree)

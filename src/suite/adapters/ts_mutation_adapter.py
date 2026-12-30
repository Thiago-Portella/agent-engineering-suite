# Role: adapter
"""Adaptador de mutação AST TypeScript/JS via tree-sitter com escrita atômica e restauração garantida."""

from __future__ import annotations

import inspect
import json
import os
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.adapters.verify_command_adapter import _normalize_executable, guard_executable_not_in_workspace, sanitize_env_path
from suite.policies.ts_mutation_policy import TS_BINARY_OP_SWAPS, TS_BOOLEAN_SWAPS, TS_CODE_SUFFIXES, TS_SKIP_AST_NODE_TYPES, apply_byte_span_mutation, find_ts_referencing_tests, is_ts_test_file, select_ts_mutation_candidates
from suite.policies.verify_command_policy import detect_zero_test_pass, validate_verify_cmd_tokens

_SUFFIX_TO_PARSER_LANG = {".ts": "typescript", ".tsx": "tsx", ".js": "javascript", ".jsx": "javascript"}
_SKIP_SCAN_DIRS = frozenset({".git", "node_modules", "dist", "build", "coverage", ".next", ".turbo", ".tmp", "__pycache__", ".venv", "venv"})
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_WIN_LOCK_ERRORS = frozenset({5, 32})
_ATOMIC_RETRY_ATTEMPTS = 8
_THREAD_LOCAL = threading.local()
_SUBPROJ_LOCKS_GUARD = threading.Lock()
_SUBPROJ_LOCKS: dict[str, threading.Lock] = {}
_DEFAULT_RUN_SILENT = run_silent


def _subproject_lock(subproj_root: Path) -> threading.Lock:
    key = str(subproj_root.resolve(strict=False)).casefold()
    with _SUBPROJ_LOCKS_GUARD:
        if key not in _SUBPROJ_LOCKS:
            _SUBPROJ_LOCKS[key] = threading.Lock()
        return _SUBPROJ_LOCKS[key]


def _get_thread_parser(lang_name: str) -> Any:
    cache: dict[str, Any] = getattr(_THREAD_LOCAL, "parsers", None) or {}
    _THREAD_LOCAL.parsers = cache
    if lang_name not in cache:
        from tree_sitter_language_pack import get_parser
        cache[lang_name] = get_parser(lang_name)
    return cache[lang_name]


def _is_symlink_or_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
    except OSError as exc:
        append_diagnostic_log("ts_mutation", f"Falha ao inspecionar lstat de '{path}': {exc}")
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_ident_byte(byte_val: int) -> bool:
    ch = chr(byte_val)
    return ch.isalnum() or ch in {"_", "$"}


def _make_candidate(node: Any, original: str, replacement: str, description: str) -> dict[str, Any]:
    return {"line": node.start_point[0] + 1, "start_byte": node.start_byte, "end_byte": node.end_byte, "original": original, "replacement": replacement, "description": description}


def _extract_operator_candidate(node: Any, source_bytes: bytes) -> dict[str, Any] | None:
    if node.type == "binary_expression":
        op = node.child_by_field_name("operator") or next((c for c in node.children if c.type in TS_BINARY_OP_SWAPS), None)
        if op is not None and op.type in TS_BINARY_OP_SWAPS:
            rep = TS_BINARY_OP_SWAPS[op.type]
            return _make_candidate(op, op.type, rep, f"{op.type} -> {rep}")
    elif node.type == "unary_expression":
        op = node.child_by_field_name("operator")
        if op is not None and op.type == "!":
            rep = " " if (op.start_byte > 0 and _is_ident_byte(source_bytes[op.start_byte - 1])) else ""
            return _make_candidate(op, "!", rep, "! -> identity")
    return None


def extract_ts_mutation_candidates(source_bytes: bytes, suffix: str) -> list[dict[str, Any]]:
    """Extrai candidatos de mutação AST TS/JS via tree-sitter ignorando comentários, strings e tipos."""
    lang_name = _SUFFIX_TO_PARSER_LANG.get((suffix or "").lower())
    if not lang_name or not source_bytes:
        return []
    try:
        tree = _get_thread_parser(lang_name).parse(source_bytes)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        append_diagnostic_log("ts_mutation", f"Falha ao analisar AST tree-sitter ({lang_name}): {exc}")
        return []
    candidates: list[dict[str, Any]] = []
    stack: list[Any] = [tree.root_node]
    while stack:
        node = stack.pop()
        ntype = node.type
        if ntype in TS_SKIP_AST_NODE_TYPES:
            continue
        if ntype in {"as_expression", "satisfies_expression"}:
            if node.named_children:
                stack.append(node.named_children[0])
            continue
        if ntype in TS_BOOLEAN_SWAPS:
            rep = TS_BOOLEAN_SWAPS[ntype]
            candidates.append(_make_candidate(node, ntype, rep, f"{ntype} -> {rep}"))
            continue
        if cand := _extract_operator_candidate(node, source_bytes):
            candidates.append(cand)
        stack.extend(reversed(node.children))
    return candidates


def find_nearest_ts_subproject_root(target_path: Path, ws_root: Path) -> Path:
    """Descobre o subprojeto ancestral mais próximo contendo package.json dentro de ws_root."""
    root_res = ws_root.resolve()
    cur = target_path.resolve().parent
    if not cur.is_relative_to(root_res):
        return root_res
    while True:
        pkg = cur / "package.json"
        if pkg.is_file() and not _is_symlink_or_reparse(pkg) and pkg.resolve(strict=False).is_relative_to(root_res):
            return cur
        if cur == root_res or cur.parent == cur:
            break
        cur = cur.parent
    return root_res


def _scan_subproject_ts_tests(subproj_root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    root_res = subproj_root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_res):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SCAN_DIRS)
        base = Path(dirpath)
        rel_dir = base.relative_to(root_res).as_posix()
        for fname in sorted(filenames):
            rel_posix = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            fpath = base / fname
            if not is_ts_test_file(rel_posix) or _is_symlink_or_reparse(fpath):
                continue
            try:
                f_res = fpath.resolve(strict=True)
                if f_res.is_relative_to(root_res) and f_res.is_file():
                    found[rel_posix] = f_res.read_text(encoding="utf-8", errors="ignore")
            except OSError as exc:
                append_diagnostic_log("ts_mutation", f"Falha ao ler teste TS '{fpath}': {exc}")
    return found


def _build_default_ts_test_command(subproj_root: Path, target_res: Path) -> list[str]:
    pkg_data: dict[str, Any] = {}
    pkg_file = subproj_root / "package.json"
    if pkg_file.is_file() and not _is_symlink_or_reparse(pkg_file):
        try:
            loaded = json.loads(pkg_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(loaded, dict):
                pkg_data = loaded
        except (OSError, ValueError) as exc:
            append_diagnostic_log("ts_mutation", f"Falha ao ler package.json em '{subproj_root}': {exc}")
    scripts = pkg_data.get("scripts") if isinstance(pkg_data.get("scripts"), dict) else {}
    deps = {
        **(pkg_data.get("dependencies") if isinstance(pkg_data.get("dependencies"), dict) else {}),
        **(pkg_data.get("devDependencies") if isinstance(pkg_data.get("devDependencies"), dict) else {}),
    }
    test_script = str(scripts.get("test") or "").lower()
    target_rel = target_res.relative_to(subproj_root).as_posix() if target_res.is_relative_to(subproj_root) else target_res.name
    matched = find_ts_referencing_tests(target_rel, _scan_subproject_ts_tests(subproj_root))
    if "vitest" in deps or "vitest" in test_script:
        return ["npx", "vitest", "run", *matched] if matched else ["npx", "vitest", "run"]
    if "jest" in deps or "jest" in test_script:
        return ["npx", "jest", "--runInBand", *matched] if matched else ["npx", "jest", "--runInBand"]
    return ["npm", "test"]


def _is_win_transient_lock(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in _WIN_LOCK_ERRORS


def _retry_win_lock(op: Callable[[], Any]) -> Any:
    for attempt in range(_ATOMIC_RETRY_ATTEMPTS):
        try:
            return op()
        except OSError as exc:
            if not _is_win_transient_lock(exc) or attempt + 1 >= _ATOMIC_RETRY_ATTEMPTS:
                raise
            time.sleep(0.025 * (attempt + 1))


def _atomic_write_bytes(target_path: Path, payload: bytes) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb", dir=target_path.parent, prefix=".suite_ts_mut_", suffix=".tmp", delete=False) as fh:
            src_path = tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
        _retry_win_lock(lambda: os.replace(src_path, target_path))
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError as exc:
                append_diagnostic_log("ts_mutation", f"Falha ao remover temporário '{tmp_path}': {exc}")


def _restore_original_bytes(target_path: Path, orig_bytes: bytes) -> None:
    try:
        _atomic_write_bytes(target_path, orig_bytes)
    except OSError as exc:
        append_diagnostic_log("ts_mutation", f"Fallback na restauração atômica de '{target_path}': {exc}")
        _retry_win_lock(lambda: target_path.write_bytes(orig_bytes))


def _runner_accepts_env(runner: Callable[..., Any]) -> bool:
    try:
        return any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "env" for p in inspect.signature(runner).parameters.values())
    except (TypeError, ValueError) as exc:
        append_diagnostic_log("ts_mutation", f"Assinatura do runner indisponível: {exc}")
        return True


def _error_result(error: str, *, mutants_tested: int = 0, killed: int = 0, survived: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"success": False, "mutants_tested": mutants_tested, "killed": killed, "survived": list(survived or []), "error": error}


def _validate_contained_ts_file(target_file: str | Path, root_res: Path) -> tuple[Path | None, str]:
    raw_target = Path(target_file)
    if not raw_target.is_absolute():
        if ".." in Path(str(target_file).replace("\\", "/")).parts:
            return None, f"Caminho de mutação TS rejeitado (traversal): '{target_file}'."
        raw_target = root_res / raw_target
    if not raw_target.exists() and not raw_target.is_symlink():
        return None, f"Arquivo TS inexistente: '{target_file}'."
    if _is_symlink_or_reparse(raw_target):
        return None, f"Arquivo TS symlink/reparse não permitido: '{target_file}'."
    try:
        if not stat.S_ISREG(os.lstat(raw_target).st_mode):
            return None, f"Alvo TS não é arquivo regular: '{target_file}'."
        target_res = raw_target.resolve(strict=True)
    except OSError as exc:
        return None, f"Falha ao resolver arquivo TS '{target_file}': {exc}"
    if not target_res.is_relative_to(root_res):
        return None, f"Arquivo TS fora do workspace permitido: '{target_file}'."
    if target_res.suffix.lower() not in TS_CODE_SUFFIXES:
        return None, f"Extensão não suportada para mutação TS: '{target_res.name}'."
    return target_res, ""


def run_isolated_ts_mutation_trial(target_file: str | Path, ws_root: str | Path, diff_lines: set[int] | None = None, *, max_mutants: int = 4, timeout_sec: float = 30.0, runner: Callable[..., Any] | None = None, test_command: list[str] | None = None) -> dict[str, Any]:
    """Executa mutação AST diff-scoped em arquivo TS/JS com escrita atômica e restauração garantida."""
    root_path = Path(ws_root)
    if not root_path.is_dir():
        return _error_result(f"Workspace inexistente: '{ws_root}'.")
    root_res = root_path.resolve()
    target_res, target_err = _validate_contained_ts_file(target_file, root_res)
    if target_res is None:
        return _error_result(target_err)
    subproj_root = find_nearest_ts_subproject_root(target_res, root_res)
    with _subproject_lock(subproj_root):
        try:
            orig_bytes = target_res.read_bytes()
        except OSError as exc:
            append_diagnostic_log("ts_mutation", f"Falha ao ler '{target_res}': {exc}")
            return _error_result(f"Falha ao ler arquivo TS '{target_res.name}': {exc}")
        selected = select_ts_mutation_candidates(extract_ts_mutation_candidates(orig_bytes, target_res.suffix.lower()), diff_lines, max_mutants=max_mutants)
        if not selected:
            return {"success": True, "mutants_tested": 0, "killed": 0, "survived": [], "error": ""}
        argv = [str(tok) for tok in test_command] if test_command is not None else _build_default_ts_test_command(subproj_root, target_res)
        cmd_ok, cmd_reason = validate_verify_cmd_tokens(argv)
        if not cmd_ok:
            return _error_result(cmd_reason)
        if runner is None or runner is _DEFAULT_RUN_SILENT:
            argv = _normalize_executable(argv, ws_root=subproj_root)
            if guard_err := guard_executable_not_in_workspace(argv[0], subproj_root, extra_dirs=(root_res,), allow_node_bin=True):
                append_diagnostic_log("ts_mutation", f"{guard_err} cmd={argv!r} root='{subproj_root}'")
                return _error_result(guard_err)
        run_env = {**os.environ, "CI": "1", "PATH": sanitize_env_path(subproj_root, extra_dirs=(root_res,))}
        effective_runner = runner or run_silent
        pass_env = _runner_accepts_env(effective_runner)
        baseline_checked, baseline_err = False, ""
        def _invoke() -> Any:
            return effective_runner(argv, cwd=subproj_root, env=run_env, timeout=float(timeout_sec)) if pass_env else effective_runner(argv, cwd=subproj_root, timeout=float(timeout_sec))
        def _check_baseline_fail_closed() -> str:
            nonlocal baseline_checked, baseline_err
            if baseline_checked:
                return baseline_err
            baseline_checked = True
            try:
                bproc = _invoke()
                brc = 1 if getattr(bproc, "returncode", 1) is None else int(getattr(bproc, "returncode", 1))
                baseline_err = f"Baseline TS falhou sem mutação (exit {brc})." if brc != 0 else (detect_zero_test_pass(str(getattr(bproc, "stdout", "") or ""), str(getattr(bproc, "stderr", "") or "")) or "")
            except OSError as exc:
                baseline_err = f"Baseline TS falhou sem mutação: {exc}"
            return baseline_err
        survived: list[dict[str, Any]] = []
        killed = tested = 0
        for mutant in selected:
            try:
                mutated_bytes = apply_byte_span_mutation(orig_bytes, int(mutant["start_byte"]), int(mutant["end_byte"]), str(mutant["replacement"]).encode("utf-8"))
            except (TypeError, ValueError) as exc:
                return _error_result(f"Mutante TS inválido: {exc}", mutants_tested=tested, killed=killed, survived=survived)
            if mutated_bytes == orig_bytes:
                continue
            proc, mutant_written = None, False
            write_os_error = restore_os_error = run_os_error = None
            try:
                try:
                    _atomic_write_bytes(target_res, mutated_bytes)
                except OSError as exc:
                    write_os_error = exc
                    append_diagnostic_log("ts_mutation", f"Erro ao gravar mutante TS '{target_res.name}': {exc}")
                else:
                    mutant_written = True
                    try:
                        proc = _invoke()
                    except OSError as exc:
                        run_os_error = exc
                        append_diagnostic_log("ts_mutation", f"Erro ao executar mutação TS '{target_res.name}': {exc}")
            finally:
                if mutant_written:
                    try:
                        _restore_original_bytes(target_res, orig_bytes)
                    except OSError as exc:
                        restore_os_error = exc
                        append_diagnostic_log("ts_mutation", f"Erro ao restaurar arquivo TS '{target_res.name}': {exc}")
            if write_os_error is not None:
                return _error_result(f"Falha ao gravar mutante TS '{target_res.name}': {write_os_error}", mutants_tested=tested, killed=killed, survived=survived)
            if restore_os_error is not None:
                return _error_result(f"Falha ao restaurar arquivo TS '{target_res.name}': {restore_os_error}", mutants_tested=tested, killed=killed, survived=survived)
            if run_os_error is not None:
                return _error_result(f"Falha ao executar runner TS: {run_os_error}", mutants_tested=tested, killed=killed, survived=survived)
            tested += 1
            rc = 1 if getattr(proc, "returncode", 1) is None else int(getattr(proc, "returncode", 1))
            if rc == 0:
                if zero_reason := detect_zero_test_pass(str(getattr(proc, "stdout", "") or ""), str(getattr(proc, "stderr", "") or "")):
                    return _error_result(zero_reason, mutants_tested=tested, killed=killed, survived=survived)
                survived.append({"line": int(mutant["line"]), "description": str(mutant["description"])})
                continue
            if rc in (2, 124, 126, 127) or rc < 0:
                if base_err := _check_baseline_fail_closed():
                    return _error_result(base_err, mutants_tested=tested, killed=killed, survived=survived)
            killed += 1
        return {"success": not survived, "mutants_tested": tested, "killed": killed, "survived": survived, "error": ""}


__all__ = ["extract_ts_mutation_candidates", "find_nearest_ts_subproject_root", "run_isolated_ts_mutation_trial"]

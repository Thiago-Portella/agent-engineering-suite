# Role: adapter
"""Adaptador de diff-coverage Python via stdlib (sys.monitoring >=3.12 com fallback sys.settrace) em diretório temporário."""

from __future__ import annotations

import json, os, sqlite3, tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.silent_subprocess_adapter import SubprocessTimeoutError, run_silent
from suite.adapters.verify_command_adapter import guard_executable_not_in_workspace, is_trusted_project_venv_python, sanitize_env_path
from suite.policies.code_hygiene_policy import is_production_code_file, is_test_code_file
from suite.policies.mutation_scope_policy import (
    TestReferenceIndex,
    build_test_reference_index,
    collect_sources_covered_by_targets,
    find_referencing_test_files_indexed,
    select_pytest_argv_targets,
    should_disable_pytest_autoload,
)
from suite.policies.test_rigor_policy import evaluate_diff_coverage, extract_executable_lines

_DEFAULT_RUN_SILENT = run_silent
_SITECUSTOMIZE_BODY = r'''_HITS, _CACHE = {}, {}
def _lookup(fn):
    if (res := _CACHE.get(fn)) is not None: return res
    if not fn or fn.startswith("<"): _CACHE[fn] = ""; return ""
    try: key = os.path.realpath(fn).replace("\\", "/").casefold()
    except OSError: key = fn.replace("\\", "/").casefold()
    rel = _TARGETS.get(key, ""); _CACHE[fn] = rel; return rel

_mon, _tid = getattr(sys, "monitoring", None), None
if _mon is not None:
    _E = _mon.events
    for _cand in dict.fromkeys((5, 4, 3, 2, _mon.PROFILER_ID, _mon.COVERAGE_ID)):
        try: _mon.use_tool_id(_cand, "suite_diff_cov"); _tid = _cand; break
        except ValueError: continue

if _tid is not None:
    def _on_start(code, _offset):
        if not _lookup(code.co_filename): return _mon.DISABLE
        _mon.set_local_events(_tid, code, _E.LINE)
        return _mon.DISABLE
    def _on_line(code, lineno):
        if (rel := _lookup(code.co_filename)) and lineno is not None: _HITS.setdefault(rel, set()).add(int(lineno))
        return _mon.DISABLE
    _mon.register_callback(_tid, _E.PY_START, _on_start)
    _mon.register_callback(_tid, _E.LINE, _on_line)
    _mon.set_events(_tid, _E.PY_START)
else:
    def _trace(frame, event, _arg):
        if not (rel := _lookup(frame.f_code.co_filename)): return None
        bucket = _HITS.setdefault(rel, set())
        if event == "line": bucket.add(int(frame.f_lineno))
        def _local(f, ev, _a):
            if ev == "line": bucket.add(int(f.f_lineno))
            return _local
        return _local
    sys.settrace(_trace)

def _flush():
    if _tid is not None:
        try:
            _mon.set_events(_tid, 0); _mon.register_callback(_tid, _E.PY_START, None)
            _mon.register_callback(_tid, _E.LINE, None); _mon.free_tool_id(_tid)
        except (ValueError, RuntimeError): pass
    else: sys.settrace(None)
    try:
        items = [(k, sorted(list(v))) for k, v in list(_HITS.items())]
        payload = dict(sorted(items))
        if _PER_PROCESS:
            os.makedirs(_OUT, exist_ok=True)
            final_p = os.path.join(_OUT, f"diff_cov_{os.getpid()}_{id(_HITS)}.json")
            tmp_p = final_p + ".tmp"
            with open(tmp_p, "w", encoding="utf-8") as fh: json.dump(payload, fh)
            os.replace(tmp_p, final_p)
        else:
            with open(_OUT, "w", encoding="utf-8") as fh: json.dump(payload, fh)
    except (OSError, RuntimeError): pass
atexit.register(_flush)
'''

def build_diff_cov_sitecustomize(target_files: Mapping[str, str], out_path: Path, *, per_process: bool = False) -> str:
    """Gera sitecustomize.py stdlib (sys.monitoring >=3.12 com fallback sys.settrace) para diff-coverage."""
    norm_targets = {str(k).replace("\\", "/").casefold(): str(v) for k, v in target_files.items() if str(k).strip() and str(v).strip()}
    return f"import atexit, json, os, sys\n\n_TARGETS = {norm_targets!r}\n_OUT = {str(out_path)!r}\n_PER_PROCESS = {bool(per_process)!r}\n" + _SITECUSTOMIZE_BODY

def _python_prefix_dirs(py_exe: str, root_res: Path) -> tuple[str, ...]:
    py_path = Path(py_exe) if py_exe else None
    if py_path is None or not py_path.is_absolute(): return ()
    in_root = py_path.resolve(strict=False).is_relative_to(root_res) or py_path.parent.resolve(strict=False).is_relative_to(root_res)
    if in_root and not is_trusted_project_venv_python(py_path, root_res): return ()
    py_dir = py_path.parent
    return (str(py_dir), *(str(py_dir / sub) for sub in ("Scripts", "bin") if (py_dir / sub).is_dir()))


def _unavailable_result(min_ratio: float, total_lines: int, reason: str = "") -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": True, "available": False, "ratio": 1.0, "min_ratio": float(min_ratio),
        "covered_lines": 0, "total_lines": total_lines, "uncovered_by_file": {},
    }
    if reason:
        res["reason"] = reason
    return res


def _format_pytest_targets(compact_targets: list[str], root_res: Path, rel_to_path: Mapping[str, Path]) -> list[str]:
    return [tgt if ((root_res / tgt).exists() or tgt not in rel_to_path) else str(rel_to_path[tgt]) for tgt in compact_targets]


def _resolve_contained_py_target(root_res: Path, raw_rel: str) -> tuple[str, Path] | None:
    text = str(raw_rel or "").strip()
    if not text:
        return None
    cand = Path(text)
    if cand.is_absolute():
        raw_path = cand
    else:
        rel_clean = text.replace("\\", "/")
        while rel_clean.startswith("./"):
            rel_clean = rel_clean[2:]
        if not rel_clean or ".." in Path(rel_clean).parts:
            return None
        raw_path = root_res / rel_clean
    try:
        if raw_path.is_symlink() and not raw_path.resolve(strict=False).is_relative_to(root_res):
            return None
        if not raw_path.exists():
            return None
        abs_path = raw_path.resolve(strict=True)
    except OSError as exc:
        append_diagnostic_log("diff_coverage", f"Arquivo alvo inacessível '{raw_rel}': {exc}")
        return None
    if not abs_path.is_relative_to(root_res) or not abs_path.is_file() or abs_path.suffix.lower() != ".py":
        return None
    rel_posix = abs_path.relative_to(root_res).as_posix()
    return (rel_posix, abs_path) if is_production_code_file(rel_posix) else None


def _parse_executed_lines_json(out_json: Path) -> dict[str, set[int]] | None:
    try:
        raw_data = json.loads(out_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        append_diagnostic_log("diff_coverage", f"Falha ao ler JSON de cobertura '{out_json}': {exc}")
        return None
    if not isinstance(raw_data, dict):
        append_diagnostic_log("diff_coverage", f"Formato JSON inesperado em '{out_json}': {type(raw_data).__name__}")
        return None
    return {
        str(k): {int(x) for x in hits if isinstance(x, int) and not isinstance(x, bool) and x > 0}
        for k, hits in raw_data.items()
        if isinstance(hits, list)
    }


def _merge_executed_lines(out_dir: Path, legacy_json: Path) -> dict[str, set[int]] | None:
    files = sorted(p for p in out_dir.glob("diff_cov_*.json") if p.is_file())
    if legacy_json.is_file(): files.append(legacy_json)
    if not files: return None
    merged: dict[str, set[int]] = {}
    valid_count = 0
    for fpath in files:
        if (parsed := _parse_executed_lines_json(fpath)) is None: continue
        valid_count += 1
        for k, hits in parsed.items(): merged.setdefault(k, set()).update(hits)
    return merged if valid_count > 0 else None


def _norm_cov_path(raw: str | Path, root_res: Path) -> str:
    cand = Path(raw)
    resolved = cand if cand.is_absolute() else (root_res / cand)
    return str(resolved.resolve(strict=False)).replace("\\", "/").casefold()


def _decode_cov_numbits(blob: Any) -> set[int] | None:
    if not isinstance(blob, (bytes, bytearray, memoryview)): return None
    return {ln for bi, bv in enumerate(bytes(blob)) if bv for bit in range(8) if (bv & (1 << bit)) and (ln := bi * 8 + bit) > 0}


def _try_read_dot_coverage_lines(
    ws_root: Path, filtered_diff_exec: Mapping[str, set[int]], suite_start_ts: float
) -> dict[str, set[int]] | None:
    """Lê linhas executadas de `.coverage` SQLite fresco (stdlib) se cobrir todos os arquivos elegíveis do diff."""
    if not filtered_diff_exec: return None
    root_res = Path(ws_root).resolve()
    cov_path = root_res / ".coverage"
    try:
        if not cov_path.is_file() or not cov_path.resolve(strict=False).is_relative_to(root_res) or not (cov_path.stat().st_mtime >= float(suite_start_ts)):
            return None
    except OSError as exc:
        append_diagnostic_log("diff_coverage", f"Falha ao inspecionar .coverage '{cov_path}': {exc}")
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{cov_path.as_uri()}?mode=ro", uri=True, timeout=2.0)
        measured_by_norm: dict[str, list[int]] = {}
        for fid, raw_path in conn.execute("SELECT id, path FROM file"):
            if isinstance(fid, int) and not isinstance(fid, bool) and raw_path:
                measured_by_norm.setdefault(_norm_cov_path(str(raw_path), root_res), []).append(fid)
        file_ids_by_rel: dict[str, list[int]] = {}
        for rel_posix in filtered_diff_exec:
            if not (matched_ids := measured_by_norm.get(_norm_cov_path(rel_posix, root_res))):
                return None
            file_ids_by_rel[rel_posix] = matched_ids
        meta_row = conn.execute("SELECT value FROM meta WHERE key = 'has_arcs'").fetchone()
        has_arcs = bool(meta_row and str(meta_row[0]).strip() == "1")
        executed_map: dict[str, set[int]] = {}
        for rel_posix, file_ids in file_ids_by_rel.items():
            ph = ",".join("?" * len(file_ids))
            hits: set[int] = set()
            if has_arcs:
                for fno, tno in conn.execute(f"SELECT fromno, tono FROM arc WHERE file_id IN ({ph})", file_ids):
                    hits.update(ln for ln in (fno, tno) if isinstance(ln, int) and not isinstance(ln, bool) and ln > 0)
            else:
                for (blob,) in conn.execute(f"SELECT numbits FROM line_bits WHERE file_id IN ({ph})", file_ids):
                    if (decoded := _decode_cov_numbits(blob)) is None: return None
                    hits.update(decoded)
            executed_map[rel_posix] = hits
        return executed_map
    except (sqlite3.Error, OSError, ValueError) as exc:
        append_diagnostic_log("diff_coverage", f"Falha ao ler .coverage '{cov_path}': {exc}")
        return None
    finally:
        if conn is not None:
            try: conn.close()
            except sqlite3.Error as exc: append_diagnostic_log("diff_coverage", f"Falha ao fechar .coverage '{cov_path}': {exc}")


def measure_python_diff_coverage(
    ws_root: Path,
    diff_lines_by_file: Mapping[str, set[int]],
    rel_test_sources: Mapping[str, str],
    rel_to_path: Mapping[str, Path],
    *,
    py_exe: str,
    min_ratio: float = 0.80,
    timeout_sec: float = 45.0,
    runner: Callable[..., Any] | None = None,
    env_base: Mapping[str, str] | None = None,
    test_reference_index: TestReferenceIndex | None = None,
    suite_start_ts: float | None = None,
) -> dict[str, Any]:
    """Mede cobertura de linhas executáveis alteradas no diff rodando apenas os testes AST-referenciadores."""
    root_res = Path(ws_root).resolve()
    filtered_diff_exec: dict[str, set[int]] = {}
    target_files: dict[str, str] = {}
    for raw_rel, raw_lines in (diff_lines_by_file or {}).items():
        if (resolved := _resolve_contained_py_target(root_res, raw_rel)) is None: continue
        rel_posix, abs_path = resolved
        try: src = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            append_diagnostic_log("diff_coverage", f"Falha ao ler '{rel_posix}': {exc}")
            continue
        diff_exec = {int(x) for x in (raw_lines or ()) if int(x) > 0} & extract_executable_lines(src)
        if not diff_exec: continue
        filtered_diff_exec.setdefault(rel_posix, set()).update(diff_exec)
        target_files[os.path.realpath(str(abs_path)).replace("\\", "/").casefold()] = rel_posix
    if not filtered_diff_exec: return evaluate_diff_coverage({}, {}, min_ratio=min_ratio)

    py_test_sources = {
        rel: txt for rel, txt in (rel_test_sources or {}).items()
        if str(rel).lower().endswith(".py") and is_test_code_file(str(rel)) and ((st := Path(str(rel).replace("\\", "/")).stem.lower()).startswith("test_") or st.endswith("_test"))
    }
    ordered_exec_keys = sorted(py_test_sources) if py_test_sources else (sorted(test_reference_index) if test_reference_index else [])
    test_ref_index = (
        test_reference_index
        if test_reference_index is not None and all(k in test_reference_index for k in ordered_exec_keys)
        else build_test_reference_index(py_test_sources)
    )
    selected_keys = sorted({
        test_rel for rel_posix in sorted(filtered_diff_exec)
        for test_rel in find_referencing_test_files_indexed(rel_posix, test_ref_index, ordered_exec_keys) if test_rel in rel_to_path
    })
    if not selected_keys: return evaluate_diff_coverage(filtered_diff_exec, {}, min_ratio=min_ratio)

    total_lines = sum(len(v) for v in filtered_diff_exec.values())
    if (runner is None or runner is _DEFAULT_RUN_SILENT) and (guard_err := guard_executable_not_in_workspace(py_exe, root_res, allow_node_bin=False, allow_project_venv=True)):
        append_diagnostic_log("diff_coverage", f"Executável bloqueado: {guard_err} root='{root_res}'")
        return {"ok": False, "available": False, "ratio": 0.0, "min_ratio": float(min_ratio), "covered_lines": 0, "total_lines": total_lines, "uncovered_by_file": {}, "error": guard_err}

    if runner is None and suite_start_ts is not None:
        if (dot_executed := _try_read_dot_coverage_lines(root_res, filtered_diff_exec, suite_start_ts)) is not None:
            dot_res = evaluate_diff_coverage(filtered_diff_exec, dot_executed, min_ratio=min_ratio)
            dot_res["source"] = "dot_coverage"
            return dot_res

    compact_targets = select_pytest_argv_targets(selected_keys, ordered_exec_keys)
    autoload_map = rel_test_sources if rel_test_sources else ({k: v[2] for k, v in test_ref_index.items()} if test_ref_index else {})
    covered_sources = collect_sources_covered_by_targets(compact_targets, autoload_map)
    pytest_targets = _format_pytest_targets(compact_targets, root_res, rel_to_path)
    effective_runner = runner or run_silent
    argv = [py_exe, "-B", "-m", "pytest", *pytest_targets, "-q", "-p", "no:cacheprovider", "--tb=no"]
    try:
        with tempfile.TemporaryDirectory(prefix="suite_cov_", ignore_cleanup_errors=True) as tmp_dir:
            tmp_root = Path(tmp_dir)
            out_dir = tmp_root / "cov_out"
            out_dir.mkdir()
            (tmp_root / "sitecustomize.py").write_text(build_diff_cov_sitecustomize(target_files, out_dir, per_process=True), encoding="utf-8")
            env = dict(os.environ if env_base is None else env_base)
            env["PATH"] = sanitize_env_path(root_res, prepend_dirs=_python_prefix_dirs(py_exe, root_res))
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["HYPOTHESIS_STORAGE_DIRECTORY"] = str(tmp_root / "hyp")
            env["COVERAGE_FILE"] = str(tmp_root / ".coverage")
            if should_disable_pytest_autoload(covered_sources): env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
            else: env.pop("PYTEST_DISABLE_PLUGIN_AUTOLOAD", None)
            orig_py_path = env.get("PYTHONPATH", "")
            py_entries = [str(tmp_root), *([orig_py_path] if orig_py_path else [])]
            if (src_dir := root_res / "src").is_dir() and str(src_dir) not in orig_py_path.split(os.pathsep): py_entries.append(str(src_dir))
            env["PYTHONPATH"] = os.pathsep.join(py_entries)
            proc = effective_runner(argv, cwd=root_res, env=env, timeout=float(timeout_sec))
            raw_rc = getattr(proc, "returncode", 0)
            rc = 0 if raw_rc is None else int(raw_rc)
            err_tail = str(getattr(proc, "stderr", "") or "").strip()[:240]
            if rc != 0:
                reason = (
                    f"Runner de diff-coverage excedeu timeout ({timeout_sec}s): {err_tail}"
                    if rc == 124
                    else (f"Runner de diff-coverage falhou (exit {rc}): {err_tail}" if err_tail else f"Runner de diff-coverage falhou (exit {rc}).")
                )
                append_diagnostic_log("diff_coverage", f"{reason}; degradando graciosamente.")
                return _unavailable_result(min_ratio, total_lines, reason=reason)
            if (executed_map := _merge_executed_lines(out_dir, tmp_root / "diff_cov.json")) is not None:
                return evaluate_diff_coverage(filtered_diff_exec, executed_map, min_ratio=min_ratio)
            reason = f"Relatório de cobertura ausente ou inválido (exit={rc}): {err_tail}" if err_tail else f"Relatório de cobertura ausente ou inválido (exit={rc})."
            append_diagnostic_log("diff_coverage", reason)
            return _unavailable_result(min_ratio, total_lines, reason=reason)
    except (OSError, SubprocessTimeoutError) as exc:
        reason = f"Falha {type(exc).__name__} em diff-coverage ({root_res}): {exc}"
        append_diagnostic_log("diff_coverage", reason)
        return _unavailable_result(min_ratio, total_lines, reason=reason)


__all__ = ["build_diff_cov_sitecustomize", "measure_python_diff_coverage"]

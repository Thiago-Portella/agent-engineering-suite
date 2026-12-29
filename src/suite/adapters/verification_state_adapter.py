# Role: adapter
"""Adaptador de inspeção Git, mutação AST isolada e certificação completa sem shell=True."""

import ast, inspect, os, shlex, time
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from suite.adapters.diff_coverage_adapter import measure_python_diff_coverage
from suite.adapters.git_diff_stats_adapter import measure_changed_line_numbers_by_file
from suite.adapters.mutation_batch_adapter import MUTABLE_ROLE_RE, PURE_ROLE_RE, run_parallel_mutation_batch
from suite.adapters.mutation_runner_adapter import ALLOWED_TEST_RUNNERS, parse_safe_test_argv, resolve_execution_cwd, run_isolated_mutation_trial
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.project_scale_config_adapter import load_project_scale_config
from suite.adapters.repo_root_adapter import detect_workspace_stack, find_git_toplevel_fast, has_git_marker, read_git_ref_fast
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.adapters.smoke_probe_adapter import execute_isolated_smoke_probe
from suite.adapters.static_analysis_adapter import run_repo_static_checks
from suite.adapters.ts_diff_coverage_adapter import combine_diff_coverage_results, measure_ts_diff_coverage
from suite.adapters.verify_command_adapter import (
    _normalize_executable,
    guard_executable_not_in_workspace,
    is_trusted_workspace_venv_python,
    resolve_project_venv_python,
    resolve_project_verify_command,
    sanitize_env_path,
)
from suite.policies.change_impact_policy import is_dirty_tracked_file
from suite.policies.code_hygiene_policy import CODE_EXTENSIONS, LATIN1_TEXT_EXTENSIONS, is_js_ts_tooling_or_declaration_file, is_test_code_file
from suite.policies.mutation_scope_policy import TestReferenceIndex, build_test_reference_index, should_disable_pytest_autoload
from suite.policies.test_rigor_policy import find_untested_modules_ast
from suite.policies.ts_mutation_policy import TS_CODE_SUFFIXES
from suite.policies.verify_command_policy import detect_zero_test_pass

_DEFAULT_RUN_SILENT, _DEFAULT_RESOLVE_REAL_PYTHON, _DEFAULT_RUN_STATIC = run_silent, resolve_real_python_executable, run_repo_static_checks
_SKIP_TEST_WALK_DIRS = frozenset(
    {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", ".hypothesis", ".tmp", "coverage", "lcov-report", ".wrangler", "dist", "build", "target", ".next", ".nuxt", ".svelte-kit", ".turbo", ".nyc_output"}
)
_ARGV_STACK_MAP = {
    "python": "python", "python3": "python", "py": "python", "pytest": "python", "unittest": "python", "tox": "python", "nox": "python",
    "npm": "node", "npx": "node", "pnpm": "node", "yarn": "node", "bun": "node", "vitest": "node", "jest": "node", "mocha": "node", "node": "node",
    "cargo": "rust", "go": "go", "nvgt": "nvgt", "dotnet": "dotnet",
}
_PLAIN_RUNNER = (
    "import importlib.util,sys;ws=sys.argv[1];sys.path[:0]=[ws,ws+'/src']\nfor p in sys.argv[2:]:\n"
    " sp=importlib.util.spec_from_file_location('t',p);m=importlib.util.module_from_spec(sp)\n"
    " try: sp.loader.exec_module(m)\n except ModuleNotFoundError:\n  import site;site.main();m=importlib.util.module_from_spec(sp);sp.loader.exec_module(m)\n"
    " for k,v in vars(m).items():\n  if k.startswith('test_') and callable(v): v()"
)
_resolve_execution_cwd = resolve_execution_cwd

def _parse_safe_test_argv(test_command: str) -> list[str]:
    return parse_safe_test_argv(test_command, python_resolver=resolve_real_python_executable)

def _read_code_text(path: Path, fallback_errors: str = "replace") -> str:
    raw = path.read_bytes()
    try: return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError: return (raw.decode("latin-1") if path.suffix.lower() in LATIN1_TEXT_EXTENSIONS else raw.decode("utf-8", errors=fallback_errors)).replace("\r\n", "\n").replace("\r", "\n")
def read_target_file_snapshot(file_path: str) -> tuple[bool, str]:
    """Lê a existência e o conteúdo textual atual de um arquivo no disco."""
    return (True, _read_code_text(target, "replace")) if (target := Path(file_path)).is_file() else (False, "")

def inspect_git_modified_code_files(workspace_dir: str | Path) -> list[Path]:
    """Lista arquivos rastreados (código e config/runtime) modificados ou não-rastreados no workspace."""
    root = Path(workspace_dir)
    if not root.is_dir(): return []
    root_res = root.resolve()
    if any((d / ".git").exists() for d in (root, *root.parents)):
        try:
            proc = run_silent(["git", "-c", "core.quotePath=false", "status", "--porcelain", "-uall"], cwd=root, timeout=5.0)
            if proc.returncode == 0:
                found: list[Path] = []
                for raw_line in proc.stdout.splitlines():
                    if len(raw_line) < 4 or "D" in raw_line[:2]: continue
                    raw_rel = raw_line[3:].strip().split(" -> ")[-1].strip().strip('"')
                    cand = (root / raw_rel).resolve()
                    if cand.is_dir():
                        found.extend(sub for sub in cand.rglob("*") if sub.is_file() and is_dirty_tracked_file(sub.relative_to(root_res).as_posix() if sub.is_relative_to(root_res) else str(sub)))
                    elif cand.is_file() and is_dirty_tracked_file(cand.relative_to(root_res).as_posix() if cand.is_relative_to(root_res) else raw_rel):
                        found.append(cand)
                return found
        except OSError as exc:
            append_diagnostic_log("verification", f"Falha em git status ({root}): {exc}")
    # Fallback ultrarrápido com teto seguro para diretórios temporários sem Git
    fallback: list[Path] = []
    for sub in root.rglob("*"):
        rel_sub = sub.relative_to(root)
        if any(p.lower() in _SKIP_TEST_WALK_DIRS for p in rel_sub.parts[:-1]): continue
        if sub.is_file() and is_dirty_tracked_file(rel_sub.as_posix()):
            fallback.append(sub.resolve())
            if len(fallback) >= 1500: break
    return fallback

def _is_hex_sha40(value: str) -> bool:
    return len(value) == 40 and all(ch in "0123456789abcdefABCDEF" for ch in value)

def _read_gitdir_head_fast(top: Path) -> str:
    if not (git_file := top / ".git").is_file(): return ""
    try:
        line = git_file.read_text(encoding="utf-8", errors="ignore").strip()
        if not line.lower().startswith("gitdir:") or not (raw_gdir := line[7:].strip()): return ""
        gdir = Path(raw_gdir) if Path(raw_gdir).is_absolute() else (top / raw_gdir).resolve(strict=False)
        raw = (gdir / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
        if _is_hex_sha40(raw): return raw.lower()
        if raw.startswith("ref: refs/") and ".." not in raw:
            common = gdir.parent.parent if gdir.parent.name.lower() == "worktrees" else gdir
            ref_file = common / Path(*raw[5:].strip().split("/"))
            if ref_file.is_file() and _is_hex_sha40(sha := ref_file.read_text(encoding="utf-8", errors="ignore").strip()): return sha.lower()
    except OSError as exc: append_diagnostic_log("verification", f"Falha ao ler HEAD rápido do gitdir '{top}': {exc}")
    return ""

def read_git_head_sha(workspace_dir: str | Path) -> str:
    """Resolve o SHA-1 de 40 hex minúsculos de HEAD (.git rápido sem subprocesso + fallback git rev-parse)."""
    if not workspace_dir or not (root := Path(workspace_dir)).is_dir(): return ""
    if not os.environ.get("GIT_DIR"):
        if not has_git_marker(root): return ""
        if top_raw := find_git_toplevel_fast(root):
            top = Path(top_raw)
            if (fast := read_git_ref_fast(top, "HEAD")) and _is_hex_sha40(fast): return fast.lower()
            if wt_fast := _read_gitdir_head_fast(top): return wt_fast
            if (top / ".git").is_dir() and not (top / ".git" / "HEAD").is_file(): return ""
    try:
        proc = run_silent(["git", "rev-parse", "--verify", "HEAD"], cwd=root, timeout=5.0)
        if proc.returncode == 0 and _is_hex_sha40(sha := proc.stdout.strip()): return sha.lower()
    except OSError as exc: append_diagnostic_log("verification", f"Falha em git rev-parse HEAD ({root}): {exc}")
    return ""

def inspect_git_head_transition_code_files(workspace_dir: str | Path, pre_head: str, post_head: str) -> list[tuple[Path, bool]]:
    """Lista [(caminho_resolvido, is_added)] de arquivos rastreados alterados entre pre_head e post_head."""
    pre, post = str(pre_head or "").strip().lower(), str(post_head or "").strip().lower()
    if not workspace_dir or not (_is_hex_sha40(pre) and _is_hex_sha40(post)) or pre == post or not (root := Path(workspace_dir)).is_dir(): return []
    base_root = Path(top_raw) if (not os.environ.get("GIT_DIR") and (top_raw := find_git_toplevel_fast(root))) else root
    base_res = base_root.resolve()
    try:
        proc = run_silent(["git", "-c", "core.quotePath=false", "diff-tree", "-r", "--name-status", "--no-commit-id", "--no-renames", "-z", pre, post], cwd=base_root, timeout=5.0)
    except OSError as exc: append_diagnostic_log("verification", f"Falha em git diff-tree ({base_root}): {exc}"); return []
    if proc.returncode != 0 or not proc.stdout: return []
    tokens, idx, seen, found = proc.stdout.split("\x00"), 0, set(), []
    while idx + 1 < len(tokens):
        if not (status := tokens[idx].strip()): idx += 1; continue
        raw_rel, idx = tokens[idx + 1], idx + 2
        if status.startswith("D") or not raw_rel: continue
        rel_posix = raw_rel.strip().replace("\\", "/")
        cand = (base_root / rel_posix).resolve()
        rel_check = cand.relative_to(base_res).as_posix() if cand.is_relative_to(base_res) else rel_posix
        if str(cand) not in seen and cand.is_file() and is_dirty_tracked_file(rel_check):
            seen.add(str(cand)); found.append((cand, status.startswith("A")))
    return found

def execute_mutation_trial(
    target_file: str, test_command: str, max_mutants: int = 10, timeout_sec: int = 20, allowed_root: Path | None = None,
    cwd_override: Path | None = None, disable_plugin_autoload: bool = False, stop_on_first_survivor: bool | None = None, *,
    fast: bool = False, use_cache: bool = True, runner: Callable[..., Any] | None = None,
    python_resolver: Callable[[], str] | None = None, target_lines: Iterable[int] | None = None,
    precomputed_test_entries: Mapping[str, str | bytes] | None = None,
    test_reference_index: TestReferenceIndex | None = None,
    max_workers: int | None = None,
) -> dict[str, Any]:
    """Delega a mutação AST isolada preservando compatibilidade com monkeypatches do módulo."""
    eff_runner = runner if runner is not None else (run_silent if run_silent is not _DEFAULT_RUN_SILENT else None)
    eff_py_resolver = python_resolver if python_resolver is not None else (resolve_real_python_executable if resolve_real_python_executable is not _DEFAULT_RESOLVE_REAL_PYTHON else None)
    return run_isolated_mutation_trial(
        target_file=target_file, test_command=test_command, max_mutants=max_mutants, timeout_sec=timeout_sec, allowed_root=allowed_root,
        cwd_override=cwd_override, disable_plugin_autoload=disable_plugin_autoload, stop_on_first_survivor=stop_on_first_survivor,
        fast=fast, use_cache=use_cache, runner=eff_runner, python_resolver=eff_py_resolver, target_lines=target_lines,
        precomputed_test_entries=precomputed_test_entries, test_reference_index=test_reference_index,
        max_workers=max_workers,
    )

def _collect_workspace_test_map(root: Path) -> dict[Path, str]:
    tmap, root_res = {}, root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in _SKIP_TEST_WALK_DIRS)
        base, rel_dir = Path(dirpath), Path(dirpath).relative_to(root).as_posix()
        for fname in sorted(filenames):
            f = base / fname
            rel_posix = fname if rel_dir == "." else f"{rel_dir}/{fname}"
            rel_low = rel_posix.lower()
            is_conf = rel_low == "conftest.py" or (rel_low.endswith("/conftest.py") and "src" not in rel_low.split("/")[:-1])
            if f.suffix.lower() in CODE_EXTENSIONS and (is_test_code_file(rel_posix) or is_conf) and f.resolve(strict=False).is_relative_to(root_res) and f.is_file():
                tmap[f] = _read_code_text(f, "ignore")
    return tmap

def _can_run_plain_python_tests(test_map: dict[Path, str]) -> bool:
    if not test_map: return False
    for path, src in test_map.items():
        if path.suffix.lower() != ".py" or any(tok in src for tok in ("pytest", "hypothesis", "unittest")): return False
        try: tree = ast.parse(src)
        except SyntaxError as exc:
            append_diagnostic_log("verification", f"AST erro em {path}: {exc}")
            return False
        if any(isinstance(n, (ast.AsyncFunctionDef, ast.ClassDef)) or (isinstance(n, ast.FunctionDef) and n.name.startswith("test_") and (n.args.args or n.decorator_list)) for n in tree.body):
            return False
    return True

def _run_plain_tests_subproc(py_exe: str, ws_root: Path, test_paths: list[Path], timeout_sec: float = 30.0, *, env: dict[str, str] | None = None):
    return run_silent([py_exe, "-B", "-S", "-c", _PLAIN_RUNNER, str(ws_root), *[str(p) for p in test_paths]], cwd=ws_root, env=env, timeout=timeout_sec)

def _resolve_effective_stack(ws_root: Path, touched_files: list[str], stack_id: str, custom_argv: list[str] | None) -> str:
    """Resolve stack real para análise estática e smoke mesmo com runners genéricos ou versionados."""
    if not custom_argv: return stack_id
    stem = Path(custom_argv[0]).stem.lower()
    if stem in _ARGV_STACK_MAP: return _ARGV_STACK_MAP[stem]
    if stem.startswith("python") and stem[6:].replace(".", "").isdigit(): return "python"
    return detect_workspace_stack([str(ws_root)], touched_files)[0]

def _fail_verify(command: str, error: str, *, static_passed: bool = False, mutants_survived: int = 0, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "command": command, "mutants_survived": mutants_survived, "static_passed": static_passed, "smoke_passed": False, "smoke_cmd": "", **extra, "error": error}

def _call_repo_static_checks(ws_root: Path, stack_id: str, runner: Any, timeout_sec: float, touched_files: list[str]) -> dict[str, Any]:
    if run_repo_static_checks is _DEFAULT_RUN_STATIC or any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "touched_files" for p in inspect.signature(run_repo_static_checks).parameters.values()):
        return run_repo_static_checks(ws_root, stack_id, runner=runner, timeout_sec=timeout_sec, touched_files=touched_files)
    return run_repo_static_checks(ws_root, stack_id, runner=runner, timeout_sec=timeout_sec)

def execute_full_workspace_verification(
    workspace: str, touched_files: list[str], new_prod_files: list[str], max_auto_mutants: int = 4
) -> dict[str, Any]:
    """Roda análise estática, suíte completa, mutação AST diff-scoped, diff-coverage e smoke real isolado."""
    ws_root, py_exe = Path(workspace).resolve(), resolve_real_python_executable()
    scale_cfg = load_project_scale_config(ws_root)
    effective_py = resolve_project_venv_python(ws_root) or py_exe
    custom_argv, custom_err = resolve_project_verify_command(ws_root)
    if custom_err: return _fail_verify("", custom_err)
    stack_id, dev_py = ("custom", None) if custom_argv is not None else detect_workspace_stack([str(ws_root)], touched_files)
    if custom_argv is not None:
        argv, cmd_label = custom_argv, " ".join(custom_argv)
    elif dev_py is not None:
        argv, cmd_label = [effective_py, "-B", str(dev_py), "check"], f'"{effective_py}" "{dev_py}" check'
    elif stack_id == "nvgt":
        nvgt_suite = next((rel for rel in ("tests/run_all_tests.nvgt", "tests/test_suite.nvgt") if (ws_root / rel).is_file()), "")
        if not nvgt_suite:
            return _fail_verify("nvgt", "Projeto NVGT sem verify_cmd configurado nem tests/run_all_tests.nvgt encontrado; defina project_meta.verify_cmd.")
        argv, cmd_label = _normalize_executable(["nvgt", nvgt_suite, "--headless"], ws_root=ws_root), f"nvgt {nvgt_suite} --headless"
    elif stack_id in {"rust", "go", "dotnet", "node"}:
        raw_argv, cmd_label = {"rust": (["cargo", "test"], "cargo test"), "go": (["go", "test", "./..."], "go test ./..."), "dotnet": (["dotnet", "test"], "dotnet test"), "node": (["npm", "test"], "npm test")}[stack_id]
        argv = _normalize_executable(raw_argv, ws_root=ws_root)
    else:
        argv, cmd_label = [effective_py, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=no"], f'"{effective_py}" -m pytest'

    raw_test_map = _collect_workspace_test_map(ws_root)
    test_map, rel_test_sources, rel_to_path = {}, {}, {}
    for p, txt in raw_test_map.items():
        p_res = p.resolve(strict=False)
        if not p_res.is_relative_to(ws_root): continue
        rel_key = p_res.relative_to(ws_root).as_posix()
        test_map[p], rel_test_sources[rel_key], rel_to_path[rel_key] = txt, txt, p
    py_exec_test_sources = {rel: txt for rel, txt in rel_test_sources.items() if rel.lower().endswith(".py") and is_test_code_file(rel) and ((st := Path(rel).stem.lower()).startswith("test_") or st.endswith("_test"))}
    new_prod_rel = [
        rel_np
        for nf in new_prod_files
        if (np_res := (Path(nf).resolve() if Path(nf).is_absolute() else (ws_root / nf).resolve())).is_file()
        and np_res.stem != "__init__"
        and is_dirty_tracked_file(rel_np := (np_res.relative_to(ws_root).as_posix() if np_res.is_relative_to(ws_root) else str(nf).replace("\\", "/")))
        and not is_js_ts_tooling_or_declaration_file(rel_np)
    ]
    untested_new = find_untested_modules_ast(new_prod_rel, rel_test_sources) if new_prod_rel else []
    if untested_new: return _fail_verify(cmd_label, f"Novos módulos de produção sem referência em testes: {', '.join(untested_new)}")

    # Propaga runner monkeypatched em testes unitários, preservando monkeypatch direto nos adaptadores.
    patched_runner = run_silent if run_silent is not _DEFAULT_RUN_SILENT else None
    eff_stack = _resolve_effective_stack(ws_root, touched_files, stack_id, custom_argv)
    plain_mode = custom_argv is None and dev_py is None and stack_id == "python" and _can_run_plain_python_tests(test_map)
    lean_pytest = custom_argv is None and dev_py is None and stack_id == "python" and should_disable_pytest_autoload(test_map.values())
    guard_err = guard_executable_not_in_workspace(argv[0] if argv else "", ws_root, allow_node_bin=True, allow_project_venv=True) if patched_runner is None else None
    if guard_err:
        static_res = _call_repo_static_checks(ws_root, eff_stack, patched_runner, scale_cfg.static_timeout_sec, touched_files)
        if not static_res["ok"]: return _fail_verify(cmd_label, f"Análise estática falhou: {static_res['error']}")
        append_diagnostic_log("verification", f"{guard_err} cmd='{cmd_label}' root='{ws_root}'")
        return _fail_verify(cmd_label, guard_err, static_passed=True)
    py_path = Path(effective_py) if effective_py else None
    safe_py = py_path is not None and py_path.is_absolute() and (
        (not py_path.resolve(strict=False).is_relative_to(ws_root) and not py_path.parent.resolve(strict=False).is_relative_to(ws_root))
        or is_trusted_workspace_venv_python(py_path, ws_root)
    )
    py_prefix_dirs = (str(py_path.parent), *(str(py_path.parent / s) for s in ("Scripts", "bin") if (py_path.parent / s).is_dir())) if safe_py else ()
    suite_env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"} if lean_pytest else dict(os.environ)
    suite_env["PATH"] = sanitize_env_path(ws_root, prepend_dirs=py_prefix_dirs)

    def _run_suite_task() -> tuple[Any, OSError | None, float]:
        t0 = time.monotonic()
        try:
            proc = (
                _run_plain_tests_subproc(effective_py, ws_root, list(test_map), timeout_sec=scale_cfg.verify_timeout_sec, env=suite_env)
                if plain_mode
                else run_silent(argv, cwd=ws_root, env=suite_env, timeout=scale_cfg.verify_timeout_sec)
            )
            return (proc, None, time.monotonic() - t0)
        except OSError as exc:
            return (None, exc, time.monotonic() - t0)

    suite_start_ts = time.time()
    with ThreadPoolExecutor(max_workers=3) as phase1_pool:
        f_static = phase1_pool.submit(_call_repo_static_checks, ws_root, eff_stack, patched_runner, scale_cfg.static_timeout_sec, touched_files)
        f_suite = phase1_pool.submit(_run_suite_task)
        f_smoke = phase1_pool.submit(execute_isolated_smoke_probe, ws_root, runner=patched_runner, stack_id=eff_stack, timeout_sec=scale_cfg.smoke_timeout_sec)
        static_res = f_static.result()
        suite_proc, suite_exc, suite_elapsed = f_suite.result()
        smoke_res = f_smoke.result()
    if not static_res["ok"]: return _fail_verify(cmd_label, f"Análise estática falhou: {static_res['error']}")
    if suite_exc is not None: return _fail_verify(cmd_label, f"Falha ao executar '{cmd_label}': {suite_exc}", static_passed=True)
    mut_timeout = max(30, int(suite_elapsed * 1.8) + 15)
    if suite_proc.returncode != 0: return _fail_verify(cmd_label, f"Suíte falhou (exit {suite_proc.returncode}): {(suite_proc.stdout + chr(10) + suite_proc.stderr).strip()[-600:]}", static_passed=True)
    if zero_reason := detect_zero_test_pass(suite_proc.stdout, suite_proc.stderr): return _fail_verify(cmd_label, zero_reason, static_passed=True)

    diff_lines_map = measure_changed_line_numbers_by_file(ws_root, touched_files, runner=patched_runner)
    diff_lines_cf = {k.replace("\\", "/").casefold(): v for k, v in diff_lines_map.items()}
    ordered_exec_keys = sorted(py_exec_test_sources)
    test_ref_index = build_test_reference_index(py_exec_test_sources) if ordered_exec_keys else {}
    use_custom_mut = bool(custom_argv) and "pytest" not in cmd_label.lower() and "dev.py" not in cmd_label.lower()
    custom_mut_cmd = shlex.join(custom_argv) if use_custom_mut and custom_argv else ""
    diff_cov: dict[str, Any] = {"ok": True, "available": False, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 0, "total_lines": 0, "uncovered_by_file": {}}

    def _run_auto_mutation() -> tuple[str | None, int, list[dict[str, Any]]]:
        batch = run_parallel_mutation_batch(
            ws_root, touched_files, rel_to_path, rel_test_sources, ordered_exec_keys, test_ref_index, diff_lines_cf,
            effective_py=effective_py, custom_mut_cmd=custom_mut_cmd, max_auto_mutants=max_auto_mutants,
            mut_timeout=mut_timeout, trial_fn=execute_mutation_trial, ts_runner=patched_runner,
        )
        return (batch["fatal_error"], int(batch["mutants_survived"]), list(batch["details"]))

    if eff_stack == "python" and diff_lines_map:
        with ThreadPoolExecutor(max_workers=1) as phase2_pool:
            f_cov = phase2_pool.submit(
                measure_python_diff_coverage, ws_root, diff_lines_map, rel_test_sources, rel_to_path,
                py_exe=effective_py, timeout_sec=mut_timeout, runner=patched_runner,
                env_base=suite_env, test_reference_index=test_ref_index, suite_start_ts=suite_start_ts,
            )
            mut_fatal_err, total_survived, survived_details = _run_auto_mutation()
            diff_cov = f_cov.result()
    else:
        mut_fatal_err, total_survived, survived_details = _run_auto_mutation()
    if diff_lines_map and any(Path(rel).suffix.lower() in TS_CODE_SUFFIXES for rel in diff_lines_map):
        diff_cov = combine_diff_coverage_results(diff_cov, measure_ts_diff_coverage(ws_root, diff_lines_map))

    if mut_fatal_err is not None:
        return _fail_verify(cmd_label, mut_fatal_err, static_passed=True)
    if total_survived > 0:
        return _fail_verify(cmd_label, f"Testes fracos: {total_survived} mutante(s) sobreviveram na mutação AST.", static_passed=True, mutants_survived=total_survived, survived_details=survived_details)
    if not diff_cov.get("ok", True):
        uncov = ", ".join(f"{f}:{lns[:10]}" for f, lns in sorted((diff_cov.get("uncovered_by_file") or {}).items())) or str(diff_cov.get("error") or "")
        return _fail_verify(cmd_label, f"Diff-coverage insuficiente ({float(diff_cov.get('ratio', 0.0)) * 100:.1f}% < {float(diff_cov.get('min_ratio', 0.8)) * 100:.0f}%): {uncov}", static_passed=True, survived_details=survived_details, diff_coverage=diff_cov)
    smoke_cmd = str(smoke_res.get("command", ""))
    if not smoke_res.get("ok", False):
        smoke_err = str(smoke_res.get("error") or smoke_res.get("stderr_excerpt") or f"exit {smoke_res.get('exit_code')}")
        return _fail_verify(cmd_label, f"Smoke real falhou: {smoke_err}", static_passed=True, survived_details=survived_details, smoke_cmd=smoke_cmd, diff_coverage=diff_cov)
    return {"ok": True, "command": cmd_label, "mutants_survived": 0, "survived_details": survived_details, "static_passed": True, "smoke_passed": bool(smoke_res.get("ok", False)), "smoke_cmd": smoke_cmd, "diff_coverage": diff_cov, "error": ""}

__all__ = ["ALLOWED_TEST_RUNNERS", "MUTABLE_ROLE_RE", "PURE_ROLE_RE", "execute_full_workspace_verification", "execute_mutation_trial", "inspect_git_head_transition_code_files", "inspect_git_modified_code_files", "read_git_head_sha", "read_target_file_snapshot", "resolve_real_python_executable", "run_silent"]

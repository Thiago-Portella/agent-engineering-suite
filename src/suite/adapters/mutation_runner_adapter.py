# Role: adapter
"""Adaptador de mutação AST isolada em diretório temporário, execução paralela e cache SHA-256."""

import fnmatch, hashlib, inspect, json, os, shlex, sqlite3, tempfile, threading, time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from typing import Any
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.adapters.verify_command_adapter import guard_executable_not_in_workspace, is_trusted_workspace_venv_python, resolve_project_venv_python, sanitize_env_path
from suite.policies.code_hygiene_policy import is_test_code_file
from suite.policies.mutation_policy import generate_single_ast_mutants
from suite.policies.mutation_scope_policy import (
    TestReferenceIndex,
    collect_sources_covered_by_targets,
    compute_mutation_cache_key,
    filter_test_sources_covered_by_targets,
    find_referencing_test_files,
    find_referencing_test_files_indexed,
    select_pytest_argv_targets,
    should_disable_pytest_autoload,
)
from suite.policies.verify_command_policy import _SHELL_METACHAR_SUBSTRINGS, validate_verify_cmd_tokens

ALLOWED_TEST_RUNNERS = frozenset({"pytest", "pytest.exe", "unittest", "vitest", "vitest.cmd", "jest", "jest.cmd", "python", "python3", "python.exe", "py", "py.exe", "uv", "uv.exe", "poetry", "poetry.exe", "npm", "npm.cmd", "cargo", "cargo.exe", "go", "go.exe", "dotnet", "dotnet.exe"})
_DIRECT_RUNNERS, _PYTHON_RUNNERS = frozenset({"pytest", "unittest", "vitest", "jest"}), frozenset({"python", "python3", "py"})
_SUBCMD_RUNNERS, _WRAPPER_RUNNERS = frozenset({"npm", "cargo", "go", "dotnet"}), frozenset({"uv", "poetry"})
_SAFE_PY_FLAGS = frozenset({"-B", "-E", "-O", "-OO", "-u", "-s", "-q", "-v", "-b", "-bb", "-I", "-S"})
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".hypothesis", ".tmp", "node_modules"})
_PYTEST_VAL_FLAGS = frozenset({"-k", "-m", "-p", "-o", "-c", "-n", "-W", "--maxfail", "--tb", "--rootdir", "--confcutdir", "--basetemp", "--junitxml", "--ignore", "--deselect"})
_CACHE_SCHEMA_SQL = "CREATE TABLE IF NOT EXISTS mutation_cache (cache_key TEXT PRIMARY KEY, target_path TEXT NOT NULL, result_json TEXT NOT NULL, updated_at REAL NOT NULL);"
_MAX_CACHE_ENTRIES, _DEFAULT_RUN_SILENT = 2048, run_silent
def _base_exe(token: str) -> str:
    n = Path(token).name.lower()
    return next((n[: -len(e)] for e in (".exe", ".cmd", ".bat") if n.endswith(e) and len(n) > len(e)), n)
def resolve_execution_cwd(target_path: Path) -> Path:
    """Resolve o diretório raiz adequado para executar os testes do módulo alvo."""
    repo_str, _ = resolve_repo_root([str(target_path.parent)])
    if repo_str and Path(repo_str).is_dir(): return Path(repo_str)
    for parent in (target_path.parent, *target_path.parents):
        if any((parent / m).exists() for m in ("pyproject.toml", "pytest.ini", "Cargo.toml", "package.json", "go.mod")): return parent
    return target_path.parent
def _validate_python_args(argv: list[str]) -> None:
    args, i = argv[1:], 0
    while i < len(args):
        tok = args[i]
        if tok in _SAFE_PY_FLAGS or (len(tok) > 2 and tok[:2] in {"-W", "-X"}): i += 1; continue
        if tok in {"-W", "-X"}: i += 2; continue
        if tok == "-m" and i + 1 < len(args) and args[i + 1].lower() in {"pytest", "unittest"}: return
        if not tok.startswith("-"):
            norm = tok.replace("\\", "/")
            while norm.startswith("./"): norm = norm[2:]
            if not Path(tok).is_absolute() and not norm.startswith("/") and ":" not in tok and ".." not in Path(norm).parts and norm.lower() == "tools/dev.py" and i + 1 < len(args) and args[i + 1].lower() == "check": return
        break
    raise ValueError("Interpretador Python em mutation-check exige '-m pytest', '-m unittest' ou 'tools/dev.py check'.")
def parse_safe_test_argv(test_command: str, python_resolver: Callable[[], str] | None = None) -> list[str]:
    """Analisa o comando de teste sem shell=True reutilizando validate_verify_cmd_tokens e allowlist de runners."""
    argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in ("'", '"') else a for a in shlex.split(test_command, posix=False)] if os.name == "nt" else shlex.split(test_command, posix=True)
    if not argv: raise ValueError("Comando de teste vazio.")
    base, lower_args = _base_exe(argv[0]), [a.lower() for a in argv[1:]]
    if base in _WRAPPER_RUNNERS:
        if not argv[0].strip() or any(m in argv[0] for m in (*_SHELL_METACHAR_SUBSTRINGS, "$")): raise ValueError(f"Wrapper rejeitado: metacaractere em '{argv[0]}'.")
        if not Path(argv[0]).is_absolute() and any(sep in argv[0] for sep in ("/", "\\", ":")): raise ValueError(f"Wrapper relativo não permitido: '{argv[0]}'.")
        if len(argv) < 3 or lower_args[0] != "run" or _base_exe(argv[2]) not in (_DIRECT_RUNNERS | _PYTHON_RUNNERS):
            raise ValueError(f"Wrapper '{argv[0]}' exige 'run <runner>' (ex.: '{base} run pytest').")
        ok, reason = validate_verify_cmd_tokens(argv[2:])
        if not ok: raise ValueError(reason)
        p2 = Path(argv[2])
        if not p2.is_absolute() and any(sep in argv[2] for sep in ("/", "\\", ":")): raise ValueError(f"Executável relativo não permitido em wrapper: '{argv[2]}'.")
        if _base_exe(argv[2]) in _PYTHON_RUNNERS:
            _validate_python_args(argv[2:])
            if not p2.is_absolute() and p2.name.lower() in {"python", "python3", "python.exe"}: argv[2] = (python_resolver or resolve_real_python_executable)()
        return argv
    ok, reason = validate_verify_cmd_tokens(argv)
    if not ok: raise ValueError(reason)
    if base in _DIRECT_RUNNERS: return argv
    if base in _SUBCMD_RUNNERS:
        if not lower_args or lower_args[0] != "test": raise ValueError(f"Runner '{base}' exige subcomando 'test'.")
        return argv
    if base in _PYTHON_RUNNERS:
        _validate_python_args(argv)
        if Path(argv[0]).name.lower() in {"python", "python3", "python.exe"} and not (Path(argv[0]).is_absolute() and Path(argv[0]).is_file()):
            argv[0] = (python_resolver or resolve_real_python_executable)()
        return argv
    raise ValueError(f"Executável não reconhecido como runner de teste: '{argv[0]}'.")
def _is_pytest_argv(argv: list[str]) -> bool:
    return bool(argv) and (_base_exe(argv[0]) == "pytest" or any(t.lower() == "pytest" for t in argv[1:]))
def _ensure_pytest_failfast(argv: list[str]) -> list[str]:
    if not _is_pytest_argv(argv): return list(argv)
    out = list(argv) if any(t in ("-x", "--exitfirst") or t.startswith("--maxfail") for t in argv) else [*argv, "-x"]
    out = out if any("no:cacheprovider" in t for t in out) else [*out, "-p", "no:cacheprovider"]
    return out if any(t.startswith("--assert") for t in out) else [*out, "--assert=plain"]  # impede AssertionRewritingHook de furar _SuiteMutFinder em test_*.py
def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
def _extract_explicit_pytest_targets(argv: list[str], root_res: Path) -> list[str]:
    start, skip_next = next((i + 1 for i, tok in enumerate(argv[1:], 1) if tok.lower() == "pytest"), 1), False
    targets: list[str] = []
    for tok in argv[start:]:
        if skip_next: skip_next = False; continue
        if tok.startswith("-"): skip_next = tok in _PYTEST_VAL_FLAGS and "=" not in tok; continue
        bare = tok.split("::", 1)[0]
        if bare.lower().endswith(".py") or (root_res / bare).exists() or Path(bare).exists():
            targets.append(bare)
    return targets
def _has_explicit_pytest_target(argv: list[str], root_res: Path) -> bool:
    return bool(_extract_explicit_pytest_targets(argv, root_res))

def derive_target_module_names(target_path: Path, run_cwd: Path) -> list[str]:
    """Deriva todos os nomes de módulo possíveis (com e sem prefixo src/) para interceptação isolada."""
    try: rel_parts = list(target_path.resolve().relative_to(run_cwd.resolve()).with_suffix("").parts)
    except ValueError as exc:
        append_diagnostic_log("mutation", f"Alvo fora de cwd ({target_path}): {exc}")
        rel_parts = [target_path.stem]
    if rel_parts and rel_parts[-1] == "__init__": rel_parts = rel_parts[:-1]
    names = list(dict.fromkeys(".".join(rel_parts[i:]) for i in range(len(rel_parts)) if rel_parts[i:]))
    return names if (not target_path.stem or target_path.stem in names) else [*names, target_path.stem]
def _scan_project_files(root_res: Path, patterns: str | tuple[str, ...]) -> dict[str, str]:
    pats = (patterns,) if isinstance(patterns, str) else patterns
    found: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root_res):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        base, rel_dir = Path(dirpath), Path(dirpath).relative_to(root_res).as_posix()
        for fname in sorted(filenames):
            if any(fnmatch.fnmatch(fname, pat) for pat in pats) and (p := base / fname).resolve(strict=False).is_relative_to(root_res) and p.is_file():
                found[fname if rel_dir == "." else f"{rel_dir}/{fname}"] = p.read_text(encoding="utf-8", errors="ignore")
    return found
def _normalize_precomputed_entries(entries: Mapping[str, str | bytes]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_k, raw_v in entries.items():
        key = str(raw_k).replace("\\", "/").strip()
        while key.startswith("./"): key = key[2:]
        if not key: continue
        out[key] = raw_v.decode("utf-8", errors="ignore") if isinstance(raw_v, (bytes, bytearray)) else str(raw_v or "")
    return out
def _collect_relevant_test_entries(
    target_path: Path, run_cwd: Path, argv: list[str], *,
    precomputed_test_entries: Mapping[str, str | bytes] | None = None,
    test_reference_index: TestReferenceIndex | None = None,
) -> tuple[list[tuple[str, str]], dict[str, str], list[str]]:
    root_res = run_cwd.resolve()
    pre_map = _normalize_precomputed_entries(precomputed_test_entries) if precomputed_test_entries is not None else None
    explicit: dict[str, str] = {}
    explicit_dirs: list[str] = []
    for tok in argv[1:]:
        bare = tok.split("::", 1)[0]
        if bare.startswith("-") or not bare.lower().endswith(".py"): continue
        cand = Path(bare) if Path(bare).is_absolute() else (root_res / bare).resolve()
        cand_res = cand.resolve(strict=False)
        rel = str(cand_res.relative_to(root_res)).replace("\\", "/") if cand_res.is_relative_to(root_res) else str(cand)
        if pre_map is not None and rel in pre_map:
            explicit[rel] = pre_map[rel]
        elif cand.is_file():
            explicit[rel] = cand.read_text(encoding="utf-8", errors="ignore")
    if _is_pytest_argv(argv):
        for bare in _extract_explicit_pytest_targets(argv, root_res):
            if bare.lower().endswith(".py"): continue
            cand = Path(bare) if Path(bare).is_absolute() else (root_res / bare).resolve()
            cand_res = cand.resolve(strict=False)
            if cand_res.is_dir() and cand_res.is_relative_to(root_res):
                explicit_dirs.append(cand_res.relative_to(root_res).as_posix() or ".")
    if pre_map is not None:
        scanned = pre_map
    elif explicit and not explicit_dirs:
        scanned = _scan_project_files(root_res, "conftest.py")
    else:
        scanned = _scan_project_files(root_res, ("conftest.py", "test_*.py", "*_test.py"))
    conftests = {k: v for k, v in scanned.items() if k.rsplit("/", 1)[-1].lower() == "conftest.py" and "src" not in k.lower().split("/")[:-1]}
    if explicit and not explicit_dirs:
        combined = {**conftests, **explicit}
        return [(k, _sha256_text(v)) for k, v in sorted(combined.items())], combined, sorted(explicit.keys())
    discovered = {
        k: v for k, v in scanned.items()
        if k.lower().endswith(".py") and is_test_code_file(k) and ((st := Path(k).stem.lower()).startswith("test_") or st.endswith("_test"))
    }
    if explicit_dirs:
        dir_targets = list(dict.fromkeys([*explicit_dirs, *sorted(explicit.keys())]))
        combined = filter_test_sources_covered_by_targets(dir_targets, {**conftests, **discovered, **explicit})
        return [(k, _sha256_text(v)) for k, v in sorted(combined.items())], combined, dir_targets
    if not discovered: return [(k, _sha256_text(v)) for k, v in sorted(conftests.items())], conftests, []
    target_rel = str(target_path.resolve().relative_to(root_res)).replace("\\", "/") if target_path.is_relative_to(root_res) else target_path.name
    ordered_disc = sorted(discovered.keys())
    if test_reference_index is not None and all(k in test_reference_index for k in ordered_disc):
        selected = find_referencing_test_files_indexed(target_rel, test_reference_index, ordered_disc)
    else:
        selected = find_referencing_test_files(target_rel, discovered)
    argv_targets = select_pytest_argv_targets(selected, ordered_disc)
    combined = filter_test_sources_covered_by_targets(argv_targets, {**conftests, **discovered})
    return [(k, _sha256_text(v)) for k, v in sorted(combined.items())], combined, argv_targets
def build_sitecustomize_source(target_names: list[str], mutated_file: Path) -> str:
    """Gera sitecustomize.py com MetaPathFinder na posição 0 garantindo precedência sobre pythonpath=['src']."""
    return f"import importlib.abc, importlib.util, sys\n_NAMES = frozenset({target_names!r})\n_MUT_PATH = {str(mutated_file)!r}\nclass _SuiteMutFinder(importlib.abc.MetaPathFinder):\n    def find_spec(self, fullname, path, target=None):\n        return importlib.util.spec_from_file_location(fullname, _MUT_PATH) if fullname in _NAMES else None\nif not any(type(f).__name__ == '_SuiteMutFinder' for f in sys.meta_path):\n    sys.meta_path.insert(0, _SuiteMutFinder())\n"
def _lookup_mutation_cache(cache_key: str) -> dict[str, Any] | None:
    try:
        with closing(PresenceStoreAdapter().connect()) as conn:
            conn.execute(_CACHE_SCHEMA_SQL)
            row = conn.execute("SELECT result_json FROM mutation_cache WHERE cache_key = ?", (cache_key,)).fetchone()
            if row is not None and isinstance((payload := json.loads(row["result_json"])), dict) and payload.get("success") is True and payload.get("survived") == []:
                return {**payload, "cache_hit": True}
    except (sqlite3.Error, OSError, ValueError) as exc:
        append_diagnostic_log("mutation", f"Falha ao ler mutation_cache: {exc}")
    return None
def _store_mutation_cache(cache_key: str, target_path: Path, result: dict[str, Any]) -> None:
    try:
        with closing(PresenceStoreAdapter().connect()) as conn:
            conn.execute(_CACHE_SCHEMA_SQL); conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("INSERT OR REPLACE INTO mutation_cache (cache_key, target_path, result_json, updated_at) VALUES (?, ?, ?, ?)", (cache_key, str(target_path), json.dumps(result, ensure_ascii=False), time.time()))
                conn.execute("DELETE FROM mutation_cache WHERE cache_key NOT IN (SELECT cache_key FROM mutation_cache ORDER BY updated_at DESC LIMIT ?)", (_MAX_CACHE_ENTRIES,))
                conn.execute("COMMIT")
            except (sqlite3.Error, OSError, ValueError):
                conn.execute("ROLLBACK"); raise
    except (sqlite3.Error, OSError, ValueError) as exc:
        append_diagnostic_log("mutation", f"Falha ao gravar mutation_cache: {exc}")
def _runner_accepts_env(runner: Callable[..., Any]) -> bool:
    try: return any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "env" for p in inspect.signature(runner).parameters.values())
    except (TypeError, ValueError) as exc:
        append_diagnostic_log("mutation", f"Assinatura do runner indisponível: {exc}")
        return True
def run_isolated_mutation_trial(
    target_file: str, test_command: str, max_mutants: int = 12, timeout_sec: int = 20, allowed_root: Path | None = None,
    cwd_override: Path | None = None, disable_plugin_autoload: bool = False, stop_on_first_survivor: bool | None = None, *,
    fast: bool = False, use_cache: bool = True, runner: Callable[..., Any] | None = None,
    python_resolver: Callable[[], str] | None = None, target_lines: Iterable[int] | None = None,
    precomputed_test_entries: Mapping[str, str | bytes] | None = None,
    test_reference_index: TestReferenceIndex | None = None,
    max_workers: int | None = None,
) -> dict[str, Any]:
    """Executa mutantes AST sem tocar no arquivo original, com isolamento, paralelismo e cache SHA-256."""
    target_path = Path(target_file).resolve()
    if not target_path.is_file() or target_path.suffix.lower() != ".py": return {"success": False, "error": f"Arquivo Python inválido: {target_path}"}
    if allowed_root is not None and not target_path.is_relative_to(allowed_root.resolve()): return {"success": False, "error": "Arquivo alvo fora do diretório permitido."}
    run_cwd = (cwd_override or resolve_execution_cwd(target_path)).resolve()
    effective_resolver = python_resolver if python_resolver is not None else (lambda: resolve_project_venv_python(run_cwd) or resolve_real_python_executable())
    try:
        argv = _ensure_pytest_failfast(parse_safe_test_argv(test_command, python_resolver=effective_resolver))
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    original_text = target_path.read_text(encoding="utf-8")
    if any(runner is r for r in (None, _DEFAULT_RUN_SILENT, run_silent)):
        check_exes = tuple(argv[:3:2]) if _base_exe(argv[0]) in _WRAPPER_RUNNERS else (argv[0],)
        for exe_tok in check_exes:
            if guard_err := guard_executable_not_in_workspace(
                exe_tok, run_cwd, allow_node_bin=_base_exe(exe_tok) in {"vitest", "jest", "npm"},
                allow_project_venv=(_base_exe(exe_tok) in _PYTHON_RUNNERS),
            ):
                append_diagnostic_log("mutation", f"{guard_err} cmd='{test_command}' root='{run_cwd}'")
                return {"success": False, "error": guard_err}
    norm_lines = frozenset(int(x) for x in target_lines) if target_lines is not None else None
    mutants = generate_single_ast_mutants(original_text, max_mutants=max_mutants, target_lines=norm_lines)
    if not mutants: return {"success": True, "mutants_tested": 0, "survived": [], "killed": 0, "cache_hit": False}
    test_entries, selected_tests, discovered_paths = _collect_relevant_test_entries(
        target_path, run_cwd, argv,
        precomputed_test_entries=precomputed_test_entries,
        test_reference_index=test_reference_index,
    )
    if _is_pytest_argv(argv) and discovered_paths and not _has_explicit_pytest_target(argv, run_cwd):
        argv = [*argv, *discovered_paths]
    cache_key = compute_mutation_cache_key(_sha256_text(original_text), test_entries, max_mutants, " ".join(argv), target_lines=norm_lines)
    if use_cache and (cached := _lookup_mutation_cache(cache_key)) is not None: return cached
    base_env = {**os.environ, "PYTHONDONTWRITEBYTECODE": os.environ.get("PYTHONDONTWRITEBYTECODE", "1")}
    exe_p = Path(argv[0]) if argv else None
    safe_exe = exe_p is not None and exe_p.is_absolute() and (
        (not exe_p.resolve(strict=False).is_relative_to(run_cwd) and not exe_p.parent.resolve(strict=False).is_relative_to(run_cwd))
        or is_trusted_workspace_venv_python(exe_p, run_cwd)
    )
    py_prefix_dirs = (str(exe_p.parent), *(str(exe_p.parent / s) for s in ("Scripts", "bin") if (exe_p.parent / s).is_dir())) if safe_exe else ()
    base_env["PATH"] = sanitize_env_path(run_cwd, prepend_dirs=py_prefix_dirs)
    autoload_sources = collect_sources_covered_by_targets(discovered_paths, selected_tests) if discovered_paths else list(selected_tests.values())
    if disable_plugin_autoload or (_is_pytest_argv(argv) and should_disable_pytest_autoload(autoload_sources)):
        base_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    effective_runner, target_names = runner or run_silent, derive_target_module_names(target_path, run_cwd)
    early_stop = bool(fast) if stop_on_first_survivor is None else bool(stop_on_first_survivor)
    pass_env, stop_event, orig_py_path = _runner_accepts_env(effective_runner), threading.Event(), base_env.get("PYTHONPATH", "")
    baseline_lock, baseline_err_box = threading.Lock(), []

    def _check_baseline_error() -> str:
        with baseline_lock:
            if baseline_err_box: return baseline_err_box[0]
            with tempfile.TemporaryDirectory(prefix="suite_mut_base_") as bdir:
                b_root = Path(bdir)
                b_hyp = b_root / "hyp"
                b_hyp.mkdir(parents=True, exist_ok=True)
                b_env = {**base_env, "COVERAGE_FILE": str(b_root / ".coverage"), "HYPOTHESIS_STORAGE_DIRECTORY": str(b_hyp)}
                try:
                    bproc = effective_runner(argv, cwd=run_cwd, env=b_env, timeout=float(timeout_sec)) if pass_env else effective_runner(argv, cwd=run_cwd, timeout=float(timeout_sec))
                    err = f"pytest falhou na coleta/ambiente mesmo sem mutação (exit {bproc.returncode})" if bproc.returncode != 0 else ""
                except OSError as exc:
                    err = f"pytest baseline falhou (sem mutação): {exc}"
            baseline_err_box.append(err)
            return err

    def _run_one(mutant: dict[str, Any]) -> tuple[str, dict[str, Any] | str]:
        if stop_event.is_set(): return ("skipped", "")
        with tempfile.TemporaryDirectory(prefix="suite_mut_") as tmp_dir:
            tmp_root, mut_file = Path(tmp_dir), Path(tmp_dir) / "_mut_target.py"
            hyp_dir = tmp_root / "hyp"
            hyp_dir.mkdir(parents=True, exist_ok=True)
            mut_file.write_text(mutant["mutated_code"], encoding="utf-8")
            (tmp_root / "sitecustomize.py").write_text(build_sitecustomize_source(target_names, mut_file), encoding="utf-8")
            mut_env = {**base_env, "COVERAGE_FILE": str(tmp_root / ".coverage"), "HYPOTHESIS_STORAGE_DIRECTORY": str(hyp_dir), "PYTHONPATH": f"{tmp_root}{os.pathsep}{orig_py_path}" if orig_py_path else str(tmp_root)}
            try:
                proc = effective_runner(argv, cwd=run_cwd, env=mut_env, timeout=float(timeout_sec)) if pass_env else effective_runner(argv, cwd=run_cwd, timeout=float(timeout_sec))
            except OSError as exc:
                stop_event.set()
                return ("error", f"Falha ao executar mutação com '{test_command}': {exc}")
        if proc.returncode == 0:
            if early_stop: stop_event.set()
            return ("survived", {"line": mutant["line"], "description": mutant["description"]})
        if _is_pytest_argv(argv) and proc.returncode in (3, 4, 5):
            stop_event.set()
            return ("error", f"pytest falhou sem executar testes (exit {proc.returncode})")
        if _is_pytest_argv(argv) and proc.returncode == 2:
            if base_err := _check_baseline_error(): stop_event.set(); return ("error", base_err)
        return ("killed", {})

    survived, killed, executed, error_msg = [], 0, 0, ""
    worker_cap = max(1, min(4, int(max_workers))) if max_workers is not None else min(4, os.cpu_count() or 2)
    effective_workers = min(worker_cap, max(1, len(mutants)))
    batches = ([mutants[0]], mutants[1:]) if early_stop and len(mutants) > 1 else (mutants,)
    with ThreadPoolExecutor(max_workers=effective_workers) as pool:
        for batch in batches:
            if error_msg or (early_stop and survived): break
            futs = [pool.submit(_run_one, m) for m in batch]
            for fut in as_completed(futs):
                status, info = fut.result()
                if status == "skipped": continue
                executed += 1
                if status == "error":
                    error_msg = str(info); stop_event.set(); [f.cancel() for f in futs]; break
                if status == "survived" and isinstance(info, dict):
                    survived.append(info)
                    if early_stop: stop_event.set(); [f.cancel() for f in futs]; break
                elif status == "killed": killed += 1
    if error_msg: return {"success": False, "error": error_msg}
    result = {"success": not survived, "mutants_tested": executed, "killed": killed, "survived": survived, "cache_hit": False}
    if use_cache and result["success"]: _store_mutation_cache(cache_key, target_path, result)
    return result

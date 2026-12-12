# Role: adapter
"""Adaptador de mutação AST isolada em diretório temporário, execução paralela e cache SHA-256."""

import hashlib, inspect, json, os, shlex, sqlite3, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.policies.mutation_policy import generate_single_ast_mutants
from suite.policies.mutation_scope_policy import compute_mutation_cache_key, find_referencing_test_files, should_disable_pytest_autoload
from suite.policies.verify_command_policy import validate_verify_cmd_tokens

ALLOWED_TEST_RUNNERS = frozenset({"pytest", "pytest.exe", "unittest", "vitest", "vitest.cmd", "jest", "jest.cmd", "python", "python3", "python.exe", "py", "py.exe", "uv", "uv.exe", "poetry", "poetry.exe", "npm", "npm.cmd", "cargo", "cargo.exe", "go", "go.exe", "dotnet", "dotnet.exe"})
_DIRECT_RUNNERS, _PYTHON_RUNNERS = frozenset({"pytest", "unittest", "vitest", "jest"}), frozenset({"python", "python3", "py"})
_SUBCMD_RUNNERS, _WRAPPER_RUNNERS = frozenset({"npm", "cargo", "go", "dotnet"}), frozenset({"uv", "poetry"})
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".hypothesis", ".tmp", "node_modules"})
_PYTEST_VAL_FLAGS = frozenset({"-k", "-m", "-p", "-o", "-c", "-n", "-W", "--maxfail", "--tb", "--rootdir", "--confcutdir", "--basetemp", "--junitxml", "--ignore", "--deselect"})
_CACHE_SCHEMA_SQL = "CREATE TABLE IF NOT EXISTS mutation_cache (cache_key TEXT PRIMARY KEY, target_path TEXT NOT NULL, result_json TEXT NOT NULL, updated_at REAL NOT NULL);"
_MAX_CACHE_ENTRIES = 256

def _base_exe(token: str) -> str:
    n = Path(token).name.lower()
    return next((n[: -len(e)] for e in (".exe", ".cmd", ".bat") if n.endswith(e) and len(n) > len(e)), n)

def resolve_execution_cwd(target_path: Path) -> Path:
    """Resolve o diretório raiz adequado para executar os testes do módulo alvo."""
    repo_str, _ = resolve_repo_root([str(target_path.parent)])
    if repo_str and Path(repo_str).is_dir():
        return Path(repo_str)
    for parent in (target_path.parent, *target_path.parents):
        if any((parent / m).exists() for m in ("pyproject.toml", "pytest.ini", "Cargo.toml", "package.json", "go.mod")):
            return parent
    return target_path.parent

def _validate_python_args(argv: list[str]) -> None:
    args = argv[1:]
    for i, tok in enumerate(args):
        if (tok == "-m" and i + 1 < len(args) and args[i + 1].lower() in {"pytest", "unittest"}) or (
            not tok.startswith("-") and Path(tok).name.lower() == "dev.py" and any(a.lower() == "check" for a in args[i + 1 :])
        ):
            return
    raise ValueError("Interpretador Python em mutation-check exige '-m pytest', '-m unittest' ou 'tools/dev.py check'.")

def parse_safe_test_argv(test_command: str, python_resolver: Callable[[], str] | None = None) -> list[str]:
    """Analisa o comando de teste sem shell=True reutilizando validate_verify_cmd_tokens e allowlist de runners."""
    argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in ("'", '"') else a for a in shlex.split(test_command, posix=False)] if os.name == "nt" else shlex.split(test_command, posix=True)
    if not argv:
        raise ValueError("Comando de teste vazio.")
    base, lower_args = _base_exe(argv[0]), [a.lower() for a in argv[1:]]
    if base in _WRAPPER_RUNNERS:
        if len(argv) < 3 or lower_args[0] != "run" or _base_exe(argv[2]) not in (_DIRECT_RUNNERS | _PYTHON_RUNNERS):
            raise ValueError(f"Wrapper '{argv[0]}' exige 'run <runner>' (ex.: '{base} run pytest').")
        ok, reason = validate_verify_cmd_tokens(argv[2:])
        if not ok:
            raise ValueError(reason)
        if _base_exe(argv[2]) in _PYTHON_RUNNERS:
            _validate_python_args(argv[2:])
        return argv
    ok, reason = validate_verify_cmd_tokens(argv)
    if not ok:
        raise ValueError(reason)
    if base in _DIRECT_RUNNERS:
        return argv
    if base in _SUBCMD_RUNNERS:
        if not lower_args or lower_args[0] != "test":
            raise ValueError(f"Runner '{base}' exige subcomando 'test'.")
        return argv
    if base in _PYTHON_RUNNERS:
        _validate_python_args(argv)
        if Path(argv[0]).name.lower() in {"python", "python3", "python.exe"} and not Path(argv[0]).is_file():
            argv[0] = (python_resolver or resolve_real_python_executable)()
        return argv
    raise ValueError(f"Executável não reconhecido como runner de teste: '{argv[0]}'.")

def _is_pytest_argv(argv: list[str]) -> bool:
    return bool(argv) and (_base_exe(argv[0]) == "pytest" or any(t.lower() == "pytest" for t in argv[1:]))
def _ensure_pytest_failfast(argv: list[str]) -> list[str]:
    out = list(argv) if (not _is_pytest_argv(argv) or any(t in ("-x", "--exitfirst") or t.startswith("--maxfail") for t in argv)) else [*argv, "-x"]
    return out if (not _is_pytest_argv(out) or any("no:cacheprovider" in t for t in out)) else [*out, "-p", "no:cacheprovider"]
def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
def _has_explicit_pytest_target(argv: list[str], root_res: Path) -> bool:
    start, skip_next = next((i + 1 for i, tok in enumerate(argv[1:], 1) if tok.lower() == "pytest"), 1), False
    for tok in argv[start:]:
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            skip_next = tok in _PYTEST_VAL_FLAGS and "=" not in tok
            continue
        bare = tok.split("::", 1)[0]
        if bare.lower().endswith(".py") or (root_res / bare).exists() or Path(bare).exists():
            return True
    return False

def derive_target_module_names(target_path: Path, run_cwd: Path) -> list[str]:
    """Deriva todos os nomes de módulo possíveis (com e sem prefixo src/) para interceptação isolada."""
    try:
        rel_parts = list(target_path.resolve().relative_to(run_cwd.resolve()).with_suffix("").parts)
    except ValueError as exc:
        append_diagnostic_log("mutation", f"Alvo fora de cwd ({target_path}): {exc}")
        rel_parts = [target_path.stem]
    if rel_parts and rel_parts[-1] == "__init__":
        rel_parts = rel_parts[:-1]
    names = list(dict.fromkeys(".".join(rel_parts[i:]) for i in range(len(rel_parts)) if rel_parts[i:]))
    return names if (not target_path.stem or target_path.stem in names) else [*names, target_path.stem]

def _scan_project_files(root_res: Path, pattern: str) -> dict[str, str]:
    return {"/".join(p.relative_to(root_res).parts): p.read_text(encoding="utf-8", errors="ignore") for p in sorted(root_res.rglob(pattern)) if p.is_file() and p.is_relative_to(root_res) and not any(pt in _SKIP_DIRS for pt in p.relative_to(root_res).parts[:-1])}

def _collect_relevant_test_entries(target_path: Path, run_cwd: Path, argv: list[str]) -> tuple[list[tuple[str, str]], dict[str, str], list[str]]:
    root_res = run_cwd.resolve()
    conftests, explicit = _scan_project_files(root_res, "conftest.py"), {}
    for tok in argv[1:]:
        bare = tok.split("::", 1)[0]
        if bare.startswith("-") or not bare.lower().endswith(".py"):
            continue
        cand = Path(bare) if Path(bare).is_absolute() else (root_res / bare).resolve()
        if cand.is_file():
            rel = str(cand.relative_to(root_res)).replace("\\", "/") if cand.is_relative_to(root_res) else str(cand)
            explicit[rel] = cand.read_text(encoding="utf-8", errors="ignore")
    if explicit:
        combined = {**conftests, **explicit}
        return [(k, _sha256_text(v)) for k, v in sorted(combined.items())], combined, sorted(explicit.keys())
    discovered = _scan_project_files(root_res, "test_*.py")
    if not discovered:
        return [(k, _sha256_text(v)) for k, v in sorted(conftests.items())], conftests, []
    target_rel = str(target_path.resolve().relative_to(root_res)).replace("\\", "/") if target_path.is_relative_to(root_res) else target_path.name
    selected = find_referencing_test_files(target_rel, discovered)
    combined = {**conftests, **{k: discovered[k] for k in selected if k in discovered}}
    return [(k, _sha256_text(v)) for k, v in sorted(combined.items())], combined, selected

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
            conn.execute(_CACHE_SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("INSERT OR REPLACE INTO mutation_cache (cache_key, target_path, result_json, updated_at) VALUES (?, ?, ?, ?)", (cache_key, str(target_path), json.dumps(result, ensure_ascii=False), time.time()))
                conn.execute("DELETE FROM mutation_cache WHERE cache_key NOT IN (SELECT cache_key FROM mutation_cache ORDER BY updated_at DESC LIMIT ?)", (_MAX_CACHE_ENTRIES,))
                conn.execute("COMMIT")
            except (sqlite3.Error, OSError, ValueError):
                conn.execute("ROLLBACK")
                raise
    except (sqlite3.Error, OSError, ValueError) as exc:
        append_diagnostic_log("mutation", f"Falha ao gravar mutation_cache: {exc}")

def _runner_accepts_env(runner: Callable[..., Any]) -> bool:
    try:
        return any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "env" for p in inspect.signature(runner).parameters.values())
    except (TypeError, ValueError) as exc:
        append_diagnostic_log("mutation", f"Assinatura do runner indisponível: {exc}")
        return True

def run_isolated_mutation_trial(
    target_file: str, test_command: str, max_mutants: int = 12, timeout_sec: int = 20, allowed_root: Path | None = None,
    cwd_override: Path | None = None, disable_plugin_autoload: bool = False, stop_on_first_survivor: bool = False, *,
    fast: bool = False, use_cache: bool = True, runner: Callable[..., Any] | None = None, python_resolver: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Executa mutantes AST sem tocar no arquivo original, com isolamento, paralelismo e cache SHA-256."""
    target_path = Path(target_file).resolve()
    if not target_path.is_file() or target_path.suffix.lower() != ".py":
        return {"success": False, "error": f"Arquivo Python inválido: {target_path}"}
    if allowed_root is not None and not target_path.is_relative_to(allowed_root.resolve()):
        return {"success": False, "error": "Arquivo alvo fora do diretório permitido."}
    try:
        argv = _ensure_pytest_failfast(parse_safe_test_argv(test_command, python_resolver=python_resolver))
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    run_cwd, original_text = (cwd_override or resolve_execution_cwd(target_path)).resolve(), target_path.read_text(encoding="utf-8")
    mutants = generate_single_ast_mutants(original_text, max_mutants=max_mutants)
    if not mutants:
        return {"success": True, "mutants_tested": 0, "survived": [], "killed": 0, "cache_hit": False}
    test_entries, selected_tests, discovered_paths = _collect_relevant_test_entries(target_path, run_cwd, argv)
    if _is_pytest_argv(argv) and discovered_paths and not _has_explicit_pytest_target(argv, run_cwd):
        argv = [*argv, *discovered_paths]
    cache_key = compute_mutation_cache_key(_sha256_text(original_text), test_entries, max_mutants, " ".join(argv))
    if use_cache and (cached := _lookup_mutation_cache(cache_key)) is not None:
        return cached
    base_env = {**os.environ, "HYPOTHESIS_STORAGE_DIRECTORY": os.environ.get("HYPOTHESIS_STORAGE_DIRECTORY", str(Path(tempfile.gettempdir()) / "suite_mut_hypothesis")), "PYTHONDONTWRITEBYTECODE": os.environ.get("PYTHONDONTWRITEBYTECODE", "1")}
    if disable_plugin_autoload or (_is_pytest_argv(argv) and should_disable_pytest_autoload(selected_tests)):
        base_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    effective_runner, target_names = runner or run_silent, derive_target_module_names(target_path, run_cwd)
    pass_env, early_stop, stop_event, orig_py_path = _runner_accepts_env(effective_runner), bool(fast or stop_on_first_survivor), threading.Event(), base_env.get("PYTHONPATH", "")

    def _run_one(mutant: dict[str, Any]) -> tuple[str, dict[str, Any] | str]:
        if early_stop and stop_event.is_set():
            return ("skipped", "")
        with tempfile.TemporaryDirectory(prefix="suite_mut_") as tmp_dir:
            tmp_root, mut_file = Path(tmp_dir), Path(tmp_dir) / "_mut_target.py"
            mut_file.write_text(mutant["mutated_code"], encoding="utf-8")
            (tmp_root / "sitecustomize.py").write_text(build_sitecustomize_source(target_names, mut_file), encoding="utf-8")
            mut_env = {**base_env, "PYTHONPATH": f"{tmp_root}{os.pathsep}{orig_py_path}" if orig_py_path else str(tmp_root)}
            try:
                proc = effective_runner(argv, cwd=run_cwd, env=mut_env, timeout=float(timeout_sec)) if pass_env else effective_runner(argv, cwd=run_cwd, timeout=float(timeout_sec))
            except OSError as exc:
                stop_event.set()
                return ("error", f"Falha ao executar mutação com '{test_command}': {exc}")
        if proc.returncode == 0:
            if early_stop:
                stop_event.set()
            return ("survived", {"line": mutant["line"], "description": mutant["description"]})
        return ("killed", {})

    survived, killed, executed, error_msg = [], 0, 0, ""
    max_workers = min(4, os.cpu_count() or 2, max(1, len(mutants)))
    batches = ([mutants[0]], mutants[1:]) if early_stop and len(mutants) > 1 else (mutants,)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for batch in batches:
            if error_msg or (early_stop and survived):
                break
            futs = [pool.submit(_run_one, m) for m in batch]
            for fut in as_completed(futs):
                status, info = fut.result()
                if status == "skipped":
                    continue
                executed += 1
                if status == "error":
                    error_msg = str(info); stop_event.set(); [f.cancel() for f in futs]; break
                if status == "survived" and isinstance(info, dict):
                    survived.append(info)
                    if early_stop:
                        stop_event.set(); [f.cancel() for f in futs]; break
                elif status == "killed":
                    killed += 1
    if error_msg:
        return {"success": False, "error": error_msg}
    result = {"success": not survived, "mutants_tested": executed, "killed": killed, "survived": survived, "cache_hit": False}
    if use_cache and result["success"]:
        _store_mutation_cache(cache_key, target_path, result)
    return result

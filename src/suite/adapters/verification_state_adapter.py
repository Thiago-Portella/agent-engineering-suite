# Role: adapter
"""Adaptador de inspeção Git, mutação AST isolada e certificação completa sem shell=True."""

import ast, os, re, shlex, time
from pathlib import Path
from typing import Any, Callable

from suite.adapters.mutation_runner_adapter import (
    ALLOWED_TEST_RUNNERS,
    parse_safe_test_argv,
    resolve_execution_cwd,
    run_isolated_mutation_trial,
)
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.repo_root_adapter import detect_workspace_stack
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.adapters.verify_command_adapter import resolve_project_verify_command
from suite.policies.change_impact_policy import is_dirty_tracked_file
from suite.policies.code_hygiene_policy import CODE_EXTENSIONS
from suite.policies.mutation_scope_policy import find_referencing_test_files, should_disable_pytest_autoload
from suite.policies.verify_command_policy import detect_zero_test_pass

PURE_ROLE_RE = re.compile(r"^\s*#\s*Role:\s*(policy|value)\b", re.IGNORECASE)
_PLAIN_RUNNER = (
    "import importlib.util,sys;ws=sys.argv[1];sys.path[:0]=[ws,ws+'/src']\n"
    "for p in sys.argv[2:]:\n"
    " sp=importlib.util.spec_from_file_location('t',p);m=importlib.util.module_from_spec(sp)\n"
    " try: sp.loader.exec_module(m)\n"
    " except ModuleNotFoundError:\n"
    "  import site;site.main();m=importlib.util.module_from_spec(sp);sp.loader.exec_module(m)\n"
    " for k,v in vars(m).items():\n"
    "  if k.startswith('test_') and callable(v): v()"
)

_resolve_execution_cwd = resolve_execution_cwd


def _parse_safe_test_argv(test_command: str) -> list[str]:
    return parse_safe_test_argv(test_command, python_resolver=resolve_real_python_executable)


def read_target_file_snapshot(file_path: str) -> tuple[bool, str]:
    """Lê a existência e o conteúdo textual atual de um arquivo no disco."""
    target = Path(file_path)
    return (True, target.read_text(encoding="utf-8", errors="replace")) if target.is_file() else (False, "")


def inspect_git_modified_code_files(workspace_dir: str | Path) -> list[Path]:
    """Lista arquivos rastreados (código e config/runtime) modificados ou não-rastreados no workspace."""
    root = Path(workspace_dir)
    if not root.is_dir():
        return []
    root_res = root.resolve()
    if any((d / ".git").exists() for d in (root, *root.parents)):
        try:
            proc = run_silent(["git", "-c", "core.quotePath=false", "status", "--porcelain"], cwd=root, timeout=5.0)
            if proc.returncode == 0:
                found: list[Path] = []
                for raw_line in proc.stdout.splitlines():
                    if len(raw_line) < 4 or "D" in raw_line[:2]:
                        continue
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
        if any(p in sub.parts for p in (".git", "node_modules", "__pycache__", ".venv", "venv")):
            continue
        if sub.is_file() and is_dirty_tracked_file(sub.relative_to(root).as_posix()):
            fallback.append(sub.resolve())
            if len(fallback) >= 1500:
                break
    return fallback


def execute_mutation_trial(
    target_file: str,
    test_command: str,
    max_mutants: int = 10,
    timeout_sec: int = 20,
    allowed_root: Path | None = None,
    cwd_override: Path | None = None,
    disable_plugin_autoload: bool = False,
    stop_on_first_survivor: bool = False,
    *,
    fast: bool = False,
    use_cache: bool = True,
    runner: Callable[..., Any] | None = None,
    python_resolver: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Delega a mutação AST isolada preservando compatibilidade com monkeypatches do módulo."""
    return run_isolated_mutation_trial(
        target_file=target_file,
        test_command=test_command,
        max_mutants=max_mutants,
        timeout_sec=timeout_sec,
        allowed_root=allowed_root,
        cwd_override=cwd_override,
        disable_plugin_autoload=disable_plugin_autoload,
        stop_on_first_survivor=stop_on_first_survivor,
        fast=fast,
        use_cache=use_cache,
        runner=runner or run_silent,
        python_resolver=python_resolver or resolve_real_python_executable,
    )


def _collect_workspace_test_map(root: Path) -> dict[Path, str]:
    tmap: dict[Path, str] = {}
    for f in root.rglob("*"):
        if any(p in f.parts for p in (".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".hypothesis")):
            continue
        if f.is_file() and f.suffix.lower() in CODE_EXTENSIONS:
            low_parts = {pt.lower() for pt in f.parts}
            stem = f.stem.lower()
            if {"tests", "test", "__tests__"} & low_parts or stem.startswith("test_") or stem.endswith(("_test", ".test", ".spec")):
                tmap[f] = f.read_text(encoding="utf-8", errors="ignore")
    return tmap


def _can_run_plain_python_tests(test_map: dict[Path, str]) -> bool:
    if not test_map:
        return False
    for path, src in test_map.items():
        if path.suffix.lower() != ".py" or any(tok in src for tok in ("pytest", "hypothesis", "unittest")):
            return False
        try:
            tree = ast.parse(src)
        except SyntaxError as exc:
            append_diagnostic_log("verification", f"AST erro em {path}: {exc}")
            return False
        if any(isinstance(n, (ast.AsyncFunctionDef, ast.ClassDef)) or (isinstance(n, ast.FunctionDef) and n.name.startswith("test_") and (n.args.args or n.decorator_list)) for n in tree.body):
            return False
    return True


def _run_plain_tests_subproc(py_exe: str, ws_root: Path, test_paths: list[Path], timeout_sec: float = 30.0):
    argv = [py_exe, "-B", "-S", "-c", _PLAIN_RUNNER, str(ws_root), *[str(p) for p in test_paths]]
    return run_silent(argv, cwd=ws_root, timeout=timeout_sec)


def execute_full_workspace_verification(
    workspace: str, touched_files: list[str], new_prod_files: list[str], max_auto_mutants: int = 4
) -> dict[str, Any]:
    """Roda a suíte completa na raiz do repositório, valida cobertura de novos módulos e mutação em policy/value."""
    ws_root, py_exe = Path(workspace).resolve(), resolve_real_python_executable()
    custom_argv, custom_err = resolve_project_verify_command(ws_root)
    if custom_err:
        return {"ok": False, "command": "", "mutants_survived": 0, "error": custom_err}
    stack_id, dev_py = ("custom", None) if custom_argv is not None else detect_workspace_stack([str(ws_root)], touched_files)
    if custom_argv is not None:
        argv, cmd_label = custom_argv, " ".join(custom_argv)
    elif dev_py is not None:
        argv, cmd_label = [py_exe, "-B", str(dev_py), "check"], f'"{py_exe}" "{dev_py}" check'
    elif stack_id == "nvgt":
        nvgt_suite = next((rel for rel in ("tests/run_all_tests.nvgt", "tests/test_suite.nvgt") if (ws_root / rel).is_file()), "")
        if not nvgt_suite:
            return {"ok": False, "command": "nvgt", "mutants_survived": 0, "error": "Projeto NVGT sem verify_cmd configurado nem tests/run_all_tests.nvgt encontrado; defina project_meta.verify_cmd."}
        argv, cmd_label = ["nvgt", nvgt_suite, "--headless"], f"nvgt {nvgt_suite} --headless"
    elif stack_id in {"rust", "go", "dotnet", "node"}:
        argv, cmd_label = {
            "rust": (["cargo", "test"], "cargo test"),
            "go": (["go", "test", "./..."], "go test ./..."),
            "dotnet": (["dotnet", "test"], "dotnet test"),
            "node": (["npm.cmd" if os.name == "nt" else "npm", "test"], "npm test"),
        }[stack_id]
    else:
        argv, cmd_label = [py_exe, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=no"], f'"{py_exe}" -m pytest'

    test_map = _collect_workspace_test_map(ws_root)
    untested_new = [Path(nf).name for nf in new_prod_files if Path(nf).is_file() and Path(nf).stem != "__init__" and not any(Path(nf).stem in t for t in test_map.values())]
    if untested_new:
        return {"ok": False, "command": cmd_label, "mutants_survived": 0, "error": f"Novos módulos de produção sem referência em testes: {', '.join(untested_new)}"}
    plain_mode = custom_argv is None and dev_py is None and stack_id == "python" and _can_run_plain_python_tests(test_map)
    lean_pytest = custom_argv is None and dev_py is None and stack_id == "python" and should_disable_pytest_autoload(test_map.values())
    suite_env, t0 = ({**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"} if lean_pytest else dict(os.environ)), time.time()
    try:
        suite_proc = _run_plain_tests_subproc(py_exe, ws_root, list(test_map)) if plain_mode else run_silent(argv, cwd=ws_root, env=suite_env, timeout=180.0)
    except OSError as exc:
        return {"ok": False, "command": cmd_label, "mutants_survived": 0, "error": f"Falha ao executar '{cmd_label}': {exc}"}
    mut_timeout = max(30, int((time.time() - t0) * 1.8) + 15)
    if suite_proc.returncode != 0:
        out_tail = (suite_proc.stdout + "\n" + suite_proc.stderr).strip()[-600:]
        return {"ok": False, "command": cmd_label, "mutants_survived": 0, "error": f"Suíte falhou (exit {suite_proc.returncode}): {out_tail}"}
    if zero_reason := detect_zero_test_pass(suite_proc.stdout, suite_proc.stderr):
        return {"ok": False, "command": cmd_label, "mutants_survived": 0, "error": zero_reason}

    rel_test_sources = {str(p.resolve().relative_to(ws_root)).replace("\\", "/"): txt for p, txt in test_map.items()}
    rel_to_path = {str(p.resolve().relative_to(ws_root)).replace("\\", "/"): p for p in test_map}
    use_custom_mut = bool(custom_argv) and "pytest" not in cmd_label.lower() and "dev.py" not in cmd_label.lower()
    custom_mut_cmd = shlex.join(custom_argv) if use_custom_mut and custom_argv else ""
    total_survived, survived_details = 0, []
    for tf in touched_files:
        raw_tp = Path(tf)
        tp = raw_tp.resolve() if raw_tp.is_absolute() else (ws_root / raw_tp).resolve()
        if tp.suffix.lower() != ".py" or not tp.is_file() or not tp.is_relative_to(ws_root):
            continue
        if not PURE_ROLE_RE.search("\n".join(tp.read_text(encoding="utf-8", errors="ignore").splitlines()[:5])):
            continue
        target_rel = str(tp.relative_to(ws_root)).replace("\\", "/")
        selected_rel = find_referencing_test_files(target_rel, rel_test_sources)
        rel_paths = [rel_to_path[k] for k in selected_rel if k in rel_to_path] or list(test_map)
        selected_sources = [rel_test_sources[k] for k in selected_rel if k in rel_test_sources]
        lean_for_target = should_disable_pytest_autoload(selected_sources)
        mut_argv = [py_exe.replace("\\", "/"), "-B", "-m", "pytest", *(str(p).replace("\\", "/") for p in rel_paths), "-q", "-p", "no:cacheprovider", "--tb=no"]
        mut_cmd = custom_mut_cmd or shlex.join(mut_argv)
        mres = execute_mutation_trial(
            str(tp),
            mut_cmd,
            max_mutants=max_auto_mutants,
            timeout_sec=mut_timeout,
            cwd_override=ws_root,
            disable_plugin_autoload=lean_for_target,
            stop_on_first_survivor=True,
            fast=True,
            use_cache=True,
        )
        surv = list(mres.get("survived") or [])
        if not mres.get("success", False) and not surv:
            mut_err = str(mres.get("error") or f"Erro interno na mutação de '{tp.name}'.")
            append_diagnostic_log("verification", f"Mutação falhou em {tp.name}: {mut_err}")
            return {"ok": False, "command": cmd_label, "mutants_survived": 0, "error": f"Falha na mutação automática de '{tp.name}': {mut_err}"}
        total_survived += len(surv)
        survived_details.extend({"file": tp.name, **s} for s in surv)
        if total_survived > 0:
            break
    return {"ok": total_survived == 0, "command": cmd_label, "mutants_survived": total_survived, "survived_details": survived_details, "error": "" if total_survived == 0 else f"Testes fracos: {total_survived} mutante(s) sobreviveram em policy/value."}


__all__ = [
    "ALLOWED_TEST_RUNNERS",
    "execute_full_workspace_verification",
    "execute_mutation_trial",
    "inspect_git_modified_code_files",
    "read_target_file_snapshot",
    "resolve_real_python_executable",
    "run_silent",
]

# Role: adapter
"""Adaptador de inspeção Git, mutação AST na raiz do repositório e certificação completa sem shell=True."""

import ast, os, re, shlex, tempfile, time
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.repo_root_adapter import detect_workspace_stack, resolve_repo_root
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.policies.code_hygiene_policy import CODE_EXTENSIONS
from suite.policies.mutation_policy import generate_single_ast_mutants

ALLOWED_TEST_RUNNERS = frozenset({"pytest", "python", "python3", "python.exe", "py", "py.exe", "uv", "poetry", "npm", "cargo", "go", "dotnet"})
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


def read_target_file_snapshot(file_path: str) -> tuple[bool, str]:
    """Lê a existência e o conteúdo textual atual de um arquivo no disco."""
    target = Path(file_path)
    if not target.is_file():
        return False, ""
    return True, target.read_text(encoding="utf-8", errors="replace")


def inspect_git_modified_code_files(workspace_dir: str | Path) -> list[Path]:
    """Lista arquivos de código modificados ou não-rastreados no workspace."""
    root = Path(workspace_dir)
    if not root.is_dir():
        return []
    has_git = any((d / ".git").exists() for d in (root, *root.parents))
    if has_git:
        try:
            proc = run_silent(["git", "status", "--porcelain"], cwd=root, timeout=5.0)
            if proc.returncode == 0:
                found: list[Path] = []
                for raw_line in proc.stdout.splitlines():
                    if len(raw_line) < 4 or "D" in raw_line[:2]:
                        continue
                    rel = raw_line[3:].strip().split(" -> ")[-1].strip().strip('"')
                    cand = (root / rel).resolve()
                    if cand.is_dir():
                        for sub in cand.rglob("*"):
                            if sub.is_file() and sub.suffix.lower() in CODE_EXTENSIONS:
                                found.append(sub)
                    elif cand.suffix.lower() in CODE_EXTENSIONS and cand.is_file():
                        found.append(cand)
                return found
        except OSError as exc:
            append_diagnostic_log("verification", f"Falha em git status ({root}): {exc}")

    # Fallback ultrarrápido com teto seguro para diretórios temporários sem Git
    fallback: list[Path] = []
    for sub in root.rglob("*"):
        if any(p in sub.parts for p in (".git", "node_modules", "__pycache__", ".venv", "venv")):
            continue
        if sub.is_file() and sub.suffix.lower() in CODE_EXTENSIONS:
            fallback.append(sub.resolve())
            if len(fallback) >= 1500:
                break
    return fallback


def _resolve_execution_cwd(target_path: Path) -> Path:
    repo_str, _ = resolve_repo_root([str(target_path.parent)])
    if repo_str:
        rp = Path(repo_str)
        if rp.is_dir():
            return rp
    for parent in [target_path.parent, *target_path.parents]:
        if any((parent / m).exists() for m in ("pyproject.toml", "pytest.ini", "Cargo.toml", "package.json", "go.mod")):
            return parent
    return target_path.parent


def _parse_safe_test_argv(test_command: str) -> list[str]:
    argv = shlex.split(test_command, posix=(os.name != "nt"))
    if os.name == "nt":
        argv = [arg.strip('"') for arg in argv]
    if not argv:
        raise ValueError("Comando de teste vazio.")
    lower_args = [a.lower() for a in argv[1:]]
    if any(a == "-c" or a.startswith("-c") for a in lower_args):
        raise ValueError("Execução inline '-c' proibida em mutation-check.")
    exe_name = Path(argv[0]).name.lower()
    if exe_name not in ALLOWED_TEST_RUNNERS:
        raise ValueError(f"Executável não permitido: '{exe_name}'.")
    if exe_name in {"python", "python3", "python.exe", "py", "py.exe"}:
        has_runner = ("pytest" in lower_args or "unittest" in lower_args) or any("dev.py" in a for a in lower_args)
        if not has_runner:
            raise ValueError("Interpretador Python em mutation-check exige '-m pytest', '-m unittest' ou 'tools/dev.py'.")
        if exe_name in {"python", "python3", "python.exe"} and not Path(argv[0]).is_file():
            argv[0] = resolve_real_python_executable()
    return argv


def execute_mutation_trial(
    target_file: str, test_command: str, max_mutants: int = 12, timeout_sec: int = 20,
    allowed_root: Path | None = None, cwd_override: Path | None = None,
    disable_plugin_autoload: bool = False, stop_on_first_survivor: bool = False,
) -> dict[str, Any]:
    """Executa mutação AST na raiz correta do repositório sem shell=True e com restauração garantida."""
    target_path = Path(target_file).resolve()
    if not target_path.is_file() or target_path.suffix.lower() != ".py":
        return {"success": False, "error": f"Arquivo Python inválido: {target_path}"}
    if allowed_root is not None and not target_path.is_relative_to(allowed_root.resolve()):
        return {"success": False, "error": "Arquivo alvo fora do diretório permitido."}
    try:
        argv = _parse_safe_test_argv(test_command)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    run_cwd = cwd_override or _resolve_execution_cwd(target_path)
    original_text = target_path.read_text(encoding="utf-8")
    mutants = generate_single_ast_mutants(original_text, max_mutants=max_mutants)
    if not mutants:
        return {"success": True, "mutants_tested": 0, "survived": [], "killed": 0}

    test_candidates = [*run_cwd.glob("test_*.py"), *(run_cwd / "tests").glob("test_*.py")] if (run_cwd / "tests").is_dir() else list(run_cwd.glob("test_*.py"))
    auto_lean = disable_plugin_autoload or ("pytest" in " ".join(argv).lower() and not any("@given" in p.read_text(encoding="utf-8", errors="ignore") for p in test_candidates))
    survived, killed, mut_env = [], 0, dict(os.environ)
    mut_env.setdefault("HYPOTHESIS_STORAGE_DIRECTORY", str(Path(tempfile.gettempdir()) / "suite_mut_hypothesis"))
    mut_env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    if auto_lean:
        mut_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    try:
        for mutant in mutants:
            target_path.write_text(mutant["mutated_code"], encoding="utf-8")
            proc = run_silent(argv, cwd=run_cwd, env=mut_env, timeout=float(timeout_sec))
            if proc.returncode == 0:
                survived.append({"line": mutant["line"], "description": mutant["description"]})
                if stop_on_first_survivor:
                    break
            else:
                killed += 1
    finally:
        target_path.write_text(original_text, encoding="utf-8")
    return {"success": len(survived) == 0, "mutants_tested": len(mutants), "killed": killed, "survived": survived}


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
    ws_root = Path(workspace).resolve()
    stack_id, dev_py = detect_workspace_stack([str(ws_root)], touched_files)
    py_exe = resolve_real_python_executable()
    if dev_py is not None:
        argv, cmd_label = [py_exe, "-B", str(dev_py), "check"], f'"{py_exe}" "{dev_py}" check'
    elif stack_id == "rust":
        argv, cmd_label = ["cargo", "test"], "cargo test"
    elif stack_id == "go":
        argv, cmd_label = ["go", "test", "./..."], "go test ./..."
    elif stack_id == "dotnet":
        argv, cmd_label = ["dotnet", "test"], "dotnet test"
    elif stack_id == "node":
        argv, cmd_label = ["npm.cmd" if os.name == "nt" else "npm", "test"], "npm test"
    else:
        argv, cmd_label = [py_exe, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--tb=no"], f'"{py_exe}" -m pytest'

    test_map = _collect_workspace_test_map(ws_root)
    untested_new = [Path(nf).name for nf in new_prod_files if Path(nf).is_file() and Path(nf).stem != "__init__" and not any(Path(nf).stem in t for t in test_map.values())]
    if untested_new:
        return {"ok": False, "command": cmd_label, "mutants_survived": 0, "error": f"Novos módulos de produção sem referência em testes: {', '.join(untested_new)}"}

    plain_mode = dev_py is None and stack_id == "python" and _can_run_plain_python_tests(test_map)
    lean_pytest = dev_py is None and stack_id == "python" and not any("@given" in t for t in test_map.values())
    suite_env = dict(os.environ)
    if lean_pytest:
        suite_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"

    t0 = time.time()
    suite_proc = _run_plain_tests_subproc(py_exe, ws_root, list(test_map)) if plain_mode else run_silent(argv, cwd=ws_root, env=suite_env, timeout=180.0)
    mut_timeout = max(30, int((time.time() - t0) * 1.8) + 15)
    if suite_proc.returncode != 0:
        out_tail = (suite_proc.stdout + "\n" + suite_proc.stderr).strip()[-600:]
        return {"ok": False, "command": cmd_label, "mutants_survived": 0, "error": f"Suíte falhou (exit {suite_proc.returncode}): {out_tail}"}

    total_survived, survived_details = 0, []
    for tf in touched_files:
        tp = Path(tf)
        if tp.is_file() and tp.suffix.lower() == ".py" and tp.is_relative_to(ws_root) and PURE_ROLE_RE.search("\n".join(tp.read_text(encoding="utf-8", errors="ignore").splitlines()[:5])):
            rel_paths = [tf_p for tf_p, txt in test_map.items() if tp.stem in txt] or list(test_map)
            if plain_mode:
                orig_text = tp.read_text(encoding="utf-8")
                try:
                    for mut in generate_single_ast_mutants(orig_text, max_mutants=max_auto_mutants):
                        tp.write_text(mut["mutated_code"], encoding="utf-8")
                        if _run_plain_tests_subproc(py_exe, ws_root, rel_paths, float(mut_timeout)).returncode == 0:
                            total_survived += 1
                            survived_details.append({"file": tp.name, "line": mut["line"], "description": mut["description"]})
                            break
                finally:
                    tp.write_text(orig_text, encoding="utf-8")
            else:
                target_args = " ".join(f'"{p}"' for p in rel_paths)
                mut_cmd = f'"{py_exe}" -B -m pytest {target_args} -q -p no:cacheprovider --tb=no'
                mres = execute_mutation_trial(str(tp), mut_cmd, max_mutants=max_auto_mutants, timeout_sec=mut_timeout, cwd_override=ws_root, disable_plugin_autoload=lean_pytest, stop_on_first_survivor=True)
                surv = list(mres.get("survived") or [])
                total_survived += len(surv)
                survived_details.extend({"file": tp.name, **s} for s in surv)
            if total_survived > 0:
                break

    return {"ok": total_survived == 0, "command": cmd_label, "mutants_survived": total_survived, "survived_details": survived_details, "error": "" if total_survived == 0 else f"Testes fracos: {total_survived} mutante(s) sobreviveram em policy/value."}

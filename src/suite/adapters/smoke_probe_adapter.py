# Role: adapter
"""Adaptador que executa smoke real em diretório temporário isolado sem mutar o workspace."""

from __future__ import annotations
import json, os, re, tempfile, time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.project_scale_config_adapter import load_project_scale_config
from suite.adapters.repo_root_adapter import detect_workspace_stack
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.adapters.verify_command_adapter import _PYTHON_NAMES, _is_symlink_or_reparse, _normalize_executable, guard_executable_not_in_workspace, is_trusted_project_venv_python, resolve_project_smoke_command, resolve_project_venv_python, sanitize_env_path, split_command_tokens
from suite.policies.smoke_execution_policy import PYTEST_VALUE_FLAGS, _FORBIDDEN_PROJECT_CLI_FLAGS, _PYTEST_NODEID_RE, is_safe_dist_executable_token, plan_auto_smoke_command, validate_smoke_cmd_tokens
from suite.policies.workspace_path_scope_policy import is_abs_path_candidate, is_path_within_allowed_workspaces
_PYTHON_CLI_CANDIDATES, _NODE_CLI_CANDIDATES = ("app.py", "cli.py", "main.py"), ("bin/cli.js", "bin/index.js", "cli.js", "src/cli.js")
_NODE_SCRIPT_EXTS, _FLAG_PATH_CHARS = frozenset({".js", ".mjs", ".cjs"}), ("..", "/", "\\", ":", '"', "'", "@")
_KNOWN_VALUE_FLAGS = PYTEST_VALUE_FLAGS | frozenset({"-p", "-W", "-w", "-C", "-o", "-tags", "--package", "--bin", "--example", "--test", "--features", "--target", "--manifest-path", "--target-dir", "--message-format", "--workspace", "--cmd", "--timeout", "--sql"})
def _has_trav(raw_val: str) -> bool: return ".." in Path(raw_val).parts or any(seg.strip() == ".." for seg in re.split(r"[/\\]", raw_val))
def _is_abs(p: Path) -> bool: return p.is_absolute() or bool(p.anchor) or bool(p.drive)
def _ensure_go_out_dir(iso_res: Path) -> str: out_dir = iso_res / "smoke_out"; out_dir.mkdir(parents=True, exist_ok=True); return str(out_dir)
def _assert_suite_cli_ro(cli_args: list[str]) -> None:
    ok_cli, reason_cli = validate_smoke_cmd_tokens(["suite-cli", *cli_args])
    if not ok_cli: raise ValueError(reason_cli)

def _is_suite_cli_file(r_file: Path, root_suite_cli: Path) -> bool:
    if r_file.name.split(":", 1)[0].rstrip(". ").lower() == "suite_cli.py": return True
    if root_suite_cli.is_file():
        try: return os.path.samefile(r_file, root_suite_cli)
        except OSError as exc: append_diagnostic_log("smoke_probe", f"Falha em samefile para '{r_file}': {exc}")
    return False
def _nvgt_ephemeral_zip(root: Path, argv: list[str]) -> Path | None:
    if len(argv) != 3 or argv[1] != "-c" or Path(Path(argv[0]).name.rstrip(". ").lower()).stem.lower() != "nvgt": return None
    src = Path(argv[2])
    if src.suffix.lower() != ".nvgt": return None
    cand = (src if src.is_absolute() else (root / src)).with_suffix(".zip")
    try: return cand if cand.resolve(strict=False).is_relative_to(root) and not cand.exists() else None
    except OSError as exc: append_diagnostic_log("smoke_probe", f"Falha ao inspecionar '{cand}': {exc}"); return None

def _resolve_contained_path(raw_cand: Path, root: Path, tok_for_err: str) -> Path:
    try:
        if raw_cand.is_symlink() and not raw_cand.resolve(strict=False).is_relative_to(root):
            raise ValueError(f"smoke_cmd rejeitado: symlink fora do workspace ('{tok_for_err}').")
        cand = raw_cand.resolve(strict=False)
    except OSError as exc:
        append_diagnostic_log("smoke_probe", f"Falha ao resolver token '{tok_for_err}' em '{root}': {exc}")
        raise ValueError(f"smoke_cmd rejeitado: caminho inválido ('{tok_for_err}'): {exc}") from exc
    if not cand.is_relative_to(root): raise ValueError(f"smoke_cmd rejeitado: caminho fora do workspace ('{tok_for_err}').")
    return cand

def _safe_rel_file(root: Path, raw_rel: str, *, allowed_exts: frozenset[str] | None = None) -> str:
    rel = raw_rel.strip()
    if not rel or _is_abs(Path(rel)) or _has_trav(rel): return ""
    cand = root / rel
    try:
        if cand.is_symlink() and not cand.resolve(strict=False).is_relative_to(root): return ""
        res = cand.resolve(strict=False)
        if not res.is_relative_to(root) or not res.is_file() or (allowed_exts is not None and res.suffix.lower() not in allowed_exts): return ""
        return res.relative_to(root).as_posix()
    except OSError as exc: append_diagnostic_log("smoke_probe", f"Falha ao inspecionar '{rel}' em '{root}': {exc}"); return ""

def _detect_python_cli_script(root: Path) -> str: return next((f for n in _PYTHON_CLI_CANDIDATES if (f := _safe_rel_file(root, n))), "")
def _detect_node_cli_script(root: Path) -> str:
    pkg = root / "package.json"
    if pkg.is_file():
        try: data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError) as exc: append_diagnostic_log("smoke_probe", f"Falha ao ler package.json em '{root}': {exc}"); data = None
        bf = data.get("bin") if isinstance(data, dict) else None
        cands = [bf] if isinstance(bf, str) else ([bf[k] for k in sorted(bf) if isinstance(bf[k], str)] if isinstance(bf, dict) else [])
        for raw_rel in cands:
            if found := _safe_rel_file(root, raw_rel, allowed_exts=_NODE_SCRIPT_EXTS): return found
    return next((f for rel in _NODE_CLI_CANDIDATES if (f := _safe_rel_file(root, rel, allowed_exts=_NODE_SCRIPT_EXTS))), "")
def _error_result(command: str, error: str, *, executed: bool = False, exit_code: int = 1, duration_ms: float = 0.0, isolated_cwd: str = "", stdout_excerpt: str = "", stderr_excerpt: str = "") -> dict[str, Any]:
    return {"ok": False, "executed": executed, "exit_code": exit_code, "command": command, "stdout_excerpt": stdout_excerpt, "stderr_excerpt": stderr_excerpt, "duration_ms": duration_ms, "isolated_cwd": isolated_cwd, "error": error}
def _resolve_contained_abs_arg(raw_val: str, root: Path, tok_for_err: str) -> Path:
    if not is_path_within_allowed_workspaces(raw_val, (str(root),)):
        raise ValueError(f"smoke_cmd rejeitado: caminho absoluto fora do workspace ou inseguro ('{tok_for_err}').")
    cand = _resolve_contained_path(Path(raw_val), root, tok_for_err)
    if ":" in cand.name: raise ValueError(f"smoke_cmd rejeitado: ':' / NTFS ADS não permitido no nome ('{tok_for_err}').")
    return cand

def _validate_flag_value(raw_val: str, *, tok_for_err: str, root: Path | None = None, allow_contained_abs: bool = False) -> str:
    if not raw_val: return raw_val
    if raw_val.lstrip().startswith("@"): raise ValueError(f"smoke_cmd rejeitado: prefixo '@' não permitido em flag ('{tok_for_err}').")
    if '"' in raw_val or "'" in raw_val: raise ValueError(f"smoke_cmd rejeitado: aspas não permitidas em flag ('{tok_for_err}').")
    if _has_trav(raw_val): raise ValueError(f"smoke_cmd rejeitado: traversal '..' não permitido em flag ('{tok_for_err}').")
    if _is_abs(Path(raw_val.lstrip())) or is_abs_path_candidate(raw_val):
        if not allow_contained_abs or root is None:
            raise ValueError(f"smoke_cmd rejeitado: caminho absoluto não permitido em flag ('{tok_for_err}').")
        return str(_resolve_contained_abs_arg(raw_val, root, tok_for_err))
    return raw_val
def _special_flag_kind(flag: str, *, cargo_chk: bool, go_bld: bool, cli_ro: bool) -> str:
    if cargo_chk and flag == "--manifest-path": return "manifest"
    if go_bld and flag in {"-C", "-o"}: return "go_c" if flag == "-C" else "go_o"
    return "workspace" if (cli_ro and flag == "--workspace") else ""
def _resolve_special_flag(kind: str, val: str, root_res: Path, iso_res: Path, tok: str) -> str:
    if kind == "manifest":
        if _has_trav(val) or val.replace("\\", "/") not in {"Cargo.toml", "./Cargo.toml"}: raise ValueError(f"smoke_cmd rejeitado: --manifest-path exige Cargo.toml na raiz ('{tok}').")
        cand = _resolve_contained_path(root_res / "Cargo.toml", root_res, tok)
        if not cand.is_file(): raise ValueError(f"smoke_cmd rejeitado: Cargo.toml regular inválido ('{tok}').")
        return str(cand)
    if kind == "go_c":
        if val != ".": raise ValueError(f"smoke_cmd rejeitado: '-C' em go build exige '.' ('{tok}').")
        return str(root_res)
    if kind == "go_o":
        if val != "smoke_out": raise ValueError(f"smoke_cmd rejeitado: '-o' em go build exige 'smoke_out' ('{tok}').")
        return _ensure_go_out_dir(iso_res)
    if not val or _has_trav(val) or val.lstrip().startswith("@"): raise ValueError(f"smoke_cmd rejeitado: --workspace inválido ('{tok}').")
    p_val = Path(val)
    if _resolve_contained_path(p_val if _is_abs(p_val) else (root_res / p_val), root_res, tok) != root_res:
        raise ValueError(f"smoke_cmd rejeitado: --workspace deve apontar para '.' / raiz ('{tok}').")
    return str(root_res)

def _resolve_positional_token(
    raw_val: str, root: Path, *, tok_for_err: str, allow_resolve_file: bool,
    is_pytest: bool = False, allow_contained_abs: bool = False,
) -> tuple[str, Path | None]:
    if not raw_val: return raw_val, None
    if raw_val.lstrip().startswith("@"): raise ValueError(f"smoke_cmd rejeitado: prefixo '@' não permitido em argumento ('{tok_for_err}').")
    if '"' in raw_val or "'" in raw_val: raise ValueError(f"smoke_cmd rejeitado: aspas não permitidas em argumento ('{tok_for_err}').")
    if _has_trav(raw_val): raise ValueError(f"smoke_cmd rejeitado: traversal '..' não é permitido ('{tok_for_err}').")
    if is_abs_path_candidate(raw_val) or _is_abs(Path(raw_val.lstrip())):
        if allow_contained_abs: return str(_resolve_contained_abs_arg(raw_val, root, tok_for_err)), None
        raise ValueError(f"smoke_cmd rejeitado: caminho absoluto não permitido neste argumento ('{tok_for_err}').")
    path_part, node_suffix = raw_val, ""
    if ":" in raw_val:
        if is_pytest and "::" in raw_val and "$" not in raw_val and _PYTEST_NODEID_RE.fullmatch(raw_val):
            path_part, node_suffix = raw_val.split("::", 1)
        else: raise ValueError(f"smoke_cmd rejeitado: ':' / NTFS ADS não permitido em argumento ('{tok_for_err}').")
    cand = _resolve_contained_path(root / Path(path_part), root, tok_for_err)
    if ":" in cand.name: raise ValueError(f"smoke_cmd rejeitado: ':' / NTFS ADS não permitido no nome ('{tok_for_err}').")
    if allow_resolve_file and cand.is_dir(): raise ValueError(f"smoke_cmd rejeitado: diretório do workspace não permitido ('{tok_for_err}').")
    is_reg = cand.is_file()
    return (f"{cand}::{node_suffix}" if node_suffix else str(cand), cand) if (allow_resolve_file and is_reg) else (raw_val, None)

def _resolve_contained_dist_executable(raw_exe: str, root_res: Path) -> Path:
    """Valida existência física e contenção estrita (ws_root e ws_root/dist) contra symlinks/junctions."""
    dist_raw = root_res / "dist"
    try: dist_res = dist_raw.resolve(strict=True)
    except OSError as exc:
        append_diagnostic_log("smoke_probe", f"Diretório dist/ ausente ou inválido em '{root_res}': {exc}")
        raise ValueError(f"smoke_cmd rejeitado: diretório 'dist/' inexistente ou inacessível ('{raw_exe}').") from exc
    if not dist_res.is_dir() or _is_symlink_or_reparse(dist_raw):
        raise ValueError(f"smoke_cmd rejeitado: diretório 'dist/' inválido ou symlink ('{raw_exe}').")
    try: exe_path = (root_res / raw_exe).resolve(strict=True)
    except OSError as exc:
        append_diagnostic_log("smoke_probe", f"Executável dist/ inexistente ou inacessível '{raw_exe}' em '{root_res}': {exc}")
        raise ValueError(f"smoke_cmd rejeitado: executável em dist/ inexistente ou inacessível ('{raw_exe}').") from exc
    if not (exe_path.is_relative_to(root_res) and exe_path.is_relative_to(dist_res)):
        raise ValueError(f"smoke_cmd rejeitado: executável '{raw_exe}' escapa de dist/ ou do workspace.")
    if not exe_path.is_file():
        raise ValueError(f"smoke_cmd rejeitado: alvo em dist/ não é arquivo regular ('{raw_exe}').")
    return exe_path

def _is_bare_python_token(raw_exe: str) -> bool:
    head = raw_exe.strip()
    if not head or any(sep in head for sep in ("/", "\\", ":", "..")): return False
    low = (head.rstrip(". ") if os.name == "nt" else head).lower()
    base = low[:-4] if low.endswith(".exe") else low
    return base in _PYTHON_NAMES

def _resolve_workspace_tokens(tokens: list[str], root: Path, iso_dir: Path) -> list[str]:
    """Normaliza executável, contém flags/posicionais sem reescrever flags genéricas e isola Rust/Go em iso_dir."""
    if not tokens: raise ValueError("smoke_cmd vazio.")
    root_res, iso_res = Path(root).resolve(), Path(iso_dir).resolve()
    is_dist_exe = is_safe_dist_executable_token(tokens[0])
    if is_dist_exe:
        head = str(_resolve_contained_dist_executable(tokens[0], root_res))
        normalized = [head, *tokens[1:]]
    else:
        if any(sep in tokens[0].strip() for sep in ("/", "\\", ":", "..")):
            raise ValueError(f"smoke_cmd rejeitado: executável '{tokens[0]}' deve ser nome nu sem caminho.")
        if _is_bare_python_token(tokens[0]):
            head = resolve_project_venv_python(root_res) or resolve_real_python_executable()
            normalized = [head, *tokens[1:]]
        else:
            normalized = _normalize_executable(tokens, ws_root=root)
            head = normalized[0]
    root_suite_cli = root_res / "src" / "suite" / "controllers" / "suite_cli.py"
    head_base = "" if is_dist_exe else Path(Path(head).name.rstrip(". ").lower()).stem.lower()
    is_py, is_pytest = (head_base == "py" or head_base.startswith("python")), head_base == "pytest"
    cargo_chk = head_base == "cargo" and len(normalized) >= 2 and normalized[1].strip() == "check"
    go_bld = head_base == "go" and len(normalized) >= 2 and normalized[1].strip() == "build"
    cli_ro = head_base == "suite-cli"
    if cli_ro: _assert_suite_cli_ro(normalized[1:])
    entry_done = is_dist_exe or cli_ro or cargo_chk or go_bld or head_base in {"cargo", "go"}
    resolved, exp_sp, exp_fv, pend_flag, go_has_o, seen_pkg = [head], "", False, "", False, False
    for idx, raw_tok in enumerate(normalized[1:], start=1):
        tok = raw_tok.strip()
        allow_abs_data = entry_done and (is_dist_exe or (is_py and not is_pytest and not cli_ro))
        if (cargo_chk or go_bld) and idx == 1: resolved.append(tok); continue
        if exp_sp:
            resolved.append(_resolve_special_flag(exp_sp, tok, root_res, iso_res, tok))
            go_has_o, exp_sp = go_has_o or exp_sp == "go_o", ""; continue
        if tok.startswith("-"):
            exp_fv, pend_flag = False, ""
            if go_bld and seen_pkg: raise ValueError(f"smoke_cmd rejeitado: flag go build '{tok}' após pacote não é permitida.")
            if go_bld and tok.startswith("--"): raise ValueError(f"smoke_cmd rejeitado: flag '--' não permitida em go build ('{tok}').")
            if "=" in tok:
                flag, val = tok.split("=", 1)
                if allow_abs_data and flag.lower() in _FORBIDDEN_PROJECT_CLI_FLAGS: raise ValueError(f"smoke_cmd rejeitado: flag mutável '{flag}' não é permitida.")
                if any(ch in flag for ch in _FLAG_PATH_CHARS): raise ValueError(f"smoke_cmd rejeitado: flag inválida ('{tok}').")
                kind = _special_flag_kind(flag, cargo_chk=cargo_chk, go_bld=go_bld, cli_ro=cli_ro)
                if kind in {"go_c", "go_o"}: raise ValueError(f"smoke_cmd rejeitado: flag go build '{tok}' não aceita '='.")
                resolved.append(f"{flag}={_resolve_special_flag(kind, val, root_res, iso_res, tok)}" if kind else f"{flag}={_validate_flag_value(val, tok_for_err=tok, root=root_res, allow_contained_abs=allow_abs_data)}"); continue
            if allow_abs_data and tok.lower() in _FORBIDDEN_PROJECT_CLI_FLAGS: raise ValueError(f"smoke_cmd rejeitado: flag mutável '{tok}' não é permitida.")
            if any(ch in tok for ch in _FLAG_PATH_CHARS): raise ValueError(f"smoke_cmd rejeitado: flag com caminho embutido não é permitida ('{tok}').")
            resolved.append(tok)
            kind = _special_flag_kind(tok, cargo_chk=cargo_chk, go_bld=go_bld, cli_ro=cli_ro)
            if kind == "go_c" and idx != 2: raise ValueError("smoke_cmd rejeitado: '-C' em go build deve ser a primeira flag.")
            if kind: exp_sp = kind
            elif tok in _KNOWN_VALUE_FLAGS: exp_fv, pend_flag = True, tok
            continue
        if exp_fv:
            val = _validate_flag_value(tok, tok_for_err=tok, root=root_res, allow_contained_abs=(allow_abs_data and pend_flag != "-m"))
            if is_py and not is_pytest and not entry_done and pend_flag == "-m":
                mod_low = val.strip().lower()
                if mod_low == "pytest": is_pytest = True
                elif mod_low == "suite.controllers.suite_cli": _assert_suite_cli_ro(normalized[idx + 1 :]); cli_ro = entry_done = True
                else: entry_done = True
            resolved.append(val); exp_fv, pend_flag = False, ""; continue
        if go_bld:
            _validate_flag_value(tok, tok_for_err=tok); _resolve_contained_path(root_res / tok, root_res, tok)
            seen_pkg = True; resolved.append(tok); continue
        r_tok, r_file = _resolve_positional_token(tok, root_res, tok_for_err=tok, allow_resolve_file=(not entry_done or is_pytest), is_pytest=is_pytest, allow_contained_abs=allow_abs_data)
        if r_file is not None:
            if _is_suite_cli_file(r_file, root_suite_cli): _assert_suite_cli_ro(normalized[idx + 1 :]); cli_ro = True
            entry_done = entry_done or (not is_pytest)
        resolved.append(r_tok)
    if exp_sp: raise ValueError(f"smoke_cmd rejeitado: flag '{normalized[-1]}' exige valor válido.")
    if is_py:
        py_init = []
        for t in resolved[1:]:
            if not t.startswith("-") or t in {"-m", "--"}: break
            py_init.append(t)
        py_chars = {c for f in py_init if not f.startswith(("--", "-W", "-X")) for c in f[1:]}
        if ({"E", "I"} & py_chars) and "B" not in py_chars: resolved.insert(1, "-B")
    if go_bld:
        if len(resolved) >= 2 and resolved[1] == "build" and resolved[2:3] != ["-C"]: resolved[2:2] = ["-C", str(root_res)]
        if not go_has_o: resolved[4:4] = ["-o", _ensure_go_out_dir(iso_res)]
    if cargo_chk:
        if any(t.partition("=")[0].lower() == "--target-dir" for t in resolved[1:]): raise ValueError("smoke_cmd rejeitado: '--target-dir' de usuário não é permitido em cargo check.")
        if resolved[1:2] == ["check"] and not any(t.partition("=")[0].lower() == "--manifest-path" for t in resolved[1:]) and (cargo_toml := root_res / "Cargo.toml").is_file():
            resolved[2:2] = ["--manifest-path", str(_resolve_contained_path(cargo_toml, root_res, "Cargo.toml"))]
        resolved.extend(["--target-dir", str(iso_res / "target")])
    return resolved

def _build_isolated_env(root: Path, iso_dir: Path, *, py_exe: str | None = None) -> dict[str, str]:
    root_res, iso_res = Path(root).resolve(), Path(iso_dir).resolve()
    py_entries = [str(p) for p in (root / "src", root) if p.is_dir()]
    if prev_py := os.environ.get("PYTHONPATH", ""): py_entries.append(prev_py)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(py_entries), "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_ADDOPTS": "-p no:cacheprovider", "HYPOTHESIS_STORAGE_DIRECTORY": str(iso_res / "hypothesis"), "SUITE_SMOKE_ISOLATED": "1", "GOCACHE": str(iso_res / "gocache"), "CARGO_TARGET_DIR": str(iso_res / "target")}
    py_raw, prefix_dirs = (py_exe if py_exe is not None else resolve_real_python_executable()), ()
    py_path = Path(py_raw) if py_raw else None
    if py_path is not None and (py_path.is_file() or py_path.is_absolute() or len(py_path.parts) > 1):
        in_ws = py_path.resolve(strict=False).is_relative_to(root_res) or py_path.parent.resolve(strict=False).is_relative_to(root_res)
        if not in_ws or is_trusted_project_venv_python(py_path, root_res):
            py_dir = py_path.parent
            prefix_dirs = (str(py_dir), *(str(py_dir / sub) for sub in ("Scripts", "bin") if (py_dir / sub).is_dir()))
    env["PATH"] = sanitize_env_path(root, extra_dirs=(iso_dir,), prepend_dirs=prefix_dirs)
    return env

def _resolve_smoke_tokens(root: Path, cmd_override: str, stack_id: str | None) -> tuple[list[str] | None, str, str]:
    override_clean = (cmd_override or "").strip()
    if override_clean:
        try: raw_tokens = split_command_tokens(override_clean)
        except ValueError as exc: return None, override_clean, f"smoke_cmd inválido (erro de aspas/sintaxe): {exc}"
        ok, reason = validate_smoke_cmd_tokens(raw_tokens, allowed_workspaces=(str(Path(root).resolve()),))
        return (raw_tokens, " ".join(raw_tokens), "") if ok else (None, " ".join(raw_tokens) or override_clean, reason)
    meta_tokens, meta_err = resolve_project_smoke_command(root)
    if meta_err: return None, "", meta_err
    if meta_tokens is not None: return meta_tokens, " ".join(meta_tokens), ""
    eff_stack = stack_id if stack_id is not None else detect_workspace_stack([str(root)], [])[0]
    auto_tokens = plan_auto_smoke_command(eff_stack, has_suite_cli=(root / "src" / "suite" / "controllers" / "suite_cli.py").is_file(), python_cli_script=_detect_python_cli_script(root), has_dev_py=(root / "tools" / "dev.py").is_file(), has_cargo_lock=(root / "Cargo.lock").is_file(), node_cli_script=_detect_node_cli_script(root))
    return (None, "", "") if auto_tokens is None else (auto_tokens, " ".join(auto_tokens), "")

def execute_isolated_smoke_probe(ws_root: str | Path, *, cmd_override: str = "", timeout_sec: float | None = None, runner: Callable[..., Any] | None = None, stack_id: str | None = None) -> dict[str, Any]:
    """Executa comando smoke seguro em TemporaryDirectory isolado e retorna diagnóstico estruturado."""
    root = Path(ws_root).resolve()
    if not root.is_dir(): return _error_result((cmd_override or "").strip(), f"Workspace inexistente: {root}")
    raw_tokens, display_cmd, resolve_err = _resolve_smoke_tokens(root, cmd_override, stack_id)
    if resolve_err: return _error_result(display_cmd, resolve_err)
    if raw_tokens is None: return {"ok": True, "executed": False, "exit_code": 0, "command": "", "stdout_excerpt": "", "stderr_excerpt": "", "duration_ms": 0.0, "isolated_cwd": "", "error": ""}
    eff_timeout = float(timeout_sec) if timeout_sec is not None else load_project_scale_config(root).smoke_timeout_sec
    exec_fn = runner or run_silent
    is_dist_exe = bool(raw_tokens) and is_safe_dist_executable_token(raw_tokens[0])
    is_bare_py = bool(raw_tokens) and not is_dist_exe and _is_bare_python_token(raw_tokens[0])
    with tempfile.TemporaryDirectory(prefix="suite_smoke_probe_", ignore_cleanup_errors=True) as iso_dir:
        iso_path = Path(iso_dir)
        try: resolved_argv = _resolve_workspace_tokens(raw_tokens, root, iso_path)
        except ValueError as exc: return _error_result(display_cmd, str(exc))
        if runner is None and not is_dist_exe and (guard_err := guard_executable_not_in_workspace(resolved_argv[0] if resolved_argv else "", root, extra_dirs=(iso_path,), allow_node_bin=False, allow_project_venv=is_bare_py)):
            msg = f"Smoke '{display_cmd}' bloqueado: {guard_err}"
            append_diagnostic_log("smoke_probe", f"{msg} root='{root}'")
            return _error_result(display_cmd, msg, executed=False, isolated_cwd=str(iso_path))
        iso_env = _build_isolated_env(root, iso_path, py_exe=(resolved_argv[0] if is_bare_py and resolved_argv else None))
        nvgt_zip, t0 = _nvgt_ephemeral_zip(root, resolved_argv), time.perf_counter()
        try: proc = exec_fn(resolved_argv, cwd=iso_path, env=iso_env, timeout=eff_timeout)
        except OSError as exc:
            dur = round((time.perf_counter() - t0) * 1000.0, 2)
            append_diagnostic_log("smoke_probe", f"Falha ao executar smoke '{display_cmd}': {exc}")
            return _error_result(display_cmd, f"Falha ao executar smoke '{display_cmd}': {exc}", executed=True, duration_ms=dur, isolated_cwd=str(iso_path), stderr_excerpt=str(exc)[:600])
        finally:
            if nvgt_zip is not None and nvgt_zip.is_file():
                try: nvgt_zip.unlink()
                except OSError as exc: append_diagnostic_log("smoke_probe", f"Falha ao limpar '{nvgt_zip}': {exc}")
        dur, raw_rc = round((time.perf_counter() - t0) * 1000.0, 2), getattr(proc, "returncode", None)
        rc = raw_rc if type(raw_rc) is int else 1
        out, err = str(getattr(proc, "stdout", "") or "").strip()[:600], str(getattr(proc, "stderr", "") or "").strip()[:600]
        ok, detail = rc == 0, err or out
        err_msg = "" if ok else (f"Smoke '{display_cmd}' falhou (exit {rc}): {detail}" if detail else f"Smoke '{display_cmd}' falhou (exit {rc}).")
        return {"ok": ok, "executed": True, "exit_code": rc, "command": display_cmd, "stdout_excerpt": out, "stderr_excerpt": err, "duration_ms": dur, "isolated_cwd": str(iso_path), "error": err_msg}

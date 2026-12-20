# Role: adapter
"""Adaptador de análise estática e build multi-stack em 100% do repositório sem sujar a árvore Git."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Callable, Collection
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import append_diagnostic_log, resolve_plugin_data_dir
from suite.adapters.project_scale_config_adapter import load_project_scale_config
from suite.adapters.silent_subprocess_adapter import resolve_real_python_executable, run_silent
from suite.adapters.verify_command_adapter import (
    _normalize_executable,
    find_python_sibling_tool,
    guard_executable_not_in_workspace,
    is_shutil_which_patched,
    resolve_project_static_command,
    sanitize_env_path,
    which_without_cwd,
)
from suite.policies.static_analysis_policy import evaluate_static_check_results, plan_static_checks

_PY_STATIC_TOOLS = ("ruff", "mypy", "pyright")
_NODE_STATIC_TOOLS = ("tsc", "eslint", "npm")


def _detect_available_tools(root: Path, stack_id: str) -> set[str]:
    """Detecta ferramentas estáticas disponíveis sem CWD shadowing (respeitando monkeypatch de shutil.which)."""
    found: set[str] = set()
    which_patched, excl = is_shutil_which_patched(), (root,)
    if stack_id == "python":
        for tool in _PY_STATIC_TOOLS:
            if which_without_cwd(tool, extra_exclude_dirs=excl) or (not which_patched and find_python_sibling_tool(tool)):
                found.add(tool)
    elif stack_id == "node":
        bin_dir = root / "node_modules" / ".bin"
        for tool in _NODE_STATIC_TOOLS:
            if which_without_cwd(tool, extra_exclude_dirs=excl):
                found.add(tool)
            elif not which_patched and tool in {"tsc", "eslint"}:
                if (bin_dir / (f"{tool}.cmd" if os.name == "nt" else tool)).is_file():
                    found.add(tool)
    elif stack_id == "rust":
        if which_without_cwd("cargo", extra_exclude_dirs=excl):
            found.add("cargo")
        if which_without_cwd("cargo-clippy", extra_exclude_dirs=excl) or which_without_cwd("clippy", extra_exclude_dirs=excl):
            found.add("clippy")
    elif stack_id in {"go", "nvgt"} and which_without_cwd(stack_id, extra_exclude_dirs=excl):
        found.add(stack_id)
    return found


def _read_config_text(path: Path, root: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        append_diagnostic_log("static_analysis", f"Falha ao ler {path.name} em '{root}': {exc}")
        return ""


def _has_ruff_config(root: Path, pyproject_text: str | None = None) -> bool:
    if (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file():
        return True
    text = _read_config_text(root / "pyproject.toml", root) if pyproject_text is None else pyproject_text
    return "[tool.ruff" in text


def _has_mypy_config(root: Path, pyproject_text: str | None = None) -> bool:
    if (root / "mypy.ini").is_file() or (root / ".mypy.ini").is_file():
        return True
    text = _read_config_text(root / "pyproject.toml", root) if pyproject_text is None else pyproject_text
    if "[tool.mypy]" in text or "[tool.mypy." in text:
        return True
    setup_cfg = _read_config_text(root / "setup.cfg", root)
    return "[mypy]" in setup_cfg or "[mypy-" in setup_cfg


def _has_pyright_config(root: Path, pyproject_text: str | None = None) -> bool:
    if (root / "pyrightconfig.json").is_file():
        return True
    text = _read_config_text(root / "pyproject.toml", root) if pyproject_text is None else pyproject_text
    return "[tool.pyright]" in text or "[tool.pyright." in text


def _has_eslint_config(root: Path) -> bool:
    return any(p.is_file() for pat in ("eslint.config.*", ".eslintrc*") for p in root.glob(pat))


def _has_package_build_script(root: Path) -> bool:
    pkg = root / "package.json"
    if not pkg.is_file():
        return False
    try:
        data = json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, ValueError) as exc:
        append_diagnostic_log("static_analysis", f"Falha ao ler package.json em '{root}': {exc}")
        return False
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return isinstance(scripts, dict) and bool(str(scripts.get("build") or "").strip())


def _resolve_static_argv(root: Path, argv: list[str]) -> list[str]:
    """Normaliza executável do comando estático sem CWD shadowing, incluindo node_modules/.bin."""
    norm = _normalize_executable(argv, ws_root=root)
    if not norm:
        return norm
    head_raw = argv[0].lower()
    if head_raw in {"tsc", "eslint"} and not is_shutil_which_patched() and not which_without_cwd(head_raw, extra_exclude_dirs=(root,)):
        local_bin = root / "node_modules" / ".bin" / (f"{head_raw}.cmd" if os.name == "nt" else head_raw)
        if local_bin.is_file():
            norm[0] = str(local_bin)
    return norm


def _build_static_run_env(root: Path, cache_dir: str) -> dict[str, str]:
    """Monta ambiente efêmero sanitizando PATH contra subárvores/relativos e priorizando o Python real."""
    cache_root = Path(cache_dir)
    run_env = {**os.environ, "RUFF_CACHE_DIR": str(cache_root / "ruff"), "MYPY_CACHE_DIR": str(cache_root / "mypy"), "PYTHONDONTWRITEBYTECODE": "1"}
    py_raw = resolve_real_python_executable()
    py_path = Path(py_raw) if py_raw else None
    prefix_dirs: tuple[str, ...] = ()
    if py_path is not None and (py_path.is_file() or py_path.is_absolute() or len(py_path.parts) > 1):
        py_dir = py_path.parent
        prefix_dirs = (str(py_dir), *(str(py_dir / sub) for sub in ("Scripts", "bin") if (py_dir / sub).is_dir()))
    run_env["PATH"] = sanitize_env_path(root, prepend_dirs=prefix_dirs)
    return run_env


def _nvgt_ephemeral_zip(root: Path, cmd: list[str]) -> Path | None:
    if len(cmd) < 3 or Path(cmd[0].replace("\\", "/")).stem.lower() != "nvgt": return None
    for idx, tok in enumerate(cmd[1:-1], start=1):
        if tok == "-c":
            target = Path(cmd[idx + 1])
            if target.suffix.lower() != ".nvgt": return None
            cand = (target if target.is_absolute() else (root / target)).with_suffix(".zip")
            try: return cand if cand.resolve(strict=False).is_relative_to(root) and not cand.exists() else None
            except OSError as exc: append_diagnostic_log("static_analysis", f"Falha ao inspecionar '{cand}': {exc}"); return None
    return None


def _guard_static_executable(root: Path, cmd: list[str], resolved_cmd: list[str]) -> str | None:
    """Delega proteção fail-closed de executável estático para guard_executable_not_in_workspace."""
    if not resolved_cmd:
        return "Executável estático bloqueado: comando vazio."
    head_raw = cmd[0].strip().lower() if cmd else ""
    allow_node = (head_raw[:-4] if head_raw.endswith((".cmd", ".exe")) else head_raw) in {"tsc", "eslint"}
    err = guard_executable_not_in_workspace(resolved_cmd[0], root, allow_node_bin=allow_node)
    if err is None and cmd and not Path(resolved_cmd[0]).is_absolute() and cmd[0] != resolved_cmd[0]:
        return guard_executable_not_in_workspace(cmd[0], root, allow_node_bin=allow_node)
    return err


def _resolve_persistent_static_cache_dir(root: Path) -> Path | None:
    """Resolve cache persistente em $PLUGIN_DATA/tool_caches/<hash>/{ruff,mypy} fora do repositório."""
    repo_hash = hashlib.sha256(str(root.resolve()).lower().encode("utf-8")).hexdigest()[:16]
    try:
        cache_root = resolve_plugin_data_dir() / "tool_caches" / repo_hash
        if cache_root.resolve(strict=False).is_relative_to(root):
            return None
        (cache_root / "ruff").mkdir(parents=True, exist_ok=True)
        (cache_root / "mypy").mkdir(parents=True, exist_ok=True)
        return cache_root
    except OSError as exc:
        try:
            append_diagnostic_log("static_analysis", f"Cache persistente indisponível em '{root}'; usando temporário: {exc}")
        except OSError as log_exc:
            sys.stderr.write(f"[static_analysis] Falha ao gravar log diagnóstico ({root}): {log_exc}\n")
        return None


def run_repo_static_checks(
    ws_root: str | Path, stack_id: str, *, runner: Callable[..., Any] | None = None,
    available_tools: Collection[str] | None = None, timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Executa análise estática/build repo-wide sem criar caches dentro da árvore do repositório."""
    root = Path(ws_root).resolve()
    if not root.is_dir(): return {"ok": False, "checks": [], "error": f"Workspace inexistente: {root}"}
    custom_argv, custom_err = resolve_project_static_command(root)
    if custom_err: return {"ok": False, "checks": [], "error": custom_err}
    tools = set(available_tools) if available_tools is not None else _detect_available_tools(root, stack_id)
    nvgt_entry, pyproject_text = ("main.nvgt" if (root / "main.nvgt").is_file() else ""), _read_config_text(root / "pyproject.toml", root)
    try:
        commands = plan_static_checks(
            stack_id, available_tools=tools, has_ruff_config=_has_ruff_config(root, pyproject_text),
            has_mypy_config=_has_mypy_config(root, pyproject_text), has_pyright_config=_has_pyright_config(root, pyproject_text),
            has_tsconfig=(root / "tsconfig.json").is_file(), has_eslint_config=_has_eslint_config(root),
            has_build_script=_has_package_build_script(root), nvgt_entrypoint=nvgt_entry, custom_argv=custom_argv,
        )
    except ValueError as exc:
        return {"ok": False, "checks": [], "error": str(exc)}
    if not commands: return {"ok": True, "checks": [], "error": ""}

    eff_timeout = float(timeout_sec) if timeout_sec is not None else load_project_scale_config(root).static_timeout_sec
    persistent_cache = _resolve_persistent_static_cache_dir(root)
    cache_ctx = (
        nullcontext(str(persistent_cache))
        if persistent_cache is not None
        else tempfile.TemporaryDirectory(prefix="suite_static_cache_", ignore_cleanup_errors=True)
    )
    exec_fn, checks = (runner or run_silent), []
    # Direciona caches (ruff/mypy) para $PLUGIN_DATA/tool_caches/ (ou temporário em falha) mantendo árvore Git limpa.
    with cache_ctx as cache_dir:
        run_env = _build_static_run_env(root, cache_dir)
        for cmd in commands:
            resolved_cmd, cmd_label, nvgt_zip = _resolve_static_argv(root, cmd), " ".join(cmd), _nvgt_ephemeral_zip(root, cmd)
            if runner is None and (guard_err := _guard_static_executable(root, cmd, resolved_cmd)):
                append_diagnostic_log("static_analysis", f"{guard_err} cmd='{cmd_label}' root='{root}'")
                checks.append({"command": cmd_label, "exit_code": 1, "stdout": "", "stderr": guard_err})
                continue
            try:
                proc = exec_fn(resolved_cmd, cwd=root, env=run_env, timeout=eff_timeout)
            except OSError as exc:
                append_diagnostic_log("static_analysis", f"Falha ao executar '{cmd_label}' em '{root}': {exc}")
                checks.append({"command": cmd_label, "exit_code": 1, "stdout": "", "stderr": str(exc)[:1000]})
                continue
            finally:
                if nvgt_zip is not None and nvgt_zip.is_file():
                    try: nvgt_zip.unlink()
                    except OSError as exc: append_diagnostic_log("static_analysis", f"Falha ao limpar '{nvgt_zip}': {exc}")
            stdout, stderr = str(getattr(proc, "stdout", "") or ""), str(getattr(proc, "stderr", "") or "")
            raw_rc = getattr(proc, "returncode", None)
            checks.append({"command": cmd_label, "exit_code": raw_rc if type(raw_rc) is int else 1, "stdout": stdout[:1000], "stderr": stderr[:1000]})

    summary = evaluate_static_check_results(checks)
    if summary.get("ok") is True: return {"ok": True, "checks": checks, "error": ""}
    failures = [
        f"{item['command']} (exit {item.get('exit_code')}): {detail}" if (detail := "\n".join(p for p in (str(item.get("stdout", "")).strip(), str(item.get("stderr", "")).strip()) if p)[-400:]) else f"{item['command']} (exit {item.get('exit_code')})"
        for item in checks if not (type(item.get("exit_code")) is int and item.get("exit_code") == 0)
    ] or [str(f) for f in (summary.get("failures") or [])]
    return {"ok": False, "checks": checks, "error": "; ".join(failures)}

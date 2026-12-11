# Role: adapter
"""Adaptador de auto-update silencioso via Git (git fetch + git pull --ff-only a cada 24h) sem abrir janela."""

import json
import os
import time
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import (
    append_diagnostic_log,
    atomic_write_json_text,
    resolve_plugin_data_dir,
    resolve_plugin_root,
    updater_state_path,
)
from suite.adapters.silent_subprocess_adapter import (
    resolve_real_python_executable,
    run_silent,
    spawn_silent_background,
)
from suite.policies.update_schedule_policy import is_update_due


def load_updater_state(data_dir: Path | None = None) -> dict[str, Any]:
    """Lê o estado persistido do auto-updater em PLUGIN_DATA."""
    base = data_dir or resolve_plugin_data_dir()
    sf = updater_state_path(base)
    if not sf.is_file():
        return {}
    try:
        data = json.loads(sf.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        append_diagnostic_log("updater", f"Estado corrompido em {sf}: {exc}", base)
        return {}


def save_updater_state(state: dict[str, Any], data_dir: Path | None = None) -> None:
    """Grava atomicamente o estado do auto-updater fora do repositório Git."""
    base = data_dir or resolve_plugin_data_dir()
    sf = updater_state_path(base)
    try:
        atomic_write_json_text(sf, json.dumps(state, ensure_ascii=False, indent=2))
    except OSError as exc:
        append_diagnostic_log("updater", f"Falha ao gravar estado em {sf}: {exc}", base)


def _git(cwd: Path, args: list[str], timeout: float = 20.0, runner: Any = None):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    exec_fn = runner or run_silent
    return exec_fn(["git", *args], cwd=cwd, env=env, timeout=timeout)


def _read_short_head_fast(root: Path, data_dir: Path) -> str:
    """Lê o SHA curto de HEAD diretamente de .git/HEAD sem spawn extra quando é ref solta."""
    git_dir = root / ".git"
    if not git_dir.is_dir():
        return ""
    try:
        head_txt = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head_txt.startswith("ref: "):
            ref_file = git_dir / head_txt[5:].strip()
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8").strip()
                return sha[:7] if len(sha) >= 7 else ""
        elif len(head_txt) >= 7:
            return head_txt[:7]
    except OSError as exc:
        append_diagnostic_log("updater", f"Leitura rápida de HEAD indisponível: {exc}", data_dir)
    return ""


def _has_configured_remote_fast(root: Path, data_dir: Path) -> bool | None:
    """Inspeciona .git/config rapidamente para detectar ausência de remote sem spawn extra."""
    cfg = root / ".git" / "config"
    if not cfg.is_file():
        return None
    try:
        return '[remote "' in cfg.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        append_diagnostic_log("updater", f"Leitura rápida de .git/config indisponível: {exc}", data_dir)
        return None


def run_auto_update_sync(
    plugin_root: Path | None = None,
    data_dir: Path | None = None,
    now_ts: float | None = None,
    force: bool = False,
    runner: Any = None,
) -> dict[str, Any]:
    """Executa verificação e fast-forward seguro se a janela de 24h venceu (ou force=True)."""
    root = plugin_root or resolve_plugin_root()
    base = data_dir or resolve_plugin_data_dir()
    now = time.time() if now_ts is None else now_ts
    state = load_updater_state(base)
    last_ts = float(state.get("last_check_ts") or 0.0)

    if not force and not is_update_due(last_ts, now):
        return {"ok": True, "status": "skipped_not_due", "last_check_ts": last_ts}

    state["last_check_ts"] = now
    if not (root / ".git").exists():
        state["last_status"] = "not_git_repo"
        save_updater_state(state, base)
        append_diagnostic_log("updater", f"Ignorado: {root} não é um clone Git.", base)
        return {"ok": True, "status": "not_git_repo"}

    try:
        dirty = _git(root, ["status", "--porcelain"], timeout=10.0, runner=runner)
        if dirty.returncode != 0 or dirty.stdout.strip():
            state["last_status"] = "dirty_worktree"
            save_updater_state(state, base)
            append_diagnostic_log("updater", "Auto-update pulado: árvore Git local possui modificações.", base)
            return {"ok": True, "status": "dirty_worktree"}

        has_remote = _has_configured_remote_fast(root, base)
        if has_remote is False or (has_remote is None and not _git(root, ["remote"], timeout=5.0, runner=runner).stdout.strip()):
            state["last_status"] = "no_remote"
            save_updater_state(state, base)
            append_diagnostic_log("updater", "Auto-update pulado: nenhum remote Git configurado.", base)
            return {"ok": True, "status": "no_remote"}

        old_head = _read_short_head_fast(root, base) or _git(root, ["rev-parse", "--short", "HEAD"], timeout=5.0, runner=runner).stdout.strip()
        pull_res = _git(root, ["pull", "--ff-only", "--quiet"], timeout=25.0, runner=runner)
        if pull_res.returncode != 0:
            err_low = pull_res.stderr.lower()
            fail_st = "fetch_failed" if any(k in err_low for k in ("could not read", "unable to access", "not appear to be a git", "repository", "failed to connect")) else "pull_ff_failed"
            state["last_status"] = fail_st
            save_updater_state(state, base)
            append_diagnostic_log("updater", f"git pull --ff-only falhou ({fail_st}): {pull_res.stderr.strip()}", base)
            return {"ok": False, "status": fail_st}

        new_head = _read_short_head_fast(root, base) or _git(root, ["rev-parse", "--short", "HEAD"], timeout=5.0, runner=runner).stdout.strip()
        status = "updated" if old_head != new_head else "up_to_date"
        state.update({"last_status": status, "head": new_head})
        if status == "updated":
            state["last_updated_ts"] = now
            append_diagnostic_log("updater", f"Atualizado silenciosamente: {old_head} -> {new_head}", base)
        else:
            append_diagnostic_log("updater", f"Sem novidades ({new_head})", base)
        save_updater_state(state, base)
        return {"ok": True, "status": status, "old_head": old_head, "new_head": new_head}
    except OSError as exc:
        state["last_status"] = "exception"
        save_updater_state(state, base)
        append_diagnostic_log("updater", f"Exceção silenciosa no auto-update: {exc}", base)
        return {"ok": False, "status": "exception"}


def trigger_auto_update_background(plugin_root: Path | None = None, data_dir: Path | None = None) -> bool:
    """Dispara o auto-update em background via pythonw/CREATE_NO_WINDOW apenas se a janela de 24h venceu."""
    if os.environ.get("SUITE_DISABLE_BG_SPAWN") == "1":
        return False
    root = plugin_root or resolve_plugin_root()
    base = data_dir or resolve_plugin_data_dir()
    state = load_updater_state(base)
    if not is_update_due(float(state.get("last_check_ts") or 0.0), time.time()):
        return False

    cli_script = root / "src" / "suite" / "controllers" / "suite_cli.py"
    bg_py = resolve_real_python_executable(prefer_windowless=True)
    try:
        return spawn_silent_background([bg_py, "-B", str(cli_script), "update"], cwd=root)
    except OSError as exc:
        append_diagnostic_log("updater", f"Falha ao iniciar background silencioso de update: {exc}", base)
        return False

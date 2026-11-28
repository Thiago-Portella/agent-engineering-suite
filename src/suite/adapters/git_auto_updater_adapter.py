# Role: adapter
"""Adaptador de auto-update silencioso via Git (git fetch + git pull --ff-only a cada 24h)."""

import json
import os
import subprocess
import sys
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


def _git(cwd: Path, args: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def run_auto_update_sync(
    plugin_root: Path | None = None,
    data_dir: Path | None = None,
    now_ts: float | None = None,
    force: bool = False,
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
        dirty = _git(root, ["status", "--porcelain"], timeout=10)
        if dirty.returncode != 0 or dirty.stdout.strip():
            state["last_status"] = "dirty_worktree"
            save_updater_state(state, base)
            append_diagnostic_log("updater", "Auto-update pulado: árvore Git local possui modificações.", base)
            return {"ok": True, "status": "dirty_worktree"}

        remotes = _git(root, ["remote"], timeout=5)
        if remotes.returncode != 0 or not remotes.stdout.strip():
            state["last_status"] = "no_remote"
            save_updater_state(state, base)
            append_diagnostic_log("updater", "Auto-update pulado: nenhum remote Git configurado.", base)
            return {"ok": True, "status": "no_remote"}

        old_head = _git(root, ["rev-parse", "--short", "HEAD"], timeout=5).stdout.strip()
        fetch_res = _git(root, ["fetch", "--quiet", "--prune"], timeout=25)
        if fetch_res.returncode != 0:
            state["last_status"] = "fetch_failed"
            save_updater_state(state, base)
            append_diagnostic_log("updater", f"Falha silenciosa no git fetch: {fetch_res.stderr.strip()}", base)
            return {"ok": False, "status": "fetch_failed"}

        pull_res = _git(root, ["pull", "--ff-only", "--quiet"], timeout=25)
        if pull_res.returncode != 0:
            state["last_status"] = "pull_ff_failed"
            save_updater_state(state, base)
            append_diagnostic_log("updater", f"git pull --ff-only não aplicável: {pull_res.stderr.strip()}", base)
            return {"ok": False, "status": "pull_ff_failed"}

        new_head = _git(root, ["rev-parse", "--short", "HEAD"], timeout=5).stdout.strip()
        status = "updated" if old_head != new_head else "up_to_date"
        state.update({"last_status": status, "head": new_head})
        if status == "updated":
            state["last_updated_ts"] = now
            append_diagnostic_log("updater", f"Atualizado silenciosamente: {old_head} -> {new_head}", base)
        else:
            append_diagnostic_log("updater", f"Sem novidades ({new_head})", base)
        save_updater_state(state, base)
        return {"ok": True, "status": status, "old_head": old_head, "new_head": new_head}
    except (OSError, subprocess.SubprocessError) as exc:
        state["last_status"] = "exception"
        save_updater_state(state, base)
        append_diagnostic_log("updater", f"Exceção silenciosa no auto-update: {exc}", base)
        return {"ok": False, "status": "exception"}


def trigger_auto_update_background(plugin_root: Path | None = None, data_dir: Path | None = None) -> bool:
    """Dispara o auto-update em background apenas se a janela de 24h já estiver vencida."""
    if os.environ.get("SUITE_DISABLE_BG_SPAWN") == "1":
        return False
    root = plugin_root or resolve_plugin_root()
    base = data_dir or resolve_plugin_data_dir()
    state = load_updater_state(base)
    if not is_update_due(float(state.get("last_check_ts") or 0.0), time.time()):
        return False

    cli_script = root / "src" / "suite" / "controllers" / "suite_cli.py"
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen([sys.executable, "-B", str(cli_script), "update"], **kwargs)
        return True
    except OSError as exc:
        if os.name == "nt" and "creationflags" in kwargs:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
                subprocess, "DETACHED_PROCESS", 0x00000008
            )
            try:
                subprocess.Popen([sys.executable, "-B", str(cli_script), "update"], **kwargs)
                return True
            except OSError as retry_exc:
                append_diagnostic_log("updater", f"Falha ao iniciar subprocesso de update: {retry_exc}", base)
                return False
        append_diagnostic_log("updater", f"Falha ao iniciar subprocesso de update: {exc}", base)
        return False

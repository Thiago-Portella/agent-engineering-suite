# Role: adapter
"""Adaptador de provisionamento e sincronização da .venv isolada em PLUGIN_DATA."""

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from suite.adapters.plugin_data_paths import (
    append_diagnostic_log,
    managed_venv_dir,
    managed_venv_python,
    resolve_plugin_data_dir,
    resolve_plugin_root,
)
from suite.policies.update_schedule_policy import compute_requirements_digest


def inspect_venv_health(plugin_root: Path | None = None, data_dir: Path | None = None) -> dict[str, Any]:
    """Inspeciona se $PLUGIN_DATA/.venv existe e corresponde ao hash atual de requirements.txt."""
    root = plugin_root or resolve_plugin_root()
    base = data_dir or resolve_plugin_data_dir()
    req_file = root / "requirements.txt"
    req_text = req_file.read_text(encoding="utf-8") if req_file.is_file() else ""
    expected_hash = compute_requirements_digest(req_text)

    venv_dir = managed_venv_dir(base)
    venv_py = managed_venv_python(base)
    ready_marker = venv_dir / ".ready_sha256"
    current_hash = ready_marker.read_text(encoding="utf-8").strip() if ready_marker.is_file() else ""
    is_ready = venv_py.is_file() and bool(expected_hash) and (current_hash == expected_hash)

    return {
        "venv_dir": str(venv_dir),
        "venv_python": str(venv_py),
        "ready": is_ready,
        "needs_sync": not is_ready,
        "expected_sha256": expected_hash,
        "installed_sha256": current_hash,
    }


def _acquire_exclusive_lock(lock_file: Path) -> bool:
    if lock_file.is_file() and (time.time() - lock_file.stat().st_mtime) >= 600:
        lock_file.unlink(missing_ok=True)
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
        return True
    except OSError as exc:
        append_diagnostic_log("venv", f"Lock ocupado ou inacessível ({lock_file.name}): {exc}", lock_file.parent)
        return False


def sync_venv_blocking(plugin_root: Path | None = None, data_dir: Path | None = None) -> dict[str, Any]:
    """Cria ou atualiza $PLUGIN_DATA/.venv de forma atômica protegida por lock exclusivo."""
    root = plugin_root or resolve_plugin_root()
    base = data_dir or resolve_plugin_data_dir()
    health = inspect_venv_health(plugin_root=root, data_dir=base)
    if health["ready"]:
        return {"ok": True, "status": "already_synced", **health}

    base.mkdir(parents=True, exist_ok=True)
    lock_file = base / ".venv_sync.lock"
    if not _acquire_exclusive_lock(lock_file):
        return {"ok": True, "status": "sync_in_progress", **health}

    try:
        venv_dir = Path(health["venv_dir"])
        venv_py = Path(health["venv_python"])
        if not venv_py.is_file():
            append_diagnostic_log("venv", f"Criando .venv em {venv_dir}", base)
            create_proc = subprocess.run(
                [sys.executable, "-m", "venv", str(venv_dir)],
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if create_proc.returncode != 0:
                append_diagnostic_log("venv", f"Falha ao criar .venv: {create_proc.stderr.strip()}", base)
                return {"ok": False, "status": "venv_create_failed", "error": create_proc.stderr.strip()}

        req_file = root / "requirements.txt"
        if req_file.is_file():
            append_diagnostic_log("venv", "Instalando pacotes de requirements.txt", base)
            pip_proc = subprocess.run(
                [str(venv_py), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r", str(req_file)],
                check=False,
                capture_output=True,
                text=True,
                timeout=300,
            )
            if pip_proc.returncode != 0:
                append_diagnostic_log("venv", f"Falha pip install: {pip_proc.stderr.strip()}", base)
                return {"ok": False, "status": "pip_install_failed", "error": pip_proc.stderr.strip()}

        (venv_dir / ".ready_sha256").write_text(health["expected_sha256"], encoding="utf-8")
        append_diagnostic_log("venv", f".venv pronta ({health['expected_sha256'][:12]})", base)
        return {"ok": True, "status": "synced", **inspect_venv_health(plugin_root=root, data_dir=base)}
    except (OSError, subprocess.SubprocessError) as exc:
        append_diagnostic_log("venv", f"Exceção em sync_venv: {exc}", base)
        return {"ok": False, "status": "exception", "error": str(exc)}
    finally:
        lock_file.unlink(missing_ok=True)


def trigger_venv_sync_background(plugin_root: Path | None = None, data_dir: Path | None = None) -> bool:
    """Dispara o provisionamento da .venv em subprocesso desacoplado sem bloquear a sessão."""
    if os.environ.get("SUITE_DISABLE_BG_SPAWN") == "1":
        return False
    root = plugin_root or resolve_plugin_root()
    base = data_dir or resolve_plugin_data_dir()
    health = inspect_venv_health(plugin_root=root, data_dir=base)
    if health["ready"]:
        return False
    lock_file = base / ".venv_sync.lock"
    if lock_file.is_file() and (time.time() - lock_file.stat().st_mtime) < 600:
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
        subprocess.Popen([sys.executable, "-B", str(cli_script), "bootstrap-venv"], **kwargs)
        return True
    except OSError as exc:
        if os.name == "nt" and "creationflags" in kwargs:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
                subprocess, "DETACHED_PROCESS", 0x00000008
            )
            try:
                subprocess.Popen([sys.executable, "-B", str(cli_script), "bootstrap-venv"], **kwargs)
                return True
            except OSError as retry_exc:
                append_diagnostic_log("venv", f"Falha ao iniciar subprocesso de venv: {retry_exc}", base)
                return False
        append_diagnostic_log("venv", f"Falha ao iniciar subprocesso de venv: {exc}", base)
        return False

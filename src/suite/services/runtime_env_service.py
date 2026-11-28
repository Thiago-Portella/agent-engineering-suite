# Role: service
"""Serviço de diagnóstico da suíte, bootstrap assíncrono da .venv e auto-update 24h."""

import importlib.util
import sys
from typing import Any

from suite import PLUGIN_NAME, SUITE_VERSION
from suite.adapters.git_auto_updater_adapter import (
    load_updater_state,
    run_auto_update_sync,
    trigger_auto_update_background,
)
from suite.adapters.plugin_data_paths import resolve_plugin_data_dir, resolve_plugin_root
from suite.adapters.tree_sitter_adapter import is_tree_sitter_available
from suite.adapters.venv_bootstrap_adapter import (
    inspect_venv_health,
    sync_venv_blocking,
    trigger_venv_sync_background,
)


def _installed_capabilities() -> dict[str, bool]:
    return {
        "mcp_sdk": importlib.util.find_spec("mcp") is not None,
        "tree_sitter": is_tree_sitter_available(),
        "ruff": importlib.util.find_spec("ruff") is not None,
        "hypothesis": importlib.util.find_spec("hypothesis") is not None,
        "icontract": importlib.util.find_spec("icontract") is not None,
    }


def get_suite_status() -> dict[str, Any]:
    """Retorna diagnóstico completo do ambiente, .venv e estado do auto-updater."""
    root = resolve_plugin_root()
    data_dir = resolve_plugin_data_dir()
    return {
        "plugin_name": PLUGIN_NAME,
        "version": SUITE_VERSION,
        "active_python": sys.executable,
        "plugin_root": str(root),
        "plugin_data_dir": str(data_dir),
        "venv": inspect_venv_health(plugin_root=root, data_dir=data_dir),
        "capabilities": _installed_capabilities(),
        "updater": load_updater_state(data_dir),
    }


def on_session_start_background_maintenance() -> None:
    """Dispara sem bloqueio o provisionamento da .venv e o auto-update diário."""
    root = resolve_plugin_root()
    data_dir = resolve_plugin_data_dir()
    trigger_venv_sync_background(plugin_root=root, data_dir=data_dir)
    trigger_auto_update_background(plugin_root=root, data_dir=data_dir)


def run_manual_or_scheduled_update(force: bool = False) -> dict[str, Any]:
    """Executa atualização Git e sincroniza a .venv se requirements.txt mudou."""
    root = resolve_plugin_root()
    data_dir = resolve_plugin_data_dir()
    upd = run_auto_update_sync(plugin_root=root, data_dir=data_dir, force=force)
    venv_res = sync_venv_blocking(plugin_root=root, data_dir=data_dir)
    return {"update": upd, "venv": venv_res}


def bootstrap_managed_venv() -> dict[str, Any]:
    """Provisiona ou sincroniza $PLUGIN_DATA/.venv sob orquestração da camada service."""
    return sync_venv_blocking(plugin_root=resolve_plugin_root(), data_dir=resolve_plugin_data_dir())

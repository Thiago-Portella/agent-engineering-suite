# Role: service
"""Serviço puro de orquestração de telemetria MCP delegando I/O integralmente ao adaptador."""

from typing import Any

from suite.adapters.telemetry_sqlite_adapter import (
    migrate_legacy_jsonl,
    register_telemetry_plugin_bundle,
    scan_project_telemetry,
    verify_telemetry_server,
)


def telemetry_scan(project_dir: str = ".") -> dict[str, Any]:
    """Orquestra radiografia de telemetria no projeto alvo."""
    return scan_project_telemetry(project_dir)


def telemetry_migrate(project_dir: str = ".", purge_legacy: bool = False) -> dict[str, Any]:
    """Orquestra migração de arquivos .jsonl legados para logs/telemetry.db."""
    return migrate_legacy_jsonl(project_dir, purge_legacy=purge_legacy)


def telemetry_verify(
    project_dir: str = ".",
    server_rel: str = "mcp/telemetry_server/server.py",
) -> dict[str, Any]:
    """Orquestra validação do servidor MCP e integridade SQLite."""
    return verify_telemetry_server(project_dir, server_rel=server_rel)


def telemetry_register_plugin(
    name: str,
    display_name: str,
    server_path: str,
    description: str = "",
    base_plugins_dir: str | None = None,
) -> dict[str, Any]:
    """Orquestra empacotamento seguro de plugin local de telemetria."""
    return register_telemetry_plugin_bundle(
        name=name,
        display_name=display_name,
        server_path=server_path,
        description=description,
        base_plugins_dir=base_plugins_dir,
    )

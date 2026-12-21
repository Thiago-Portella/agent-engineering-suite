# Role: service
"""Serviço fino de coordenação IPC loopback para despacho de hooks sem import pesado no cliente."""

from __future__ import annotations

from typing import Any, Callable


def try_remote_hook_dispatch(
    event_name: str,
    payload: dict[str, Any],
    timeout_sec: float = 0.15,
) -> dict[str, Any] | None:
    """Tenta despachar evento via servidor MCP residente com fingerprint válido; cai em None se defasado."""
    from suite.adapters.hook_ipc_adapter import try_dispatch_via_ipc

    return try_dispatch_via_ipc(event_name, payload, timeout_sec=timeout_sec)


def start_mcp_hook_ipc_server(
    handler: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> Any:
    """Inicia listener IPC de hooks com import lazy de lifecycle_service quando handler for None."""
    from suite.adapters.hook_ipc_adapter import start_hook_ipc_server

    active_handler = handler
    if active_handler is None:
        from suite.services.lifecycle_service import dispatch_hook_event

        active_handler = dispatch_hook_event
    return start_hook_ipc_server(active_handler)


def stop_mcp_hook_ipc_server(server: Any) -> None:
    """Encerra de forma limpa o listener IPC de hooks iniciado pelo servidor MCP."""
    from suite.adapters.hook_ipc_adapter import stop_hook_ipc_server

    stop_hook_ipc_server(server)

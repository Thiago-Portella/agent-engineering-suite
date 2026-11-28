# Role: policy
"""Política pura de classificação dos 5 perfis universais de telemetria MCP e esquema SQLite."""

from typing import Any

REQUIRED_TABLES = (
    "telemetry_sessions",
    "telemetry_events",
    "telemetry_perf_samples",
    "telemetry_bug_snapshots",
    "telemetry_mcp_commands",
)

REQUIRED_INDEXES = (
    "idx_events_session_trace",
    "idx_events_session_cat",
    "idx_perf_session_tick",
    "idx_bugs_session_seq",
)


def classify_software_profile(signals: dict[str, bool]) -> dict[str, Any]:
    """Classifica os sinais do projeto em um dos 5 perfis universais de software."""
    if signals.get("has_realtime_or_game"):
        return {
            "id": "REALTIME_ENGINE",
            "name": "Perfil 1 — Motor em Tempo Real, Simulação ou Jogos Interativos",
            "ipc_recommendation": "Socket/UDP/Loopback sincronizado no início do tick com fila determinística",
            "diagnostics": ["FRAME_SPIKE", "INPUT_DROP", "STATE_DRIFT", "RESOURCE_STALL"],
        }
    if signals.get("has_desktop_gui"):
        return {
            "id": "DESKTOP_GUI",
            "name": "Perfil 2 — Aplicação Desktop Gráfica / Acessível",
            "ipc_recommendation": "Socket Local Loopback (127.0.0.1) despachando ações na UI thread com trace_id",
            "diagnostics": ["UI_THREAD_BLOCK", "DEAD_KEY", "FOCUS_DESYNC", "STATE_MUTATION_LEAK"],
        }
    if signals.get("has_web_frontend"):
        return {
            "id": "WEB_APP",
            "name": "Perfil 3 — Aplicação Web / Full-Stack Interativa",
            "ipc_recommendation": "WebSocket / HTTP Loopback com correlação de trace_id ponta a ponta",
            "diagnostics": ["HYDRATION_ERROR", "API_LATENCY_SPIKE", "STATE_DESYNC", "A11Y_TREE_MISMATCH"],
        }
    if signals.get("has_backend_api"):
        return {
            "id": "BACKEND_API",
            "name": "Perfil 4 — Backend, API, Workers ou Microsserviços",
            "ipc_recommendation": "Canal administrativo local autenticado ou Streamable HTTP Loopback",
            "diagnostics": ["SLOW_QUERY", "UNHANDLED_ERROR", "QUEUE_BACKPRESSURE", "SECRET_LEAK_GUARD"],
        }
    return {
        "id": "CLI_SERVICE",
        "name": "Perfil 5 — Ferramenta CLI, Biblioteca ou Automação em Lote",
        "ipc_recommendation": "Stdio / Socket Local com captura determinística de subcomandos e códigos de saída",
        "diagnostics": ["NON_ZERO_EXIT", "SUBPROCESS_TIMEOUT", "IO_BOTTLENECK", "SCHEMA_DRIFT"],
    }

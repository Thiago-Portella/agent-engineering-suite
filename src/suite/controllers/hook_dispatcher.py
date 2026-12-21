#!/usr/bin/env python3
# Role: controller
"""Controlador fino único para todos os eventos de hooks.json."""

import json
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[2]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite.policies.hook_response_policy import sanitize_hook_response
from suite.services.hook_ipc_service import try_remote_hook_dispatch


def dispatch_hook_event(event_name: str, payload: dict) -> dict:
    """Importa lifecycle_service sob demanda somente no fallback local (zero cold-start no caminho IPC)."""
    from suite.services.lifecycle_service import dispatch_hook_event as local_dispatch

    return local_dispatch(event_name, payload)


def _record_hook_warning(event_name: str, payload: dict, warning_text: str) -> dict:
    """Persiste aviso fail-open via serviço JIT sem cold-start no caminho feliz e devolve payload protojson."""
    from suite.policies.hook_response_policy import INJECT_STEP_EVENTS, build_hook_warning_response

    ev = str(event_name or "").strip().lower()
    conv_id = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
    should_enqueue = ev not in INJECT_STEP_EVENTS and bool(conv_id)
    try:
        from suite.services.jit_memory_service import record_hook_warning_context

        record_hook_warning_context(conv_id, warning_text, enqueue=should_enqueue)
    except Exception as exc:
        sys.stderr.write(f"[hook_dispatcher] Falha ao registrar aviso fail-open: {exc}\n")
    return build_hook_warning_response(ev, warning_text)


class _MalformedStdinPayloadError(ValueError):
    """Sinaliza JSON malformado ou payload não-dict recebido via stdin."""


def _read_stdin_payload() -> dict:
    if sys.stdin.isatty():
        return {}
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise _MalformedStdinPayloadError(f"JSON inválido no stdin: {exc}") from exc
    if not isinstance(parsed, dict):
        raise _MalformedStdinPayloadError(
            f"Payload JSON do stdin deve ser objeto (dict), recebido {type(parsed).__name__}"
        )
    return parsed


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")

    args = list(sys.argv[1:] if argv is None else argv)
    event_name = args[0].strip().lower() if args else ""

    if not event_name:
        sys.stdout.write(json.dumps(sanitize_hook_response("", {}), ensure_ascii=True))
        return 0

    payload: dict = {}
    try:
        payload = _read_stdin_payload()
        remote = try_remote_hook_dispatch(event_name, payload)
        if isinstance(remote, dict):
            sys.stdout.write(json.dumps(sanitize_hook_response(event_name, remote), ensure_ascii=True))
            sys.stdout.flush()
            return 0
        result = sanitize_hook_response(event_name, dispatch_hook_event(event_name, payload))
    except _MalformedStdinPayloadError as exc:
        sys.stderr.write(f"[hook_dispatcher] {exc}\n")
        warning_text = f"[SUITE-HOOK-WARNING] Hook '{event_name}': {str(exc)[:220]}"
        result = _record_hook_warning(event_name, payload, warning_text)
    except Exception as exc:
        sys.stderr.write(f"[hook_dispatcher] Erro inesperado em {event_name}: {exc}\n")
        warning_text = (
            f"[SUITE-HOOK-WARNING] Falha interna no hook '{event_name}': {type(exc).__name__}: {str(exc)[:220]}"
        )
        result = _record_hook_warning(event_name, payload, warning_text)

    sys.stdout.write(json.dumps(sanitize_hook_response(event_name, result), ensure_ascii=True))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
# Role: controller
"""Controlador fino único para todos os eventos de hooks.json."""

import json
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[2]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite.services.hook_ipc_service import try_remote_hook_dispatch


def dispatch_hook_event(event_name: str, payload: dict) -> dict:
    """Importa lifecycle_service sob demanda somente no fallback local (zero cold-start no caminho IPC)."""
    from suite.services.lifecycle_service import dispatch_hook_event as local_dispatch

    return local_dispatch(event_name, payload)


def _read_stdin_payload() -> dict:
    if sys.stdin.isatty():
        return {}
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError as exc:
        sys.stderr.write(f"[hook_dispatcher] JSON inválido no stdin: {exc}\n")
        return {}


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")

    args = list(sys.argv[1:] if argv is None else argv)
    event_name = args[0].strip().lower() if args else ""
    default_out = {} if event_name in {"session-start", "pre-invocation", "post-tool"} else {"decision": "allow"}

    if not event_name:
        sys.stdout.write(json.dumps(default_out, ensure_ascii=True))
        return 0

    try:
        payload = _read_stdin_payload()
        remote = try_remote_hook_dispatch(event_name, payload)
        if isinstance(remote, dict):
            sys.stdout.write(json.dumps(remote, ensure_ascii=True))
            sys.stdout.flush()
            return 0
        result = dispatch_hook_event(event_name, payload)
    except Exception as exc:
        sys.stderr.write(f"[hook_dispatcher] Erro inesperado em {event_name}: {exc}\n")
        result = default_out

    sys.stdout.write(json.dumps(result, ensure_ascii=True))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

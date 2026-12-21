# Role: adapter
"""Servidor TCP loopback autenticado e cliente fino para despacho de hooks sem cold-start."""

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path
from typing import Any, Callable

from suite.adapters.plugin_data_paths import resolve_plugin_data_dir

_MAX_LINE_BYTES = 4 * 1024 * 1024
_SERVER_SOCKET_TIMEOUT_SEC = 2.0
_MAX_CONCURRENT_CONNS = 16
_IPC_FP_CHECK_TTL_S = 3.0
_DEFAULT_COMPUTE_FP: Any = None
_SERVER_CLASSES: tuple[type[Any], type[Any]] | None = None


def _log_ipc(component: str, message: str) -> None:
    """Importa append_diagnostic_log sob demanda apenas em ramos de erro ou no servidor."""
    from suite.adapters.plugin_data_paths import append_diagnostic_log

    append_diagnostic_log(component, message)


def _get_default_compute_fp() -> Any:
    global _DEFAULT_COMPUTE_FP
    if _DEFAULT_COMPUTE_FP is None:
        from suite.adapters import hook_ipc_fingerprint_adapter

        _DEFAULT_COMPUTE_FP = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint
    return _DEFAULT_COMPUTE_FP


def hook_ipc_descriptor_path() -> Path:
    """Retorna o caminho do descritor JSON do listener IPC de hooks em $PLUGIN_DATA."""
    return resolve_plugin_data_dir() / "hook_ipc.json"


def _is_server_fingerprint_fresh(srv: Any) -> bool:
    """Valida fingerprint do servidor com cache TTL curto (sem cache se monkeypatchado)."""
    from suite.adapters import hook_ipc_fingerprint_adapter

    if hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint is not _get_default_compute_fp():
        return hook_ipc_fingerprint_adapter.is_ipc_descriptor_fresh(srv.boot_fingerprint)
    now = time.monotonic()
    with srv._fp_lock:
        last_mono = srv._last_fp_check_mono
        if last_mono is not None and srv._last_fp_fresh and (now - last_mono) < _IPC_FP_CHECK_TTL_S:
            return True
    fresh = hook_ipc_fingerprint_adapter.is_ipc_descriptor_fresh(srv.boot_fingerprint)
    with srv._fp_lock:
        srv._last_fp_check_mono = now
        srv._last_fp_fresh = fresh
    return fresh


def _ensure_server_classes() -> tuple[type[Any], type[Any]]:
    """Constroi sob demanda classes do servidor TCP para evitar socketserver/threading/hmac no cliente."""
    global _SERVER_CLASSES
    if _SERVER_CLASSES is not None:
        return _SERVER_CLASSES

    import hmac
    import socketserver
    import threading

    class _HookIpcTcpServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

        def __init__(
            self,
            handler: Callable[[str, dict[str, Any]], dict[str, Any]],
            token: str,
            descriptor_path: Path,
            pid: int,
            boot_fingerprint: dict[str, Any],
        ) -> None:
            self.hook_handler = handler
            self.auth_token = token
            self.descriptor_path = descriptor_path
            self.owner_pid = pid
            self.boot_fingerprint = dict(boot_fingerprint)
            self.stopped = False
            self._stop_lock = threading.Lock()
            self._fp_lock = threading.Lock()
            self._last_fp_check_mono: float | None = None
            self._last_fp_fresh: bool = False
            self._conn_sem = threading.BoundedSemaphore(_MAX_CONCURRENT_CONNS)
            self._thread: threading.Thread | None = None
            super().__init__(("127.0.0.1", 0), _HookIpcRequestHandler)

    class _HookIpcRequestHandler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            srv = self.server
            if not isinstance(srv, _HookIpcTcpServer):
                self._send_json({"ipc_ok": False, "error": "invalid_request"})
                return
            if not srv._conn_sem.acquire(blocking=False):
                self._send_json({"ipc_ok": False, "error": "too_busy"})
                return
            try:
                self._dispatch_request(srv)
            finally:
                srv._conn_sem.release()

        def _dispatch_request(self, srv: _HookIpcTcpServer) -> None:
            self.connection.settimeout(_SERVER_SOCKET_TIMEOUT_SEC)
            try:
                raw = self.rfile.readline(_MAX_LINE_BYTES + 1)
            except OSError as exc:
                _log_ipc("hook_ipc_server", f"Leitura interrompida: {exc}")
                return
            if not raw or len(raw) > _MAX_LINE_BYTES or not raw.endswith(b"\n"):
                self._send_json({"ipc_ok": False, "error": "invalid_request"})
                return
            try:
                req = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json({"ipc_ok": False, "error": "invalid_json"})
                return
            if not isinstance(req, dict):
                self._send_json({"ipc_ok": False, "error": "invalid_request"})
                return
            if not hmac.compare_digest(str(req.get("token") or ""), srv.auth_token):
                self._send_json({"ipc_ok": False, "error": "unauthorized"})
                return
            if not _is_server_fingerprint_fresh(srv):
                _log_ipc("hook_ipc_server", "Servidor IPC defasado em relação ao código em disco; encerrando.")
                self._send_json({"ipc_ok": False, "error": "stale_server"})
                threading.Thread(target=stop_hook_ipc_server, args=(srv,), daemon=True).start()
                return
            event_name = str(req.get("event") or "")
            payload = req["payload"] if isinstance(req.get("payload"), dict) else {}
            try:
                result = srv.hook_handler(event_name, payload)
            except Exception as exc:
                self._send_json({"ipc_ok": False, "error": str(exc)})
                return
            if not isinstance(result, dict):
                self._send_json({"ipc_ok": False, "error": "invalid_result"})
                return
            self._send_json({"ipc_ok": True, "result": result})

        def _send_json(self, body: dict[str, Any]) -> None:
            try:
                self.wfile.write((json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()
            except OSError as exc:
                _log_ipc("hook_ipc_server", f"Envio interrompido: {exc}")

    _SERVER_CLASSES = (_HookIpcTcpServer, _HookIpcRequestHandler)
    globals()["_HookIpcTcpServer"] = _HookIpcTcpServer
    globals()["_HookIpcRequestHandler"] = _HookIpcRequestHandler
    return _SERVER_CLASSES


def __getattr__(name: str) -> Any:
    """Expõe classes do servidor via PEP 562 sem importá-las no caminho cliente."""
    if name == "_HookIpcTcpServer":
        return _ensure_server_classes()[0]
    if name == "_HookIpcRequestHandler":
        return _ensure_server_classes()[1]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _remove_descriptor_if_owned(desc_path: Path, expected_pid: int, expected_token: str) -> None:
    import hmac

    try:
        if not desc_path.is_file():
            return
        data = json.loads(desc_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        raw_pid = data.get("pid")
        pid_ok = isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid == expected_pid
        if pid_ok and hmac.compare_digest(str(data.get("token", "")), expected_token):
            desc_path.unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        _log_ipc("hook_ipc_server", f"Cleanup de descritor ignorado: {exc}")


def _write_private_descriptor_atomic(desc_path: Path, descriptor_text: str) -> None:
    """Grava hook_ipc.json via arquivo temporário 0o600 criado antes de escrever o token."""
    import secrets

    desc_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = desc_path.parent / f".hook_ipc.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd: int | None = None
    try:
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        raw_fd, fd = fd, None
        with os.fdopen(raw_fd, "wb") as handle:
            handle.write(descriptor_text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(desc_path))
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError as close_exc:
                _log_ipc("hook_ipc_server", f"Fechamento de fd ignorado: {close_exc}")
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            _log_ipc("hook_ipc_server", f"Limpeza de temp IPC ignorada: {unlink_exc}")
        raise


def start_hook_ipc_server(handler: Callable[[str, dict[str, Any]], dict[str, Any]]) -> Any:
    """Inicia listener loopback autenticado em thread daemon e grava hook_ipc.json com fingerprint."""
    import atexit
    import secrets
    import threading
    from suite.adapters import hook_ipc_fingerprint_adapter

    _get_default_compute_fp()
    server_cls, _ = _ensure_server_classes()
    token, pid, desc_path = secrets.token_hex(32), os.getpid(), hook_ipc_descriptor_path()
    boot_fp = hook_ipc_fingerprint_adapter.compute_suite_code_fingerprint()
    server = server_cls(handler, token, desc_path, pid, boot_fp)
    port = int(server.server_address[1])
    descriptor = {**boot_fp, "port": port, "token": token, "pid": pid}
    try:
        _write_private_descriptor_atomic(desc_path, json.dumps(descriptor, ensure_ascii=False))
    except Exception:
        try:
            server.server_close()
        except OSError as close_exc:
            _log_ipc("hook_ipc_server", f"Fechamento de socket IPC após erro de descritor: {close_exc}")
        raise
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    server._thread = thread
    thread.start()
    atexit.register(stop_hook_ipc_server, server)
    return server


def stop_hook_ipc_server(server: Any) -> None:
    """Encerra listener TCP e remove hook_ipc.json somente se ainda pertencer a este PID e token."""
    if _SERVER_CLASSES is None or not isinstance(server, _SERVER_CLASSES[0]):
        return
    with server._stop_lock:
        if server.stopped:
            return
        server.stopped = True
    try:
        server.shutdown()
    except OSError as exc:
        _log_ipc("hook_ipc_server", f"Shutdown IPC com erro: {exc}")
    finally:
        try:
            server.server_close()
        except OSError as exc:
            _log_ipc("hook_ipc_server", f"Fechamento de socket IPC com erro: {exc}")
        if server._thread is not None and server._thread.is_alive():
            server._thread.join(timeout=1.0)
        _remove_descriptor_if_owned(server.descriptor_path, server.owner_pid, server.auth_token)


def _read_ipc_descriptor() -> dict[str, Any] | None:
    desc_path = hook_ipc_descriptor_path()
    if not desc_path.is_file():
        return None
    try:
        meta = json.loads(desc_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _log_ipc("hook_ipc_client", f"Descritor IPC ilegível: {exc}")
        return None
    if not isinstance(meta, dict):
        return None
    raw_port, token = meta.get("port"), str(meta.get("token") or "").strip()
    if not isinstance(raw_port, int) or isinstance(raw_port, bool) or not (1 <= raw_port <= 65535) or not token:
        return None
    return meta


def try_dispatch_via_ipc(
    event_name: str, payload: dict[str, Any], timeout_sec: float = 0.15
) -> dict[str, Any] | None:
    """Envia evento de hook ao listener IPC atualizado; retorna None em falha ou descritor defasado."""
    desc = _read_ipc_descriptor()
    if desc is None:
        return None
    from suite.adapters.hook_ipc_fingerprint_adapter import is_ipc_descriptor_fresh

    if not is_ipc_descriptor_fresh(desc):
        _log_ipc("hook_ipc_client", "Descritor IPC defasado ou de outra árvore; ativando fallback local.")
        return None
    port, token = int(desc["port"]), str(desc["token"]).strip()
    req_bytes = (
        json.dumps({"token": token, "event": event_name, "payload": payload}, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout_sec) as sock:
            sock.settimeout(max(timeout_sec, 5.0))
            sock.sendall(req_bytes)
            chunks: list[bytes] = []
            total, found_newline = 0, False
            while total < _MAX_LINE_BYTES:
                part = sock.recv(min(65536, _MAX_LINE_BYTES - total))
                if not part:
                    break
                chunks.append(part)
                total += len(part)
                if b"\n" in part:
                    found_newline = True
                    break
        if not found_newline:
            return None
        raw_payload = b"".join(chunks)
        nl_idx = raw_payload.find(b"\n")
        if nl_idx < 0 or nl_idx + 1 > _MAX_LINE_BYTES:
            return None
        raw_line = raw_payload[:nl_idx].strip()
        resp = json.loads(raw_line.decode("utf-8")) if raw_line else None
        if isinstance(resp, dict) and resp.get("ipc_ok") is True and isinstance(resp.get("result"), dict):
            return resp["result"]
        return None
    except (OSError, TimeoutError, ValueError, UnicodeDecodeError) as exc:
        _log_ipc("hook_ipc_client", f"Fallback local ativado para '{event_name}': {exc}")
        return None

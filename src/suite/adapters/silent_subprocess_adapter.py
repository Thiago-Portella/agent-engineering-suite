# Role: adapter
"""
Adaptador centralizado de subprocessos silenciosos multiplataforma:
aplica CREATE_NO_WINDOW + STARTUPINFO(SW_HIDE) em 100% das chamadas no Windows,
jamais usa a flag conflitante de processo destacado, prefere interpretador sem console
para tarefas de fundo e descarta atalhos falsos da loja do sistema.
"""

import os
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

SubprocessTimeoutError = subprocess.TimeoutExpired


def is_windowsapps_stub_path(raw_path: str | Path) -> bool:
    """Retorna True se o caminho aponta para os atalhos vazios WindowsApps da Microsoft Store."""
    norm = str(raw_path or "").replace("/", "\\").lower()
    return "\\microsoft\\windowsapps\\" in norm or norm.endswith("\\windowsapps\\python.exe") or norm.endswith("\\windowsapps\\python3.exe")


@lru_cache(maxsize=4)
def resolve_real_python_executable(prefer_windowless: bool = False) -> str:
    """Resolve um executável Python válido ignorando atalhos WindowsApps."""
    candidates: list[Path] = []
    if sys.executable and not is_windowsapps_stub_path(sys.executable):
        cur = Path(sys.executable)
        if prefer_windowless and os.name == "nt":
            pyw = cur.with_name("pythonw.exe")
            if pyw.is_file():
                candidates.append(pyw)
        candidates.append(cur)

    for cmd_name in ("python3", "python"):
        found = shutil.which(cmd_name)
        if found and not is_windowsapps_stub_path(found):
            p = Path(found)
            if prefer_windowless and os.name == "nt":
                pyw = p.with_name("pythonw.exe")
                if pyw.is_file():
                    candidates.append(pyw)
            candidates.append(p)

    if os.name == "nt":
        for root_dir in sorted(Path("C:/").glob("Python*"), reverse=True):
            exe = root_dir / ("pythonw.exe" if prefer_windowless else "python.exe")
            if exe.is_file():
                candidates.append(exe)
            fallback_exe = root_dir / "python.exe"
            if fallback_exe.is_file():
                candidates.append(fallback_exe)

    for cand in candidates:
        if cand.is_file() and not is_windowsapps_stub_path(cand):
            return str(cand)
    return sys.executable or "python3"


def _win32_silent_kwargs() -> dict[str, Any]:
    if os.name != "nt":
        return {}
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
    startup.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    return {"creationflags": create_no_window, "startupinfo": startup}


def run_silent(
    argv: list[str],
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float | None = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Executa um subprocesso síncrono garantidamente invisível (zero janela de console)."""
    kwargs: dict[str, Any] = {
        "check": False,
        "shell": False,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        **_win32_silent_kwargs(),
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if env is not None:
        kwargs["env"] = env
    if input_text is not None:
        kwargs["input"] = input_text
    try:
        return subprocess.run(argv, **kwargs)
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            args=argv,
            returncode=124,
            stdout=str(exc.stdout or ""),
            stderr=f"Timeout após {timeout}s",
        )


def run_silent_bytes(
    argv: list[str],
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    timeout: float | None = 30.0,
) -> subprocess.CompletedProcess[bytes]:
    """Executa subprocesso silencioso em modo binário (text=False, zero janela de console)."""
    kwargs: dict[str, Any] = {
        "check": False,
        "shell": False,
        "capture_output": True,
        "text": False,
        "timeout": timeout,
        **_win32_silent_kwargs(),
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if env is not None:
        kwargs["env"] = env
    if input_bytes is not None:
        kwargs["input"] = input_bytes
    try:
        return subprocess.run(argv, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raw_out = exc.stdout if isinstance(exc.stdout, bytes) else b""
        return subprocess.CompletedProcess(
            args=argv,
            returncode=124,
            stdout=raw_out,
            stderr=f"Timeout após {timeout}s".encode("utf-8"),
        )


def spawn_silent_background(argv: list[str], cwd: str | Path | None = None) -> bool:
    """Inicia processo assíncrono em segundo plano sem abrir ou piscar janela no Windows."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "shell": False,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)

    if os.name == "nt":
        base_win = _win32_silent_kwargs()
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        try_flags = [
            base_win["creationflags"] | breakaway | new_group,
            base_win["creationflags"] | new_group,
        ]
        for flg in try_flags:
            try:
                subprocess.Popen(argv, creationflags=flg, startupinfo=base_win["startupinfo"], **kwargs)
                return True
            except OSError as exc:
                last_err = exc
        raise OSError(f"Não foi possível iniciar processo silencioso em background: {last_err}")

    kwargs["start_new_session"] = True
    subprocess.Popen(argv, **kwargs)
    return True

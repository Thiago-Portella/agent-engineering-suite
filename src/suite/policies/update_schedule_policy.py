# Role: policy
"""Políticas puras de janela de 24h para auto-update e hash de requirements.txt."""

import hashlib

UPDATE_INTERVAL_SECONDS = 86_400.0


def is_update_due(last_check_ts: float, now_ts: float, interval_sec: float = UPDATE_INTERVAL_SECONDS) -> bool:
    """Retorna True quando nunca houve checagem (<= 0) ou quando o intervalo expirou."""
    if last_check_ts <= 0.0:
        return True
    return (now_ts - last_check_ts) >= interval_sec


def compute_requirements_digest(requirements_text: str) -> str:
    """Calcula SHA-256 canônico ignorando linhas vazias e comentários."""
    normalized_lines: list[str] = []
    for raw in requirements_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        normalized_lines.append(line)
    payload = "\n".join(normalized_lines).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()

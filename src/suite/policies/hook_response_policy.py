# Role: policy
"""Política pura de sanitização estrita protojson para as respostas dos 5 hooks do Antigravity."""

from __future__ import annotations

from typing import Any

INJECT_STEP_EVENTS: frozenset[str] = frozenset({"session-start", "pre-invocation"})

_DEFAULT_PRE_TOOL_DENY_REASON = "Bloqueado pelo hook PreToolUse."
_DEFAULT_STOP_CONTINUE_REASON = "Encerramento bloqueado pelo Stop Gate."


def _normalize_event_name(event_name: Any) -> str:
    return str(event_name or "").strip().lower()


def extract_injected_messages(response: Any) -> list[str]:
    """Extrai textos não-vazios de injectSteps[*].systemMessage.systemMessage ignorando itens inválidos."""
    if not isinstance(response, dict):
        return []
    steps = response.get("injectSteps")
    if not isinstance(steps, list):
        return []
    messages: list[str] = []
    for item in steps:
        if not isinstance(item, dict):
            continue
        sys_msg = item.get("systemMessage")
        if not isinstance(sys_msg, dict):
            continue
        raw_text = sys_msg.get("systemMessage")
        if not isinstance(raw_text, str):
            continue
        cleaned = raw_text.strip()
        if cleaned:
            messages.append(cleaned)
    return messages


def build_inject_steps_response(*messages: str) -> dict[str, Any]:
    """Constrói resposta protojson válida com um único step systemMessage deduplicado ou {}."""
    cleaned_items: list[str] = []
    for msg in messages:
        if not isinstance(msg, str):
            continue
        cleaned = msg.strip()
        if cleaned:
            cleaned_items.append(cleaned)
    parts = list(dict.fromkeys(cleaned_items))
    if not parts:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": "\n\n".join(parts)}}]}


def merge_inject_steps(base_response: Any, *extra_messages: str) -> dict[str, Any]:
    """Combina mensagens válidas de base_response com mensagens extras sem vazar outras chaves."""
    existing = extract_injected_messages(base_response)
    return build_inject_steps_response(*existing, *extra_messages)


def sanitize_hook_response(event_name: str, response: Any) -> dict[str, Any]:
    """Garante conformidade protojson estrita para cada um dos 5 eventos de hook do Antigravity."""
    ev = _normalize_event_name(event_name)
    raw = response if isinstance(response, dict) else {}

    if ev in INJECT_STEP_EVENTS:
        return build_inject_steps_response(*extract_injected_messages(raw))

    if ev == "pre-tool":
        if str(raw.get("decision") or "").strip().lower() == "deny":
            reason = str(raw.get("reason") or "").strip() or _DEFAULT_PRE_TOOL_DENY_REASON
            return {"decision": "deny", "reason": reason}
        return {"decision": "allow"}

    if ev == "post-tool":
        return {}

    if ev == "stop":
        if str(raw.get("decision") or "").strip().lower() == "continue":
            reason = str(raw.get("reason") or "").strip() or _DEFAULT_STOP_CONTINUE_REASON
            return {"decision": "continue", "reason": reason}
        return {"decision": "allow"}

    return {"decision": "allow"}


def build_hook_warning_response(event_name: str, warning_text: str) -> dict[str, Any]:
    """Constrói resposta fail-open estritamente compatível com protojson para avisos internos de hook."""
    ev = _normalize_event_name(event_name)
    if ev in INJECT_STEP_EVENTS:
        return build_inject_steps_response(warning_text)
    if ev == "post-tool":
        return {}
    return {"decision": "allow"}


__all__ = [
    "INJECT_STEP_EVENTS",
    "build_hook_warning_response",
    "build_inject_steps_response",
    "extract_injected_messages",
    "merge_inject_steps",
    "sanitize_hook_response",
]

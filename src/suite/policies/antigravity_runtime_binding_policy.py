# Role: policy
"""Política pura de parsing e validação para binding autoritativo via logs do runtime Antigravity."""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from typing import Any

from suite.policies.agent_gate_policy import GENERIC_SPAWN_ROLES, TOP_LEVEL_AGENT_ROLES, normalize_agent_role

_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{3,63}", re.ASCII)
_ROLE_RE = re.compile(r"[a-z][a-z0-9_-]{1,63}", re.ASCII)
_WIN_DRIVE_RE = re.compile(r"[A-Za-z]:", re.ASCII)
_VALID_TRANSCRIPT_NAMES = frozenset({"transcript.jsonl", "transcript_full.jsonl"})
_WORKFLOW_AGENT_LINE_RE = re.compile(
    r"^\s*-\s+\[agent:([A-Za-z0-9_-]{2,64})\]\s+[^:\r\n]{1,160}:\s+"
    r"[a-z][a-z0-9_-]{1,24}\s+\(([A-Za-z0-9_-]{4,64})\)(?:\s*[:\r\n]|$)"
)
_SUBAGENT_CREATED_MARKER = "Created the following subagent:"
_CONV_ID_JSON_RE = re.compile(r'"conversationId"\s*:\s*"([A-Za-z0-9][A-Za-z0-9_-]{3,63})"')
_PRIMARY_ROLE_ARG_KEYS = ("TypeName", "typeName", "type_name")

def is_safe_session_id(raw: Any) -> bool:
    """Valida se raw é um identificador de sessão ASCII seguro contra traversal e injeção."""
    return isinstance(raw, str) and bool(_SESSION_ID_RE.fullmatch(raw.strip()))

def is_bindable_specific_role(raw: Any) -> bool:
    """Retorna True apenas para papéis específicos vinculáveis (exclui genéricos e de topo)."""
    if not isinstance(raw, str):
        return False
    role = normalize_agent_role(raw)
    return bool(_ROLE_RE.fullmatch(role)) and role not in GENERIC_SPAWN_ROLES and role not in TOP_LEVEL_AGENT_ROLES


def is_bindable_subagent_role(raw: Any, *, allow_sub_orchestrator: bool = False) -> bool:
    """Retorna True para papéis específicos vinculáveis, liberando 'orchestrator' quando allow_sub_orchestrator=True."""
    if is_bindable_specific_role(raw):
        return True
    return bool(allow_sub_orchestrator and isinstance(raw, str) and normalize_agent_role(raw) == "orchestrator")

def extract_brain_dir_and_conv_from_transcript_path(transcript_path: str) -> tuple[str, str] | None:
    """Extrai (brain_dir, conv_id) de um transcriptPath estruturalmente seguro."""
    if not isinstance(transcript_path, str):
        return None
    raw = transcript_path.strip()
    if not raw or any(ch in raw for ch in "\x00\r\n"):
        return None
    norm_raw = raw.replace("\\", "/")
    if norm_raw.startswith("//") or not (norm := norm_raw.rstrip("/")):
        return None
    raw_parts = norm.split("/")
    if any(seg.strip() in {".", ".."} for seg in raw_parts):
        return None
    is_posix = norm.startswith("/")
    body = raw_parts[1:] if is_posix else raw_parts
    if "" in body or len(body) < 5:
        return None
    conv_id, sysgen, logs_seg, fname = body[-4:]
    if sysgen != ".system_generated" or logs_seg != "logs" or fname not in _VALID_TRANSCRIPT_NAMES:
        return None
    if conv_id != conv_id.strip() or not is_safe_session_id(conv_id):
        return None
    prefix = body[:-4]
    if is_posix:
        return None if any(":" in s for s in prefix) else ("/" + "/".join(prefix), conv_id)
    if _WIN_DRIVE_RE.fullmatch(prefix[0]):
        return None if len(prefix) < 2 or any(":" in s for s in prefix[1:]) else ("/".join(prefix), conv_id)
    return None if any(":" in s for s in prefix) else ("/".join(prefix), conv_id)

def parse_workflow_task_log_for_child(
    log_text: str, child_conv_id: str, *, allow_sub_orchestrator: bool = False
) -> str:
    """Extrai o papel autoritativo de child_conv_id do cabeçalho de progresso de task-*.log."""
    if not isinstance(log_text, str) or not log_text or not is_safe_session_id(child_conv_id):
        return ""
    target_lower = child_conv_id.strip().lower()
    for line in log_text.splitlines():
        if line.strip().startswith("Output:"):
            break
        match = _WORKFLOW_AGENT_LINE_RE.match(line.rstrip())
        if match is not None and match.group(2).lower() == target_lower and is_bindable_subagent_role(
            match.group(1), allow_sub_orchestrator=allow_sub_orchestrator
        ):
            return normalize_agent_role(match.group(1))
    return ""

def _unquote_scalar_arg(value: Any) -> str:
    """Desescapa uma única camada de string JSON-quoted (usada em transcript.jsonl compacto)."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        decoded: Any = None
        try:
            decoded = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            decoded = text
        return decoded.strip() if isinstance(decoded, str) else ""
    return text

def _extract_invoke_role_from_args(args: Any, *, allow_sub_orchestrator: bool = False) -> str:
    if not isinstance(args, dict):
        return ""
    for key in _PRIMARY_ROLE_ARG_KEYS:
        if cand := _unquote_scalar_arg(args.get(key)):
            return normalize_agent_role(cand) if is_bindable_subagent_role(cand, allow_sub_orchestrator=allow_sub_orchestrator) else ""
    if cand := _unquote_scalar_arg(args.get("name")):
        return normalize_agent_role(cand) if is_bindable_subagent_role(cand, allow_sub_orchestrator=allow_sub_orchestrator) else ""
    return ""

def _parse_planner_calls(raw_calls: Any, *, allow_sub_orchestrator: bool = False) -> list[tuple[str, str]]:
    if not isinstance(raw_calls, list):
        return []
    calls: list[tuple[str, str]] = []
    for tc in raw_calls:
        if not isinstance(tc, dict):
            calls.append(("", ""))
            continue
        tname = str(tc.get("name") or "").strip().lower()
        calls.append((
            tname,
            _extract_invoke_role_from_args(tc.get("args"), allow_sub_orchestrator=allow_sub_orchestrator)
            if tname == "invoke_subagent"
            else "",
        ))
    return calls

def _extract_created_subagent_id(content: str) -> str:
    if (marker_idx := content.find(_SUBAGENT_CREATED_MARKER)) < 0:
        return ""
    tail = content[marker_idx + len(_SUBAGENT_CREATED_MARKER) :]
    if (brace_idx := tail.find("{")) >= 0:
        parsed: Any = None
        try:
            parsed, _ = json.JSONDecoder().raw_decode(tail, brace_idx)
            decoded_ok = True
        except (json.JSONDecodeError, ValueError):
            decoded_ok = False
        if decoded_ok:
            if isinstance(parsed, dict):
                raw_cid = parsed.get("conversationId") or parsed.get("conversation_id")
                return raw_cid.strip() if is_safe_session_id(raw_cid) else ""
            return ""
    match = _CONV_ID_JSON_RE.search(tail)
    return match.group(1).strip() if match is not None and is_safe_session_id(match.group(1)) else ""

def parse_parent_transcript_invoke_bindings(
    transcript_text: str, *, target_step_idx: int | None = None, allow_sub_orchestrator: bool = False
) -> dict[str, str]:
    """Correlaciona pares PLANNER_RESPONSE <-> GENERIC no transcript.jsonl do pai."""
    if not isinstance(transcript_text, str) or not transcript_text:
        return {}
    if target_step_idx is not None and type(target_step_idx) is not int:
        return {}
    planner_by_step: dict[int, list[tuple[str, str]]] = {}
    generic_events: list[tuple[int, str]] = []
    for raw_line in transcript_text.splitlines():
        if not (line := raw_line.strip()):
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            obj = None
        if not isinstance(obj, dict):
            continue
        step_index = obj.get("step_index") if "step_index" in obj else obj.get("stepIndex")
        if type(step_index) is not int or step_index < 0:
            continue
        rec_type = obj.get("type")
        if rec_type == "PLANNER_RESPONSE":
            raw_calls = obj.get("tool_calls") if "tool_calls" in obj else obj.get("toolCalls")
            planner_by_step[step_index] = _parse_planner_calls(raw_calls, allow_sub_orchestrator=allow_sub_orchestrator)
        elif rec_type == "GENERIC" and isinstance(content := obj.get("content"), str):
            if child_id := _extract_created_subagent_id(content):
                generic_events.append((step_index, child_id))
    planner_steps, bindings = sorted(planner_by_step), {}
    for step_index, child_id in sorted(generic_events, key=lambda item: item[0]):
        if (pos := bisect_left(planner_steps, step_index) - 1) < 0:
            continue
        planner_step = planner_steps[pos]
        calls = planner_by_step[planner_step]
        call_idx = step_index - planner_step - 1
        if not (0 <= call_idx < len(calls)):
            continue
        tool_name, role = calls[call_idx]
        if tool_name != "invoke_subagent" or not is_bindable_subagent_role(role, allow_sub_orchestrator=allow_sub_orchestrator):
            continue
        if target_step_idx is None or step_index == target_step_idx or planner_step == target_step_idx or abs(step_index - target_step_idx) <= len(calls):
            bindings[child_id] = role
    return bindings

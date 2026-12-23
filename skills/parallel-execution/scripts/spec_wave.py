# Role: controller
"""Workflow nativo run_workflow para execução paralela de specs disjuntas via Sub-Orchestrators.

Args: ``workspace`` (str), ``max_parallel_specs`` (int, default 2, max 3), ``specs`` (list[dict] com ``spec_id``
e opcionais ``branch``, ``worktree_path``, ``prompt``/``title``, ``depends_on_specs``, ``target_globs``/``target_paths``),
``completed_specs`` (list[str]), ``auto_worktree`` (bool, default True), ``check_db_deps`` (bool, default True).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any


def _bootstrap_suite_src() -> None:
    cands = [Path(__file__).resolve().parents[3] / "src"] if "__file__" in globals() else []
    cands.extend(Path(r) / "src" for r in (os.environ.get("SUITE_PLUGIN_ROOT"), os.environ.get("CLAUDE_PLUGIN_ROOT")) if r)
    cands.append(Path.home() / ".gemini" / "config" / "plugins" / "agent-engineering-suite" / "src")
    cands.extend(Path(str(ws)) / "src" for ws in (globals().get("WORKSPACES") or ()) if ws)
    for cand in (*cands, Path.cwd() / "src"):
        if (cand / "suite" / "policies" / "spec_wave_policy.py").is_file():
            resolved = str(cand.resolve())
            if resolved not in sys.path:
                sys.path.insert(0, resolved)
            break


_bootstrap_suite_src()
from suite.policies.spec_wave_policy import DEFAULT_MAX_PARALLEL_SPECS, validate_spec_wave_plan

_SUCCESS_STATUSES: frozenset[str] = frozenset({"ok", "completed"})
_CTRL_BREAKS: frozenset[str] = frozenset({"\u0085", "\u2028", "\u2029"})

SPEC_WAVE_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "completed", "failed", "blocked"]},
        "spec_id": {"type": "string"}, "branch": {"type": "string"}, "worktree_path": {"type": "string"},
        "commit_sha": {"type": "string"}, "verified_ok": {"type": "boolean"}, "reviews_approved": {"type": "boolean"},
        "summary": {"type": "string"}, "modified_files": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "verified_ok", "reviews_approved", "summary"],
}


def _has_ctrl(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in _CTRL_BREAKS for ch in text)


def _normalize_output(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    raise TypeError(f"Retorno do agente/tool deve ser objeto JSON, recebido: {type(raw).__name__}")


def _parse_bool_arg(raw_args: dict[str, Any], key: str, default: bool) -> bool:
    raw = raw_args.get(key)
    if raw is None:
        return default
    if type(raw) is not bool:
        raise ValueError(f"args['{key}'] deve ser booleano.")
    return raw


def _build_worktree_session_id(spec_id: str, used: set[str]) -> str:
    base = f"spec-{spec_id.replace('.', '-')}"
    if len(base) <= 48 and base not in used:
        used.add(base)
        return base
    suffix = hashlib.sha256(spec_id.encode("utf-8")).hexdigest()[:8]
    candidate = f"{base[:39]}-{suffix}"
    used.add(candidate)
    return candidate


def _local_call_tool(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    ws = str(payload.get("workspace") or "").strip()
    if not ws or not Path(ws).is_dir():
        raise RuntimeError(f"Workspace inexistente para {tool_name}: {ws}")
    if tool_name == "project_query":
        from suite.services.project_db_service import project_query

        raw_limit = payload.get("limit")
        return project_query(ws, sql=str(payload.get("sql") or ""), limit=200 if raw_limit is None else raw_limit)
    if tool_name == "workspace_checkpoint":
        from suite.services.checkpoint_service import dispatch_checkpoint_tool

        return dispatch_checkpoint_tool(payload)
    raise RuntimeError(f"Tool local não suportada em spec_wave.py: {tool_name}")


def _validate_preprovisioned_wt(raw_wt: Any, spec_id: str, main_canon: str, used_canons: set[str]) -> str:
    if not isinstance(raw_wt, str) or _has_ctrl(raw_wt) or not (wt := raw_wt.strip()):
        raise ValueError(f"worktree_path pré-provisionado inválido para '{spec_id}'.")
    wt_p = Path(wt)
    if not wt_p.is_absolute():
        raise ValueError(f"worktree_path pré-provisionado deve ser absoluto para '{spec_id}': {wt}")
    if not wt_p.is_dir():
        raise ValueError(f"worktree_path pré-provisionado inexistente para '{spec_id}': {wt}")
    canon = os.path.normcase(os.path.realpath(wt))
    if canon == main_canon or canon in used_canons:
        raise ValueError(f"worktree_path pré-provisionado não-isolado/duplicado para '{spec_id}': {wt}")
    used_canons.add(canon)
    return wt


async def _call_tool_json(call_tool_fn: Any, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    raw = call_tool_fn(tool_name, payload)
    if inspect.isawaitable(raw):
        raw = await raw
    return _normalize_output(raw)


async def _query_db_rows(call_tool_fn: Any, workspace: str, sql: str, limit: int, label: str) -> list[Any]:
    try:
        res = await _call_tool_json(call_tool_fn, "project_query", {"workspace": workspace, "sql": sql, "limit": limit})
    except Exception as exc:
        raise RuntimeError(f"Falha ao ler {label} via project_query: {type(exc).__name__}: {exc}") from exc
    if res.get("ok") is not True or not isinstance(res.get("rows"), list):
        raise RuntimeError(f"project_query ({label}) falhou: {res.get('error') or res!r}")
    if res.get("truncated") is True:
        raise RuntimeError(f"project_query ({label}) retornou resultado truncado; recusa fail-closed.")
    return res["rows"]


async def _load_db_state(call_tool_fn: Any, workspace: str) -> tuple[set[str], dict[str, list[str]]]:
    db_completed: set[str] = set()
    db_deps: dict[str, list[str]] = {}
    for row in await _query_db_rows(call_tool_fn, workspace, "SELECT id FROM specs WHERE status = 'completed'", 500, "specs"):
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip():
            db_completed.add(row["id"].strip())
    for row in await _query_db_rows(call_tool_fn, workspace, "SELECT * FROM spec_dependencies", 1000, "spec_dependencies"):
        if not isinstance(row, dict):
            continue
        sid = str(row.get("spec_id") or "").strip()
        dep = str(row.get("depends_on_spec_id") or row.get("depends_on") or "").strip()
        if sid and dep and dep not in (deps_list := db_deps.setdefault(sid, [])):
            deps_list.append(dep)
    return db_completed, db_deps


def _build_sub_orchestrator_prompt(workspace: str, spec: dict[str, Any], worktree_path: str) -> str:
    spec_id, branch = spec["spec_id"], spec["branch"]
    objective = spec.get("prompt") or f"Executar integralmente a Spec `{spec_id}`."
    globs = spec.get("target_globs") or []
    parts = [
        f"Você é um Sub-Orchestrator dedicado à Spec `{spec_id}`.",
        f"Worktree isolado obrigatório: `{worktree_path}` (branch `{branch}`; repo principal: `{workspace}`).",
        f"Objetivo da spec:\n{objective}",
    ]
    if globs:
        parts.append(f"Escopo de arquivos/globs da spec: {json.dumps(globs, ensure_ascii=False)}")
    parts.extend([
        "Regras invioláveis:",
        f"1. Trabalhe EXCLUSIVAMENTE dentro de `{worktree_path}`; nunca edite arquivos fora desse worktree.",
        "2. Respeite max_depth=1: NUNCA invoque outro `orchestrator` nem execute `spec_wave.py`.",
        f"3. Execute TDD completo + `verify` completo (`verify_full_suite` / `bin/suite-cli verify`) + dupla revisão cega (`blind_review_gate.py`) + commit local na branch `{branch}`.",
        "4. NUNCA execute `git push` (a integração e merge ficam sob posse exclusiva do Chat de Topo).",
        "5. Retorne JSON estrito conforme SPEC_WAVE_RESULT_SCHEMA.",
    ])
    return "\n".join(parts)


_raw_args = globals().get("args")
_raw_args = _raw_args if isinstance(_raw_args, dict) else {}
_ws_list = globals().get("WORKSPACES")
_fallback_ws = _ws_list[0] if isinstance(_ws_list, list) and _ws_list else ""
_raw_ws = _raw_args.get("workspace") if _raw_args.get("workspace") is not None else _fallback_ws
if not isinstance(_raw_ws, str) or not _raw_ws.strip():
    raise ValueError("args['workspace'] é obrigatório para spec_wave.py.")
if _has_ctrl(_raw_ws):
    raise ValueError("args['workspace'] não pode conter quebras de linha ou caracteres de controle.")
_workspace = _raw_ws.strip()

_auto_worktree = _parse_bool_arg(_raw_args, "auto_worktree", True)
_check_db_deps = _parse_bool_arg(_raw_args, "check_db_deps", True)
_raw_completed = _raw_args.get("completed_specs")
if _raw_completed is None:
    _completed_set: set[str] = set()
elif isinstance(_raw_completed, (list, tuple, set, frozenset)) and all(isinstance(s, str) for s in _raw_completed):
    _completed_set = {s.strip() for s in _raw_completed if s.strip()}
else:
    raise ValueError("args['completed_specs'] deve ser uma lista de spec_ids.")

_call_tool_fn = globals().get("call_tool")
_effective_tool_fn = _call_tool_fn if callable(_call_tool_fn) else _local_call_tool
_db_deps: dict[str, list[str]] | None = None
if _check_db_deps:
    _db_completed, _loaded_deps = await _load_db_state(_effective_tool_fn, _workspace)
    _completed_set.update(_db_completed)
    _db_deps = _loaded_deps or None

_raw_max_parallel = _raw_args.get("max_parallel_specs")
_plan = validate_spec_wave_plan(
    _raw_args.get("specs"), max_parallel_specs=DEFAULT_MAX_PARALLEL_SPECS if _raw_max_parallel is None else _raw_max_parallel,
    completed_specs=_completed_set, db_dependencies=_db_deps,
)
_max_parallel_specs: int = _plan["max_parallel_specs"]
_wave_specs: list[str] = list(_plan["spec_ids"])
_preprovisioned_wt: dict[str, Any] = {
    s: it["worktree_path"] for it in (_raw_args.get("specs") or ())
    if isinstance(it, dict) and (s := str(it.get("spec_id") or "").strip()) and it.get("worktree_path") is not None
}

_ready_items: list[dict[str, Any]] = []
_failed: list[dict[str, Any]] = []
_used_sids: set[str] = set()
_used_canons: set[str] = set()
_main_canon = os.path.normcase(os.path.realpath(_workspace))

if _auto_worktree or _preprovisioned_wt:
    phase("Provision Worktrees")
for _spec in _plan["specs"]:
    _sid, _branch = _spec["spec_id"], _spec["branch"]
    try:
        if _sid in _preprovisioned_wt:
            _wt_path = _validate_preprovisioned_wt(_preprovisioned_wt[_sid], _sid, _main_canon, _used_canons)
            _ready_items.append({**_spec, "worktree_path": _wt_path})
        elif _auto_worktree:
            _wt_sid = _build_worktree_session_id(_sid, _used_sids)
            _wt_res = await _call_tool_json(
                _effective_tool_fn, "workspace_checkpoint",
                {"workspace": _workspace, "action": "worktree_ensure", "session_id": _wt_sid, "branch": _branch},
            )
            _wt_path, _wt_branch = str(_wt_res.get("worktree_path") or "").strip(), str(_wt_res.get("branch") or "").strip()
            if _wt_res.get("ok") is not True or _wt_res.get("detached") is True or not _wt_path or _wt_branch != _branch:
                raise RuntimeError(str(_wt_res.get("error") or f"worktree_ensure inválido para '{_sid}': {_wt_res!r}"))
            _wt_canon = os.path.normcase(os.path.realpath(_wt_path))
            if _wt_canon == _main_canon or _wt_canon in _used_canons:
                raise RuntimeError(f"worktree_ensure retornou worktree não-isolado/duplicado para '{_sid}': {_wt_path}")
            _used_canons.add(_wt_canon)
            _ready_items.append({**_spec, "branch": _wt_branch, "worktree_path": _wt_path})
        else:
            _ready_items.append({**_spec, "worktree_path": _workspace})
    except Exception as exc:
        _err = f"{type(exc).__name__}: {exc}"
        log(f"[spec_wave] Falha ao provisionar worktree de {_sid}: {_err}")
        _failed.append({"spec_id": _sid, "branch": _branch, "worktree_path": "", "error": _err})


async def _run_spec(item: dict[str, Any]) -> dict[str, Any]:
    sid, branch, wt_path = item["spec_id"], item["branch"], item["worktree_path"]
    try:
        raw_out = await agent(
            prompt=_build_sub_orchestrator_prompt(_workspace, item, wt_path), schema=SPEC_WAVE_RESULT_SCHEMA,
            role="orchestrator", type_name="orchestrator", workspace="inherit", model="inherit",
        )
        data = _normalize_output(raw_out)
        status = str(data.get("status") or "").strip().lower()
        if status not in _SUCCESS_STATUSES:
            raise ValueError(f"status não aprovado '{status}': {data.get('summary') or ''}".strip())
        verified_ok, reviews_approved = data.get("verified_ok"), data.get("reviews_approved")
        if type(verified_ok) is not bool or type(reviews_approved) is not bool:
            raise TypeError("verified_ok e reviews_approved devem ser booleanos estritos.")
        return {
            "ok": True, "spec_id": sid, "branch": branch, "worktree_path": wt_path,
            "commit_sha": str(data.get("commit_sha") or "").strip(),
            "verified_ok": verified_ok, "reviews_approved": reviews_approved,
            "summary": str(data.get("summary") or "").strip(),
        }
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        log(f"[spec_wave] Falha isolada na spec {sid}: {err}")
        return {"ok": False, "spec_id": sid, "branch": branch, "worktree_path": wt_path, "error": err}


phase("Spec Wave")
_outcomes = await parallel(_ready_items, _run_spec) if _ready_items else []

_completed: list[dict[str, Any]] = []
for _out in _outcomes:
    if _out["ok"]:
        _completed.append({k: _out[k] for k in ("spec_id", "branch", "worktree_path", "commit_sha", "verified_ok", "reviews_approved", "summary")})
    else:
        _failed.append({"spec_id": _out["spec_id"], "branch": _out["branch"], "worktree_path": _out["worktree_path"], "error": _out["error"]})

_ready_for_integration = not _failed and len(_completed) == len(_wave_specs) and all(c["verified_ok"] is True and c["reviews_approved"] is True for c in _completed)
_merge_branches = [c["branch"] for c in _completed if c["verified_ok"] is True and c["reviews_approved"] is True]

result: dict[str, Any] = {
    "workspace": _workspace, "max_parallel_specs": _max_parallel_specs, "wave_specs": _wave_specs,
    "completed": _completed, "failed": _failed,
    "ready_for_integration": _ready_for_integration, "merge_branches": _merge_branches,
}
print(json.dumps(result, ensure_ascii=False))

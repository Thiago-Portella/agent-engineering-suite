# Role: adapter
"""Testes TDD (hotfix): conv_id em blind_review_gate, rg -C em readonly_command_policy e dica CLI em test-engineer."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import inspect
import time
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.policies.readonly_command_policy import _strip_safe_rg_context_flags, is_safe_readonly_command
from suite.services.review_certification_service import get_tree_gate_status, submit_review_verdict

ROOT_DIR = Path(__file__).resolve().parent.parent
BLIND_SCRIPT = ROOT_DIR / "skills" / "closed-loop-engineering" / "scripts" / "blind_review_gate.py"


def _make_runtime(
    args_dict: dict[str, Any],
    agent_handler: Callable[[str, dict[str, Any]], Any],
    *,
    call_tool_fn: Callable[[str, dict[str, Any]], Any] | None = None,
    extra_globals: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    async def fake_parallel(items: Any, fn: Callable[[Any], Any]) -> list[Any]:
        return list(await asyncio.gather(*(fn(x) for x in items)))

    async def fake_agent(
        prompt: str | None = None,
        schema: dict[str, Any] | None = None,
        role: str | None = None,
        type_name: str = "self",
        workspace: str = "inherit",
        model: str | None = None,
    ) -> Any:
        kw = {"schema": schema, "role": role, "type_name": type_name, "workspace": workspace, "model": model}
        calls.append({"prompt": prompt or "", **kw})
        out = agent_handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out

    rt: dict[str, Any] = {
        "agent": fake_agent,
        "parallel": fake_parallel,
        "phase": lambda _n: None,
        "log": lambda *_p: None,
        "args": args_dict,
        "WORKSPACES": ["/ws"],
    }
    if call_tool_fn is not None:
        rt["call_tool"] = call_tool_fn
    if extra_globals:
        rt.update(extra_globals)
    return rt, calls


def _read_blind_source() -> str:
    spec = importlib.util.find_spec(BLIND_SCRIPT.stem)
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        return Path(spec.origin).read_text(encoding="utf-8")
    return BLIND_SCRIPT.read_text(encoding="utf-8")


def _exec_blind_wf(runtime_globals: dict[str, Any]) -> dict[str, Any]:
    src = _read_blind_source()
    code = compile(src, str(BLIND_SCRIPT), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict[str, Any] = {"__name__": "__workflow__", "__file__": str(BLIND_SCRIPT), **runtime_globals}
    maybe_coro = eval(code, ns)
    if inspect.iscoroutine(maybe_coro):
        asyncio.run(maybe_coro)
    return ns


def test_blind_review_gate_forwards_conv_id_only_to_gate_status_and_skips_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_SESSION_ID", raising=False)
    monkeypatch.delenv("CONVERSATION_ID", raising=False)
    gate_payloads: list[dict[str, Any]] = []

    async def _fake_gate(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert tool_name == "gate_status"
        gate_payloads.append(dict(payload))
        return {
            "requires_reviews": True,
            "dirty_code": False,
            "verify_receipt": {"valid": True},
            "pending_reviews": ["spec-reviewer (pendente)"],
        }

    rt, calls = _make_runtime(
        {"workspace": "/ws", "spec_id": "0042-hotfix", "conv_id": "root-123", "skip_approved": True},
        lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"},
        call_tool_fn=_fake_gate,
    )
    res = _exec_blind_wf(rt)["result"]

    assert gate_payloads == [{"workspace": "/ws", "conv_id": "root-123"}]
    assert [c["type_name"] for c in calls] == ["spec-reviewer"]
    assert "root-123" not in calls[0]["prompt"]
    assert res["skipped_already_approved"] == ["security-reviewer"]
    assert res["security_verdict"] == "APPROVED"
    assert res["spec_verdict"] == "APPROVED"
    assert res["approved_all"] is True
    assert "conv_id" in BLIND_SCRIPT.read_text(encoding="utf-8").split('"""', 2)[1]


def test_blind_review_gate_conv_id_env_fallbacks_and_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    gate_payloads: list[dict[str, Any]] = []

    def _fake_gate(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert tool_name == "gate_status"
        gate_payloads.append(dict(payload))
        return {"requires_reviews": True, "dirty_code": False, "pending_reviews": ["spec-reviewer", "security-reviewer"]}

    ok_handler = lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"}
    base_args = {"workspace": "/ws", "spec_id": "0042-hotfix"}

    # Prioridade canônica primária de AGY_CONVERSATION_ID sobre global e demais envs.
    monkeypatch.setenv("AGY_CONVERSATION_ID", "env-agy-conv-01")
    monkeypatch.setenv("AGY_SESSION_ID", "env-agy-77")
    monkeypatch.setenv("CONVERSATION_ID", "env-conv-88")
    rt_primary, calls_primary = _make_runtime(
        base_args,
        ok_handler,
        call_tool_fn=_fake_gate,
        extra_globals={"CONVERSATION_ID": "glob-conv-99"},
    )
    _exec_blind_wf(rt_primary)
    assert gate_payloads[-1] == {"workspace": "/ws", "conv_id": "env-agy-conv-01"}
    assert all("env-agy-conv-01" not in c["prompt"] for c in calls_primary)

    # Sentinela "default" (case-insensitive) é ignorado sem mascarar o próximo candidato válido.
    monkeypatch.setenv("AGY_CONVERSATION_ID", "default")
    monkeypatch.setenv("AGY_SESSION_ID", "sess-real")
    rt_def_skip, _ = _make_runtime(base_args, ok_handler, call_tool_fn=_fake_gate)
    _exec_blind_wf(rt_def_skip)
    assert gate_payloads[-1] == {"workspace": "/ws", "conv_id": "sess-real"}

    monkeypatch.setenv("AGY_CONVERSATION_ID", "DEFAULT")
    rt_def_explicit, _ = _make_runtime(
        {**base_args, "conv_id": "default"},
        ok_handler,
        call_tool_fn=_fake_gate,
        extra_globals={"CONVERSATION_ID": "Default"},
    )
    _exec_blind_wf(rt_def_explicit)
    assert gate_payloads[-1] == {"workspace": "/ws", "conv_id": "sess-real"}

    # Fallback para AGY_SESSION_ID quando AGY_CONVERSATION_ID e global são omitidos.
    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False)
    monkeypatch.setenv("AGY_SESSION_ID", "env-agy-77")
    rt_env, calls_env = _make_runtime(base_args, ok_handler, call_tool_fn=_fake_gate)
    _exec_blind_wf(rt_env)
    assert gate_payloads[-1] == {"workspace": "/ws", "conv_id": "env-agy-77"}
    assert all("env-agy-77" not in c["prompt"] for c in calls_env)

    # Prioridade do global CONVERSATION_ID sobre AGY_SESSION_ID, ignorando candidatos inválidos.
    rt_glob, _ = _make_runtime(
        base_args,
        ok_handler,
        call_tool_fn=_fake_gate,
        extra_globals={"CONVERSATION_ID": "glob-conv-99"},
    )
    _exec_blind_wf(rt_glob)
    assert gate_payloads[-1] == {"workspace": "/ws", "conv_id": "glob-conv-99"}

    monkeypatch.setenv("AGY_SESSION_ID", "bad id with spaces")
    rt_env2, _ = _make_runtime(
        base_args,
        ok_handler,
        call_tool_fn=_fake_gate,
        extra_globals={"CONVERSATION_ID": 123},
    )
    _exec_blind_wf(rt_env2)
    assert gate_payloads[-1] == {"workspace": "/ws", "conv_id": "env-conv-88"}

    # Ausência de args['conv_id'] e fallbacks (ou apenas "default") envia somente {"workspace": ...}.
    monkeypatch.setenv("AGY_CONVERSATION_ID", "default")
    monkeypatch.delenv("AGY_SESSION_ID", raising=False)
    monkeypatch.delenv("CONVERSATION_ID", raising=False)
    rt_none, _ = _make_runtime({**base_args, "conv_id": "DEFAULT"}, ok_handler, call_tool_fn=_fake_gate)
    _exec_blind_wf(rt_none)
    assert gate_payloads[-1] == {"workspace": "/ws"}


def test_blind_review_gate_service_replay_multi_session_get_tree_gate_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_SESSION_ID", raising=False)
    monkeypatch.delenv("CONVERSATION_ID", raising=False)

    ws = tmp_path / "ws_multi"
    pkg = ws / "src" / "pkg"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    alpha = pkg / "alpha_policy.py"
    alpha.write_text("# Role: policy\ndef calc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

    repo_root, _ = resolve_repo_root([str(ws)])
    now = time.time()
    pstore = PresenceStoreAdapter()
    pstore.upsert_session("root-a", repo_root, repo_root, "m", "task-a", "ACTIVE", now)
    pstore.upsert_session("sec-a", repo_root, repo_root, "m", "", "ACTIVE", now, explicit_role="security-reviewer")
    pstore.upsert_session("root-b", repo_root, repo_root, "m", "task-b", "ACTIVE", now)

    vstore = VerificationStoreAdapter(pstore)
    vstore.mark_tree_dirty("root-a", str(alpha), is_new_file=True, repo_root=repo_root)
    _, digest = vstore.compute_candidate_entries_and_digest(
        vstore.get_tree_state("root-a")["touched_files"], workspace=str(ws)
    )
    vstore.mark_tree_verified("root-a", "pytest -q", digest, static_passed=True, smoke_passed=True, smoke_cmd="smoke")
    verdict_res = submit_review_verdict(str(ws), "sec-a", "security-reviewer", "APPROVED", "ok sec")
    assert verdict_res["ok"] is True

    observed_statuses: list[dict[str, Any]] = []

    def _real_gate_status(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert tool_name == "gate_status"
        st_data = get_tree_gate_status(payload["workspace"], conv_id=payload.get("conv_id", "default"))
        observed_statuses.append(st_data)
        return st_data

    ok_handler = lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"}

    # Sem conv_id com 2 sessões ativas -> ambiguous_active_sessions + conv_id_warning -> fail-closed [].
    rt_amb, calls_amb = _make_runtime(
        {"workspace": str(ws), "spec_id": "0042-hotfix", "skip_approved": True},
        ok_handler,
        call_tool_fn=_real_gate_status,
    )
    res_amb = _exec_blind_wf(rt_amb)["result"]
    assert observed_statuses[-1]["resolved_from"] == "ambiguous_active_sessions"
    assert observed_statuses[-1].get("conv_id_warning")
    assert res_amb["skipped_already_approved"] == []
    assert {c["type_name"] for c in calls_amb} == {"spec-reviewer", "security-reviewer"}

    # Com conv_id explícito -> resolved_from == "explicit" -> pula security-reviewer já APPROVED.
    rt_exp, calls_exp = _make_runtime(
        {"workspace": str(ws), "spec_id": "0042-hotfix", "conv_id": "root-a", "skip_approved": True},
        ok_handler,
        call_tool_fn=_real_gate_status,
    )
    res_exp = _exec_blind_wf(rt_exp)["result"]
    assert observed_statuses[-1]["resolved_from"] == "explicit"
    assert not observed_statuses[-1].get("conv_id_warning")
    assert observed_statuses[-1]["verify_receipt"]["valid"] is True
    assert res_exp["skipped_already_approved"] == ["security-reviewer"]
    assert [c["type_name"] for c in calls_exp] == ["spec-reviewer"]
    assert "root-a" not in calls_exp[0]["prompt"]
    assert res_exp["approved_all"] is True


def test_blind_review_gate_rejects_invalid_conv_id_fail_closed() -> None:
    ok_handler = lambda _p, _kw: {"verdict": "APPROVED", "summary": "ok"}
    for bad_conv in ("", "   ", "root 123", "root\n123", "root/123", 123, True):
        rt, calls = _make_runtime({"workspace": "/ws", "spec_id": "0042-hotfix", "conv_id": bad_conv}, ok_handler)
        with pytest.raises(ValueError):
            _exec_blind_wf(rt)
        assert calls == []


def test_readonly_rg_context_flag_allow_and_fail_closed_blocks() -> None:
    allowed = (
        'rg -n -C 5 "def query_slice" src/a.py',
        'rg.exe -C 5 "foo" src/a.py',
        'rg.exe -n -C=3 "foo" src/a.py',
        'rg -C5 "foo" src/a.py',
        'rg -C=10 "foo" src/a.py',
        'rg -C 0 "foo" src/a.py',
        'rg -C=0 "foo" src/a.py',
        'rg -n -C 2 -- "foo" src/a.py',
        'rg -C 2 -C=4 "foo" src/a.py',
        'rg -n -C 3 "foo" src/ | Select-Object -First 5',
        'rg -c "a" src/',
        'rg.exe -c "foo" src/a.py',
        'rg -n -c "foo" src/a.py',
        'rg -c "foo" src/ | Select-Object -First 5',
    )
    for cmd in allowed:
        assert is_safe_readonly_command(cmd) is True, cmd

    blocked = (
        "rg -C",
        'rg -C abc "a" src/',
        'rg.exe -C evil "foo" src/a.py',
        'rg -C -1 "a" src/',
        'rg -C "5" "a" src/',
        'rg "-C" 5 "a" src/',
        'rg -C= "a" src/',
        'rg -C=abc "a" src/',
        'rg -C=-1 "a" src/',
        'rg -Cevil "a" src/',
        'rg -C/etc "a" src/',
        'rg -C==5 "a" src/',
        'rg -C 5 "a" ; rm -rf /',
        'rg -C 5 --pre=cat "a" src/',
        'rg -C 5 --pre-glob="*.py" "a" src/',
        'rg -c5 "a" src/',
        'rg -c=5 "a" src/',
        'rg "-c" "a" src/',
        'rg -n -- -c "a" src/',
        'rg -c --pre=cat "a" src/',
        'rg -c "a" ; rm -rf /',
        'rg -n -- -C 5 "a" src/',
        "python -C 5",
        'python -c "print(1)"',
        "sh -C 5",
        "git -C 5",
        "git -c core.fsmonitor=calc status",
    )
    for cmd in blocked:
        assert is_safe_readonly_command(cmd) is False, cmd

    # Fronteiras diretas do helper puro _strip_safe_rg_context_flags.
    assert _strip_safe_rg_context_flags([]) == []
    assert _strip_safe_rg_context_flags([("rg.exe", False), ("-C", False), ("3", False), ("foo", True)]) == [
        ("rg.exe", False),
        ("foo", True),
    ]
    assert _strip_safe_rg_context_flags([("RG", False), ("-C=7", False), ("foo", True)]) == [
        ("RG", False),
        ("foo", True),
    ]
    assert _strip_safe_rg_context_flags([("rg", False), ("-c", False), ("foo", True)]) == [("rg", False), ("foo", True)]
    assert _strip_safe_rg_context_flags([("rg.exe", False), ("-n", False), ("-c", False), ("foo", True)]) == [
        ("rg.exe", False),
        ("-n", False),
        ("foo", True),
    ]
    quoted_head = [("rg", True), ("-C", False), ("5", False)]
    assert _strip_safe_rg_context_flags(quoted_head) == quoted_head
    after_dd = [("rg", False), ("--", False), ("-C", False), ("5", False)]
    assert _strip_safe_rg_context_flags(after_dd) == after_dd
    after_dd_c = [("rg", False), ("--", False), ("-c", False)]
    assert _strip_safe_rg_context_flags(after_dd_c) == after_dd_c
    assert _strip_safe_rg_context_flags([("rg", False), ("-C", False), ("5", True)]) is None
    assert _strip_safe_rg_context_flags([("rg", False), ("-C", False), ("\u00b2", False)]) is None
    assert _strip_safe_rg_context_flags([("rg", False), ("-C\u00b2", False)]) is None
    assert _strip_safe_rg_context_flags([("rg", False), ("-C=\u00b2", False)]) is None


@settings(max_examples=20, deadline=None, database=None)
@given(
    lines=st.integers(min_value=0, max_value=999),
    form=st.sampled_from(["sep", "compact", "eq"]),
)
def test_property_rg_context_non_negative_integers_allowed(lines: int, form: str) -> None:
    flag = f"-C {lines}" if form == "sep" else (f"-C{lines}" if form == "compact" else f"-C={lines}")
    assert is_safe_readonly_command(f'rg -n {flag} "needle" src/a.py') is True


def test_test_engineer_prompt_large_diff_cli_verify_hint_and_budget() -> None:
    te_path = ROOT_DIR / "agents" / "test-engineer.md"
    te_text = te_path.read_text(encoding="utf-8")
    te_low = te_text.lower()

    assert ">= 6" in te_text and "módulos" in te_low
    assert "<plugin>/bin/suite-cli verify" in te_text
    assert "verify_full_suite" in te_text
    assert "3m" in te_low and "timeout" in te_low
    assert len(te_text.splitlines()) <= 80

    orch_path = ROOT_DIR / "agents" / "orchestrator.md"
    orch_raw = orch_path.read_bytes()
    assert len(orch_raw) <= 9216 and len(orch_raw.decode("utf-8").splitlines()) <= 120

    agent_paths = sorted((ROOT_DIR / "agents").glob("*.md"))
    skill_paths = sorted((ROOT_DIR / "skills").glob("*/SKILL.md"))
    assert len(agent_paths) == 10
    raw_agents_total = sum(len(path.read_bytes()) for path in agent_paths)
    assert raw_agents_total <= 38000, f"Soma raw agents/*.md excedeu 38000B: {raw_agents_total}B"

    prompt_files: dict[str, str] = {"rules/AGENTS.md": (ROOT_DIR / "rules" / "AGENTS.md").read_text(encoding="utf-8")}
    for path in (*agent_paths, *skill_paths):
        prompt_files[path.relative_to(ROOT_DIR).as_posix()] = path.read_text(encoding="utf-8")

    budget = audit_prompt_budget(
        prompt_files,
        {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
        max_bytes_map={"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216},
        max_category_total_bytes_map={"agents": 38000},
    )
    assert budget["ok"] is True and budget["violations"] == []

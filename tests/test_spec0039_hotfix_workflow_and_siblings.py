# Role: adapter
"""Testes TDD do hotfix Watchdog #1 (Spec 0039): spec_wave.py sem __file__ (<workflow>) e irmãos Sub-Orchestrator."""

from __future__ import annotations

import ast, asyncio, importlib, importlib.util, inspect, shutil, sys, time
from pathlib import Path
from typing import Any

import pytest

from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services.presence_service import PresenceCoordService

ROOT_DIR = Path(__file__).resolve().parent.parent
SPEC_WAVE_SCRIPT = ROOT_DIR / "skills" / "parallel-execution" / "scripts" / "spec_wave.py"
POLICY_FILE = ROOT_DIR / "src" / "suite" / "policies" / "spec_wave_policy.py"


def _make_fake_plugin_root(root: Path) -> Path:
    dst = root / "src" / "suite" / "policies" / "spec_wave_policy.py"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(POLICY_FILE, dst)
    (root / "src" / "suite" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "suite" / "policies" / "__init__.py").write_text("", encoding="utf-8")
    return root


def _read_spec_wave_source() -> str:
    spec = importlib.util.find_spec(SPEC_WAVE_SCRIPT.stem)
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        return Path(spec.origin).read_text(encoding="utf-8")
    return SPEC_WAVE_SCRIPT.read_text(encoding="utf-8")


def _run_spec_wave_isolated(
    *, workspaces: list[str] | None, include_file: bool = False, extra_sys_path: list[str] | None = None
) -> tuple[dict[str, Any], list[str]]:
    src = _read_spec_wave_source()
    orig_path = list(sys.path)
    orig_suite = {k: v for k, v in sys.modules.items() if k == "suite" or k.startswith("suite.")}
    try:
        sys.path[:] = [p for p in orig_path if not (Path(p) / "suite" / "policies" / "spec_wave_policy.py").is_file()]
        sys.path.extend(extra_sys_path or ())
        for mod_name in list(orig_suite):
            sys.modules.pop(mod_name, None)
        async def _fake_par(items: Any, fn: Any) -> list[Any]:
            return list(await asyncio.gather(*(fn(x) for x in items)))
        async def _fake_agent(**_kw: Any) -> dict[str, Any]:
            return {"status": "completed", "verified_ok": True, "reviews_approved": True, "summary": "ok"}
        ns: dict[str, Any] = {
            "__name__": "__workflow__", "agent": _fake_agent, "parallel": _fake_par,
            "phase": lambda _n: None, "log": lambda *_p: None, "WORKSPACES": workspaces,
            "args": {"workspace": "/repo", "auto_worktree": False, "check_db_deps": False, "specs": [{"spec_id": "s1", "prompt": "Impl s1", "target_globs": ["src/s1/**"]}]},
        }
        if include_file:
            ns["__file__"] = str(SPEC_WAVE_SCRIPT)
        coro = eval(compile(src, "<workflow>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT), ns)
        if inspect.iscoroutine(coro):
            asyncio.run(coro)
        return ns, list(sys.path)
    finally:
        sys.path[:] = orig_path
        for mod_name in [k for k in sys.modules if k == "suite" or k.startswith("suite.")]:
            sys.modules.pop(mod_name, None)
        sys.modules.update(orig_suite)


def test_bug1_spec_wave_workflow_bootstrap_without_file_all_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #1: spec_wave.py em <workflow> (sem __file__) descobre src/ via env, home, WORKSPACES, cwd e respeita ordem."""
    with monkeypatch.context() as mp:
        mp.syspath_prepend(str(SPEC_WAVE_SCRIPT.parent))
        with pytest.raises(SyntaxError):
            importlib.import_module("spec_wave")
    empty_home, empty_cwd = tmp_path / "empty_home", tmp_path / "empty_cwd"
    empty_home.mkdir(); empty_cwd.mkdir()
    fake_a, fake_b, fake_home = _make_fake_plugin_root(tmp_path / "plugin_a"), _make_fake_plugin_root(tmp_path / "plugin_b"), tmp_path / "fake_home"
    _make_fake_plugin_root(fake_home / ".gemini" / "config" / "plugins" / "agent-engineering-suite")
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: empty_home))
    monkeypatch.delenv("SUITE_PLUGIN_ROOT", raising=False); monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)

    # 1) SUITE_PLUGIN_ROOT vence CLAUDE_PLUGIN_ROOT, para no 1º candidato (break) e não duplica em sys.path.
    monkeypatch.setenv("SUITE_PLUGIN_ROOT", str(fake_a)); monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(fake_b))
    ns_a, path_a = _run_spec_wave_isolated(workspaces=[])
    assert ns_a["result"]["ready_for_integration"] is True and ns_a["result"]["wave_specs"] == ["s1"]
    assert path_a[0] == str((fake_a / "src").resolve())
    assert str((fake_b / "src").resolve()) not in path_a
    _, path_dedup = _run_spec_wave_isolated(workspaces=[], extra_sys_path=[str((fake_a / "src").resolve())])
    assert path_dedup.count(str((fake_a / "src").resolve())) == 1

    # 2) __file__ presente vence SUITE_PLUGIN_ROOT.
    ns_f, path_f = _run_spec_wave_isolated(workspaces=[], include_file=True)
    assert ns_f["result"]["ready_for_integration"] is True
    assert path_f[0] == str((ROOT_DIR / "src").resolve()) and str((fake_a / "src").resolve()) not in path_f

    # 3) CLAUDE_PLUGIN_ROOT quando SUITE_PLUGIN_ROOT está vazio.
    monkeypatch.setenv("SUITE_PLUGIN_ROOT", "")
    ns_b, path_b = _run_spec_wave_isolated(workspaces=[])
    assert ns_b["result"]["ready_for_integration"] is True and path_b[0] == str((fake_b / "src").resolve())

    # 4) Path.home()/.gemini/config/plugins/agent-engineering-suite/src.
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    ns_h, path_h = _run_spec_wave_isolated(workspaces=[])
    home_src = str((fake_home / ".gemini" / "config" / "plugins" / "agent-engineering-suite" / "src").resolve())
    assert ns_h["result"]["ready_for_integration"] is True and path_h[0] == home_src

    # 5) WORKSPACES (ignorando entradas vazias e None) e 6) Path.cwd()/src quando anteriores falham.
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: empty_home))
    ns_ws, path_ws = _run_spec_wave_isolated(workspaces=["", str(fake_a)])
    assert ns_ws["result"]["ready_for_integration"] is True and path_ws[0] == str((fake_a / "src").resolve())
    monkeypatch.chdir(ROOT_DIR)
    ns_cwd, path_cwd = _run_spec_wave_isolated(workspaces=None)
    assert ns_cwd["result"]["ready_for_integration"] is True and path_cwd[0] == str((ROOT_DIR / "src").resolve())


def test_bug2_sibling_sub_orchestrators_no_pre_invocation_spam_but_keep_guards(tmp_path: Path) -> None:
    """Bug #2: irmãos sem touched_files não geram spam no PreInvocation, mas PreToolUse, touched_files e humano seguem ativos."""
    ws = tmp_path / "ws_bug2_siblings"
    (ws / "src").mkdir(parents=True)
    ws_l, now = [str(ws)], time.time()
    repo_root, _ = resolve_repo_root(ws_l)
    store = PresenceStoreAdapter()
    graph, svc = PresenceGraphAdapter(store), PresenceCoordService(store=store)
    topo, topo2, sub1, sub2, sub_other, human = "topo-b2", "topo2-b2", "sub1-b2", "sub2-b2", "sub-other-b2", "human-b2"

    store.upsert_session(topo, repo_root, repo_root, "m", "Onda", "ACTIVE", now - 10.0, explicit_role="orchestrator")
    store.register_sub_orchestrator_spawn(topo, sub1, workspace_path=repo_root, repo_root=repo_root, now_ts=now - 5.0)
    store.register_sub_orchestrator_spawn(topo, sub2, workspace_path=repo_root, repo_root=repo_root, now_ts=now - 4.0)

    # 1) Irmãos com touched_files=[] -> zero spam em session-start e pre-invocation.
    pl_sub1 = {"conversationId": sub1, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Spec 1"}
    pl_sub2 = {"conversationId": sub2, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Spec 2"}
    assert svc.on_session_or_invocation(pl_sub1, "session-start") == {}
    assert svc.on_session_or_invocation(pl_sub1, "pre-invocation") == {}
    assert svc.on_session_or_invocation(pl_sub2, "session-start") == {}
    assert svc.on_session_or_invocation(pl_sub2, "pre-invocation") == {}

    # 2) Tentativa real de write_file em ws_main (on_pre_tool_use) CONTINUA bloqueando fail-closed!
    deny_write = svc.on_pre_tool_use({"conversationId": sub1, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(ws / "src" / "a.py"), "Content": "# Role: value\nA = 1\n"}}})
    assert deny_write["decision"] == "deny" and "[PRESENCE-MESH]" in deny_write["reason"]

    # 3) Irmão de OUTRO pai (parent_root_id != topo) sem touched_files ainda é exibido para sub1.
    store.upsert_session(topo2, repo_root, repo_root, "m", "Outro Topo", "ACTIVE", now - 3.0, explicit_role="orchestrator")
    store.register_sub_orchestrator_spawn(topo2, sub_other, workspace_path=repo_root, repo_root=repo_root, now_ts=now - 2.0)
    inv_other = "\n".join(extract_injected_messages(svc.on_session_or_invocation(pl_sub1, "pre-invocation")))
    assert "[PRESENCE-MESH]" in inv_other and sub_other in inv_other and sub2 not in inv_other
    store.mark_session_status(topo2, "STOPPED", now); store.mark_session_status(sub_other, "STOPPED", now)

    # 4) Chat de topo humano (parent_root_id="") é visto por sub1 (sem sub2) e vê topo/sub1/sub2 inalterado.
    store.upsert_session(human, repo_root, repo_root, "m", "Humano", "ACTIVE", now - 1.0, explicit_role="orchestrator")
    inv_sub1_h = "\n".join(extract_injected_messages(svc.on_session_or_invocation(pl_sub1, "pre-invocation")))
    assert "[PRESENCE-MESH]" in inv_sub1_h and human in inv_sub1_h and sub2 not in inv_sub1_h
    inv_h = "\n".join(extract_injected_messages(svc.on_session_or_invocation({"conversationId": human, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Humano"}, "pre-invocation")))
    assert "[PRESENCE-MESH]" in inv_h and topo in inv_h and sub1 in inv_h and sub2 in inv_h
    store.mark_session_status(human, "STOPPED", now)

    # 5) Assim que sub1 toca arquivo em ws_main, sub2 VOLTA a receber alerta [PRESENCE-MESH] no PreInvocation!
    graph.record_touched_file(sub1, repo_root, "src/a.py", now)
    inv_sub2_after = "\n".join(extract_injected_messages(svc.on_session_or_invocation(pl_sub2, "pre-invocation")))
    assert "[PRESENCE-MESH]" in inv_sub2_after and sub1 in inv_sub2_after and "src/a.py" in inv_sub2_after

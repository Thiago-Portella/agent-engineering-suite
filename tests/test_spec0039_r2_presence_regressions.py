# Role: adapter
"""Regressões das Rodadas 2 e 3 (Spec 0039): B1/B2, slots spec_wave, prioridade workflow, reconciliação e #3/#4."""

from __future__ import annotations

import json, time
from contextlib import closing
from pathlib import Path

from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, resolve_repo_root
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter
from suite.policies.agent_gate_policy import is_readonly_agent_role
from suite.policies.hook_response_policy import extract_injected_messages
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.presence_service import PresenceCoordService


def _setup_ws(tmp_path: Path, name: str) -> tuple[Path, str]:
    ws = tmp_path / name
    (ws / "src").mkdir(parents=True)
    repo_root, _ = resolve_repo_root([str(ws)])
    return ws, repo_root


def _insert_spawn(
    store: PresenceStoreAdapter, *, parent_id: str, root_session_id: str, agent_role: str, repo_root: str, spawned_at: float, slots: int = 1
) -> None:
    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES (?, ?, ?, ?, ?, ?)",
            (parent_id, root_session_id, agent_role, slots, repo_root, spawned_at),
        )
        conn.commit()


def test_b1a_depth1_dag_wave_slot_never_creates_depth2_orchestrator_but_allows_coder(tmp_path: Path) -> None:
    """B1a: slot genérico de S1 (depth=1) nunca vincula orchestrator (depth=2), mas continua vinculando coder/subagentes."""
    ws, repo_root = _setup_ws(tmp_path, "ws_b1a")
    store = PresenceStoreAdapter()
    graph = PresenceGraphAdapter(store)
    now = time.time()
    t1, s1 = "topo-b1a", "sub-s1-b1a"
    wt1 = str((ws / ".worktrees" / "s1").resolve())

    store.upsert_session(t1, repo_root, repo_root, "m", "Orquestrar topo", "ACTIVE", now - 20.0, explicit_role="orchestrator")
    store.register_sub_orchestrator_spawn(t1, s1, workspace_path=wt1, repo_root=repo_root, now_ts=now - 15.0)
    # S1 dispara dag_wave.py -> grava slot 'subagent' com timestamp anterior para validar janela temporal.
    graph.record_subagent_spawn(s1, repo_root, now - 5.0, agent_role="subagent", slots=1)
    _insert_spawn(store, parent_id=s1, root_session_id=s1, agent_role="run_workflow", repo_root=repo_root, spawned_at=now - 4.0)
    _insert_spawn(store, parent_id=s1, root_session_id=s1, agent_role="main", repo_root=repo_root, spawned_at=now - 3.0)

    # Nova sessão orchestrator (is_workflow_child=True) NÃO pode consumir nenhum slot de S1 (depth=1).
    orch_child = "orch-wf-b1a"
    assert store.upsert_session(orch_child, repo_root, repo_root, "m", "Sub", "ACTIVE", now, explicit_role="orchestrator", is_workflow_child=True) == orch_child
    assert store.get_session_identity(orch_child) == (orch_child, "orchestrator")
    assert store.get_parent_root_id(orch_child) == ""

    # Subagentes comuns (explicit_role="", is_workflow_child=True) seguem consumindo os slots de S1 normalmente.
    assert store.upsert_session("coder-wf-1", repo_root, repo_root, "m", "Task 1", "ACTIVE", now + 0.1, explicit_role="", is_workflow_child=True) == s1
    assert store.get_session_identity("coder-wf-1") == (s1, "subagent")
    assert store.get_parent_root_id("coder-wf-1") == ""

    assert store.upsert_session("coder-wf-2", repo_root, repo_root, "m", "Task 2", "ACTIVE", now + 0.2, explicit_role="", is_workflow_child=True) == s1
    assert store.get_session_identity("coder-wf-2") == (s1, "run_workflow")

    assert store.upsert_session("coder-wf-3", repo_root, repo_root, "m", "Task 3", "ACTIVE", now + 0.3, explicit_role="", is_workflow_child=True) == s1
    assert store.get_session_identity("coder-wf-3") == (s1, "subagent")


def test_b1b_generic_workflow_spawn_skips_older_depth1_and_consumes_depth0(tmp_path: Path) -> None:
    """B1b: iteração em subagent_spawns pula linhas mais antigas de S1 (depth=1) e consome slot elegível de T1 (depth=0)."""
    ws, repo_root = _setup_ws(tmp_path, "ws_b1b")
    store = PresenceStoreAdapter()
    now = time.time()
    t1, s1 = "topo-b1b", "sub-s1-b1b"

    store.upsert_session(t1, repo_root, repo_root, "m", "Topo", "ACTIVE", now - 20.0, explicit_role="orchestrator")
    store.register_sub_orchestrator_spawn(t1, s1, workspace_path=str(ws), repo_root=repo_root, now_ts=now - 15.0)

    # Caso 1: fila com sub_orchestrator_wf de S1 (mais antigo, root_session_id='' -> fallback parent_id) e T1 (mais novo).
    _insert_spawn(store, parent_id=s1, root_session_id="", agent_role="sub_orchestrator_wf", repo_root=repo_root, spawned_at=now - 10.0)
    _insert_spawn(store, parent_id=t1, root_session_id=t1, agent_role="sub_orchestrator_wf", repo_root=repo_root, spawned_at=now - 5.0)
    sub_from_wf = "sub-skip-wf-1"
    assert store.upsert_session(sub_from_wf, repo_root, repo_root, "m", "Spec A", "ACTIVE", now, explicit_role="", is_workflow_child=True) == sub_from_wf
    assert store.get_session_identity(sub_from_wf) == (sub_from_wf, "orchestrator")
    assert store.get_parent_root_id(sub_from_wf) == t1

    # Caso 2: fila genérica 'subagent' de S1 (mais antigo) + 'subagent' de T1 (mais novo), sem sub_orchestrator_wf de T1.
    _insert_spawn(store, parent_id=s1, root_session_id=s1, agent_role="subagent", repo_root=repo_root, spawned_at=now - 8.0)
    _insert_spawn(store, parent_id=t1, root_session_id=t1, agent_role="subagent", repo_root=repo_root, spawned_at=now - 2.0)
    sub_from_generic = "sub-skip-generic-2"
    assert store.upsert_session(sub_from_generic, repo_root, repo_root, "m", "Spec B", "ACTIVE", now + 0.1, explicit_role="orchestrator", is_workflow_child=True) == sub_from_generic
    assert store.get_session_identity(sub_from_generic) == (sub_from_generic, "orchestrator")
    assert store.get_parent_root_id(sub_from_generic) == t1


def test_b2a_spec_wave_never_hijacks_human_top_chats_and_preserves_presence_mesh(tmp_path: Path) -> None:
    """B2a: spec_wave.py ativo em T1 nunca sequestra chats humanos (T2, T3, T4) nem quebra visibilidade [PRESENCE-MESH]."""
    ws, repo_root = _setup_ws(tmp_path, "ws_b2a")
    ws_l = [str(ws)]
    store = PresenceStoreAdapter()
    graph = PresenceGraphAdapter(store)
    t1, t2, t3, t4 = "topo-t1-b2a", "human-t2-b2a", "human-t3-b2a", "human-t4-b2a"

    dispatch_hook_event("session-start", {"conversationId": t1, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Onda spec_wave"})
    assert dispatch_hook_event("pre-tool", {"conversationId": t1, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"}}}) == {"decision": "allow"}

    with closing(store.connect()) as conn:
        initial_slots = conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = ? AND agent_role = 'sub_orchestrator_wf'", (t1,)).fetchone()[0]

    # T2 (orchestrator + prompt humano), T3 (orchestrator + input vazio), T4 (sem agentName + input vazio).
    start_t2 = dispatch_hook_event("session-start", {"conversationId": t2, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Corrigir bug X"})
    start_t3 = dispatch_hook_event("session-start", {"conversationId": t3, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": ""})
    start_t4 = dispatch_hook_event("session-start", {"conversationId": t4, "agentName": "", "workspacePaths": ws_l, "lastUserInput": ""})

    for cid, expected_role in ((t1, "orchestrator"), (t2, "orchestrator"), (t3, "orchestrator"), (t4, "main")):
        assert store.get_session_identity(cid) == (cid, expected_role)
        assert store.get_parent_root_id(cid) == ""

    # Pool sub_orchestrator_wf permanece 100% intacto.
    with closing(store.connect()) as conn:
        after_slots = conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = ? AND agent_role = 'sub_orchestrator_wf'", (t1,)).fetchone()[0]
    assert after_slots == initial_slots

    # Todos os 4 chats de topo se enxergam mutuamente no [PRESENCE-MESH] (list_active_peers, SessionStart, PreInvocation e PreToolUse).
    now = time.time()
    all_tops = {t1, t2, t3, t4}
    for cid in all_tops:
        peer_ids = {p["conversation_id"] for p in graph.list_active_peers(cid, repo_root, now)}
        assert peer_ids == all_tops - {cid}

    for start_resp in (start_t2, start_t3, start_t4):
        assert "[PRESENCE-MESH]" in "\n".join(extract_injected_messages(start_resp))
        assert t1 in "\n".join(extract_injected_messages(start_resp))

    inv_t3 = dispatch_hook_event("pre-invocation", {"conversationId": t3, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Revisar modulo"})
    assert "[PRESENCE-MESH]" in "\n".join(extract_injected_messages(inv_t3))
    deny_t2 = dispatch_hook_event("pre-tool", {"conversationId": t2, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "write_file", "args": {"Path": str(ws / "src" / "x.py"), "Content": "# Role: policy\nX = 1\n"}}})
    assert deny_t2["decision"] == "deny" and "[PRESENCE-MESH]" in deny_t2["reason"]

    # Valida também _find_root_from_spawn_or_tree: com 2+ topos ativos e spawn 'coder' recente de T1, filho explícito resolve T1 via spawn (não via sub_orchestrator_wf).
    _insert_spawn(store, parent_id=t1, root_session_id=t1, agent_role="coder", repo_root=repo_root, spawned_at=now - 5.0)
    assert store.upsert_session("te-fallback-b2a", repo_root, repo_root, "m", "", "ACTIVE", now, explicit_role="test-engineer") == t1


def test_b2b_explicit_orchestrator_spawn_binds_empty_session_start_but_not_human_prompt(tmp_path: Path) -> None:
    """B2b: invoke_subagent(orchestrator) vincula filho SessionStart sem input, mas nunca chat humano com prompt ou role='main'."""
    ws, repo_root = _setup_ws(tmp_path, "ws_b2b")
    ws_l = [str(ws)]
    store = PresenceStoreAdapter()
    t1, human_prompt, human_main, sub_orch = "topo-t1-b2b", "human-prompt-b2b", "human-main-b2b", "sub-orch-b2b"

    dispatch_hook_event("session-start", {"conversationId": t1, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Coordenar"})
    assert dispatch_hook_event("pre-tool", {"conversationId": t1, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}}}) == {"decision": "allow"}

    # Chat humano com lastUserInput não-vazio NÃO consome o slot 'orchestrator'.
    dispatch_hook_event("session-start", {"conversationId": human_prompt, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Prompt humano"})
    assert store.get_session_identity(human_prompt) == (human_prompt, "orchestrator")
    assert store.get_parent_root_id(human_prompt) == ""

    # Chat com agentName='main' também NÃO consome o slot 'orchestrator'.
    dispatch_hook_event("session-start", {"conversationId": human_main, "agentName": "main", "workspacePaths": ws_l, "lastUserInput": ""})
    assert store.get_session_identity(human_main) == (human_main, "main")
    assert store.get_parent_root_id(human_main) == ""

    # Filho real de invoke_subagent(TypeName='orchestrator') chega com agentName='orchestrator' e lastUserInput='' -> vincula T1!
    dispatch_hook_event("session-start", {"conversationId": sub_orch, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": ""})
    assert store.get_session_identity(sub_orch) == (sub_orch, "orchestrator")
    assert store.get_parent_root_id(sub_orch) == t1


def test_issue8_get_session_identity_parity_for_direct_binding_orchestrator_and_coder(tmp_path: Path) -> None:
    """#8: get_session_identity devolve (child_id, 'orchestrator') para binding residual de orchestrator e (parent_id, 'coder') para coder."""
    ws, repo_root = _setup_ws(tmp_path, "ws_issue8")
    store = PresenceStoreAdapter()
    now = time.time()
    parent_id = "topo-parent-8"
    store.upsert_session(parent_id, repo_root, repo_root, "m", "Topo", "ACTIVE", now, explicit_role="orchestrator")

    # Casos com linha em agent_sessions + binding residual em subagent_direct_bindings.
    store.upsert_session("orch-with-row", repo_root, repo_root, "m", "", "ACTIVE", now, explicit_role="main")
    store.upsert_session("orch-preserved-row", repo_root, repo_root, "m", "", "ACTIVE", now, explicit_role="orchestrator")
    store.upsert_session("coder-with-row", repo_root, repo_root, "m", "", "ACTIVE", now, explicit_role="main")

    with closing(store.connect()) as conn:
        for child_id, role in (
            ("orch-no-row", "orchestrator"),
            ("orch-with-row", "orchestrator"),
            ("orch-preserved-row", "subagent"),
            ("coder-no-row", "coder"),
            ("coder-with-row", "coder"),
        ):
            conn.execute(
                "INSERT OR REPLACE INTO subagent_direct_bindings (child_conversation_id, root_session_id, agent_role, bound_at) VALUES (?, ?, ?, ?)",
                (child_id, parent_id, role, now),
            )
        conn.commit()
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    assert store.get_session_identity("orch-no-row") == ("orch-no-row", "orchestrator")
    assert store.get_session_identity("orch-with-row") == ("orch-with-row", "orchestrator")
    assert store.get_session_identity("orch-preserved-row") == ("orch-preserved-row", "orchestrator")
    assert store.get_session_identity("coder-no-row") == (parent_id, "coder")
    assert store.get_session_identity("coder-with-row") == (parent_id, "coder")


def test_r3_h1a_spec_wave_slot_count_exact_no_zombie_32(tmp_path: Path) -> None:
    """H1a: PreToolUse(run_workflow, spec_wave.py) aloca 1..3 slots exatos (default 2, nunca 32); dag_wave mantém 32."""
    ws, repo_root = _setup_ws(tmp_path, "ws_h1a")
    ws_l, store, t1 = [str(ws)], PresenceStoreAdapter(), "topo-h1a"
    dispatch_hook_event("session-start", {"conversationId": t1, "agentName": "orchestrator", "workspacePaths": ws_l, "lastUserInput": "Onda"})

    cases = (
        ({"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py"}, 2),
        ({"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py", "Args": {"specs": [{"spec_id": "s1"}]}}, 1),
        ({"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py", "Args": {"specs": [{"spec_id": "s1"}, {"spec_id": "s2"}]}}, 2),
        ({"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py", "Args": {"specs": [{"spec_id": "s1"}, {"spec_id": "s2"}, {"spec_id": "s3"}]}}, 3),
        ({"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py", "Args": {"specs": [{"spec_id": f"s{i}"} for i in range(5)]}}, 3),
        ({"ScriptPath": "skills/parallel-execution/scripts/spec_wave.py", "args": '{"max_parallel_specs": 3}'}, 3),
    )
    for wf_args, expected_slots in cases:
        with closing(store.connect()) as conn:
            conn.execute("DELETE FROM subagent_spawns WHERE parent_id = ?;", (t1,))
            conn.commit()
        assert dispatch_hook_event("pre-tool", {"conversationId": t1, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "run_workflow", "args": wf_args}}) == {"decision": "allow"}
        with closing(store.connect()) as conn:
            row = conn.execute("SELECT agent_role, remaining_slots FROM subagent_spawns WHERE parent_id = ? AND repo_root = ?;", (t1, repo_root)).fetchone()
        assert row is not None and row["agent_role"] == "sub_orchestrator_wf" and int(row["remaining_slots"]) == expected_slots

    with closing(store.connect()) as conn:
        conn.execute("DELETE FROM subagent_spawns WHERE parent_id = ?;", (t1,))
        conn.commit()
    assert dispatch_hook_event("pre-tool", {"conversationId": t1, "agentName": "orchestrator", "workspacePaths": ws_l, "toolCall": {"name": "run_workflow", "args": {"ScriptPath": "skills/parallel-execution/scripts/dag_wave.py"}}}) == {"decision": "allow"}
    with closing(store.connect()) as conn:
        dag_row = conn.execute("SELECT agent_role, remaining_slots FROM subagent_spawns WHERE parent_id = ?;", (t1,)).fetchone()
    assert dag_row is not None and dag_row["agent_role"] == "subagent" and int(dag_row["remaining_slots"]) == 32


def test_r3_h1b_generic_workflow_child_prefers_subagent_over_older_sub_orchestrator_wf(tmp_path: Path) -> None:
    """H1b: filho genérico de workflow consome pool 'subagent' de S1/T2 antes de 'sub_orchestrator_wf' mais antigo de T1."""
    ws, repo_root = _setup_ws(tmp_path, "ws_h1b")
    store, now = PresenceStoreAdapter(), time.time()
    t1, t2, s1 = "topo-t1-h1b", "topo-t2-h1b", "sub-s1-h1b"

    store.upsert_session(t1, repo_root, repo_root, "m", "Topo 1", "ACTIVE", now - 30.0, explicit_role="orchestrator")
    store.upsert_session(t2, repo_root, repo_root, "m", "Topo 2", "ACTIVE", now - 25.0, explicit_role="orchestrator")
    store.register_sub_orchestrator_spawn(t1, s1, workspace_path=str(ws / "wt_s1"), repo_root=repo_root, now_ts=now - 20.0)

    # T1 abriu spec_wave.py mais antigo; S1 abriu dag_wave.py mais novo.
    _insert_spawn(store, parent_id=t1, root_session_id=t1, agent_role="sub_orchestrator_wf", repo_root=repo_root, spawned_at=now - 10.0, slots=2)
    _insert_spawn(store, parent_id=s1, root_session_id=s1, agent_role="subagent", repo_root=repo_root, spawned_at=now - 2.0, slots=2)

    assert store.upsert_session("child-dag-1", repo_root, repo_root, "m", "Subtask 1", "ACTIVE", now, explicit_role="", is_workflow_child=True) == s1
    assert store.get_session_identity("child-dag-1") == (s1, "subagent")
    assert store.get_parent_root_id("child-dag-1") == ""

    # Promoção tardia (main -> is_workflow_child=True) também prefere pool 'subagent' de S1 sobre sub_orchestrator_wf de T1.
    store.upsert_session("child-dag-late", repo_root, repo_root, "m", "Init", "ACTIVE", now + 0.1, explicit_role="", is_workflow_child=False)
    assert store.upsert_session("child-dag-late", repo_root, repo_root, "m", "Init", "ACTIVE", now + 0.2, explicit_role="", is_workflow_child=True) == s1
    assert store.get_session_identity("child-dag-late") == (s1, "subagent")

    with closing(store.connect()) as conn:
        wf_rem = int(conn.execute("SELECT remaining_slots FROM subagent_spawns WHERE parent_id = ? AND agent_role = 'sub_orchestrator_wf';", (t1,)).fetchone()[0])
    assert wf_rem == 2

    # Com pool de S1 esgotado e T2 abrindo blind_review_gate.py mais novo, filho genérico vai para T2 (não T1).
    _insert_spawn(store, parent_id=t2, root_session_id=t2, agent_role="subagent", repo_root=repo_root, spawned_at=now - 1.0, slots=1)
    assert store.upsert_session("child-t2-rev", repo_root, repo_root, "m", "Review", "ACTIVE", now + 0.3, explicit_role="", is_workflow_child=True) == t2
    assert store.get_session_identity("child-t2-rev") == (t2, "subagent")

    # Já um filho explícito orchestrator (forbid_depth1_parent=True) ainda consome sub_orchestrator_wf de T1.
    _insert_spawn(store, parent_id=s1, root_session_id=s1, agent_role="subagent", repo_root=repo_root, spawned_at=now - 15.0, slots=1)
    assert store.upsert_session("real-sub-orch", repo_root, repo_root, "m", "Spec", "ACTIVE", now + 0.4, explicit_role="orchestrator", is_workflow_child=True) == "real-sub-orch"
    assert store.get_parent_root_id("real-sub-orch") == t1

    # register_sub_orchestrator_spawn prefere slot 'orchestrator' sobre 'sub_orchestrator_wf' mais antigo.
    _insert_spawn(store, parent_id=t1, root_session_id=t1, agent_role="orchestrator", repo_root=repo_root, spawned_at=now - 1.0, slots=1)
    store.register_sub_orchestrator_spawn(t1, "direct-sub-orch", workspace_path=str(ws / "wt_d"), repo_root=repo_root, now_ts=now + 0.5)
    with closing(store.connect()) as conn:
        rem_direct = conn.execute("SELECT agent_role, remaining_slots FROM subagent_spawns WHERE parent_id = ?;", (t1,)).fetchall()
    assert [(r["agent_role"], int(r["remaining_slots"])) for r in rem_direct] == [("sub_orchestrator_wf", 1)]


def test_r3_h1c_speculative_sub_orchestrator_reconciles_to_real_subagent_and_enforces_readonly(tmp_path: Path) -> None:
    """H1c: vínculo especulativo em sub_orchestrator_wf auto-reconcilia via task-*.log, ativa sandbox RO e protege orquestradores reais."""
    ws, repo_root = _setup_ws(tmp_path, "ws_h1c")
    wt1, brain = ws / ".worktrees" / "s1", tmp_path / "brain_h1c"
    (wt1 / "src").mkdir(parents=True)
    (wt1 / ".worktree_root").write_text(str(ws), encoding="utf-8")
    brain.mkdir()
    ws_l, wt1_l = [str(ws)], [str(wt1)]
    store = PresenceStoreAdapter()
    graph = PresenceGraphAdapter(store)
    now = time.time()
    t1, s1, child_x = "topo-t1-h1c", "sub-s1-h1c", "sec-rev-x-h1c"

    store.upsert_session(t1, repo_root, repo_root, "m", "Topo", "ACTIVE", now - 20.0, explicit_role="orchestrator")
    store.register_sub_orchestrator_spawn(t1, s1, workspace_path=canonicalize_fs_path(wt1), repo_root=repo_root, now_ts=now - 15.0)
    _insert_spawn(store, parent_id=t1, root_session_id=t1, agent_role="sub_orchestrator_wf", repo_root=repo_root, spawned_at=now - 10.0, slots=2)

    # child_x entra antes do flush do task-*.log de S1 e cai especulativamente em sub_orchestrator_wf de T1.
    assert store.upsert_session(child_x, repo_root, canonicalize_fs_path(wt1), "m", "Audit", "ACTIVE", now - 1.0, explicit_role="", is_workflow_child=True) == child_x
    assert store.get_session_identity(child_x) == (child_x, "orchestrator")
    assert store.get_parent_root_id(child_x) == t1
    assert child_x in [c["conversation_id"] for c in graph.list_child_sub_orchestrators(t1)]

    # S1 tem spawn de workflow recente e grava task-*.log identificando child_x como security-reviewer.
    _insert_spawn(store, parent_id=s1, root_session_id=s1, agent_role="subagent", repo_root=repo_root, spawned_at=now - 2.0, slots=4)
    (brain / s1 / ".system_generated" / "tasks").mkdir(parents=True)
    tp_x = str(brain / child_x / ".system_generated" / "logs" / "transcript.jsonl")
    explicit_orch, established_top, established_sub = "exp-orch-h1c", "est-top-h1c", "est-sub-h1c"
    (brain / s1 / ".system_generated" / "tasks" / "task-7001.log").write_text(
        f"- [agent:security-reviewer] sec1: running ({child_x})\n"
        f"- [agent:security-reviewer] sec2: running ({explicit_orch})\n"
        f"- [agent:security-reviewer] sec3: running ({established_top})\n"
        f"- [agent:security-reviewer] sec4: running ({established_sub})\n",
        encoding="utf-8",
    )

    # Próxima chamada (PreToolUse write_file sem agentName="orchestrator") reconcilia e bloqueia escrita no sandbox RO!
    deny_write = dispatch_hook_event("pre-tool", {
        "conversationId": child_x, "workspacePaths": wt1_l, "transcriptPath": tp_x,
        "toolCall": {"name": "write_file", "args": {"Path": str(wt1 / "src" / "hack.py"), "Content": "# Role: value\nX = 1\n"}},
    })
    assert deny_write["decision"] == "deny" and "SANDBOX SOMENTE-LEITURA" in deny_write["reason"] and "security-reviewer" in deny_write["reason"]
    assert store.get_session_identity(child_x) == (s1, "security-reviewer")
    assert store.get_parent_root_id(child_x) == ""
    assert is_readonly_agent_role(store.get_session_identity(child_x)[1]) is True
    assert child_x not in [c["conversation_id"] for c in graph.list_child_sub_orchestrators(t1)]

    # Guardas negativos: (1) explicit_role='orchestrator' em sessão nova (atinge guarda is_explicit_orch em presence_service:139) NÃO é rebaixado;
    tp_exp = str(brain / explicit_orch / ".system_generated" / "logs" / "transcript.jsonl")
    dispatch_hook_event("session-start", {"conversationId": explicit_orch, "agentName": "orchestrator", "workspacePaths": ws_l, "transcriptPath": tp_exp, "lastUserInput": "Orch"})
    assert store.get_session_identity(explicit_orch) == (explicit_orch, "orchestrator")
    assert store.get_parent_root_id(explicit_orch) == ""

    # (2) orquestrador de topo estabelecido (parent_root_id == '') NÃO é rebaixado mesmo sem agentName no payload;
    store.upsert_session(established_top, repo_root, repo_root, "m", "Top", "ACTIVE", now - 1.0, explicit_role="orchestrator")
    tp_top = str(brain / established_top / ".system_generated" / "logs" / "transcript.jsonl")
    dispatch_hook_event("pre-invocation", {"conversationId": established_top, "workspacePaths": ws_l, "transcriptPath": tp_top})
    assert store.get_session_identity(established_top) == (established_top, "orchestrator")

    # (3) Sub-Orchestrator que já possui spawn próprio (_has_established_top_markers=True) NÃO é rebaixado!
    store.register_sub_orchestrator_spawn(t1, established_sub, workspace_path=canonicalize_fs_path(wt1), repo_root=repo_root, now_ts=now - 1.0)
    _insert_spawn(store, parent_id=established_sub, root_session_id=established_sub, agent_role="coder", repo_root=repo_root, spawned_at=now - 0.5, slots=1)
    tp_sub = str(brain / established_sub / ".system_generated" / "logs" / "transcript.jsonl")
    dispatch_hook_event("pre-invocation", {"conversationId": established_sub, "workspacePaths": wt1_l, "transcriptPath": tp_sub})
    assert store.get_session_identity(established_sub) == (established_sub, "orchestrator")
    assert store.get_parent_root_id(established_sub) == t1


def test_r3_item3_workspace_path_collision_and_item4_defensive_value_error(tmp_path: Path) -> None:
    """#3: get_file_owners detecta colisão entre caminho Windows bruto e canônico; #4: ValueError não derruba hooks nem lote."""
    ws, repo_root = _setup_ws(tmp_path, "ws_r3_34")
    wt_a, wt_b, brain = ws / ".worktrees" / "wt_a", ws / ".worktrees" / "wt_b", tmp_path / "brain_r3_34"
    for d in (wt_a, wt_b, brain):
        d.mkdir(parents=True)
    store, svc, now = PresenceStoreAdapter(), PresenceCoordService(), time.time()
    graph, binder = PresenceGraphAdapter(store), SubagentBindingAdapter(store)
    t1, s1, s2, c1 = "topo-34", "sub-a-34", "sub-b-34", "coder-a-34"

    store.upsert_session(t1, repo_root, repo_root, "m", "Topo", "ACTIVE", now - 20.0, explicit_role="orchestrator")
    # Registra s1 com caminho Windows bruto (C:\...\wt_a) e s2 em wt_b.
    store.register_sub_orchestrator_spawn(t1, s1, workspace_path=str(wt_a.resolve()), repo_root=repo_root, now_ts=now - 15.0)
    store.register_sub_orchestrator_spawn(t1, s2, workspace_path=str(wt_b.resolve()), repo_root=repo_root, now_ts=now - 14.0)
    binder.bind_child_session(c1, s1, "coder", now - 13.0)
    store.upsert_session(c1, repo_root, str(wt_a.resolve()), "m", "Edit A", "ACTIVE", now - 12.0, explicit_role="coder")
    graph.record_touched_file(s1, repo_root, "src/shared.py", now - 10.0)
    graph.record_touched_file(c1, repo_root, "src/shared.py", now - 3.0)
    graph.record_touched_file(s2, repo_root, "src/shared.py", now - 2.0)

    owners = graph.get_file_owners(repo_root, canonicalize_fs_path(wt_a), "src/shared.py", "other-root-34", now)
    assert len(owners) == 1 and owners[0]["conversation_id"] == s1 and owners[0]["touched_at"] == now - 3.0

    # PostToolUse invoke_subagent(orchestrator) canonicaliza Workspace antes de persistir.
    post_res = svc.on_post_tool_use({
        "conversationId": t1, "workspacePaths": [str(ws)],
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator", "Workspace": str(wt_b.resolve())}},
        "toolResult": {"conversationId": "sub-post-canon-34"},
    })
    assert post_res["root_session_id"] == "sub-post-canon-34"
    assert graph.get_effective_workspace_path("sub-post-canon-34", repo_root) == canonicalize_fs_path(wt_b)

    # #4a: ValueError em register_sub_orchestrator_spawn (tentando promover t1 que já tem filhos) não derruba PostToolUse direto.
    t_other = "topo-other-34"
    store.upsert_session(t_other, repo_root, repo_root, "m", "Outro Topo", "ACTIVE", now - 10.0, explicit_role="orchestrator")
    assert svc.on_post_tool_use({
        "conversationId": t_other, "workspacePaths": [str(ws)],
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "orchestrator"}},
        "toolResult": {"conversationId": t1},
    }) == {}

    # #4b: ValueError no meio do lote transcript_bindings não aborta demais vínculos do lote!
    (brain / t_other / ".system_generated" / "logs").mkdir(parents=True)
    tp_other = brain / t_other / ".system_generated" / "logs" / "transcript.jsonl"
    good_coder = "zzz-good-coder-34"
    tp_other.write_text("\n".join([
        json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "tool_calls": [
            {"name": "invoke_subagent", "args": {"TypeName": '"orchestrator"'}},
            {"name": "invoke_subagent", "args": {"TypeName": '"coder"'}},
        ]}),
        json.dumps({"step_index": 6, "type": "GENERIC", "content": f'Created the following subagent: {{"conversationId": "{t1}"}}'}),
        json.dumps({"step_index": 7, "type": "GENERIC", "content": f'Created the following subagent: {{"conversationId": "{good_coder}"}}'}),
    ]) + "\n", encoding="utf-8")
    batch_res = svc.on_post_tool_use({
        "conversationId": t_other, "workspacePaths": [str(ws)], "transcriptPath": str(tp_other),
        "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "coder"}},
    })
    assert batch_res.get("child_conversation_id") == good_coder
    assert store.get_session_identity(good_coder) == (t_other, "coder")

    # #4c: ValueError em _reconcile_runtime_child_binding (bind_child_session -> register_sub_orchestrator_spawn) não derruba PreToolUse!
    (brain / t_other / ".system_generated" / "tasks").mkdir(parents=True)
    (brain / t_other / ".system_generated" / "tasks" / "task-8001.log").write_text(f"- [agent:orchestrator] bad: running ({t1})\n", encoding="utf-8")
    _insert_spawn(store, parent_id=t_other, root_session_id=t_other, agent_role="orchestrator", repo_root=repo_root, spawned_at=now - 1.0, slots=1)
    t1_parent_holder = "topo-has-child-34"
    store.upsert_session(t1_parent_holder, repo_root, repo_root, "m", "Holder", "ACTIVE", now - 1.0, explicit_role="main")
    store.register_sub_orchestrator_spawn(t1_parent_holder, "sub-of-holder-34", workspace_path=canonicalize_fs_path(wt_a), repo_root=repo_root, now_ts=now - 1.0)
    (brain / t_other / ".system_generated" / "tasks" / "task-8002.log").write_text(f"- [agent:orchestrator] bad2: running ({t1_parent_holder})\n", encoding="utf-8")
    tp_holder = str(brain / t1_parent_holder / ".system_generated" / "logs" / "transcript.jsonl")
    assert svc.on_pre_tool_use({
        "conversationId": t1_parent_holder, "workspacePaths": [str(ws)], "transcriptPath": tp_holder,
        "toolCall": {"name": "read_file", "args": {"Path": "README.md"}},
    }) == {"decision": "allow"}
    assert store.get_parent_root_id(t1_parent_holder) == ""


def test_r3_mutation_kill_reconciliation_context_and_nonblocking_peer_dedup(tmp_path: Path) -> None:
    """Mata mutantes AST em subagent_binding_adapter:168 (And->Or) e presence_service:165 (And->Or)."""
    ws, repo_root = _setup_ws(tmp_path, "ws_r3_mut")
    wt_iso = ws / ".worktrees" / "iso"
    wt_iso.mkdir(parents=True)
    store, svc, now = PresenceStoreAdapter(), PresenceCoordService(), time.time()
    graph = PresenceGraphAdapter(store)
    topo = "topo-r3-mut"
    store.upsert_session(topo, repo_root, repo_root, "m", "Topo", "ACTIVE", now - 40.0, explicit_role="orchestrator")

    # 1) subagent_binding_adapter:168 (outer And->Or e inner And->Or):
    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) "
            "VALUES (?, ?, '', 'main', ?, ?, 'm', '', 'ACTIVE', ?, ?)",
            ("child-main-r3", topo, repo_root, repo_root, now - 30.0, now - 1.0),
        )
        conn.commit()
    assert store.get_reconciliation_context("child-main-r3", repo_root, now) == (False, "main", topo, [topo])
    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) "
            "VALUES (?, ?, ?, 'coder', ?, ?, 'm', '', 'ACTIVE', ?, ?)",
            ("coder-parent-r3", "coder-parent-r3", topo, repo_root, repo_root, now - 10.0, now - 1.0),
        )
        conn.commit()
    _insert_spawn(store, parent_id=topo, root_session_id=topo, agent_role="coder", repo_root=repo_root, spawned_at=now - 8.0, slots=1)
    assert store.get_reconciliation_context("coder-parent-r3", repo_root, now) == (False, "coder", "coder-parent-r3", [])

    # 2) presence_service:165 (And->Or): peer não-bloqueante em outro worktree (handshake=None) não re-injeta em pre-invocation.
    peer_wt = "peer-wt-r3-mut"
    store.upsert_session(peer_wt, repo_root, canonicalize_fs_path(wt_iso), "m", "Outro WT", "ACTIVE", now - 5.0, explicit_role="orchestrator")
    payload_topo = {"conversationId": topo, "agentName": "orchestrator", "workspacePaths": [str(ws)], "lastUserInput": "Check"}
    first_inj = svc.on_session_or_invocation(payload_topo, "session-start")
    assert "AVISO — OUTRO WORKTREE" in "\n".join(extract_injected_messages(first_inj))
    assert svc.on_session_or_invocation(payload_topo, "pre-invocation") == {}

    # Também valida o ramo inverso: peer bloqueante no mesmo workspace COM handshake já enviado não re-injeta em pre-invocation.
    peer_same = "peer-same-r3-mut"
    store.upsert_session(peer_same, repo_root, repo_root, "m", "Outro Topo", "ACTIVE", now - 2.0, explicit_role="orchestrator")
    graph.record_handshake(topo, peer_same, repo_root, "alinhado", now - 1.0)
    second_inj = svc.on_session_or_invocation(payload_topo, "session-start")
    assert "[PRESENCE-MESH]" in "\n".join(extract_injected_messages(second_inj))
    assert svc.on_session_or_invocation(payload_topo, "pre-invocation") == {}

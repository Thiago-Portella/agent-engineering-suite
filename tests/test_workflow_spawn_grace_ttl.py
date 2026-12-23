# Role: adapter
"""Testes TDD para TTL dedicado de pools de workflow (WORKFLOW_SPAWN_GRACE_SECONDS = 1800s vs SUBAGENT_GRACE_SECONDS = 120s)."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from suite.adapters import presence_store_adapter as psa
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import resolve_repo_root
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter, query_reconciliation_context


def _setup_repo(tmp_path: Path, name: str) -> str:
    ws = tmp_path / name
    ws.mkdir(parents=True)
    return resolve_repo_root([str(ws)])[0]


def _remaining_slots(store: PresenceStoreAdapter, parent_id: str, agent_role: str) -> int:
    with closing(store.connect()) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(remaining_slots), 0) FROM subagent_spawns WHERE parent_id = ? AND agent_role = ?;",
            (parent_id, agent_role),
        ).fetchone()
    return int(row[0]) if row is not None else 0


def _assert_sqlite_ok(conn: sqlite3.Connection) -> None:
    assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_multiphase_workflow_children_bind_to_parent_after_20min_phase1_and_survive_unrelated_spawns(tmp_path: Path) -> None:
    """Reproduz blind_review_gate(run_verify=True) > 20min com peer ativo e spawns não relacionados no mesmo repo."""
    repo, store, t0, t_mid, t1 = _setup_repo(tmp_path, "ws_phase1_20min"), PresenceStoreAdapter(), 10_000.0, 10_600.0, 11_203.0
    graph = PresenceGraphAdapter(store)

    # Arrange: root-m7 abre pool de workflow (32 slots) + spawn pontual coder; watchdog-root ativo em paralelo.
    store.upsert_session("root-m7", repo, repo, "m", "Orquestrar Spec M7", "ACTIVE", t0, explicit_role="orchestrator")
    store.upsert_session("watchdog-root", repo, repo, "m", "Watchdog paralelo", "ACTIVE", t0, explicit_role="main")
    graph.record_subagent_spawn("root-m7", repo, t0, agent_role="subagent", slots=32)
    graph.record_subagent_spawn("root-m7", repo, t0, agent_role="coder", slots=1)

    # Act 1 (T0 + 600s > 240s): outro chat dispara spawn coder -> purga coder antigo de T0, mas preserva pool de workflow.
    graph.record_subagent_spawn("watchdog-root", repo, t_mid, agent_role="coder", slots=1)
    assert _remaining_slots(store, "root-m7", "subagent") == 32
    assert _remaining_slots(store, "root-m7", "coder") == 0
    assert _remaining_slots(store, "watchdog-root", "coder") == 1

    # Act 2 (T0 + 1203s = 20min, ambos os chats de topo ACTIVE): filhos da Fase 2 vinculam-se a root-m7.
    store.mark_session_status("root-m7", "ACTIVE", t1 - 5.0)
    store.mark_session_status("watchdog-root", "ACTIVE", t1 - 5.0)
    root_spec = store.upsert_session("rev-spec", repo, repo, "m", "Auditoria adversarial cega da spec M7", "ACTIVE", t1, is_workflow_child=True)
    root_sec = store.upsert_session("rev-sec", repo, repo, "m", "Auditoria de segurança cega", "ACTIVE", t1 + 0.5, explicit_role="security-reviewer", is_workflow_child=True)
    assert root_spec == "root-m7"
    assert store.get_session_identity("rev-spec") == ("root-m7", "subagent")
    assert root_sec == "root-m7"
    assert store.get_session_identity("rev-sec") == ("root-m7", "security-reviewer")
    assert _remaining_slots(store, "root-m7", "subagent") == 30

    # Vínculo direto prévio (direct_binding) também consome slot do pool de workflow após 20 min.
    SubagentBindingAdapter(store).bind_child_session("rev-bound", "root-m7", "spec-reviewer", t1 + 1.0)
    root_bound = store.upsert_session("rev-bound", repo, repo, "m", "Auditoria direta", "ACTIVE", t1 + 1.5, is_workflow_child=True)
    assert root_bound == "root-m7"
    assert store.get_session_identity("rev-bound") == ("root-m7", "spec-reviewer")
    assert _remaining_slots(store, "root-m7", "subagent") == 29

    # Contexto de reconciliação aos 20 min inclui root-m7 tanto para rev-spec quanto para sessão main recém-chegada.
    has_dir, ex_role, ex_root, cands_spec = store.get_reconciliation_context("rev-spec", repo, t1 + 2.0)
    assert has_dir is False and ex_role == "subagent" and ex_root == "root-m7" and "root-m7" in cands_spec
    store.upsert_session("rev-orphan-main", repo, repo, "m", "Inicial", "ACTIVE", t1 + 2.0, is_workflow_child=False)
    _, _, _, cands_orphan = store.get_reconciliation_context("rev-orphan-main", repo, t1 + 2.5)
    assert "root-m7" in cands_orphan

    assert psa.SUBAGENT_GRACE_SECONDS == 120.0
    assert getattr(psa, "WORKFLOW_SPAWN_GRACE_SECONDS", None) == 1800.0
    with closing(store.connect()) as conn:
        _assert_sqlite_ok(conn)


def test_workflow_spawn_pool_expires_strictly_after_workflow_grace_seconds_and_never_captures_human_top_chat(tmp_path: Path) -> None:
    """Chat humano nunca é capturado; pool de workflow expira estritamente após 1800s; coder pontual expira após 120s."""
    repo_wf, repo_sp, store, t0 = _setup_repo(tmp_path, "ws_wf_expiry"), _setup_repo(tmp_path, "ws_specific_expiry"), PresenceStoreAdapter(), 20_000.0
    graph, wf_grace = PresenceGraphAdapter(store), float(getattr(psa, "WORKFLOW_SPAWN_GRACE_SECONDS", 1800.0))

    # Arrange: 2 pais ativos em cada repo para impedir fallback por pai único ativo.
    store.upsert_session("root-m7", repo_wf, repo_wf, "m", "Workflow ativo", "ACTIVE", t0, explicit_role="orchestrator")
    store.upsert_session("peer-top", repo_wf, repo_wf, "m", "Peer ativo", "ACTIVE", t0, explicit_role="main")
    graph.record_subagent_spawn("root-m7", repo_wf, t0, agent_role="subagent", slots=32)

    store.upsert_session("sp-parent-1", repo_sp, repo_sp, "m", "Pai 1", "ACTIVE", t0, explicit_role="orchestrator")
    store.upsert_session("sp-parent-2", repo_sp, repo_sp, "m", "Pai 2", "ACTIVE", t0, explicit_role="main")
    graph.record_subagent_spawn("sp-parent-1", repo_sp, t0, agent_role="coder", slots=1)

    # 1) Spawn pontual coder expira após SUBAGENT_GRACE_SECONDS + 1.0 (121s) — não herda 1800s.
    t_coder_exp = t0 + psa.SUBAGENT_GRACE_SECONDS + 1.0
    store.mark_session_status("sp-parent-1", "ACTIVE", t_coder_exp - 5.0)
    store.mark_session_status("sp-parent-2", "ACTIVE", t_coder_exp - 5.0)
    assert store.upsert_session("late-coder", repo_sp, repo_sp, "m", "", "ACTIVE", t_coder_exp, explicit_role="coder") == "late-coder"
    assert store.get_session_identity("late-coder") == ("late-coder", "coder")
    assert _remaining_slots(store, "sp-parent-1", "coder") == 1
    # Purga de spawn específico respeita 2x SUBAGENT_GRACE_SECONDS (240s): sobrevive em T0+180s e é purgado em T0+241s.
    graph.record_subagent_spawn("sp-parent-2", repo_sp, t0 + 180.0, agent_role="reviewer", slots=1)
    assert _remaining_slots(store, "sp-parent-1", "coder") == 1
    graph.record_subagent_spawn("sp-parent-2", repo_sp, t0 + 241.0, agent_role="reviewer", slots=1)
    assert _remaining_slots(store, "sp-parent-1", "coder") == 0

    # 2) Novo chat humano em T0 + 500s (dentro dos 1800s) nunca é capturado pelo pool de workflow.
    t_mid = t0 + 500.0
    store.mark_session_status("root-m7", "ACTIVE", t_mid - 5.0)
    store.mark_session_status("peer-top", "ACTIVE", t_mid - 5.0)
    human_root = store.upsert_session(
        "human-top", repo_wf, repo_wf, "m", "Nova tarefa humana", "ACTIVE", t_mid, explicit_role="", is_workflow_child=False,
    )
    assert human_root == "human-top"
    assert store.get_session_identity("human-top") == ("human-top", "main")
    assert _remaining_slots(store, "root-m7", "subagent") == 32

    # 3) Fronteira exata (T0 + 1800.0): pool ainda válido (<= 1800s).
    t_edge = t0 + wf_grace
    store.mark_session_status("root-m7", "ACTIVE", t_edge - 5.0)
    store.mark_session_status("peer-top", "ACTIVE", t_edge - 5.0)
    edge_root = store.upsert_session("wf-at-edge", repo_wf, repo_wf, "m", "Prompt na borda", "ACTIVE", t_edge, is_workflow_child=True)
    assert edge_root == "root-m7"
    assert _remaining_slots(store, "root-m7", "subagent") == 31

    # 4) Estritamente após 1800s (T2 = T0 + 1801.0): filho não consome pool expirado e novo spawn purga o pool de T0.
    t2 = t0 + wf_grace + 1.0
    store.mark_session_status("root-m7", "ACTIVE", t2 - 5.0)
    store.mark_session_status("peer-top", "ACTIVE", t2 - 5.0)
    exp_root = store.upsert_session("wf-expired", repo_wf, repo_wf, "m", "Prompt tardio", "ACTIVE", t2, is_workflow_child=True)
    assert exp_root == "wf-expired"
    assert store.get_session_identity("wf-expired") == ("wf-expired", "main")
    assert _remaining_slots(store, "root-m7", "subagent") == 31

    graph.record_subagent_spawn("peer-top", repo_wf, t2, agent_role="coder", slots=1)
    assert _remaining_slots(store, "root-m7", "subagent") == 0
    assert _remaining_slots(store, "peer-top", "coder") == 1
    assert psa.SUBAGENT_GRACE_SECONDS == 120.0
    assert getattr(psa, "WORKFLOW_SPAWN_GRACE_SECONDS", None) == 1800.0


def test_sub_orchestrator_wf_pool_uses_workflow_grace_while_direct_orchestrator_uses_subagent_grace(tmp_path: Path) -> None:
    """sub_orchestrator_wf usa 1800s em reconciliação/consumo/promoção; orchestrator direto e spawns pontuais seguem 120s."""
    repo = _setup_repo(tmp_path, "ws_sub_orch_grace")
    repo_tree_sp = _setup_repo(tmp_path, "ws_tree_specific")
    repo_tree_wf = _setup_repo(tmp_path, "ws_tree_workflow")
    store = PresenceStoreAdapter()
    graph = PresenceGraphAdapter(store)
    t0, t_mid = 30_000.0, 30_500.0

    # Arrange em repo principal: topo-wf (sub_orchestrator_wf) e topo-direct (orchestrator pontual) registrados em T0.
    store.upsert_session("topo-wf", repo, repo, "m", "Spec Wave", "ACTIVE", t0, explicit_role="orchestrator")
    store.upsert_session("topo-direct", repo, repo, "m", "Invoke Sub Orch", "ACTIVE", t0, explicit_role="orchestrator")
    graph.record_subagent_spawn("topo-wf", repo, t0, agent_role="sub_orchestrator_wf", slots=4)
    graph.record_subagent_spawn("topo-direct", repo, t0, agent_role="orchestrator", slots=1)

    store.mark_session_status("topo-wf", "ACTIVE", t_mid - 5.0)
    store.mark_session_status("topo-direct", "ACTIVE", t_mid - 5.0)

    # 1) list_orchestrator_reconciliation_parents vê topo-wf (1800s), mas exclui topo-direct expirado (> 120s).
    store.upsert_session("sub-recon", repo, repo, "m", "Sub pendente", "ACTIVE", t_mid, explicit_role="orchestrator", is_workflow_child=False)
    assert graph.list_orchestrator_reconciliation_parents("sub-recon", repo, t_mid + 1.0, include_active_top=False) == ["topo-wf"]

    # 2) _consume_sub_orchestrator_spawn via upsert_session: direto expirado não vincula; workflow child consome topo-wf.
    store.upsert_session("sub-dir-exp", repo, repo, "m", "", "ACTIVE", t_mid + 2.0, explicit_role="orchestrator", is_workflow_child=False)
    assert store.get_parent_root_id("sub-dir-exp") == ""
    assert _remaining_slots(store, "topo-direct", "orchestrator") == 1

    store.upsert_session("sub-wf-1", repo, repo, "m", "Spec A", "ACTIVE", t_mid + 3.0, explicit_role="orchestrator", is_workflow_child=True)
    assert store.get_session_identity("sub-wf-1") == ("sub-wf-1", "orchestrator")
    assert store.get_parent_root_id("sub-wf-1") == "topo-wf"
    assert _remaining_slots(store, "topo-wf", "sub_orchestrator_wf") == 3
    assert _remaining_slots(store, "topo-direct", "orchestrator") == 1

    # 3) register_sub_orchestrator_spawn consome slot de sub_orchestrator_wf (1800s), mas não o orchestrator expirado (> 120s).
    reg_wf = store.register_sub_orchestrator_spawn("topo-wf", "sub-reg-wf", repo_root=repo, now_ts=t_mid + 4.0)
    assert reg_wf["parent_root_id"] == "topo-wf"
    assert _remaining_slots(store, "topo-wf", "sub_orchestrator_wf") == 2
    store.register_sub_orchestrator_spawn("topo-direct", "sub-reg-dir", repo_root=repo, now_ts=t_mid + 4.5)
    assert _remaining_slots(store, "topo-direct", "orchestrator") == 1

    # 4) _try_promote_detached_sub_orchestrator: promove sub_orchestrator_wf em 500s, recusa orchestrator direto expirado.
    with closing(store.connect()) as conn:
        assert store._try_promote_detached_sub_orchestrator(conn, "det-dir", repo, t_mid + 5.0, "orchestrator", is_workflow_child=False) == ""
        assert store._try_promote_detached_sub_orchestrator(conn, "det-wf", repo, t_mid + 5.0, "", is_workflow_child=True) == "topo-wf"
        conn.commit()
    assert _remaining_slots(store, "topo-wf", "sub_orchestrator_wf") == 1
    assert _remaining_slots(store, "topo-direct", "orchestrator") == 1

    # 5) _find_root_from_spawn_or_tree e guarda de pool 'subagent' em _try_promote_detached_sub_orchestrator aos 500s.
    store.upsert_session("p-sp-1", repo_tree_sp, repo_tree_sp, "m", "P1", "ACTIVE", t_mid - 5.0, explicit_role="orchestrator")
    store.upsert_session("p-sp-2", repo_tree_sp, repo_tree_sp, "m", "P2", "ACTIVE", t_mid - 5.0, explicit_role="main")
    graph.record_subagent_spawn("p-sp-1", repo_tree_sp, t0, agent_role="coder", slots=1)

    store.upsert_session("p-wf-1", repo_tree_wf, repo_tree_wf, "m", "W1", "ACTIVE", t_mid - 5.0, explicit_role="orchestrator")
    store.upsert_session("p-wf-2", repo_tree_wf, repo_tree_wf, "m", "W2", "ACTIVE", t_mid - 5.0, explicit_role="main")
    graph.record_subagent_spawn("p-wf-1", repo_tree_wf, t0, agent_role="subagent", slots=8)
    graph.record_subagent_spawn("p-wf-1", repo_tree_wf, t0, agent_role="sub_orchestrator_wf", slots=2)

    with closing(store.connect()) as conn:
        assert store._find_root_from_spawn_or_tree(conn, "probe-sp", repo_tree_sp, t_mid) == "probe-sp"
        assert store._find_root_from_spawn_or_tree(conn, "probe-wf", repo_tree_wf, t_mid) == "p-wf-1"
        # Pool genérico 'subagent' vivo em 500s bloqueia sequestro por sub_orchestrator_wf quando norm_explicit == "".
        assert store._try_promote_detached_sub_orchestrator(conn, "probe-dag", repo_tree_wf, t_mid, "", is_workflow_child=True) == ""
        _assert_sqlite_ok(conn)
    graph.record_subagent_spawn("p-sp-1", repo_tree_sp, t_mid - 10.0, agent_role="coder", slots=1)
    with closing(store.connect()) as conn:
        assert store._find_root_from_spawn_or_tree(conn, "probe-sp-fresh", repo_tree_sp, t_mid) == "p-sp-1"


def test_query_reconciliation_context_honors_workflow_grace_for_generic_and_subagent_grace_for_specific(tmp_path: Path) -> None:
    """query_reconciliation_context inclui pools de workflow em T0+500s, exclui spawn específico expirado e respeita 1800s."""
    repo = _setup_repo(tmp_path, "ws_recon_ctx")
    store = PresenceStoreAdapter()
    t0, t_mid = 40_000.0, 40_500.0
    wf_grace = float(getattr(psa, "WORKFLOW_SPAWN_GRACE_SECONDS", 1800.0))

    # Arrange: insere spawns diretamente para garantir que o coder expirado de T0 esteja fisicamente na tabela durante a consulta.
    with closing(store.connect()) as conn:
        conn.executemany(
            "INSERT INTO subagent_spawns (parent_id, root_session_id, agent_role, remaining_slots, repo_root, spawned_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("parent-wf-sub", "parent-wf-sub", "subagent", 32, repo, t0),
                ("parent-wf-orch", "parent-wf-orch", "sub_orchestrator_wf", 2, repo, t0),
                ("parent-specific-exp", "parent-specific-exp", "coder", 1, repo, t0),
                ("parent-specific-fresh", "parent-specific-fresh", "coder", 1, repo, t_mid - 10.0),
            ],
        )
        conn.commit()

    store.upsert_session("orphan-main", repo, repo, "m", "Sessão inicial", "ACTIVE", t_mid, is_workflow_child=False)
    with closing(store.connect()) as conn:
        conn.execute(
            "INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) "
            "VALUES (?, ?, '', 'coder', ?, ?, 'm', '', 'ACTIVE', ?, ?)",
            ("child-bound", "parent-existing", repo, repo, t_mid, t_mid),
        )
        conn.commit()

        # Caminho 1: sessão main órfã (root == conv)
        has_d1, role1, root1, cands1 = query_reconciliation_context(
            conn, "orphan-main", repo, t_mid + 1.0,
            spawn_grace_sec=psa.SUBAGENT_GRACE_SECONDS, heartbeat_ttl_sec=psa.ACTIVE_HEARTBEAT_TTL_SECONDS,
        )
        assert has_d1 is False and role1 == "main" and root1 == "orphan-main"
        assert "parent-wf-sub" in cands1
        assert "parent-wf-orch" in cands1
        assert "parent-specific-fresh" in cands1
        assert "parent-specific-exp" not in cands1

        # Caminho 2: sessão já vinculada sem direct_binding (root != conv)
        has_d2, role2, root2, cands2 = query_reconciliation_context(
            conn, "child-bound", repo, t_mid + 1.0,
            spawn_grace_sec=psa.SUBAGENT_GRACE_SECONDS, heartbeat_ttl_sec=psa.ACTIVE_HEARTBEAT_TTL_SECONDS,
        )
        assert has_d2 is False and role2 == "coder" and root2 == "parent-existing"
        assert "parent-existing" in cands2 and "parent-wf-sub" in cands2 and "parent-wf-orch" in cands2
        assert "parent-specific-fresh" in cands2 and "parent-specific-exp" not in cands2

        # Na borda exata (T0 + 1800s), pools de T0 ainda estão ativos; após 1800s (T0 + 1801s), expiram.
        t_edge = t0 + wf_grace
        conn.execute(
            "INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) "
            "VALUES (?, ?, '', 'main', ?, ?, 'm', 'Borda', 'ACTIVE', ?, ?)",
            ("orphan-edge", "orphan-edge", repo, repo, t_edge, t_edge),
        )
        t_exp = t0 + wf_grace + 1.0
        conn.execute(
            "INSERT INTO agent_sessions (conversation_id, root_session_id, parent_root_id, agent_role, repo_root, workspace_path, model_name, current_task, status, started_at, last_heartbeat_at) "
            "VALUES (?, ?, '', 'main', ?, ?, 'm', 'Tarde', 'ACTIVE', ?, ?)",
            ("orphan-late", "orphan-late", repo, repo, t_exp, t_exp),
        )
        conn.commit()
        _, _, _, cands_edge = query_reconciliation_context(
            conn, "orphan-edge", repo, t_edge,
            spawn_grace_sec=psa.SUBAGENT_GRACE_SECONDS, heartbeat_ttl_sec=psa.ACTIVE_HEARTBEAT_TTL_SECONDS,
        )
        assert "parent-wf-sub" in cands_edge and "parent-wf-orch" in cands_edge
        _, _, _, cands_exp = query_reconciliation_context(
            conn, "orphan-late", repo, t_exp,
            spawn_grace_sec=psa.SUBAGENT_GRACE_SECONDS, heartbeat_ttl_sec=psa.ACTIVE_HEARTBEAT_TTL_SECONDS,
        )
        assert cands_exp == []
        _assert_sqlite_ok(conn)

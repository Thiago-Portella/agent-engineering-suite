# Role: adapter
"""Testes determinísticos da Spec 0036 (c0036-05): isolamento cross-workspace do lembrete [SUITE-COMMIT]."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.session_runtime_state_adapter import has_uncommitted_git_changes
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.services.jit_memory_service import drain_pre_invocation_jit_blocks
from suite.services.session_lifecycle_service import finalize_approved_stop_session
from suite.services.workspace_doctor_service import session_bundle


def _clone_git_repo(template_git_repo: Path, dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template_git_repo / ".git", dest / ".git")
    shutil.copy2(template_git_repo / "README.md", dest / "README.md")
    return dest


def _seed_verified_session(
    root_id: str,
    ws_ide: Path | None,
    touched_files: list[Path],
    *,
    store: PresenceStoreAdapter,
) -> dict[str, object]:
    ws_str = str(ws_ide) if ws_ide is not None else ""
    store.upsert_session(root_id, ws_str, ws_str, "main", "commit-cross-ws", "ACTIVE", 100.0)
    vstore = VerificationStoreAdapter(store)
    for fpath in touched_files:
        vstore.mark_tree_dirty(root_id, str(fpath), is_new_file=False, repo_root=ws_str)
    if touched_files:
        vstore.mark_tree_verified(root_id, "pytest", "digest-ok")
    return {
        "conversationId": root_id,
        "workspacePaths": [ws_str] if ws_ide is not None else [],
        "terminationReason": "NO_TOOL_CALL",
        "fullyIdle": True,
    }


def test_cross_workspace_dirty_ide_clean_target_does_not_emit_commit_reminder_and_closes_manifest(
    tmp_path: Path, template_git_repo: Path
) -> None:
    """(a) ws_ide sujo + ws_target limpo + touched_files em ws_target -> NÃO emite [SUITE-COMMIT] e fecha manifesto."""
    ws_ide = _clone_git_repo(template_git_repo, tmp_path / "repo_a_ide_dirty")
    (ws_ide / "other_chat_change.txt").write_text("sujeira de outra conversa\n", encoding="utf-8")
    ws_target = _clone_git_repo(template_git_repo, tmp_path / "repo_b_target_clean")

    assert has_uncommitted_git_changes(str(ws_ide)) is True
    assert has_uncommitted_git_changes(str(ws_target)) is False

    store = PresenceStoreAdapter(tmp_path / "presence_a.db")
    root_id = "cw-commit-clean-target"
    session_bundle(str(ws_ide), "init", root_id, goal="Sessão cross-repo", mode="light")
    manifest_path = ws_ide / ".tmp" / "sessions" / root_id / ".manifest.json"
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "active"

    payload = _seed_verified_session(root_id, ws_ide, [ws_target / "README.md"], store=store)
    res = finalize_approved_stop_session(payload, {"decision": "allow"}, store=store)

    assert res == {"decision": "allow"}
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "completed"
    assert drain_pre_invocation_jit_blocks({"conversationId": root_id}, store=store) == []


def test_cross_workspace_clean_ide_dirty_target_emits_commit_reminder(
    tmp_path: Path, template_git_repo: Path
) -> None:
    """(b) ws_ide limpo + ws_target sujo + touched_files em ws_target -> EMITE [SUITE-COMMIT]."""
    ws_ide = _clone_git_repo(template_git_repo, tmp_path / "repo_a_ide_clean")
    ws_target = _clone_git_repo(template_git_repo, tmp_path / "repo_b_target_dirty")
    target_mod = ws_target / "src" / "feature_policy.py"
    target_mod.parent.mkdir(parents=True, exist_ok=True)
    target_mod.write_text("# Role: policy\nVAL = 1\n", encoding="utf-8")

    assert has_uncommitted_git_changes(str(ws_ide)) is False
    assert has_uncommitted_git_changes(str(ws_target)) is True

    store = PresenceStoreAdapter(tmp_path / "presence_b.db")
    root_id = "cw-commit-dirty-target"
    payload = _seed_verified_session(root_id, ws_ide, [target_mod], store=store)
    res = finalize_approved_stop_session(payload, {"decision": "allow"}, store=store)

    assert res == {"decision": "allow"}
    drained = drain_pre_invocation_jit_blocks({"conversationId": root_id}, store=store)
    assert len(drained) == 1
    assert "smart-commit-worktrees" in drained[0]
    assert "Conventional Commit" in drained[0]
    assert "git push" in drained[0]


def test_same_repo_session_preserves_dirty_and_clean_commit_reminder_behavior(
    tmp_path: Path, template_git_repo: Path
) -> None:
    """(c) Sessão normal no mesmo repo (touched_files em ws_ide) preserva emissão em repo sujo e silêncio em repo limpo."""
    ws_dirty = _clone_git_repo(template_git_repo, tmp_path / "same_repo_dirty")
    dirty_mod = ws_dirty / "src" / "local_policy.py"
    dirty_mod.parent.mkdir(parents=True, exist_ok=True)
    dirty_mod.write_text("# Role: policy\nX = 2\n", encoding="utf-8")
    ws_clean = _clone_git_repo(template_git_repo, tmp_path / "same_repo_clean")

    store = PresenceStoreAdapter(tmp_path / "presence_c.db")
    payload_dirty = _seed_verified_session("same-dirty", ws_dirty, [dirty_mod], store=store)
    assert finalize_approved_stop_session(payload_dirty, {"decision": "allow"}, store=store) == {"decision": "allow"}
    drained_dirty = drain_pre_invocation_jit_blocks({"conversationId": "same-dirty"}, store=store)
    assert len(drained_dirty) == 1 and "smart-commit-worktrees" in drained_dirty[0]

    payload_clean = _seed_verified_session("same-clean", ws_clean, [ws_clean / "README.md"], store=store)
    assert finalize_approved_stop_session(payload_clean, {"decision": "allow"}, store=store) == {"decision": "allow"}
    assert drain_pre_invocation_jit_blocks({"conversationId": "same-clean"}, store=store) == []


def test_readonly_session_with_empty_touched_files_never_emits_commit_reminder(
    tmp_path: Path, template_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(d) Sessão somente leitura (touched_files=[]) não emite [SUITE-COMMIT] nem consulta git status por sujeira alheia."""
    import suite.services.session_lifecycle_service as sls

    ws_ide = _clone_git_repo(template_git_repo, tmp_path / "repo_a_ro_dirty")
    (ws_ide / "unrelated.txt").write_text("sujeira\n", encoding="utf-8")
    assert has_uncommitted_git_changes(str(ws_ide)) is True

    git_calls: list[str] = []

    def _spy_git(ws: str) -> bool:
        git_calls.append(ws)
        return True

    monkeypatch.setattr(sls, "has_uncommitted_git_changes", _spy_git)
    store = PresenceStoreAdapter(tmp_path / "presence_d.db")
    payload = _seed_verified_session("ro-empty-touched", ws_ide, [], store=store)
    res = finalize_approved_stop_session(payload, {"decision": "allow"}, store=store)

    assert res == {"decision": "allow"}
    assert git_calls == []
    assert drain_pre_invocation_jit_blocks({"conversationId": "ro-empty-touched"}, store=store) == []


def test_cross_workspace_boundaries_non_git_target_empty_workspaces_and_same_repo_subdir(
    tmp_path: Path, template_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bordas fail-closed: alvo sem .git, workspacePaths vazio e subdiretório irmão do mesmo repositório Git."""
    store = PresenceStoreAdapter(tmp_path / "presence_edges.db")

    # 1. IDE sujo + alvo externo sem .git (apenas .agents/project.db + pyproject.toml) -> NÃO emite [SUITE-COMMIT].
    ws_ide_dirty = _clone_git_repo(template_git_repo, tmp_path / "edge_ide_dirty")
    (ws_ide_dirty / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    ws_nongit = tmp_path / "edge_target_nongit"
    (ws_nongit / ".agents").mkdir(parents=True)
    (ws_nongit / ".agents" / "project.db").write_bytes(b"")
    (ws_nongit / "pyproject.toml").write_text("[project]\nname='nongit'\n", encoding="utf-8")
    nongit_mod = ws_nongit / "src" / "a.py"
    nongit_mod.parent.mkdir(parents=True)
    nongit_mod.write_text("# Role: policy\nA = 1\n", encoding="utf-8")

    p_nongit = _seed_verified_session("edge-nongit", ws_ide_dirty, [nongit_mod], store=store)
    assert finalize_approved_stop_session(p_nongit, {"decision": "allow"}, store=store) == {"decision": "allow"}
    assert drain_pre_invocation_jit_blocks({"conversationId": "edge-nongit"}, store=store) == []

    # 2. workspacePaths vazio (mesmo com cwd no repo alvo) + touched_files em repo Git sujo -> EMITE [SUITE-COMMIT].
    ws_target_dirty = _clone_git_repo(template_git_repo, tmp_path / "edge_target_dirty")
    t_mod = ws_target_dirty / "src" / "b.py"
    t_mod.parent.mkdir(parents=True)
    t_mod.write_text("# Role: policy\nB = 2\n", encoding="utf-8")
    monkeypatch.chdir(ws_target_dirty)
    p_empty_ws = _seed_verified_session("edge-empty-ws", None, [t_mod], store=store)
    assert finalize_approved_stop_session(p_empty_ws, {"decision": "allow"}, store=store) == {"decision": "allow"}
    drained_empty = drain_pre_invocation_jit_blocks({"conversationId": "edge-empty-ws"}, store=store)
    assert len(drained_empty) == 1 and "smart-commit-worktrees" in drained_empty[0]

    # 3. IDE aberto em subdiretório sem .git próprio (outer/sub_a) de um repo Git sujo e edição em outer/sub_b ->
    # resolve_repo_root reconhece mesmo repositório (não cross-repo) e preserva contrato original (sem [SUITE-COMMIT]).
    outer = _clone_git_repo(template_git_repo, tmp_path / "edge_outer_repo")
    sub_ide = outer / "sub_a"
    sub_ide.mkdir(parents=True)
    sub_mod = outer / "sub_b" / "c.py"
    sub_mod.parent.mkdir(parents=True)
    sub_mod.write_text("# Role: policy\nC = 3\n", encoding="utf-8")
    p_subdir = _seed_verified_session("edge-subdir", sub_ide, [sub_mod], store=store)
    assert finalize_approved_stop_session(p_subdir, {"decision": "allow"}, store=store) == {"decision": "allow"}
    assert drain_pre_invocation_jit_blocks({"conversationId": "edge-subdir"}, store=store) == []

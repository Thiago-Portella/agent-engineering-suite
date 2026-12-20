# Role: adapter
"""Testes TDD Red da Spec 0013 (c1, c2, c3, c7): verify_receipt, mutação AST isolada, cache SHA-256 e export SQL."""

from __future__ import annotations

import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, strategies as st

from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.verification_state_adapter import execute_mutation_trial
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.services.project_db_service import project_init, project_migrate_legacy, project_upsert_note
from suite.services.review_certification_service import get_tree_gate_status, verify_workspace_suite

ROOT = Path(__file__).resolve().parent.parent


def _completed(returncode: int = 0, stdout: str = "4 passed in 0.04s\n", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["pytest"], returncode=returncode, stdout=stdout, stderr=stderr)


def _seed_python_ws(tmp_path: Path, name: str) -> tuple[Path, Path, Path]:
    ws = tmp_path / name
    (ws / "src" / "pkg").mkdir(parents=True, exist_ok=True)
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    mod = ws / "src" / "pkg" / "rules.py"
    mod.write_text("# Role: policy\ndef is_positive(x: int) -> bool:\n    return x > 0 and x != 99\n", encoding="utf-8")
    test_mod = ws / "tests" / "test_rules.py"
    test_mod.write_text("# Role: adapter\nfrom pkg.rules import is_positive\n\ndef test_pos() -> None:\n    assert is_positive(1)\n", encoding="utf-8")
    return ws, mod, test_mod


# --- 0013-c1: verify_receipt e prompts dos revisores/coder ---

def test_c1_verify_receipt_valid_after_verify_and_invalid_after_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, mod, _ = _seed_python_ws(tmp_path, "c1_receipt")
    store = PresenceStoreAdapter()
    store.upsert_session("r-c1", str(ws), str(ws), "m", "spec0013", "ACTIVE", 10.0)
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("r-c1", str(mod), is_new_file=False, repo_root=str(ws))

    monkeypatch.setattr("suite.adapters.verification_state_adapter.resolve_real_python_executable", lambda: "python")

    def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        # Análise estática e suíte completa passam; ensaios de mutação via pytest matam o mutante
        is_mut = "-m" in argv and "pytest" in argv and any("test_rules.py" in str(a) for a in argv)
        return _completed(1, "1 failed\n") if is_mut else _completed(0, "3 passed in 0.02s\n")

    monkeypatch.setattr("suite.adapters.verification_state_adapter.run_silent", fake_run)
    res = verify_workspace_suite(str(ws), conv_id="r-c1")
    assert res["ok"] is True, res.get("error")

    status_ok = get_tree_gate_status(str(ws), conv_id="r-c1")
    assert "verify_receipt" in status_ok
    receipt = status_ok["verify_receipt"]
    assert receipt["valid"] is True
    assert receipt["static_passed"] is True
    assert receipt["smoke_passed"] is True
    assert receipt["files_digest"] == status_ok["files_digest"] and receipt["files_digest"] != ""
    assert float(receipt["verified_at"]) > 0.0
    assert str(receipt["command"]).strip() != ""
    assert int(receipt["mutants_survived"]) == 0

    mod.write_text("# Role: policy\ndef is_positive(x: int) -> bool:\n    return x >= 1\n", encoding="utf-8")
    vstore.mark_tree_dirty("r-c1", str(mod), is_new_file=False, repo_root=str(ws))
    status_dirty = get_tree_gate_status(str(ws), conv_id="r-c1")
    assert status_dirty["verify_receipt"]["valid"] is False


def test_c1_agent_prompts_cite_verify_receipt_and_fast_mutation_within_limit() -> None:
    spec_rev = (ROOT / "agents" / "spec-reviewer.md").read_text(encoding="utf-8")
    sec_rev = (ROOT / "agents" / "security-reviewer.md").read_text(encoding="utf-8")
    coder = (ROOT / "agents" / "coder.md").read_text(encoding="utf-8")

    assert "verify_receipt" in spec_rev
    assert "verify_receipt" in sec_rev
    assert "mutation-check --fast" not in coder
    assert "suite-cli verify" in coder and "test-engineer" in coder
    assert len(spec_rev.splitlines()) <= 80
    assert len(sec_rev.splitlines()) <= 80


# --- 0013-c2: mutation_scope_policy + isolamento de arquivo, -x/--maxfail=1 e fail-fast ---

def test_c2_mutation_scope_policy_ast_selection_and_autoload() -> None:
    from suite.policies.mutation_scope_policy import (
        find_referencing_test_files,
        should_disable_pytest_autoload,
    )

    test_sources = {
        "tests/test_alpha.py": "from suite.policies.alpha_policy import calc\ndef test_a(): assert calc(1)\n",
        "tests/test_beta.py": "import suite.policies.beta_policy\ndef test_b(): assert True is not False\n",
        "tests/test_hyp.py": "from hypothesis import given\nfrom suite.policies.alpha_policy import calc\n@given(x=1)\ndef test_h(x): assert calc(x)\n",
    }
    selected = find_referencing_test_files("src/suite/policies/alpha_policy.py", test_sources)
    assert set(selected) == {"tests/test_alpha.py", "tests/test_hyp.py"}

    fallback = find_referencing_test_files("src/suite/policies/unreferenced_policy.py", test_sources)
    assert set(fallback) == set(test_sources.keys())

    assert should_disable_pytest_autoload({"tests/test_alpha.py": test_sources["tests/test_alpha.py"]}) is True
    assert should_disable_pytest_autoload({"tests/test_hyp.py": test_sources["tests/test_hyp.py"]}) is False
    assert should_disable_pytest_autoload({}) is True


@given(
    target_sha=st.text(alphabet="0123456789abcdef", min_size=8, max_size=64),
    t_sha=st.text(alphabet="0123456789abcdef", min_size=8, max_size=64),
    max_mut=st.integers(min_value=1, max_value=32),
    cmd_sig=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 _-", min_size=1, max_size=32),
)
def test_c2_mutation_cache_key_deterministic_and_sensitive(target_sha: str, t_sha: str, max_mut: int, cmd_sig: str) -> None:
    from suite.policies.mutation_scope_policy import compute_mutation_cache_key

    entries = [("tests/test_a.py", t_sha)]
    k1 = compute_mutation_cache_key(target_sha, entries, max_mut, cmd_sig)
    k2 = compute_mutation_cache_key(target_sha, list(entries), max_mut, cmd_sig)
    assert k1 == k2 and len(k1) >= 32
    assert k1 != compute_mutation_cache_key(target_sha + "0", entries, max_mut, cmd_sig)
    assert k1 != compute_mutation_cache_key(target_sha, [("tests/test_a.py", t_sha + "1")], max_mut, cmd_sig)
    assert k1 != compute_mutation_cache_key(target_sha, entries, max_mut + 1, cmd_sig)
    assert k1 != compute_mutation_cache_key(target_sha, entries, max_mut, cmd_sig + "x")


def test_c2_execute_mutation_trial_never_mutates_original_uses_failfast_and_fast_mode(tmp_path: Path) -> None:
    ws, mod, _ = _seed_python_ws(tmp_path, "c2_trial")
    original = mod.read_text(encoding="utf-8")
    seen_disk_contents: list[str] = []
    seen_argvs: list[list[str]] = []

    def fake_runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_disk_contents.append(mod.read_text(encoding="utf-8"))
        seen_argvs.append(list(argv))
        return _completed(0, "1 passed\n")  # mutante sobrevive

    res = execute_mutation_trial(
        str(mod), "pytest tests/test_rules.py", max_mutants=6, cwd_override=ws, fast=True, runner=fake_runner
    )
    assert res["success"] is False
    assert len(res["survived"]) == 1
    assert len(seen_argvs) == 1
    assert all(txt == original for txt in seen_disk_contents)
    assert any(tok in ("-x", "--maxfail=1") for tok in seen_argvs[0])


# --- 0013-c3: cache SHA-256 de mutação na sessão ---

def test_c3_mutation_session_cache_hit_and_invalidation(tmp_path: Path) -> None:
    ws, mod, test_mod = _seed_python_ws(tmp_path, "c3_cache")
    calls: list[list[str]] = []

    def killing_runner(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return _completed(1, "1 failed\n")

    first = execute_mutation_trial(str(mod), "pytest tests/test_rules.py", max_mutants=4, cwd_override=ws, runner=killing_runner)
    assert first["success"] is True and first["survived"] == []
    first_count = len(calls)
    assert first_count >= 1

    second = execute_mutation_trial(str(mod), "pytest tests/test_rules.py", max_mutants=4, cwd_override=ws, runner=killing_runner)
    assert second["success"] is True and second["survived"] == []
    assert second.get("cache_hit") is True
    assert len(calls) == first_count

    # Alterar 1 byte no módulo alvo invalida cache
    mod.write_text(mod.read_text(encoding="utf-8") + " ", encoding="utf-8")
    third = execute_mutation_trial(str(mod), "pytest tests/test_rules.py", max_mutants=4, cwd_override=ws, runner=killing_runner)
    assert third["success"] is True and third.get("cache_hit") is not True
    after_mod_change = len(calls)
    assert after_mod_change > first_count

    # Alterar 1 byte no teste relevante invalida cache
    test_mod.write_text(test_mod.read_text(encoding="utf-8") + " ", encoding="utf-8")
    fourth = execute_mutation_trial(str(mod), "pytest tests/test_rules.py", max_mutants=4, cwd_override=ws, runner=killing_runner)
    assert fourth["success"] is True and fourth.get("cache_hit") is not True
    assert len(calls) > after_mod_change


# --- 0013-c7: exportação agrupada de .agents/project.sql ---

def test_c7_batched_project_sql_export_on_init_migrate_and_single_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    orig_export = ProjectDbCoreAdapter.export_deterministic_sql
    export_calls = 0

    def counting_export(cls: type[ProjectDbCoreAdapter], workspace: str | Path, *, conn: Any = None) -> Path:
        nonlocal export_calls
        export_calls += 1
        return orig_export.__func__(cls, workspace, conn=conn)

    monkeypatch.setattr(ProjectDbCoreAdapter, "export_deterministic_sql", classmethod(counting_export))

    ws_init = tmp_path / "c7_init"
    ws_init.mkdir()
    res_init = project_init(str(ws_init), name="x", stack="python", verify_cmd="pytest", summary="s")
    assert res_init["ok"] is True
    assert export_calls == 1

    # Escrita avulsa continua exportando imediatamente (1 chamada)
    export_calls = 0
    note_res = project_upsert_note(str(ws_init), note_id="n1", kind="pitfall", topic="perf", body="batched export")
    assert note_res["ok"] is True
    assert export_calls == 1

    # Migração legada com múltiplos artefatos executa no máximo 1 exportação
    ws_mig = tmp_path / "c7_mig"
    (ws_mig / "specs").mkdir(parents=True)
    (ws_mig / "src").mkdir(parents=True)
    (ws_mig / "src" / "sample.py").write_text("# Role: policy\ndef f() -> int:\n    return 1\n", encoding="utf-8")
    (ws_mig / "specs" / "0001-vision.md").write_text("# Visão\n- [ ] M1 | core | Item A\n- [ ] M1 | core | Item B\n", encoding="utf-8")
    (ws_mig / "specs" / "0002-spec.md").write_text("# Spec Demo\n- Given a When b Then c\n", encoding="utf-8")
    (ws_mig / ".agents" / "context").mkdir(parents=True)
    (ws_mig / ".agents" / "context" / "notes.md").write_text("# Notas\nConteúdo legado relevante.\n", encoding="utf-8")

    export_calls = 0
    mig_res = project_migrate_legacy(str(ws_mig))
    assert mig_res["ok"] is True
    assert export_calls <= 1

    for ws in (ws_init, ws_mig):
        with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
            assert conn.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

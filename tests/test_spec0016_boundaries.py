# Role: adapter
"""Testes de fronteira e smoke direto da Spec 0016: repair adapter, active_spec_id e sensitive_path_policy."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, strategies as st

from suite.adapters.plugin_data_paths import project_db_backups_dir
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_schema_repair_adapter import (
    _MAX_BACKUPS_PER_WORKSPACE,
    backup_obsolete_project_db,
    compute_sql_sha256,
    ensure_schema_synced_with_repair,
    is_db_divergent_from_sql,
    read_applied_sql_sha256,
    record_applied_sql_sha256,
    workspace_state_key,
)
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies.sensitive_path_policy import (
    DEFAULT_SENSITIVE_PATHS,
    is_sensitive_production_path,
    normalize_sensitive_paths,
)
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init
from suite.services.review_certification_service import get_tree_gate_status


def test_repair_adapter_prunes_backups_in_plugin_data(tmp_path: Path, isolated_plugin_data: Path) -> None:
    ws = tmp_path / "ws_prune"
    agents_dir = ws / ".agents"
    agents_dir.mkdir(parents=True)
    db_path = agents_dir / "project.db"
    assert backup_obsolete_project_db(db_path) is None

    db_path.write_bytes(b"sqlite-snapshot")
    for _ in range(_MAX_BACKUPS_PER_WORKSPACE + 3):
        bkp = backup_obsolete_project_db(db_path)
        assert bkp is not None and bkp.is_file()

    backups_dir = project_db_backups_dir()
    assert backups_dir.parent == isolated_plugin_data
    key = workspace_state_key(db_path)
    assert len(sorted(backups_dir.glob(f"{key}_*.db"))) == _MAX_BACKUPS_PER_WORKSPACE
    assert sorted(p.name for p in agents_dir.iterdir()) == ["project.db"]


def test_repair_adapter_sha256_divergence_ro_no_side_effects_and_force_rebuild(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    ws = tmp_path / "ws_sha"
    ws.mkdir()
    missing_db, missing_sql = ws / ".agents" / "project.db", ws / ".agents" / "project.sql"
    assert compute_sql_sha256(missing_sql) == ""
    assert is_db_divergent_from_sql(missing_db, missing_sql, 12) is False
    assert ensure_schema_synced_with_repair(missing_db, missing_sql, 12) is False

    assert project_init(str(ws), name="sha-proj", stack="python", verify_cmd="pytest")["ok"] is True
    db_path, sql_path = ProjectDbCoreAdapter.project_db_path(ws), ProjectDbCoreAdapter.project_sql_path(ws)
    record_applied_sql_sha256(db_path, sql_path)
    sha_before = compute_sql_sha256(sql_path)
    assert len(sha_before) == 64
    assert read_applied_sql_sha256(db_path) == sha_before
    assert is_db_divergent_from_sql(db_path, sql_path, 12) is False

    # Divergência exclusiva por SHA-256 (user_version e tabelas intactas) sem side-effects no modo RO
    sql_path.write_text(sql_path.read_text(encoding="utf-8") + "\n-- sha-drift\n", encoding="utf-8")
    assert compute_sql_sha256(sql_path) != sha_before

    agents_before = sorted(p.name for p in (ws / ".agents").iterdir())
    db_stat_before = (db_path.stat().st_size, db_path.stat().st_mtime_ns)
    assert is_db_divergent_from_sql(db_path, sql_path, 12) is True
    assert sorted(p.name for p in (ws / ".agents").iterdir()) == agents_before
    assert (db_path.stat().st_size, db_path.stat().st_mtime_ns) == db_stat_before
    assert not list(project_db_backups_dir().glob("*.db"))

    assert ensure_schema_synced_with_repair(db_path, sql_path, 12) is True
    assert read_applied_sql_sha256(db_path) == compute_sql_sha256(sql_path)
    assert is_db_divergent_from_sql(db_path, sql_path, 12) is False
    assert ensure_schema_synced_with_repair(db_path, sql_path, 12) is False

    with closing(sqlite3.connect(str(db_path))) as conn:
        assert conn.execute("PRAGMA integrity_check;").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

    forced_calls: list[tuple[Path, Path]] = []
    assert ensure_schema_synced_with_repair(
        db_path, sql_path, 12, force=True, rebuild_fn=lambda d, s: forced_calls.append((d, s))
    ) is True
    assert forced_calls == [(db_path, sql_path)]


def test_pre_tool_auto_captures_active_spec_id_and_ignores_denied_or_unrelated(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='cap'\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    ws_l, vstore = [str(tmp_path)], VerificationStoreAdapter()
    base = {"conversationId": "spec-cap", "agentName": "orchestrator", "workspacePaths": ws_l}
    dispatch_hook_event("session-start", {**base, "lastUserInput": "Spec"})
    assert vstore.get_tree_state("spec-cap")["active_spec_id"] == ""

    assert dispatch_hook_event(
        "pre-tool",
        {**base, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "project_upsert_spec", "Arguments": {"spec_id": "0016-auto"}}}},
    )["decision"] == "allow"
    assert vstore.get_tree_state("spec-cap")["active_spec_id"] == "0016-auto"

    assert dispatch_hook_event(
        "pre-tool",
        {**base, "toolCall": {"name": "mcp_agent-engineering-suite_project_upsert_criterion", "args": {"spec_id": "0016-crit"}}},
    )["decision"] == "allow"
    assert vstore.get_tree_state("spec-cap")["active_spec_id"] == "0016-crit"

    # Ferramenta negada (orchestrator não pode chamar record_review_verdict) não altera active_spec_id
    denied = dispatch_hook_event(
        "pre-tool",
        {**base, "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "agent-engineering-suite", "ToolName": "record_review_verdict", "Arguments": {"spec_id": "0016-hijack"}}}},
    )
    assert denied["decision"] == "deny"
    assert vstore.get_tree_state("spec-cap")["active_spec_id"] == "0016-crit"

    # Ferramenta não relacionada mantém active_spec_id intacto
    assert dispatch_hook_event(
        "pre-tool",
        {**base, "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / "README.md")}}},
    )["decision"] == "allow"
    assert vstore.get_tree_state("spec-cap")["active_spec_id"] == "0016-crit"


def test_get_tree_gate_status_honors_project_sensitive_paths(tmp_path: Path) -> None:
    ws = tmp_path / "ws_gate_sens"
    (ws / "src" / "auth").mkdir(parents=True)
    (ws / "src" / "custom_vault").mkdir(parents=True)
    auth_file = ws / "src" / "auth" / "login.py"
    vault_file = ws / "src" / "custom_vault" / "secret.py"
    auth_file.write_text("# Role: policy\ndef check() -> bool:\n    return True\n", encoding="utf-8")
    vault_file.write_text("# Role: policy\ndef seal() -> bool:\n    return True\n", encoding="utf-8")

    assert project_init(str(ws), name="vault-proj", stack="python", sensitive_paths=["custom_vault"])["ok"] is True
    vstore = VerificationStoreAdapter()

    vstore.mark_tree_dirty("conv-auth-only", str(auth_file), is_new_file=False, repo_root=str(ws))
    st_auth = get_tree_gate_status(str(ws), "conv-auth-only")
    assert st_auth["requires_reviews"] is False
    assert st_auth["pending_reviews"] == []

    vstore.mark_tree_dirty("conv-vault", str(vault_file), is_new_file=False, repo_root=str(ws))
    st_vault = get_tree_gate_status(str(ws), "conv-vault")
    assert st_vault["requires_reviews"] is True
    assert set(st_vault["pending_reviews"]) == {"security-reviewer (pendente)", "spec-reviewer (pendente)"}

    # Sem projeto inicializado: fallback para DEFAULT_SENSITIVE_PATHS
    plain_ws = tmp_path / "ws_plain"
    (plain_ws / "src" / "auth").mkdir(parents=True)
    plain_auth = plain_ws / "src" / "auth" / "token.py"
    plain_auth.write_text("# Role: policy\ndef ok() -> bool:\n    return True\n", encoding="utf-8")
    vstore.mark_tree_dirty("conv-plain", str(plain_auth), is_new_file=False, repo_root=str(plain_ws))
    st_plain = get_tree_gate_status(str(plain_ws), "conv-plain")
    assert st_plain["requires_reviews"] is True
    assert set(st_plain["pending_reviews"]) == {"security-reviewer (pendente)", "spec-reviewer (pendente)"}


@pytest.mark.parametrize(
    ("raw_input", "expected"),
    [
        (None, []),
        ("", []),
        ("   ", []),
        ([], []),
        ((), []),
        (" Auth , , db , AUTH , a\\b ", ["auth", "db", "a/b"]),
        ('["Billing", "./Core//Sub/", "billing", ""]', ["billing", "core/sub"]),
        (("Z", "a", "z", "a/b", "A\\B"), ["z", "a", "a/b"]),
        (["  ", "a..b"], ["a..b"]),
    ],
)
def test_normalize_sensitive_paths_valid_formats_and_dedup(raw_input: Any, expected: list[str]) -> None:
    assert normalize_sensitive_paths(raw_input) == expected


@pytest.mark.parametrize(
    "bad_input",
    [123, {"auth": True}, True, "[not-valid-json", '["auth", 42]', [123], [None], ["../auth"], ["a/../b"], [".."], ["auth\x00x"], ["/"], ["./."], ["."]],
)
def test_normalize_sensitive_paths_rejects_invalid_and_unsafe_inputs(bad_input: Any) -> None:
    with pytest.raises(ValueError):
        normalize_sensitive_paths(bad_input)


def test_is_sensitive_production_path_boundaries_and_false_positive_guards() -> None:
    # Defaults completos vs lista explicitamente vazia (não cai no default)
    assert is_sensitive_production_path("src/auth/login.py", None) is True
    assert is_sensitive_production_path("src/auth/login.py", []) is False
    assert is_sensitive_production_path("src/schema_migrations.py") is True
    assert is_sensitive_production_path("src/my-db-client.py") is True
    assert is_sensitive_production_path("src/__auth__.py") is True

    # Anti falso-positivo: dashboard vs db, author vs auth, docs/tests
    assert is_sensitive_production_path("src/dashboard/view.py", DEFAULT_SENSITIVE_PATHS) is False
    assert is_sensitive_production_path("src/dashboard_view.py", DEFAULT_SENSITIVE_PATHS) is False
    assert is_sensitive_production_path("src/author/profile.py", DEFAULT_SENSITIVE_PATHS) is False
    assert is_sensitive_production_path("src/author_service.py", DEFAULT_SENSITIVE_PATHS) is False
    assert is_sensitive_production_path("tests/auth/test_login.py", DEFAULT_SENSITIVE_PATHS) is False
    assert is_sensitive_production_path("README.md", ["readme"]) is False

    # Migrations, entrypoints, CamelCase, dot-segments, dir tokens e filtros de teste
    assert is_sensitive_production_path("") is False
    assert is_sensitive_production_path("src/migrations/0001_init.py") is True
    assert is_sensitive_production_path("src/auth/__init__.py") is True
    assert is_sensitive_production_path("src/auth.service.ts") is True
    assert is_sensitive_production_path("src/services/AuthService.ts") is True
    assert is_sensitive_production_path("src/services/HTTPAuthClient.ts") is True
    assert is_sensitive_production_path("src/auth_service/login.py") is True
    assert is_sensitive_production_path("src/AuthDir/view.py") is True
    assert is_sensitive_production_path("src/user.AuthService.ts") is True
    assert is_sensitive_production_path("src/auth_service/login.py", ["auth_service"]) is True
    assert is_sensitive_production_path("src/auth/conftest.py") is False
    assert is_sensitive_production_path("src/auth/login_test.py") is False
    assert is_sensitive_production_path("src/auth/login.spec.ts") is False
    assert is_sensitive_production_path("fixtures/auth/login.py") is False

    # Subcaminhos a/b e arquivo exato a/b.py sem vazamento parcial
    assert is_sensitive_production_path("src/a/b/core.py", ["a/b"]) is True
    assert is_sensitive_production_path("src/A/B.py", ["a/b"]) is True
    assert is_sensitive_production_path("src/a/b.py", ["a/b.py"]) is True
    assert is_sensitive_production_path("src/xa/b.py", ["a/b"]) is False
    assert is_sensitive_production_path("src/a/bx.py", ["a/b"]) is False
    assert is_sensitive_production_path("src/a/x/b.py", ["a/b"]) is False


@given(
    items=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", min_size=1, max_size=8),
        max_size=8,
    )
)
def test_property_normalize_sensitive_paths_is_idempotent_lowercase_and_unique(items: list[str]) -> None:
    norm = normalize_sensitive_paths(items)
    assert norm == normalize_sensitive_paths(norm)
    assert len(norm) == len(set(norm))
    assert all(p == p.lower() and "\\" not in p and p != "" for p in norm)

# Role: adapter
"""Testes TDD da Spec 0039 (c0039-01 e c0039-02): PROJECT_DB v14 (spec_dependencies) e DB central em worktrees."""

from __future__ import annotations

import argparse, hashlib, json, os, shutil, sqlite3, subprocess, tempfile
from contextlib import closing
from pathlib import Path

import pytest

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter, SchemaDowngradeError
from suite.adapters.project_db_tasks_adapter import ProjectDbTasksAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.adapters.repo_root_adapter import (
    _find_secondary_worktree_main_root, canonicalize_fs_path, is_secondary_git_worktree,
    resolve_project_store_root, resolve_repo_root, resolve_touched_repo_root,
)
from suite.adapters.review_verification_adapter import upsert_spec_with_vision_links
from suite.controllers import suite_cli
from suite.controllers.project_cli_controller import dispatch_project_cli
from suite.policies.project_mcp_tools_catalog import PROJECT_TOOLS_CATALOG
from suite.policies.project_schema_ddl import DUMP_TABLE_ORDER, PROJECT_DB_USER_VERSION, PROJECT_SCHEMA_SQL
from suite.policies.review_evidence_policy import evaluate_project_math_gates
from suite.services.project_db_service import (
    dispatch_project_tool, project_init, project_query, project_sync_modules,
    project_upsert_criterion, project_upsert_note, project_upsert_spec, project_upsert_vision,
)
from suite.services.project_gate_service import evaluate_project_stop_gate, validate_and_record_project_review


def _strip_spec_dependencies_from_ddl(schema_sql: str) -> str:
    """Remove tabela e índice de spec_dependencies do DDL para simular um banco v13 real."""
    out_lines: list[str] = []
    skipping_table = False
    for line in schema_sql.splitlines():
        if line.strip().startswith("CREATE TABLE IF NOT EXISTS spec_dependencies"):
            skipping_table = True
            continue
        if skipping_table:
            if line.strip().startswith(");"):
                skipping_table = False
            continue
        if "idx_spec_dependencies_depends" in line:
            continue
        out_lines.append(line)
    return "\n".join(out_lines) + "\n"


def _git_run(repo: Path, *args: str, check: bool = True) -> None:
    subprocess.run(["git", *args], cwd=str(repo), check=check, capture_output=True)


def _git_commit_all(repo: Path, msg: str) -> None:
    _git_run(repo, "add", "-A")
    _git_run(repo, "commit", "-q", "-m", msg)


def test_c0039_01_schema_v14_catalog_migration_v13_and_v15_antidowngrade(
    tmp_path: Path,
) -> None:
    """Valida DDL v14 (15 tabelas), catálogo MCP (30 tools), migração idempotente v13->v14 e anti-downgrade v15."""
    assert tmp_path.is_dir()
    assert PROJECT_DB_USER_VERSION == 14
    table_names = [entry[0] for entry in DUMP_TABLE_ORDER]
    assert len(table_names) == 15
    assert "spec_dependencies" in table_names
    assert table_names.index("specs") < table_names.index("spec_dependencies")
    assert "idx_spec_dependencies_depends" in PROJECT_SCHEMA_SQL

    assert len(PROJECT_TOOLS_CATALOG) == 10
    tools_by_name = {tool["name"]: tool for tool in PROJECT_TOOLS_CATALOG}
    assert "spec_dependencies(spec_id,depends_on_spec_id)" in tools_by_name["project_query"]["description"]
    spec_tool = tools_by_name["project_upsert_spec"]
    assert "depends_on_specs" in spec_tool["description"]
    assert spec_tool["inputSchema"]["properties"]["depends_on_specs"] == {
        "type": "array",
        "items": {"type": "string"},
    }

    # Migração idempotente v13 -> v14 preservando dados legados
    ws_v13 = tmp_path / "ws_v13_migrate"
    db_path = ProjectDbCoreAdapter.project_db_path(ws_v13)
    sql_path = ProjectDbCoreAdapter.project_sql_path(ws_v13)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_ddl = _strip_spec_dependencies_from_ddl(PROJECT_SCHEMA_SQL)
    seed_spec = (
        "INSERT INTO specs (id, title, milestone, scope_kind, domain_scope, proposal, tech_notes, "
        "rejected_alternatives, status, updated_at) VALUES ('s-v13', 'Legada v13', 'M1', 'user_facing', "
        "'core', '', '', '[]', 'completed', '2026-01-01T00:00:00Z');"
    )
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript(legacy_ddl)
        conn.execute(seed_spec)
        conn.execute("PRAGMA user_version = 13;")
        conn.commit()
    sql_path.write_text(
        f"-- agent-engineering-suite project store (schema_version=1, user_version=13)\n"
        f"BEGIN TRANSACTION;\n{seed_spec}\nCOMMIT;\n",
        encoding="utf-8",
        newline="\n",
    )

    assert ProjectDbCoreAdapter.ensure_db(ws_v13) == db_path
    with closing(ProjectDbCoreAdapter.connect_ro(ws_v13)) as conn:
        assert int(conn.execute("PRAGMA user_version;").fetchone()[0]) == 14
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
        indexes = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index';").fetchall()}
        assert "spec_dependencies" in tables
        assert "idx_spec_dependencies_depends" in indexes
        row = conn.execute("SELECT title FROM specs WHERE id = 's-v13';").fetchone()
        assert row is not None and row["title"] == "Legada v13"
    assert ProjectDbCoreAdapter.check_integrity(ws_v13)["ok"] is True

    # Segunda chamada é estritamente idempotente e dump exporta header user_version=14
    ProjectDbCoreAdapter.ensure_db(ws_v13)
    exported = ProjectDbCoreAdapter.export_deterministic_sql(ws_v13)
    assert "user_version=14" in exported.read_text(encoding="utf-8").splitlines()[0]
    ws_fresh_export = tmp_path / "ws_fresh_export"
    ws_fresh_export.mkdir()
    fresh_sql = ProjectDbCoreAdapter.export_deterministic_sql(ws_fresh_export)
    assert fresh_sql.is_file() and "user_version=14" in fresh_sql.read_text(encoding="utf-8").splitlines()[0]

    # Anti-downgrade fail-closed para v15 (db e sql)
    ws_v15 = tmp_path / "ws_v15_future"
    db_v15 = ProjectDbCoreAdapter.project_db_path(ws_v15)
    sql_v15 = ProjectDbCoreAdapter.project_sql_path(ws_v15)
    db_v15.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_v15))) as conn:
        conn.executescript(PROJECT_SCHEMA_SQL)
        conn.execute(f"PRAGMA user_version = {PROJECT_DB_USER_VERSION + 1};")
        conn.commit()
    sql_v15.write_text(
        f"-- agent-engineering-suite project store (schema_version=1, user_version={PROJECT_DB_USER_VERSION + 1})\n"
        "BEGIN TRANSACTION;\n-- SENTINEL_V15\nCOMMIT;\n",
        encoding="utf-8",
        newline="\n",
    )
    orig_v15 = sql_v15.read_bytes()
    with pytest.raises(SchemaDowngradeError):
        ProjectDbCoreAdapter.connect_ro(ws_v15)
    with pytest.raises(SchemaDowngradeError):
        ProjectDbCoreAdapter.export_deterministic_sql(ws_v15)
    assert sql_v15.read_bytes() == orig_v15


def test_c0039_01_spec_dependencies_crud_non_clobber_cycles_fk_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Valida depends_on_specs: sucesso, dedup, non-clobber, limpeza, auto-dep, ciclos 2/3 nós, FK e CLI/MCP."""
    ws = tmp_path / "ws_spec_deps"
    ws.mkdir()
    assert project_init(str(ws), name="deps-proj", stack="python")["ok"] is True

    res_a = project_upsert_spec(str(ws), spec_id="spec-a", title="Spec A", status="draft")
    assert res_a["ok"] is True and res_a["depends_on_specs"] == []

    # Auto-dependência rejeitada fail-closed (nova spec e spec existente)
    with pytest.raises(ValueError, match="auto-depend"):
        project_upsert_spec(str(ws), spec_id="spec-self", title="Self", depends_on_specs=["spec-self"])
    assert project_query(str(ws), sql="SELECT id FROM specs WHERE id = 'spec-self'")["rows"] == []

    with pytest.raises(ValueError, match="auto-depend"):
        project_upsert_spec(str(ws), spec_id="spec-a", title="Spec A", depends_on_specs=["spec-a"])

    # FK inexistente rejeitada fail-closed sem persistir a spec
    with pytest.raises(ValueError, match="inexistentes"):
        project_upsert_spec(str(ws), spec_id="spec-ghost", title="Ghost", depends_on_specs=["spec-missing"])
    assert project_query(str(ws), sql="SELECT id FROM specs WHERE id = 'spec-ghost'")["rows"] == []

    # Tipo/item inválido rejeitado fail-closed
    with pytest.raises(ValueError):
        project_upsert_spec(str(ws), spec_id="spec-bad", title="Bad", depends_on_specs="spec-a")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        project_upsert_spec(str(ws), spec_id="spec-bad", title="Bad", depends_on_specs=[123])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        project_upsert_spec(str(ws), spec_id="spec-bad", title="Bad", depends_on_specs=[""])

    # Grafo válido em diamante: B -> A, C -> B, D -> [A, C, A] (deduplicado)
    res_b = dispatch_project_tool(
        "project_upsert_spec",
        {"workspace": str(ws), "id": "spec-b", "title": "Spec B", "depends_on_specs": ["spec-a"]},
    )
    assert res_b["ok"] is True and res_b["depends_on_specs"] == ["spec-a"]

    res_c = project_upsert_spec(str(ws), spec_id="spec-c", title="Spec C", depends_on_specs=["spec-b"])
    assert res_c["depends_on_specs"] == ["spec-b"]

    res_d = project_upsert_spec(
        str(ws), spec_id="spec-d", title="Spec D", depends_on_specs=["spec-a", "spec-c", "spec-a"]
    )
    assert res_d["depends_on_specs"] == ["spec-a", "spec-c"]

    # Non-clobber quando depends_on_specs é None (omitido)
    res_d_upd = project_upsert_spec(str(ws), spec_id="spec-d", title="Spec D Atualizada", status="active")
    assert res_d_upd["depends_on_specs"] == ["spec-a", "spec-c"]

    # Ciclo direto A -> B -> A rejeitado com rollback
    with pytest.raises(ValueError, match="[Cc]iclo"):
        project_upsert_spec(str(ws), spec_id="spec-a", title="Spec A Quebrada", depends_on_specs=["spec-b"])
    row_a = project_query(str(ws), sql="SELECT title FROM specs WHERE id = 'spec-a'")["rows"][0]
    assert row_a["title"] == "Spec A"
    assert project_query(str(ws), sql="SELECT depends_on_spec_id FROM spec_dependencies WHERE spec_id = 'spec-a'")["rows"] == []

    # Ciclo indireto A -> C -> B -> A rejeitado com rollback
    with pytest.raises(ValueError, match="[Cc]iclo"):
        project_upsert_spec(str(ws), spec_id="spec-a", title="Spec A Ciclo 3", depends_on_specs=["spec-c"])
    assert project_query(str(ws), sql="SELECT depends_on_spec_id FROM spec_dependencies WHERE spec_id = 'spec-a'")["rows"] == []

    # Dump determinístico + round-trip rebuild preserva spec_dependencies e integridade FK
    sql_dump = ProjectDbCoreAdapter.project_sql_path(ws).read_text(encoding="utf-8")
    assert "INSERT INTO spec_dependencies (spec_id, depends_on_spec_id) VALUES ('spec-b', 'spec-a');" in sql_dump
    assert "INSERT INTO spec_dependencies (spec_id, depends_on_spec_id) VALUES ('spec-d', 'spec-c');" in sql_dump
    assert project_init(str(ws), rebuild_from_sql=True)["ok"] is True
    deps_d = project_query(
        str(ws),
        sql="SELECT depends_on_spec_id FROM spec_dependencies WHERE spec_id = ? ORDER BY depends_on_spec_id",
        params=["spec-d"],
    )["rows"]
    assert [r["depends_on_spec_id"] for r in deps_d] == ["spec-a", "spec-c"]

    # Adapter direto upsert_spec_with_vision_links + CLI espelho --depends-on-specs e --rejected-alternatives-json
    with pytest.raises(ValueError):
        upsert_spec_with_vision_links(ws, spec_id="spec-adp-bad", title="Bad", depends_on_specs=[123])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="inexistentes"):
        upsert_spec_with_vision_links(ws, spec_id="spec-adp-miss", title="Miss", depends_on_specs=["spec-missing"])
    cli_ns = argparse.Namespace(
        project_cmd="upsert-spec", workspace=str(ws), id="spec-cli-direct", title="Spec CLI Direct",
        milestone="", scope_kind="user_facing", domain_scope="", vision_item_ids=None,
        depends_on_specs="spec-a", proposal="", tech_notes="", rejected_alternatives_json='["Alt CLI"]', status="draft",
    )
    cli_direct = dispatch_project_cli(cli_ns)
    assert cli_direct["ok"] is True and cli_direct["depends_on_specs"] == ["spec-a"]
    rej_row = project_query(str(ws), sql="SELECT rejected_alternatives FROM specs WHERE id = 'spec-cli-direct'")["rows"][0]
    assert json.loads(rej_row["rejected_alternatives"]) == ["Alt CLI"]
    rc1 = suite_cli.main([
        "project", "upsert-spec", "--workspace", str(ws), "--id", "spec-cli",
        "--title", "Spec CLI", "--depends-on-specs", "spec-a,spec-b",
    ])
    out1 = json.loads(capsys.readouterr().out)
    assert rc1 == 0 and out1["ok"] is True and out1["depends_on_specs"] == ["spec-a", "spec-b"]

    rc2 = suite_cli.main([
        "project", "upsert-spec", "--workspace", str(ws), "--id", "spec-cli",
        "--title", "Spec CLI Limpa", "--depends-on-specs", "[]",
    ])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0 and out2["ok"] is True and out2["depends_on_specs"] == []
    assert project_query(str(ws), sql="SELECT * FROM spec_dependencies WHERE spec_id = 'spec-cli'")["rows"] == []


def test_c0039_02_worktree_root_helpers_and_math_gate_policy(tmp_path: Path, isolated_plugin_data: Path) -> None:
    """Valida is_secondary_git_worktree, resolve_project_store_root e allow_extra_db_modules."""
    assert isolated_plugin_data.is_dir()
    # Repositório principal, subdiretório normal, diretório sem Git e submódulo
    main_repo = tmp_path / "main_repo"
    (main_repo / ".git" / "worktrees" / "wt1").mkdir(parents=True)
    (main_repo / "src").mkdir(parents=True)
    plain_dir = tmp_path / "plain_dir"
    plain_dir.mkdir()
    submod_dir = main_repo / "vendor" / "submod"
    submod_dir.mkdir(parents=True)
    (submod_dir / ".git").write_text(f"gitdir: {(main_repo / '.git' / 'modules' / 'submod').as_posix()}\n", encoding="utf-8")

    assert is_secondary_git_worktree("") is False
    assert is_secondary_git_worktree(str(main_repo)) is False
    assert is_secondary_git_worktree(str(main_repo / "src")) is False
    assert is_secondary_git_worktree(str(plain_dir)) is False
    assert is_secondary_git_worktree(str(submod_dir)) is False
    assert _find_secondary_worktree_main_root(submod_dir) is None
    self_git_dir = tmp_path / "self_git_dir"
    self_git_dir.mkdir()
    (self_git_dir / ".git").write_text("gitdir: ./git_internal\n", encoding="utf-8")
    assert _find_secondary_worktree_main_root(self_git_dir) is None
    assert is_secondary_git_worktree(str(self_git_dir)) is False
    # --separate-git-dir real e ponteiro .git sem /worktrees/ nem commondir NÃO são worktrees secundários
    sep_meta, sep_repo = tmp_path / "sep_meta_dir", tmp_path / "sep_repo_ws"
    subprocess.run(["git", "init", "-q", "-b", "main", "--separate-git-dir", str(sep_meta), str(sep_repo)], check=True, capture_output=True)
    assert is_secondary_git_worktree(str(sep_repo)) is False and _find_secondary_worktree_main_root(sep_repo) is None
    assert Path(resolve_project_store_root(str(sep_repo))) == sep_repo.resolve()
    assert resolve_repo_root([str(sep_repo)])[0] == canonicalize_fs_path(sep_repo)
    sep_dotgit = tmp_path / "sep_dotgit_ws"; sep_dotgit.mkdir()
    (sep_dotgit / ".git").write_text(f"gitdir: {(main_repo / '.git').as_posix()}\n", encoding="utf-8")
    assert is_secondary_git_worktree(str(sep_dotgit)) is False and _find_secondary_worktree_main_root(sep_dotgit) is None
    # Worktree com gitdir fora de .git/worktrees/ mas com commondir apontando para main_repo/.git é reconhecido
    custom_gdir, wt_common = tmp_path / "custom_gdir" / "wt_c", tmp_path / "wt_common"
    custom_gdir.mkdir(parents=True); wt_common.mkdir()
    (custom_gdir / "commondir").write_text(f"{(main_repo / '.git').as_posix()}\n", encoding="utf-8")
    (wt_common / ".git").write_text(f"gitdir: {custom_gdir.as_posix()}\n", encoding="utf-8")
    assert is_secondary_git_worktree(str(wt_common)) is True and Path(resolve_project_store_root(str(wt_common), prefer_canonical=True)) == main_repo.resolve()
    assert Path(resolve_project_store_root(str(main_repo))) == main_repo.resolve()
    assert Path(resolve_project_store_root(str(plain_dir))) == plain_dir.resolve()

    # Worktree secundário sem store no pai -> mantém workspace local, exceto com prefer_canonical=True
    wt_dir = tmp_path / "wt1"; wt_dir.mkdir()
    (wt_dir / ".git").write_text(f"gitdir: {(main_repo / '.git' / 'worktrees' / 'wt1').as_posix()}\n", encoding="utf-8")
    wt_file = wt_dir / "mod.py"; wt_file.write_text("# Role: value\nX = 1\n", encoding="utf-8")
    assert is_secondary_git_worktree(str(wt_dir)) is True; assert is_secondary_git_worktree(str(wt_file)) is True
    assert Path(resolve_project_store_root(str(wt_dir))) == wt_dir.resolve(); assert Path(resolve_project_store_root(str(wt_dir), prefer_canonical=True)) == main_repo.resolve()
    assert resolve_repo_root([str(wt_dir)])[0] == canonicalize_fs_path(main_repo)
    bad_gf = tmp_path / "bad_gitfile_dir"; bad_gf.mkdir(); (bad_gf / ".git").write_text("corrupt\n", encoding="utf-8")
    assert resolve_repo_root([str(bad_gf)])[0] == canonicalize_fs_path(bad_gf)

    # Quando o repo principal tem .agents/project.sql ou .db -> redireciona para main_repo (inclusive a partir de arquivo)
    (main_repo / ".agents").mkdir(); (main_repo / ".agents" / "project.sql").write_text("COMMIT;\n", encoding="utf-8")
    assert Path(resolve_project_store_root(str(wt_dir))) == main_repo.resolve(); assert Path(resolve_project_store_root(str(wt_file))) == main_repo.resolve()

    # Ponteiro .worktree_root relativo identifica worktree secundário; vazio ou auto-apontando NÃO
    wt_marker = tmp_path / "wt_marker"; wt_marker.mkdir(); (wt_marker / ".worktree_root").write_text("../main_repo\n", encoding="utf-8")
    assert is_secondary_git_worktree(str(wt_marker)) is True; assert Path(resolve_project_store_root(str(wt_marker))) == main_repo.resolve()
    for nm, content in (("wt_empty_m", "\n"), ("wt_self_m", ".\n")):
        dm = tmp_path / nm; dm.mkdir(); (dm / ".worktree_root").write_text(content, encoding="utf-8")
        assert _find_secondary_worktree_main_root(dm) is None; assert is_secondary_git_worktree(str(dm)) is False

    # Worktree secundário inicializando store novo via project_init usa raiz canônica (prefer_canonical=True)
    main_fresh = tmp_path / "main_fresh"; (main_fresh / ".git" / "worktrees" / "wt_fresh").mkdir(parents=True)
    wt_fresh = tmp_path / "wt_fresh"; wt_fresh.mkdir()
    (wt_fresh / ".git").write_text(f"gitdir: {(main_fresh / '.git' / 'worktrees' / 'wt_fresh').as_posix()}\n", encoding="utf-8")
    init_wt = project_init(str(wt_fresh), name="fresh-wt", stack="python")
    assert init_wt["ok"] is True and init_wt["sql_path"] == "" and init_wt["sql_deferred"] is True
    assert Path(init_wt["db_path"]) == (main_fresh / ".agents" / "project.db").resolve(); assert not (wt_fresh / ".agents" / "project.sql").exists()

    # Anti-downgrade v15 continua ativo em worktree secundário (export_deterministic_sql deferred)
    with closing(sqlite3.connect(str(main_fresh / ".agents" / "project.db"))) as conn:
        conn.execute(f"PRAGMA user_version = {PROJECT_DB_USER_VERSION + 1};")
        conn.commit()
    with pytest.raises(SchemaDowngradeError):
        ProjectDbCoreAdapter.export_deterministic_sql(wt_fresh)

    # Política pura evaluate_project_math_gates com allow_extra_db_modules
    ok_strict, errs_strict = evaluate_project_math_gates(
        active_specs=[], criteria=[], open_gaps=[],
        disk_modules={"src/a.py"}, db_modules={"src/a.py", "src/other_wt.py"},
        allow_extra_db_modules=False,
    )
    assert ok_strict is False and any("obsoletos" in e for e in errs_strict)

    ok_wt, errs_wt = evaluate_project_math_gates(
        active_specs=[], criteria=[], open_gaps=[],
        disk_modules={"src/a.py"}, db_modules={"src/a.py", "src/other_wt.py"},
        allow_extra_db_modules=True,
    )
    assert ok_wt is True and errs_wt == []

    # Módulo ausente no DB continua bloqueando fail-closed mesmo com allow_extra_db_modules=True
    ok_miss, errs_miss = evaluate_project_math_gates(
        active_specs=[], criteria=[], open_gaps=[],
        disk_modules={"src/a.py", "src/unsynced.py"}, db_modules={"src/a.py", "src/other_wt.py"},
        allow_extra_db_modules=True,
    )
    assert ok_miss is False and any("src/unsynced.py" in e for e in errs_miss)


def test_c0039_02_e2e_real_git_worktrees_central_db_no_sql_conflict_and_incremental_sync(template_git_repo: Path, tmp_path: Path) -> None:
    """E2E com git worktree add real: DB central, tasks deferred, resolve_touched_repo_root e merge limpo + sync."""
    seed_cache = Path(tempfile.gettempdir()) / f"suite_spec39_wt_bundle_v{PROJECT_DB_USER_VERSION}_{hashlib.sha256(PROJECT_SCHEMA_SQL.encode()).hexdigest()[:8]}"
    main, wt_a, wt_b = tmp_path / "repo_ws", tmp_path / "wt_feat_a", tmp_path / "wt_feat_b"
    if (seed_cache / "main" / ".git" / "HEAD").is_file() and (seed_cache / "wt_feat_a" / ".git").is_file() and (seed_cache / "wt_feat_b" / ".git").is_file():
        shutil.copytree(seed_cache / "main", main); shutil.copytree(seed_cache / "wt_feat_a", wt_a); shutil.copytree(seed_cache / "wt_feat_b", wt_b)
        for nm, wt in (("wt_feat_a", wt_a), ("wt_feat_b", wt_b)):
            (wt / ".git").unlink(missing_ok=True); (wt / ".git").write_text(f"gitdir: {(main / '.git' / 'worktrees' / nm).as_posix()}\n", encoding="utf-8")
            (main / ".git" / "worktrees" / nm / "gitdir").write_text(f"{(wt / '.git').as_posix()}\n", encoding="utf-8")
    else:
        shutil.copytree(template_git_repo, main); (main / "src").mkdir(parents=True, exist_ok=True)
        (main / "src" / "shared.py").write_text("# Role: policy\ndef base() -> int:\n    return 1\n", encoding="utf-8")
        (main / ".gitignore").write_text(".agents/project.db\n.agents/project.db-*\n", encoding="utf-8")
        assert project_init(str(main), name="wt-e2e", stack="python", verify_cmd="pytest")["ok"] is True
        assert project_sync_modules(str(main))["synced"] == 1
        project_upsert_vision(str(main), item_id="v1", milestone="M1", domain="core", title="Visão 1")
        project_upsert_spec(str(main), spec_id="spec-a", title="Spec A", scope_kind="foundation_scope", domain_scope="domain-a", vision_item_ids=["v1"], rejected_alternatives=["Alt A rejeitada"], status="active")
        project_upsert_criterion(str(main), criterion_id="c-a1", spec_id="spec-a", given_when_then="G W T", status="verified_e2e", entry_point="src/mod_a.py", e2e_evidence="pytest OK")
        _git_commit_all(main, "seed main with project.sql")
        _git_run(main, "worktree", "add", "-b", "feat/spec-a", str(wt_a), "HEAD")
        _git_run(main, "worktree", "add", "-b", "feat/spec-b", str(wt_b), "HEAD")
        st_dir = Path(tempfile.gettempdir()) / f"suite_spec39_wt_bstage_{os.getpid()}"
        try:
            shutil.rmtree(st_dir, ignore_errors=True); st_dir.mkdir(parents=True)
            shutil.copytree(main, st_dir / "main"); shutil.copytree(wt_a, st_dir / "wt_feat_a"); shutil.copytree(wt_b, st_dir / "wt_feat_b")
            os.replace(st_dir, seed_cache)
        except OSError: shutil.rmtree(st_dir, ignore_errors=True)
    assert main.is_dir() and (main / ".agents" / "project.sql").is_file()
    try:
        assert is_secondary_git_worktree(str(main)) is False
        assert is_secondary_git_worktree(str(wt_a)) is True
        assert is_secondary_git_worktree(str(wt_b)) is True
        assert ProjectDbCoreAdapter.project_db_path(wt_a) == ProjectDbCoreAdapter.project_db_path(main)
        assert ProjectDbCoreAdapter.project_db_path(wt_b) == ProjectDbCoreAdapter.project_db_path(main)

        orig_main_sql = (main / ".agents" / "project.sql").read_bytes()
        orig_wta_sql = (wt_a / ".agents" / "project.sql").read_bytes()
        orig_wtb_sql = (wt_b / ".agents" / "project.sql").read_bytes()

        # Escritas em wt_a vão para o DB central sem reescrever project.sql em nenhum worktree
        note_res = project_upsert_note(
            str(wt_a), note_id="note-from-wta", kind="pattern", topic="WT A", body="Gravado em wt_a"
        )
        assert note_res["ok"] is True
        assert note_res["sql_path"] == ""
        assert note_res["sql_deferred"] is True
        assert (wt_a / ".agents" / "project.sql").read_bytes() == orig_wta_sql
        assert (main / ".agents" / "project.sql").read_bytes() == orig_main_sql

        # Visível imediatamente a partir de main e wt_b (DB central WAL compartilhado)
        q_from_b = project_query(str(wt_b), sql="SELECT body FROM knowledge_notes WHERE id = 'note-from-wta'")
        q_from_main = project_query(str(main), sql="SELECT body FROM knowledge_notes WHERE id = 'note-from-wta'")
        assert q_from_b["rows"] == [{"body": "Gravado em wt_a"}]
        assert q_from_main["rows"] == [{"body": "Gravado em wt_a"}]

        # wt_a adiciona src/mod_a.py -> Stop gate bloqueia até sincronizar
        (wt_a / "src" / "mod_a.py").write_text("# Role: policy\ndef calc_a() -> int:\n    return 2\n", encoding="utf-8")
        (wt_a / "tests").mkdir(exist_ok=True)
        (wt_a / "tests" / "test_a.py").write_text("def test_a():\n    assert 2 == 2\n", encoding="utf-8")
        ok_before, errs_before = evaluate_project_stop_gate(str(wt_a), check_active_specs=False)
        assert ok_before is False and any("src/mod_a.py" in e for e in errs_before)

        sync_a = project_sync_modules(str(wt_a))
        assert sync_a["ok"] is True and sync_a["incremental"] is True and sync_a["removed"] == []
        assert sync_a["sql_path"] == "" and sync_a["sql_deferred"] is True

        # wt_b adiciona src/mod_b.py e sincroniza incrementalmente SEM remover src/mod_a.py do DB central
        (wt_b / "src" / "mod_b.py").write_text("# Role: policy\ndef calc_b() -> int:\n    return 3\n", encoding="utf-8")
        sync_b = project_sync_modules(str(wt_b))
        assert sync_b["ok"] is True and sync_b["incremental"] is True and sync_b["removed"] == []
        # Adapter direto com prune_missing=None (default worktree), False e True preserva contrato explícito e incremental
        writer = ProjectDbWriteAdapter()
        wt_b_mods = [{"path": "src/shared.py", "role": "policy", "line_count": 3}, {"path": "src/mod_b.py", "role": "policy", "line_count": 3}]
        w_auto = writer.sync_modules(wt_b, wt_b_mods)
        assert w_auto["incremental"] is True and w_auto["removed"] == []
        w_keep = writer.sync_modules(wt_b, wt_b_mods, prune_missing=False)
        assert w_keep["incremental"] is True and w_keep["removed"] == []
        w_prune = writer.sync_modules(wt_b, [*wt_b_mods, {"path": "src/mod_a.py", "role": "policy", "line_count": 3}], prune_missing=True)
        assert w_prune["incremental"] is False and w_prune["removed"] == []
        db_mods = {r["path"] for r in project_query(str(main), sql="SELECT path FROM modules ORDER BY path")["rows"]}
        assert db_mods == {"src/shared.py", "src/mod_a.py", "src/mod_b.py"}

        # Stop gate em wt_a e wt_b ignora módulos extras de outros worktrees, mas exige módulos locais
        assert evaluate_project_stop_gate(str(wt_a), check_active_specs=False) == (True, [])
        assert evaluate_project_stop_gate(str(wt_b), check_active_specs=False) == (True, [])

        # validate_and_record_project_review em wt_a aprova spec-a mesmo com src/mod_b.py extra no DB central
        ev = {"reachability": ["src/mod_a.py -> calc_a chamado no fluxo"], "orphans_checked": True, "vision_alignment": "Alinhado a v1", "e2e_evidence": "pytest tests/test_a.py OK"}
        verifs = [
            {"kind": "criterion", "target_id": "c-a1", "writer_ref": "src/mod_a.py:2-3", "consumer_ref": "src/shared.py:2-3", "test_ref": "tests/test_a.py:1-2", "outcome": "fulfilled_full", "notes": "Fluxo calc_a verificado em wt_a"},
            {"kind": "vision", "target_id": "v1", "writer_ref": "src/mod_a.py:2-3", "consumer_ref": "src/shared.py:2-3", "test_ref": "tests/test_a.py:1-2", "outcome": "fulfilled_full", "notes": "Visao v1 atendida em wt_a"},
        ]
        rev_ok, rev_msg, rev_meta = validate_and_record_project_review(workspace=str(wt_a), spec_id="spec-a", files_digest="a" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-wta", verdict="APPROVED", evidence=ev, gaps=None, summary="ok wt_a", verifications=verifs)
        assert rev_ok is True, rev_msg
        assert rev_meta["audit"]["sql_deferred"] is True and rev_meta["audit"]["sql_path"] == ""
        assert evaluate_project_stop_gate(str(wt_a), active_spec_id="spec-a", check_active_specs=True) == (True, [])

        # Se wt_a criar módulo não sincronizado, validate_and_record_project_review bloqueia fail-closed
        unsynced = wt_a / "src" / "unsynced_a.py"; unsynced.write_text("# Role: policy\ndef u() -> int:\n    return 0\n", encoding="utf-8")
        rev_blk, blk_msg, _ = validate_and_record_project_review(workspace=str(wt_a), spec_id="spec-a", files_digest="b" * 64, reviewer_role="spec-reviewer", reviewer_conv_id="rev-wta-2", verdict="APPROVED", evidence=ev, gaps=None, summary="fail unsynced", verifications=verifs)
        assert rev_blk is False and "src/unsynced_a.py" in blk_msg
        unsynced.unlink()

        # resolve_touched_repo_root detecta wt_a quando ws_canon é main_repo (evitando digest mismatch com workspace=inherit)
        main_canon, wt_a_canon = canonicalize_fs_path(main), canonicalize_fs_path(wt_a)
        assert resolve_touched_repo_root([str(wt_a / "src" / "mod_a.py")], main_canon, main_canon) == wt_a_canon
        assert resolve_touched_repo_root([str(wt_a / "src" / "mod_a.py")], wt_a_canon, main_canon) is None
        assert resolve_touched_repo_root([str(wt_a / "src" / "mod_a.py"), str(wt_b / "src" / "mod_b.py")], main_canon, main_canon) is None
        assert resolve_touched_repo_root([str(main / "src" / "shared.py"), str(wt_a / "src" / "mod_a.py")], main_canon, main_canon) is None

        # ProjectDbTasksAdapter em worktree secundário retorna sql_deferred=True e sql_path="" sem reescrever project.sql
        tasks_adp = ProjectDbTasksAdapter()
        up_wt = tasks_adp.upsert_feature_tasks(wt_a, "feat-wt", [{"subtask_id": "t1", "title": "T1", "target_files": ["src/mod_a.py"]}])
        assert up_wt["ok"] is True and up_wt["sql_path"] == "" and up_wt["sql_deferred"] is True
        comp_wt = tasks_adp.complete_subtask(wt_a, "feat-wt", "t1", "concluído em wt_a")
        assert comp_wt["status"] == "completed" and comp_wt["sql_path"] == "" and comp_wt["sql_deferred"] is True
        assert tasks_adp.read_feature_tasks(main, "feat-wt")["status"] == "completed"
        assert (wt_a / ".agents" / "project.sql").read_bytes() == orig_wta_sql
        assert (wt_b / ".agents" / "project.sql").read_bytes() == orig_wtb_sql
        assert (main / ".agents" / "project.sql").read_bytes() == orig_main_sql

        # Merge limpo no Topo + project_sync_modules(main) regenera .agents/project.sql MESMO com changed=False
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as _gp:
            f1 = _gp.submit(_git_commit_all, wt_a, "feat: mod_a"); f2 = _gp.submit(_git_commit_all, wt_b, "feat: mod_b")
            f1.result(); f2.result()
        _git_run(main, "merge", "--no-edit", "feat/spec-a"); _git_run(main, "merge", "--no-edit", "feat/spec-b")
        assert (main / ".agents" / "project.sql").read_bytes() == orig_main_sql
        sync_main = project_sync_modules(str(main))
        assert sync_main["ok"] is True and sync_main["incremental"] is False and sync_main["removed"] == []
        assert sync_main["sql_path"].endswith("project.sql") and "sql_deferred" not in sync_main
        final_main_sql = (main / ".agents" / "project.sql").read_text(encoding="utf-8")
        assert "user_version=14" in final_main_sql.splitlines()[0] and "note-from-wta" in final_main_sql and "feat-wt" in final_main_sql
        up_main = tasks_adp.upsert_feature_tasks(main, "feat-main", [{"subtask_id": "m1", "title": "M1", "target_files": ["src/shared.py"]}])
        assert up_main["sql_path"].endswith("project.sql") and "sql_deferred" not in up_main
        (main / "src" / "mod_b.py").unlink()
        assert project_sync_modules(str(main))["removed"] == ["src/mod_b.py"]
        assert (wt_a / ".agents" / "project.sql").read_bytes() == orig_wta_sql
    finally:
        for wt in (wt_a, wt_b):
            shutil.rmtree(wt, ignore_errors=True)

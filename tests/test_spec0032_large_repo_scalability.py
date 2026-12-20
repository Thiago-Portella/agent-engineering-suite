# Role: adapter
"""Testes TDD da Spec 0032: escalabilidade de verify, mutação, hooks e limites em grandes repos."""

from __future__ import annotations

import inspect, json, os, subprocess, sys, types
from contextlib import closing
from pathlib import Path
from typing import Any

from hypothesis import given, settings, strategies as st

from suite.adapters import (
    code_intel_cache_adapter as cica,
    diff_coverage_adapter as dca,
    gate_telemetry_adapter as gta,
    git_checkpoint_adapter as gca,
    jit_notes_state_adapter as jnsa,
    mutation_runner_adapter as mra,
    project_scale_config_adapter as psca,
    smoke_probe_adapter as spa,
    static_analysis_adapter as saa,
    verification_state_adapter as vsa,
)
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.verification_store_adapter import VerificationStoreAdapter
from suite.policies import code_hygiene_policy as chp, mutation_scope_policy as msp
from suite.services import checkpoint_service as cs, jit_memory_service as jms, verification_service as vs


def _seed_project_meta(ws: Path, meta: dict[str, str]) -> None:
    with closing(ProjectDbCoreAdapter.connect_rw(ws)) as conn:
        for key, value in meta.items():
            conn.execute(
                "INSERT OR REPLACE INTO project_meta (key, value, updated_at) VALUES (?, ?, '2026-01-01T00:00:00Z');",
                (key, value),
            )
        conn.commit()
    ProjectDbCoreAdapter.export_deterministic_sql(ws)


def _assert_sqlite_healthy(conn: Any) -> None:
    assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def _fake_proc(rc: int = 0, stdout: str = "", stderr: str = "") -> types.SimpleNamespace:
    return types.SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)


def test_scale_config_defaults_clamping_bool_and_globs(tmp_path: Path, monkeypatch: Any) -> None:
    """0032-c1: sem store retorna defaults sem criar .agents/; project_meta aplica clamp e fail-closed."""
    empty_ws = tmp_path / "no_store"
    empty_ws.mkdir()
    assert psca.load_project_scale_config("") == psca.ProjectScaleConfig()
    assert psca.load_project_scale_config(empty_ws) == psca.ProjectScaleConfig()
    assert not (empty_ws / ".agents").exists()

    ws_low, ws_high = tmp_path / "low", tmp_path / "high"
    ws_low.mkdir(); ws_high.mkdir()
    _seed_project_meta(ws_low, {
        "verify_timeout_sec": "1", "static_timeout_sec": "0", "smoke_timeout_sec": "-5",
        "auto_checkpoint": "off", "auto_checkpoint_max_file_mb": "0.1", "jit_dedup_ttl_sec": "5",
        "hygiene_exempt_globs": '["generated/**/**/*.py", "src/i18n/*.py", "../escape/**", "src/i18n/*.py", "README.md"]',
    })
    cfg_low = psca.load_project_scale_config(ws_low)
    assert (cfg_low.verify_timeout_sec, cfg_low.static_timeout_sec, cfg_low.smoke_timeout_sec) == (15.0, 15.0, 5.0)
    assert cfg_low.auto_checkpoint is False and cfg_low.auto_checkpoint_max_file_mb == 1.0 and cfg_low.jit_dedup_ttl_sec == 60.0
    assert cfg_low.hygiene_exempt_globs == ("generated/**/*.py", "src/i18n/*.py", "README.md")

    _seed_project_meta(ws_high, {
        "verify_timeout_sec": "9999", "static_timeout_sec": "9999", "smoke_timeout_sec": "9999",
        "auto_checkpoint": "on", "auto_checkpoint_max_file_mb": "999", "jit_dedup_ttl_sec": "999999",
        "hygiene_exempt_globs": "./src/gen/, src/i18n/*.py, * , **, *.py, */*.py, /abs.py, C:/x.py, //unc/a.py, src//a.py, src/./a.py, ./",
    })
    cfg_high = psca.load_project_scale_config(ws_high)
    assert (cfg_high.verify_timeout_sec, cfg_high.static_timeout_sec, cfg_high.smoke_timeout_sec) == (900.0, 600.0, 180.0)
    assert cfg_high.auto_checkpoint is True and cfg_high.auto_checkpoint_max_file_mb == 50.0 and cfg_high.jit_dedup_ttl_sec == 86400.0
    assert cfg_high.hygiene_exempt_globs == ("src/gen", "src/i18n/*.py")

    for bad in (None, True, False, "", "   ", "abc", "nan", "inf", "-inf", float("nan"), float("inf"), [10]):
        assert psca._parse_clamped_float(bad, 42.0, (15.0, 900.0)) == 42.0
    assert psca._parse_clamped_float(15, 42.0, (15.0, 900.0)) == 15.0; assert psca._parse_clamped_float(" 120.5 ", 42.0, (15.0, 900.0)) == 120.5
    assert psca._parse_bool(None, True) is True and psca._parse_bool(None, False) is False; assert psca._parse_bool(False, True) is False and psca._parse_bool(True, False) is True
    assert all(psca._parse_bool(t, True) is False for t in ("false", "0", "no", "off")); assert all(psca._parse_bool(t, False) is True for t in ("true", "1", "yes", "on"))
    assert psca._parse_bool("invalid", True) is True and psca._parse_bool("invalid", False) is False
    assert psca._normalize_hygiene_exempt_glob(123) is None and psca._normalize_hygiene_exempt_glob("src/a\x00.py") is None; assert psca._normalize_hygiene_exempt_glob(".//src/a.py") is None
    assert psca.is_safe_hygiene_exempt_glob("a/" + "b" * 254) is True and psca.is_safe_hygiene_exempt_glob("a/" + "b" * 255) is False
    assert psca._parse_hygiene_exempt_globs(None) == () and psca._parse_hygiene_exempt_globs("  ") == (); assert psca._parse_hygiene_exempt_globs("[bad-json") == () and psca._parse_hygiene_exempt_globs(123) == ()
    assert len(psca._parse_hygiene_exempt_globs([f"gen/f_{i}.py" for i in range(70)])) == 64
    fp1 = psca._store_stat_fingerprint(ws_low)
    assert fp1 is not None and fp1[0] > 0 and fp1[4] > 0; assert psca.load_project_scale_config(ws_low) == cfg_low
    wfp = tmp_path / "wfp"; (wfp / ".agents").mkdir(parents=True); (wfp / ".agents" / "project.db").write_bytes(b"d"); (wfp / ".agents" / "project.db-wal").write_bytes(b"w")
    fp2 = psca._store_stat_fingerprint(wfp)
    assert fp2 is not None and fp2[0] > 0 and fp2[2] > 0 and fp2[4] == -1
    _seed_project_meta(ws_low, {"verify_timeout_sec": "222"}); assert psca.load_project_scale_config(ws_low).verify_timeout_sec == 222.0; assert psca.resolve_workspace_relative_path("", "a.py") == "a.py" and psca.resolve_workspace_relative_path(ws_low, "") == "" and psca.resolve_workspace_relative_path(ws_low, str(ws_low / "x.py")) == str(ws_low / "x.py") and psca.resolve_workspace_relative_path(ws_low, "rel/x.py") == str(ws_low / "rel" / "x.py")

    monkeypatch.setattr(psca.ProjectDbCoreAdapter, "connect_ro", lambda _ws: (_ for _ in ()).throw(OSError("ro fail")))
    assert psca.load_project_scale_config(ws_low) == psca.ProjectScaleConfig()


@given(
    prefix=st.sampled_from(["generated", "src/i18n", "assets/lang"]),
    leaf=st.sampled_from(["*.py", "**/*.py", "file.py"]),
    bad_tok=st.sampled_from(["..", "/abs/x.py", "C:/x.py", "//unc/x.py", "a\x00b", "a\nb", "a\rb", "*", "**", "*.py", "*/*.py"]),
)
@settings(max_examples=20, deadline=None, database=None)
def test_hygiene_exempt_glob_hypothesis_properties(prefix: str, leaf: str, bad_tok: str) -> None:
    """0032-c1: propriedade fail-closed em is_safe_hygiene_exempt_glob."""
    assert psca.is_safe_hygiene_exempt_glob(f"{prefix}/{leaf}") is True
    assert psca.is_safe_hygiene_exempt_glob(bad_tok) is False
    if bad_tok == "..":
        assert psca.is_safe_hygiene_exempt_glob(f"{prefix}/../{leaf}") is False


def test_gate_telemetry_hit_does_not_rewrite_project_sql(tmp_path: Path) -> None:
    """0032-c1: record_gate_telemetry_hit grava apenas em WAL; export explícito inclui gate_telemetry."""
    _seed_project_meta(tmp_path, {"verify_timeout_sec": "180"})
    sql_path = ProjectDbCoreAdapter.project_sql_path(tmp_path)
    before_bytes, before_mtime = sql_path.read_bytes(), sql_path.stat().st_mtime_ns - 5_000_000_000
    os.utime(sql_path, ns=(before_mtime, before_mtime))

    assert gta.record_gate_telemetry_hit(tmp_path, "PreToolUse", "rule_scale", "blocked") is True
    assert sql_path.read_bytes() == before_bytes and sql_path.stat().st_mtime_ns == before_mtime
    with closing(ProjectDbCoreAdapter.connect_ro(tmp_path)) as conn:
        _assert_sqlite_healthy(conn)
        row = conn.execute("SELECT hit_count FROM gate_telemetry WHERE rule_code = ?;", ("rule_scale",)).fetchone()
        assert row is not None and int(row["hit_count"]) == 1

    ProjectDbCoreAdapter.export_deterministic_sql(tmp_path)
    exported = sql_path.read_text(encoding="utf-8")
    assert "INSERT INTO gate_telemetry" in exported and "rule_scale" in exported


def test_git_checkpoint_filtering_chunking_timeout_and_errors(tmp_path: Path, fast_git_repo: Path, monkeypatch: Any) -> None:
    """0032-c2: save_checkpoint_ref propaga timeout=4.0, filtra pesados/maiores/symlinks e faz stage em chunks."""
    (tmp_path / ".git").mkdir(); (tmp_path / ".git" / "index").write_bytes(b"DIRC"); (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8"); (tmp_path / "subdir").mkdir()
    (tmp_path / "abs.py").write_text("x=1\n", encoding="utf-8")
    (tmp_path / "exact_ok.py").write_bytes(b"x" * 100); (tmp_path / "too_big.py").write_bytes(b"x" * 101)
    for ext in (".sqlite", ".pbf", ".wav", ".ogg", ".zst", ".exe"):
        (tmp_path / f"blob{ext}").write_bytes(b"ab")
    (tmp_path / "fake_link.py").write_bytes(b"ln")
    chunk_files = [f"f_{i:03d}.py" for i in range(85)]
    for name in chunk_files:
        (tmp_path / name).write_bytes(b"a=1\n")

    raw_untracked = "\0".join([
        "", ".", str(tmp_path / "abs.py"), "../escape.py", ".git/config", "subdir", "ghost.py",
        "exact_ok.py", "too_big.py", "fake_link.py",
        *(f"blob{ext}" for ext in (".sqlite", ".pbf", ".wav", ".ogg", ".zst", ".exe")), *chunk_files, "",
    ])
    orig_is_link = gca._is_link_or_junction
    monkeypatch.setattr(gca, "_is_link_or_junction", lambda p: p.name == "fake_link.py" or orig_is_link(p))
    assert gca._filter_safe_untracked_files(str(tmp_path), "", max_untracked_bytes=100) == []
    filtered_100 = gca._filter_safe_untracked_files(str(tmp_path), raw_untracked, max_untracked_bytes=100)
    assert "exact_ok.py" in filtered_100 and "too_big.py" not in filtered_100 and "fake_link.py" not in filtered_100
    assert "subdir" not in filtered_100 and all(not f.startswith("blob.") for f in filtered_100) and len(filtered_100) == 86
    assert gca._filter_safe_untracked_files(str(tmp_path), "too_big.py\0", max_untracked_bytes=None) == ["too_big.py"]

    calls: list[tuple[list[str], float]] = []

    def fake_runner(argv: list[str], cwd: Any = None, env: Any = None, timeout: float = 0.0) -> Any:
        calls.append((list(argv), float(timeout)))
        if argv[1] == "rev-parse":
            return _fake_proc(0, str(tmp_path) if "--show-toplevel" in argv else "a" * 40)
        if argv[1] == "ls-files":
            return _fake_proc(0, raw_untracked)
        return _fake_proc(0, "b" * 40 if argv[1] in ("write-tree", "commit-tree") else "")

    res = gca.save_checkpoint_ref(str(tmp_path), "s1", "auto", runner=fake_runner, timeout_sec=4.0, exclude_large_untracked=True, max_untracked_bytes=100)
    assert res["ok"] is True and all(0.05 < t <= 4.0 for _, t in calls)
    assert all(calls[i][1] >= calls[i + 1][1] for i in range(len(calls) - 1))
    assert any(c[1:3] == ["read-tree", "HEAD"] for c, _ in calls) and any(c[1:3] == ["add", "-u"] for c, _ in calls)
    assert [len(c[3:]) for c, _ in calls if c[1:3] == ["add", "--"]] == [80, 6]

    assert gca.save_checkpoint_ref(str(tmp_path), "s1", "b", runner=fake_runner, timeout_sec=0.05)["error"] == "timeout_budget_exhausted"
    assert gca.list_checkpoint_refs(str(tmp_path), runner=fake_runner, timeout_sec=0.05) == []
    assert gca.delete_checkpoint_ref(str(tmp_path), "refs/suite-checkpoints/s1/a", runner=fake_runner, timeout_sec=0.05)["error"] == "timeout_budget_exhausted"
    clk = iter([10.0, 10.0, 10.0, 14.0, 14.0])
    monkeypatch.setattr(gca.time, "monotonic", lambda: next(clk, 20.0))
    assert gca.save_checkpoint_ref(str(tmp_path), "s1", "exp", runner=fake_runner, timeout_sec=4.0)["error"] == "timeout_budget_exhausted"
    monkeypatch.undo()
    monkeypatch.setattr(gca, "_is_link_or_junction", lambda p: p.name == "fake_link.py" or orig_is_link(p))

    calls.clear()
    assert gca.save_checkpoint_ref(str(tmp_path), "s1", "m", runner=fake_runner, exclude_large_untracked=False)["ok"] is True
    assert any(c[1:3] == ["add", "-A"] for c, _ in calls)

    for fail_sub, ex_flag, err_text in (
        ("read-tree", True, ""), ("add", False, "addA fail"), ("add", True, ""), ("ls-files", True, "ls fail"), ("add_chunk", True, "chunk fail"), ("write-tree", True, "wt fail"), ("commit-tree", True, "ct fail"), ("update-ref", True, "ur fail"),
    ):
        def err_runner(argv: list[str], cwd: Any = None, env: Any = None, timeout: float = 0.0, _fs: str = fail_sub, _et: str = err_text) -> Any:
            if argv[1] == "rev-parse": return _fake_proc(0, str(tmp_path) if "--show-toplevel" in argv else "a" * 40)
            if argv[1] == "ls-files": return _fake_proc(1, "", _et) if _fs == "ls-files" else _fake_proc(0, "exact_ok.py\0")
            if (_fs == "add_chunk" and argv[1:3] == ["add", "--"]) or (argv[1] == _fs and not (_fs == "add" and argv[1:3] == ["add", "--"])): return _fake_proc(1, "", _et)
            return _fake_proc(0, "b" * 40)
        r_err = gca.save_checkpoint_ref(str(tmp_path), "s1", "a", runner=err_runner, exclude_large_untracked=ex_flag, max_untracked_bytes=100)
        assert r_err["ok"] is False and bool(r_err["error"]) and (not err_text or err_text in r_err["error"])
    hd = (fast_git_repo / ".git" / "refs" / "heads" / "main").read_text(encoding="utf-8").strip()
    (fast_git_repo / ".git" / "packed-refs").write_text(f"# pack-refs with: peeled fully-peeled sorted\n{hd} refs/suite-checkpoints/sp/packed\n", encoding="utf-8", newline="\n")
    assert any(r["label"] == "packed" for r in gca.list_checkpoint_refs(str(fast_git_repo)))


def test_checkpoint_service_auto_checkpoint_config_and_propagation(tmp_path: Path, monkeypatch: Any) -> None:
    """0032-c2: auto_checkpoint=false retorna disabled_by_config; true propaga 4.0s e max_untracked_bytes."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    target = repo / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")
    store = PresenceStoreAdapter(tmp_path / "presence.db")
    payload = {"toolCall": {"name": "edit_file", "args": {"Path": str(target)}}, "workspacePaths": [str(repo)], "conversationId": "conv-1"}

    _seed_project_meta(repo, {"auto_checkpoint": "false"})
    called_git: list[Any] = []
    assert cs.ensure_session_auto_checkpoint(payload, store=store, runner=lambda *a, **k: called_git.append(a)) == {"ok": True, "skipped": True, "status": "disabled_by_config", "ref": ""}
    assert called_git == []
    with closing(store.connect()) as conn:
        _assert_sqlite_healthy(conn)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()}
        assert "session_auto_checkpoints" not in tables or conn.execute("SELECT COUNT(*) FROM session_auto_checkpoints;").fetchone()[0] == 0

    _seed_project_meta(repo, {"auto_checkpoint": "true", "auto_checkpoint_max_file_mb": "3"})
    captured: dict[str, Any] = {}
    prune_called: list[float] = []
    monkeypatch.setattr(cs, "save_checkpoint_ref", lambda _r, sid, lbl, **kw: (captured.update(kw), {"ok": True, "ref": f"refs/suite-checkpoints/{sid}/{lbl}"})[1])
    monkeypatch.setattr(cs, "_prune_excess_auto_checkpoints", lambda *a, **k: (prune_called.append(float(k.get("timeout_sec", 0.0))), 0)[1])
    ticks = iter([-4.0, -0.2])
    monkeypatch.setattr(cs.time, "monotonic", lambda: next(ticks, 104.0))
    res_on = cs.ensure_session_auto_checkpoint(payload, store=store)
    assert res_on["ok"] is True and res_on["created"] is True and prune_called == []
    assert captured["timeout_sec"] == 4.0 and captured["exclude_large_untracked"] is True and captured["max_untracked_bytes"] == 3 * 1024 * 1024
    monkeypatch.undo()
    jit_st, listed = jnsa.JitNotesStateAdapter(store), []
    monkeypatch.setattr(cs.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(cs, "list_checkpoint_refs", lambda *_a, **_k: (listed.append(1), [{"ref": "refs/suite-checkpoints/old/auto-session", "session_id": "old", "label": "auto-session", "created_ts": 1.0}, {"ref": "refs/suite-checkpoints/old2/auto-session", "session_id": "old2", "label": "auto-session", "created_ts": 2.0}])[1])
    assert cs._prune_excess_auto_checkpoints(str(repo), jit_st, "s1", max_auto_refs=1, runner=lambda *_a, **_k: _fake_proc(0, str(repo)), timeout_sec=0.2) == 0 and listed == []
    p_ticks = iter([0.0, -1.0, 0.0])
    monkeypatch.setattr(cs.time, "monotonic", lambda: next(p_ticks, 1.0))
    assert cs._prune_excess_auto_checkpoints(str(repo), jit_st, "s1", max_auto_refs=0, runner=lambda *_a, **_k: _fake_proc(0, str(repo)), timeout_sec=0.2) == 0


def test_code_intel_cache_cold_scan_and_warm_config_boundaries(tmp_path: Path, monkeypatch: Any) -> None:
    """0032-c3: 450 .wav/.ogg e dirs ignorados não consomem budget; fronteira exata de scan e 262_144B warm."""
    assert inspect.signature(cica.load_index_for_jit_fast).parameters["max_scan_files"].default == 1200
    ws, data_dir = tmp_path / "ws", tmp_path / "data"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "main.py").write_text("def greet():\n    return 1\n", encoding="utf-8")
    (ws / "src" / "link_in.py").write_text("def linked():\n    return greet()\n", encoding="utf-8")
    (ws / "cfg.json").write_text('{"fn": "greet"}\n', encoding="utf-8")
    for idx in range(450):
        (ws / f"snd_{idx}{'.wav' if idx % 2 == 0 else '.ogg'}").write_bytes(b"RIFF")
    for ignored in ("assets", "data", ".cache", "docs"):
        (ws / ignored).mkdir(); (ws / ignored / "noise.py").write_text("def ignored_fn():\n    return 0\n", encoding="utf-8")

    orig_link = cica._is_link_or_junction
    monkeypatch.setattr(cica, "_is_link_or_junction", lambda p: p.name == "link_in.py" or orig_link(p))
    cold_ok = cica.load_index_for_jit_fast(str(ws), "src/main.py", data_dir=str(data_dir), max_scan_files=3, time_budget_sec=2.0)
    assert cold_ok is not None and cold_ok["cache_hit"] is False
    entry_paths = {e["path"] for e in cold_ok["entries"]}
    assert {"src/main.py", "src/link_in.py"}.issubset(entry_paths) and all("noise.py" not in p for p in entry_paths)
    assert [c["path"] for c in cold_ok["config_files"]] == ["cfg.json"]
    assert cica.load_index_for_jit_fast(str(ws), "src/main.py", data_dir=str(tmp_path / "d2"), max_scan_files=2, time_budget_sec=2.0) is None
    assert cica.load_index_for_jit_fast(str(ws), "src/main.py", data_dir=str(tmp_path / "d0"), max_scan_files=0, time_budget_sec=2.0) is None

    (ws / "exact_cfg.json").write_bytes(b" " * cica._MAX_WARM_CONFIG_BYTES)
    (ws / "over_cfg.json").write_bytes(b" " * (cica._MAX_WARM_CONFIG_BYTES + 1))
    cica.load_or_update_index(str(ws), data_dir=str(data_dir))
    cache_file = cica.workspace_cache_path(str(ws), data_dir=str(data_dir))
    payload = json.loads(cache_file.read_text(encoding="utf-8"))
    payload["config_paths"] = ["missing.json", "src/main.py", "exact_cfg.json", "over_cfg.json"]
    cache_file.write_text(json.dumps(payload), encoding="utf-8")

    monkeypatch.setattr(os, "walk", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no walk")))
    warm = cica.load_index_for_jit_fast(str(ws), "src/main.py", data_dir=str(data_dir), time_budget_sec=2.0)
    assert warm is not None and warm["cache_hit"] is True and [c["path"] for c in warm["config_files"]] == ["exact_cfg.json"]


def test_mutation_scope_index_equivalence_and_argv_compaction() -> None:
    """0032-c4: índice AST equivale a find_referencing_test_files e compactação respeita 40/6000."""
    sources: dict[str, Any] = {
        "tests/a/test_alpha.py": "from pkg import alpha\ndef test_a(): assert alpha\n",
        "tests/b/test_word.py": "def test_w(): assert 'beta' in 'beta'\n",
        "tests/c/test_empty.py": None,
    }
    idx = msp.build_test_reference_index(sources)
    assert msp.build_test_reference_index({}) == {} and msp.find_referencing_test_files("src/pkg/alpha.py", {}) == []
    assert msp.find_referencing_test_files_indexed("src/pkg/alpha.py", {}) == []
    assert msp.find_referencing_test_files_indexed("src/pkg/alpha.py", idx, ["tests/missing.py"]) == []
    for target in ("src/pkg/alpha.py", "src/pkg/beta.py", "src/pkg/gamma.py", ""):
        assert msp.find_referencing_test_files_indexed(target, idx) == msp.find_referencing_test_files(target, sources)
    assert msp.find_referencing_test_files_indexed("src/pkg/gamma.py", idx, ["tests/c/test_empty.py", "tests/missing.py", "tests/a/test_alpha.py"]) == ["tests/c/test_empty.py", "tests/a/test_alpha.py"]

    assert msp.select_pytest_argv_targets([], []) == [] and msp.select_pytest_argv_targets(["  "], []) == []
    assert msp._extract_dir_target("test_root.py", top_level=True) == "test_root.py"
    assert msp._extract_dir_target("./tests\\unit/test_x.py", top_level=False) == "tests/unit"

    f40 = [f"tests/g{i % 2}/test_{i:02d}.py" for i in range(40)]
    f41 = [*f40, "tests/g1/test_40.py"]
    f50 = [*f41, *(f"tests/g2/test_{i:02d}.py" for i in range(41, 50))]
    assert msp.select_pytest_argv_targets(f40, f50) == f40
    assert msp.select_pytest_argv_targets(f41, f50) == ["tests/g0", "tests/g1"]
    assert msp.select_pytest_argv_targets(f41, f41) == ["tests"]
    assert msp.select_pytest_argv_targets(f41, []) == ["tests/g0", "tests/g1"]

    two = ["tests/sub/test_01.py", "tests/sub/test_02.py"]
    exact_chars = sum(len(p) for p in two)
    assert msp.select_pytest_argv_targets(two, [*two, "tests/other/test_03.py"], max_argv_chars=exact_chars) == two
    assert msp.select_pytest_argv_targets(two, [*two, "tests/other/test_03.py"], max_argv_chars=exact_chars - 1) == ["tests/sub"]
    p2 = ["tests/d1/test_a.py", "tests/d1/test_b.py", "tests/d2/test_c.py"]
    p_len = len("tests/d1") + len("tests/d2")
    assert msp.select_pytest_argv_targets(p2, [*p2, "tests/d3/test_d.py"], max_explicit_files=2, max_argv_chars=p_len) == ["tests/d1", "tests/d2"]
    assert msp.select_pytest_argv_targets(p2, [*p2, "tests/d3/test_d.py"], max_explicit_files=2, max_argv_chars=p_len - 1) == ["tests"]
    assert msp.select_pytest_argv_targets(p2, [*p2, "tests/d3/test_d.py"], max_explicit_files=1, max_argv_chars=999) == ["tests"]


@given(n_sel=st.integers(1, 50), max_files=st.integers(1, 45), max_chars=st.integers(10, 200))
@settings(max_examples=20, deadline=None, database=None)
def test_select_pytest_argv_targets_hypothesis_invariants(n_sel: int, max_files: int, max_chars: int) -> None:
    """0032-c4: invariantes de compactação de alvos pytest sob Hypothesis."""
    selected = [f"tests/m{i % 4}/test_{i:02d}.py" for i in range(n_sel)]
    out = msp.select_pytest_argv_targets(selected, [*selected, "tests/extra/test_extra.py"], max_explicit_files=max_files, max_argv_chars=max_chars)
    assert len(out) >= 1 and len(out) == len(dict.fromkeys(out))
    assert (out == selected) if (n_sel <= max_files and sum(len(p) for p in selected) <= max_chars) else all(t.startswith("tests") for t in out)


def test_mutation_runner_precomputed_entries_and_cache_cap(tmp_path: Path, monkeypatch: Any) -> None:
    """0032-c4: _MAX_CACHE_ENTRIES==2048 e precomputed_test_entries+index evitam os.walk."""
    assert mra._MAX_CACHE_ENTRIES == 2048
    (tmp_path / "src").mkdir(); (tmp_path / "tests").mkdir()
    target = tmp_path / "src" / "calc.py"
    target.write_text("# Role: policy\ndef inc(x):\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_calc.py").write_text("from calc import inc\ndef test_i(): assert inc(1) == 2\n", encoding="utf-8")
    (tmp_path / "tests" / "conftest.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "notes.txt").write_text("ignore\n", encoding="utf-8")

    assert set(mra._scan_project_files(tmp_path, ("conftest.py", "test_*.py"))) == {"tests/conftest.py", "tests/test_calc.py"}
    assert mra._normalize_precomputed_entries({"": "x", "./tests\\test_a.py": b"import calc\n", "tests/empty.py": None}) == {"tests/test_a.py": "import calc\n", "tests/empty.py": ""}

    pre = {
        "tests/conftest.py": "X = 1\n", "src/conftest.py": "BAD = 1\n", "src/test_prod.py": "import calc\n",
        "tests/helper.py": "import calc\n", "tests/test_calc.py": "from calc import inc\n", "tests/other_test.py": "def test_o(): assert 1\n",
    }
    ref_idx = msp.build_test_reference_index({k: v for k, v in pre.items() if k.startswith("tests/")})
    orig_scan = mra._scan_project_files
    monkeypatch.setattr(mra, "_scan_project_files", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no scan")))
    monkeypatch.setattr(mra, "find_referencing_test_files", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no reparse")))
    entries, combined, argv_t = mra._collect_relevant_test_entries(target, tmp_path, ["pytest"], precomputed_test_entries=pre, test_reference_index=ref_idx)
    assert entries and "tests/conftest.py" in combined and "src/conftest.py" not in combined and argv_t == ["tests/test_calc.py"]

    _, comb_exp, exp_paths = mra._collect_relevant_test_entries(target, tmp_path, ["pytest", "tests/test_virtual.py"], precomputed_test_entries={**pre, "tests/test_virtual.py": "from calc import inc\n"})
    assert exp_paths == ["tests/test_virtual.py"] and "tests/test_virtual.py" in comb_exp
    _, comb_disk, disk_paths = mra._collect_relevant_test_entries(target, tmp_path, ["pytest", "tests/test_calc.py"], precomputed_test_entries={"tests/conftest.py": "X = 1\n"})
    assert disk_paths == ["tests/test_calc.py"] and "tests/test_calc.py" in comb_disk
    res = mra.run_isolated_mutation_trial(target, "pytest", max_mutants=2, cwd_override=tmp_path, use_cache=False, runner=lambda *_a, **_k: _fake_proc(1, "", "killed"), precomputed_test_entries=pre, test_reference_index=ref_idx)
    assert res["success"] is True and res["killed"] >= 1

    monkeypatch.setattr(mra, "_scan_project_files", orig_scan)
    monkeypatch.setattr(mra, "find_referencing_test_files", msp.find_referencing_test_files)
    assert mra._collect_relevant_test_entries(target, tmp_path, ["pytest"], test_reference_index={})[2] == ["tests/test_calc.py"]


def test_verify_static_smoke_and_diff_coverage_scalability(tmp_path: Path, monkeypatch: Any) -> None:
    """0032-c4: propagação de timeouts, cache persistente fora do repo e diff-coverage com compactação/reason."""
    ws, plugin_data = tmp_path / "repo", tmp_path / "pdata"
    (ws / "src" / "pkg").mkdir(parents=True); (ws / "tests" / "unit").mkdir(parents=True); (ws / "tools").mkdir()
    (ws / "tools" / "dev.py").write_text("print('ok')\n", encoding="utf-8")
    mod = ws / "src" / "pkg" / "calc.py"
    mod.write_text("# Role: policy\ndef inc(x):\n    return x + 1\n", encoding="utf-8")
    t_calc = ws / "tests" / "unit" / "test_calc.py"
    t_calc.write_text("from pkg import calc\ndef test_c(): assert calc.inc(1) == 2\n", encoding="utf-8")
    t_other = ws / "tests" / "unit" / "test_other.py"
    t_other.write_text("def test_o(): assert 1 == 1\n", encoding="utf-8")
    _seed_project_meta(ws, {"verify_timeout_sec": "310", "static_timeout_sec": "123", "smoke_timeout_sec": "42"})

    monkeypatch.setattr(saa, "resolve_plugin_data_dir", lambda: plugin_data)
    static_calls: list[tuple[float, dict[str, str]]] = []
    assert saa.run_repo_static_checks(ws, "python", available_tools={"ruff"}, runner=lambda _a, cwd=None, env=None, timeout=0.0: (static_calls.append((float(timeout), dict(env or {}))), _fake_proc(0))[1])["ok"] is True
    ruff_dir, mypy_dir = Path(static_calls[0][1]["RUFF_CACHE_DIR"]), Path(static_calls[0][1]["MYPY_CACHE_DIR"])
    assert static_calls[0][0] == 123.0 and ruff_dir.is_dir() and mypy_dir.is_dir() and str(plugin_data / "tool_caches") in str(ruff_dir) and not ruff_dir.resolve().is_relative_to(ws.resolve())
    assert saa.run_repo_static_checks(ws, "python", available_tools={"ruff"}, timeout_sec=77.0, runner=lambda _a, cwd=None, env=None, timeout=0.0: (static_calls.append((float(timeout), {})), _fake_proc(0))[1])["ok"] is True and static_calls[1][0] == 77.0
    monkeypatch.setattr(saa, "resolve_plugin_data_dir", lambda: ws / "inside_repo")
    assert saa._resolve_persistent_static_cache_dir(ws) is None
    monkeypatch.setattr(saa, "resolve_plugin_data_dir", lambda: (_ for _ in ()).throw(OSError("ro")))
    fb_envs: list[dict[str, str]] = []
    assert saa.run_repo_static_checks(ws, "python", available_tools={"ruff"}, runner=lambda _a, cwd=None, env=None, timeout=0.0: (fb_envs.append(dict(env or {})), _fake_proc(0))[1])["ok"] is True
    assert "suite_static_cache_" in fb_envs[0]["RUFF_CACHE_DIR"]

    smoke_timeouts: list[float] = []
    assert spa.execute_isolated_smoke_probe(ws, runner=lambda _a, cwd=None, env=None, timeout=0.0: (smoke_timeouts.append(float(timeout)), _fake_proc(0, "ok"))[1])["ok"] is True
    assert spa.execute_isolated_smoke_probe(ws, timeout_sec=19.0, runner=lambda _a, cwd=None, env=None, timeout=0.0: (smoke_timeouts.append(float(timeout)), _fake_proc(0, "ok"))[1])["ok"] is True
    assert smoke_timeouts == [42.0, 19.0]

    assert dca._format_pytest_targets(["tests/unit/test_calc.py", "virtual/x.py", "ghost/y.py"], ws, {"tests/unit/test_calc.py": t_calc, "virtual/x.py": t_other}) == ["tests/unit/test_calc.py", str(t_other), "ghost/y.py"]
    many_rel = {f"tests/sub/test_{i:02d}.py": "from pkg import calc\n" for i in range(45)}
    many_idx, cov_argvs = msp.build_test_reference_index(many_rel), []
    monkeypatch.setattr(dca, "build_test_reference_index", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("reused")))
    r_124 = dca.measure_python_diff_coverage(ws, {"src/pkg/calc.py": {2, 3}}, many_rel, {k: ws / k for k in many_rel}, py_exe=sys.executable, test_reference_index=many_idx, runner=lambda argv, cwd=None, env=None, timeout=0.0: (cov_argvs.append(list(argv)), _fake_proc(124, "", "timed out"))[1])
    assert r_124["available"] is False and "timeout" in r_124["reason"] and "timed out" in r_124["reason"] and "tests" in cov_argvs[0] and len(cov_argvs[0]) < 15
    monkeypatch.setattr(dca, "build_test_reference_index", msp.build_test_reference_index)
    assert dca.measure_python_diff_coverage(ws, {"src/pkg/calc.py": {2}}, many_rel, {}, py_exe=sys.executable)["ok"] is False
    single_src, single_map = {"tests/unit/test_calc.py": t_calc.read_text()}, {"tests/unit/test_calc.py": t_calc}
    for runner_fn, expected_tok in (
        (lambda *_a, **_k: _fake_proc(1, "", "boom"), "boom"),
        (lambda *_a, **_k: _fake_proc(0, "", ""), "ausente"),
        (lambda *_a, **_k: (_ for _ in ()).throw(subprocess.TimeoutExpired(["pytest"], 5)), "TimeoutExpired"),
        (lambda *_a, **_k: (_ for _ in ()).throw(OSError("no bin")), "OSError"),
    ):
        r_fail = dca.measure_python_diff_coverage(ws, {"src/pkg/calc.py": {2}}, single_src, single_map, py_exe=sys.executable, test_reference_index={}, runner=runner_fn)
        assert r_fail["available"] is False and expected_tok in r_fail["reason"]

    seen: dict[str, Any] = {}
    monkeypatch.setattr(vsa, "run_repo_static_checks", lambda _w, _s, runner=None, timeout_sec=None: (seen.setdefault("static_to", timeout_sec), {"ok": True, "checks": [], "error": ""})[1])
    monkeypatch.setattr(vsa, "run_silent", lambda argv, cwd=None, env=None, timeout=0.0: (seen.setdefault("verify_to", timeout), _fake_proc(0, "2 passed"))[1])
    monkeypatch.setattr(vsa, "measure_changed_line_numbers_by_file", lambda *_a, **_k: {"src/pkg/calc.py": {2, 3}})
    monkeypatch.setattr(vsa, "execute_mutation_trial", lambda _tp, cmd, **kw: (seen.setdefault("mut_cmds", []).append((cmd, kw)), {"success": True, "survived": [], "killed": 1})[1])
    monkeypatch.setattr(vsa, "measure_python_diff_coverage", lambda *_a, **kw: (seen.setdefault("cov_idx", kw.get("test_reference_index")), {"ok": True, "available": True, "ratio": 1.0, "min_ratio": 0.8, "covered_lines": 2, "total_lines": 2, "uncovered_by_file": {}})[1])
    monkeypatch.setattr(vsa, "execute_isolated_smoke_probe", lambda _w, runner=None, stack_id=None, timeout_sec=None: (seen.setdefault("smoke_to", timeout_sec), {"ok": True, "command": "ok"})[1])
    assert vsa.execute_full_workspace_verification(str(ws), [str(mod)], [])["ok"] is True
    assert (seen["static_to"], seen["verify_to"], seen["smoke_to"]) == (123.0, 310.0, 42.0)
    assert "test_calc.py" in seen["mut_cmds"][0][0] and "test_other.py" not in seen["mut_cmds"][0][0] and seen["mut_cmds"][0][1]["test_reference_index"] and seen["cov_idx"]

    seen["mut_cmds"] = []
    monkeypatch.setattr(vsa, "_collect_workspace_test_map", lambda _r: {})
    assert vsa.execute_full_workspace_verification(str(ws), [str(mod)], [])["ok"] is True and seen["mut_cmds"] == []
    monkeypatch.setattr(vsa, "resolve_project_verify_command", lambda _r: (["python", "run_all.py"], ""))
    assert vsa.execute_full_workspace_verification(str(ws), [str(mod)], [])["ok"] is True and len(seen["mut_cmds"]) == 1


def test_verification_store_caps_and_jit_notes_ttl_boundaries(tmp_path: Path) -> None:
    """0032-c5: mark_tree_dirty preserva >120 touched e >80 new_prod; JIT TTL 2700s/0/sintético."""
    store = PresenceStoreAdapter(tmp_path / "state.db")
    vstore = VerificationStoreAdapter(store)
    vstore.mark_tree_dirty("sess-big", str(tmp_path / "src" / "m_000.py"), is_new_file=True, repo_root=str(tmp_path))
    seed_touched = [str((tmp_path / "src" / f"m_{i:03d}.py").resolve(strict=False)) for i in range(145)]
    seed_new = seed_touched[:95]
    with closing(store.connect()) as conn:
        conn.execute(
            "UPDATE verification_trees SET touched_files_json = ?, new_prod_files_json = ? WHERE root_session_id = ?;",
            (json.dumps(seed_touched), json.dumps(seed_new), "sess-big"),
        )
        conn.commit()
    for i in range(145, 150):
        vstore.mark_tree_dirty("sess-big", str(tmp_path / "src" / f"m_{i:03d}.py"), is_new_file=True, repo_root=str(tmp_path))
    state = vstore.get_tree_state("sess-big")
    assert len(state["touched_files"]) == 150 and len(state["new_prod_files"]) == 100

    jit, t0 = jnsa.JitNotesStateAdapter(store), 1_700_000_000.0
    assert jnsa.DEFAULT_JIT_DEDUP_TTL_SEC == 2700.0
    assert jit.mark_notes_injected("s1", ["n1"], now_ts=t0, ttl_sec=2700.0) == ["n1"]
    assert jit.resolve_root_and_injected_ids("s1", now_ts=t0 + 2700.0, ttl_sec=2700.0) == ("s1", {"n1"})
    assert jit.mark_notes_injected("s1", ["n1"], now_ts=t0 + 2700.0, ttl_sec=2700.0) == []
    assert jit.resolve_root_and_injected_ids("s1", now_ts=t0 + 2700.001, ttl_sec=2700.0) == ("s1", set())
    assert jit.mark_notes_injected("s1", ["n1"], now_ts=t0 + 2700.001, ttl_sec=2700.0) == ["n1"]
    assert jit.resolve_root_and_injected_ids("s1", now_ts=t0 + 999999.0, ttl_sec=0.0) == ("s1", {"n1"})
    assert jit.mark_notes_injected("s1", ["n1"], now_ts=t0 + 999999.0, ttl_sec=0.0) == []
    assert jit.mark_notes_injected("s2", ["n_old"], now_ts=1_100_000_000.0, ttl_sec=2700.0) == ["n_old"]
    assert jit.mark_notes_injected("s2", ["n_synth"], now_ts=100.0, ttl_sec=0.0) == ["n_synth"]
    assert jit.resolve_root_and_injected_ids("s2", now_ts=None, ttl_sec=2700.0) == ("s2", {"n_synth"})
    assert jit.mark_notes_injected("s2", ["n_synth", "n_old"], now_ts=None, ttl_sec=2700.0) == ["n_old"]
    assert jit.resolve_root_and_injected_ids("", now_ts=t0, ttl_sec=0.0)[0] == "default"

    assert jit.claim_blast_radius_injection("s1", "repo", "src/a.py", now_ts=t0, ttl_sec=2700.0) is True
    assert jit.claim_blast_radius_injection("s1", "repo", "src/a.py", now_ts=t0 + 2700.0, ttl_sec=2700.0) is False
    assert jit.claim_blast_radius_injection("s1", "repo", "src/a.py", now_ts=t0 + 2700.001, ttl_sec=2700.0) is True
    assert jit.claim_blast_radius_injection("s1", "repo", "src/a.py", now_ts=t0 + 999999.0, ttl_sec=0.0) is False
    assert jit.claim_blast_radius_injection("s2", "repo", "src/s.py", now_ts=50.0, ttl_sec=2700.0) is True
    assert jit.claim_blast_radius_injection("s2", "repo", "src/s.py", now_ts=None, ttl_sec=2700.0) is False
    with closing(store.connect()) as conn:
        _assert_sqlite_healthy(conn)


def test_r2_jit_ttl_hygiene_exempt_and_target_autoload(tmp_path: Path, monkeypatch: Any) -> None:
    """R2: jit_dedup_ttl_sec, hygiene_exempt_globs em check_file_gates e autoload sob alvos compactados."""
    ws = tmp_path / "r2ws"
    (ws / "generated" / "a").mkdir(parents=True); (ws / "src").mkdir(); (ws / "tests" / "unit").mkdir(parents=True)
    app_py = ws / "src" / "app.py"; app_py.write_text("# Role: policy\ndef calc():\n    return 1 + 1\n", encoding="utf-8")
    _seed_project_meta(ws, {"jit_dedup_ttl_sec": "120", "hygiene_exempt_globs": '["generated/**", "vendor/exact", "tests/gen/*.py", "*.py", "../bad"]'})
    store, seen_ttls, orig_claim = PresenceStoreAdapter(tmp_path / "r2_jit.db"), [], jnsa.JitNotesStateAdapter.claim_blast_radius_injection
    monkeypatch.setattr(jnsa.JitNotesStateAdapter, "claim_blast_radius_injection", lambda self, *a, **kw: (seen_ttls.append(float(kw.get("ttl_sec", -1))), orig_claim(self, *a, **kw))[1])
    monkeypatch.setattr(jms, "load_index_for_jit_fast", lambda *_a, **_k: None)
    jms.attach_pre_tool_jit_notes({"toolCall": {"name": "edit_file", "args": {"Path": str(app_py)}}, "workspacePaths": [str(ws)], "conversationId": "r2-c"}, {"decision": "allow"}, store=store)
    assert seen_ttls == [120.0]
    big = "\n".join(f"v_{i} = {i}" for i in range(360)) + "\n"
    assert vs.check_file_gates(str(ws / "generated" / "a" / "b.py"), content=big, is_new_file=True, workspace=str(ws))["ok"] is True
    assert vs.check_file_gates("vendor/exact/sub.py", content=big, is_new_file=True, workspace=str(ws))["ok"] is True
    assert vs.check_file_gates("src/app.py", content=big, is_new_file=True, workspace=str(ws))["ok"] is False
    assert chp.validate_code_hygiene("tests/gen/test_big.py", "def test_a():\n" + "\n".join(f"    v_{i} = {i}" for i in range(505)) + "\n    assert v_0 == 0\n", is_new_file=True, exempt_globs=("tests/gen/*.py",)) == []
    assert not chp._matches_exempt_glob("", ("generated/**",)) and not chp._matches_exempt_glob("/abs.py", ("generated/**",)) and not chp._matches_exempt_glob("../x.py", ("generated/**",))
    assert not chp._matches_exempt_glob("src/a.py", ("*.py", "*/*.py", "a/" + "b" * 255)) and chp._matches_exempt_glob("gen/x/y.py", ("gen/**/**/*.py",)) and chp._matches_exempt_glob("a/" + "b" * 254, ("a/" + "b" * 254,))
    all_srcs = {"": "x", "conftest.py": "X=1\n", "tests/conftest.py": "Y=1\n", "src/conftest.py": "def f(mocker): pass\n", "tests/unit/test_a.py": "from app import calc\n", "tests/unit/test_plug.py": "def test_p(mocker): assert 1\n", "tests/other/test_o.py": "def test_o(): assert 1\n"}
    cov_o = msp.collect_sources_covered_by_targets(["tests/other/test_o.py"], all_srcs)
    assert msp._normalize_rel_posix("/") == "" and msp._normalize_rel_posix("././") == "." and "X=1\n" in cov_o and "Y=1\n" in cov_o and "def test_o(): assert 1\n" in cov_o
    assert not msp.should_disable_pytest_autoload(msp.collect_sources_covered_by_targets(["tests/unit"], all_srcs)) and msp.should_disable_pytest_autoload(cov_o)
    assert len(msp.collect_sources_covered_by_targets(["."], all_srcs)) == 6 and msp.collect_sources_covered_by_targets([], {}) == []
    cov_envs, mut_envs = [], []; monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    many_rel = {**{f"tests/unit/test_{i:02d}.py": "from app import calc\n" for i in range(41)}, "tests/unit/test_plug.py": "def test_p(mocker): assert 1\n", "src/conftest.py": "mocker"}
    dca.measure_python_diff_coverage(ws, {"src/app.py": {2, 3}}, many_rel, {k: ws / k for k in many_rel if k.startswith("tests/")}, py_exe=sys.executable, runner=lambda _a, cwd=None, env=None, timeout=0.0: (cov_envs.append(dict(env or {})), _fake_proc(1, "", "err"))[1])
    mra.run_isolated_mutation_trial(app_py, "pytest tests/unit", max_mutants=1, cwd_override=ws, use_cache=False, runner=lambda _a, cwd=None, env=None, timeout=0.0: (mut_envs.append(dict(env or {})), _fake_proc(1, "", "k"))[1], precomputed_test_entries={"tests/unit/test_a.py": "from app import calc\n", "tests/unit/test_plug.py": "def test_p(mocker): assert 1\n"})
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in cov_envs[0] and "PYTEST_DISABLE_PLUGIN_AUTOLOAD" not in mut_envs[0]

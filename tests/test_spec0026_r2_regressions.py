# Role: adapter
"""Testes TDD de regressão da Rodada 2 da Spec 0026 (Blocos A e B): auditorias spec-reviewer e security-reviewer."""

from __future__ import annotations

import json, os
from contextlib import closing
from pathlib import Path

import pytest

from suite.adapters import code_intel_cache_adapter as cica, repo_root_adapter as rra
from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.policies.agent_gate_policy import is_background_workflow_launch
from suite.policies.code_intel_policy import compute_blast_radius
from suite.policies.jit_blast_radius_policy import format_blast_radius_jit_block
from suite.policies.review_learning_policy import redact_sensitive_text
from suite.services import checkpoint_service as cps, jit_memory_service as jms
from suite.services.lifecycle_service import dispatch_hook_event


def _link_dir(target_dir: Path, link_path: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target_dir), str(link_path))
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


def _unlink_dir(link_path: Path) -> None:
    if link_path.exists() or link_path.is_symlink():
        (link_path.rmdir if os.name == "nt" else link_path.unlink)()


def test_r2_code_intel_public_symbols_prioritized_over_private_without_starvation() -> None:
    """0026-c1 (R2): compute_blast_radius prioriza símbolos públicos sobre _privados sob max_symbols=24."""
    priv_syms = [{"name": f"_priv_{i:02d}", "line": i + 1} for i in range(26)]
    pub_syms = [{"name": "pub_alpha", "line": 40}, {"name": "pub_beta", "line": 50}, {"name": "pub_gamma", "line": 60}]
    entries = [
        {"path": "src/mod.py", "symbols": priv_syms + pub_syms, "references": []},
        {"path": "src/caller.py", "symbols": [], "references": [{"name": "pub_alpha", "line": 3}, {"name": "pub_gamma", "line": 7}]},
    ]
    res = compute_blast_radius("", entries, [], file_path="src/mod.py", max_symbols=24)
    def_names = [d["symbol"] for d in res["definitions"]]
    assert len(def_names) == 24
    assert {"pub_alpha", "pub_beta", "pub_gamma"}.issubset(set(def_names))
    assert [(r["file"], r["symbol"]) for r in res["code_references"]] == [("src/caller.py", "pub_alpha"), ("src/caller.py", "pub_gamma")]


def test_r2_warm_cache_case_mismatch_canonical_target_and_no_self_leak(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0026-c1 (R2): case-mismatch no cache quente não gera duplicata stale nem vaza auto-referência."""
    ws = tmp_path / "ws_case"
    (ws / "Src").mkdir(parents=True)
    mod = ws / "Src" / "MyMod.py"
    caller = ws / "Src" / "Caller.py"
    mod.write_text("# Role: policy\ndef pub_op():\n    return 1\ndef helper_self():\n    return pub_op()\n", encoding="utf-8")
    caller.write_text("# Role: service\nfrom MyMod import pub_op\nRES = pub_op()\n", encoding="utf-8")
    data_dir = str(isolated_plugin_data)

    cica.load_or_update_index(str(ws), data_dir=data_dir)
    cache_file = cica.workspace_cache_path(str(ws), data_dir=data_dir)
    raw = json.loads(cache_file.read_text(encoding="utf-8"))
    orig_key = next(k for k in raw["files"] if k.casefold() == "src/mymod.py")
    raw["files"]["SRC/MYMOD.PY"] = raw["files"].pop(orig_key)
    raw["config_paths"] = ["Src/MyMod.py"]  # não-config no cache deve ser ignorado
    cache_file.write_text(json.dumps(raw), encoding="utf-8")

    monkeypatch.setattr(cica.os, "walk", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("os.walk proibido no warm-cache")))
    warm = cica.load_index_for_jit_fast(str(ws), "src/mymod.py", data_dir=data_dir, time_budget_sec=2.0)
    assert warm is not None and warm["cache_hit"] is True
    assert warm["target_rel_path"] == "SRC/MYMOD.PY" and warm["case_insensitive"] is (os.name == "nt")
    assert warm["config_files"] == []
    mod_entries = [e for e in warm["entries"] if str(e["path"]).casefold() == "src/mymod.py"]
    assert len(mod_entries) == 1 and mod_entries[0]["path"] == "SRC/MYMOD.PY"

    # Link/junction interno dentro do workspace continua permitido e resolve canonicamente
    alias_dir = ws / "SrcAlias"
    _link_dir(ws / "Src", alias_dir)
    try:
        via_alias = cica.load_index_for_jit_fast(str(ws), "SrcAlias/MyMod.py", data_dir=data_dir, time_budget_sec=2.0)
        assert via_alias is not None and via_alias["cache_hit"] is True and via_alias["target_rel_path"] == "SRC/MYMOD.PY"
    finally:
        _unlink_dir(alias_dir)

    # _resolve_warm_target_key: match exato, match único case-insensitive, case-sensitive POSIX e ambíguo (2 chaves)
    assert cica._resolve_warm_target_key("Src/A.py", {"Src/A.py": {}}) == "Src/A.py"
    assert cica._resolve_warm_target_key("src/a.py", {"SRC/A.PY": {}}, case_insensitive=True) == "SRC/A.PY"
    assert cica._resolve_warm_target_key("src/foo.py", {"src/Foo.py": {}}, case_insensitive=False) == "src/foo.py"
    assert cica._resolve_warm_target_key("src/a.py", {"Src/A.py": {}, "SRC/A.PY": {}}) == "src/a.py"

    # E2E via attach_pre_tool_jit_notes + fila PreInvocation sem auto-referência mesmo com chave maiúscula no cache
    case_payload = {"conversationId": "sess-case-e2e", "workspacePaths": [str(ws)], "toolCall": {"name": "edit_file", "args": {"Path": str(mod)}}}
    res = jms.attach_pre_tool_jit_notes(case_payload, {"decision": "allow"})
    assert res == {"decision": "allow"}
    ctx = "\n".join(jms.drain_pre_invocation_jit_blocks(case_payload))
    assert "[BLAST-RADIUS-JIT]" in ctx and "Caller.py" in ctx and "mymod.py:" not in ctx.lower()

    # Cache com schema_version inválido cai para cold-cache sem quebrar
    monkeypatch.undo()
    cache_file.write_text(json.dumps({"schema_version": 999, "files": {}}), encoding="utf-8")
    cold_fallback = cica.load_index_for_jit_fast(str(ws), "Src/MyMod.py", data_dir=data_dir, time_budget_sec=2.0)
    assert cold_fallback is not None and cold_fallback["cache_hit"] is False


def test_r2_blast_radius_policy_case_insensitive_nan_inf_and_relative_artifact(
    tmp_path: Path,
) -> None:
    """0026-c1 (R2): case_insensitive=True, line=NaN/+-Inf em _safe_line e is_artifact_path com caminho relativo."""
    assert tmp_path.is_dir()
    blast = {
        "code_references": [
            {"file": "SRC/MOD.PY", "line": 10, "symbol": "self_upper"},
            {"file": "src/ext_inf.py", "line": float("inf"), "symbol": "fn_inf"},
            {"file": "src/ext_ninf.py", "line": float("-inf"), "symbol": "fn_ninf"},
            {"file": "src/ext_nan.py", "line": float("nan"), "symbol": "fn_nan"},
        ],
        "config_references": [
            {"file": "src/MOD.py", "line": 2},
            {"file": "cfg/app.json", "line": float("nan")},
        ],
    }
    ci_out = format_blast_radius_jit_block("Src/Mod.py", blast, case_insensitive=True)
    assert "SRC/MOD.PY:" not in ci_out and "src/MOD.py:" not in ci_out
    assert "src/ext_inf.py:1 (fn_inf)" in ci_out and "src/ext_ninf.py:1 (fn_ninf)" in ci_out
    assert "src/ext_nan.py:1 (fn_nan)" in ci_out and "cfg/app.json:1" in ci_out

    cs_out = format_blast_radius_jit_block("Src/Mod.py", blast, case_insensitive=False)
    assert "SRC/MOD.PY:10 (self_upper)" in cs_out and "src/MOD.py:2" in cs_out

    # Caminho relativo dentro de artifactDirectoryPath não deve disparar [BLAST-RADIUS-JIT]
    ws = tmp_path / "ws_rel_art"
    (ws / "artifacts").mkdir(parents=True)
    (ws / "src").mkdir(parents=True)
    art_py = ws / "artifacts" / "plan_mod.py"
    art_py.write_text("# Role: policy\ndef plan_fn():\n    return 1\n", encoding="utf-8")
    (ws / "src" / "use_plan.py").write_text("# Role: service\nfrom plan_mod import plan_fn\nX = plan_fn()\n", encoding="utf-8")
    cica.load_or_update_index(str(ws))
    art_payload = {
        "conversationId": "sess-rel-art", "workspacePaths": [str(ws)], "artifactDirectoryPath": str(ws / "artifacts"),
        "toolCall": {"name": "edit_file", "args": {"Path": "artifacts/plan_mod.py"}},
    }
    art_res = jms.attach_pre_tool_jit_notes(art_payload, {"decision": "allow"})
    assert art_res == {"decision": "allow"}
    assert jms.drain_pre_invocation_jit_blocks(art_payload) == []


def test_r2_review_learning_redacts_hyphen_keys_basic_auth_and_url_creds() -> None:
    """0026-c2 (R2): redige api-key/x-api-key/x-auth-token, Basic <b64> (sem estragar 'Basic auth') e URLs com credenciais."""
    sample = (
        "Headers api-key=sec111 x-api-key: 'sec222' x-auth-token=sec333 secret-key=sec444 private-key=sec555 | "
        "Authorization: Basic dXNlcjpwYXNz123 | standalone Basic YWJjMTIz== | Basic <tok> | "
        "https://alice:s3cr3t@api.example.com/v1 e https://tok_99:pw_88@host.io:8443/db e https://user:p:w@multi.io/x | "
        "Preservar Basic auth, Basic usage., https://docs.example.com:8443/guide e https://noauth.io:8080/a:b:c:d"
    )
    out = redact_sensitive_text(sample)
    for leaked in ("sec111", "sec222", "sec333", "sec444", "sec555", "dXNlcjpwYXNz123", "YWJjMTIz==", "alice:s3cr3t", "tok_99:pw_88", "s3cr3t", "pw_88", "user:p:w"):
        assert leaked not in out
    assert "api-key=[REDACTED]" in out and "x-api-key: [REDACTED]" in out and "x-auth-token=[REDACTED]" in out
    assert "Authorization: Basic [REDACTED]" in out and "standalone Basic [REDACTED]" in out
    assert "https://[REDACTED]@api.example.com/v1" in out and "https://[REDACTED]@host.io:8443/db" in out and "https://[REDACTED]@multi.io/x" in out
    assert "Preservar Basic auth, Basic usage., https://docs.example.com:8443/guide e https://noauth.io:8080/a:b:c:d" in out


def test_r2_background_workflow_terminal_short_circuit_and_stop_gate_no_bypass(
    tmp_path: Path,
) -> None:
    """0026-c4 (R2): status terminal/sync=False bloqueia falso background mesmo com texto longo/aninhado e mantém Stop Gate."""
    assert tmp_path.is_dir()
    # Short-circuit terminal/async=False/background=False sobre status=running aninhado ou relatório longo
    for terminal_payload in (
        {"status": "completed", "toolResult": {"status": "running"}},
        {"status": "failed", "toolResult": "running as a background task"},
        {"async": False, "toolResult": {"status": "running"}},
        {"background": False, "toolResult": {"async": True}},
        {"toolCall": {"status": "done", "result": {"status": "running"}}},
        {"toolResult": {"status": "ok", "child": {"status": "running"}}},
        {"toolResult": {"status": "completed", "text": "running as a background task"}},
        {"toolResult": {"a": {"text": "running as a background task"}}},  # depth 2 > 1 em string -> False
    ):
        assert is_background_workflow_launch(terminal_payload) is False, f"Esperado False: {terminal_payload}"

    # Fronteira exata de banner: depth=1 + 400 chars -> True; 401 chars -> False
    prefix = "running as a background task "
    banner_400 = prefix + ("x" * (400 - len(prefix)))
    banner_401 = banner_400 + "y"
    assert len(banner_400) == 400 and len(banner_401) == 401
    assert is_background_workflow_launch({"toolResult": {"text": banner_400}}) is True
    assert is_background_workflow_launch({"toolResult": {"text": banner_401}}) is False

    # E2E Stop Gate: workflow síncrono concluído com relatório longo citando background desarma async_wait e NÃO burla Stop Gate
    ws = tmp_path / "ws_stop_nb"
    ws.mkdir()
    src_f = ws / "app.py"
    src_f.write_text("# Role: policy\nVAL = 1\n", encoding="utf-8")
    root_id = "orch-stop-r2"
    base = {"conversationId": root_id, "workspacePaths": [str(ws)], "lastUserInput": "Executar e encerrar"}
    dispatch_hook_event("session-start", base)
    assert dispatch_hook_event("pre-tool", {**base, "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "VAL = 1", "Replacement": "VAL = 2"}}})["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", {**base, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"

    sync_report_post = {
        **base, "toolCall": {"name": "run_workflow", "args": {}},
        "toolResult": {"status": "completed", "summary": banner_401, "child": {"status": "running"}},
    }
    assert dispatch_hook_event("post-tool", sync_report_post) == {}
    store = PresenceStoreAdapter()
    with closing(store.connect()) as conn:
        vt = conn.execute("SELECT dirty_code, async_wait_ts FROM verification_trees WHERE root_session_id = ?;", (root_id,)).fetchone()
    assert vt is not None and int(vt["dirty_code"]) == 1 and float(vt["async_wait_ts"]) == 0.0

    stop_res = dispatch_hook_event("stop", {**base, "terminationReason": "NO_TOOL_CALL"})
    assert stop_res["decision"] == "continue" and "verify" in str(stop_res.get("reason") or "").lower()


def test_r2_stat_only_regular_file_guard_and_zero_stat_second_edit_short_circuit(
    tmp_path: Path, fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0026-c3 (R2): is_existing_regular_file_within_root lê 0 bytes, bloqueia links/escapes e 2ª edição faz curto-circuito RO."""
    assert tmp_path.is_dir()
    readme = fast_git_repo / "README.md"
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    out_file = outside / "secret.py"
    out_file.write_text("X = 1\n", encoding="utf-8")
    (fast_git_repo / "sub").mkdir()
    sub_file = fast_git_repo / "sub" / "mod.py"
    sub_file.write_text("# Role: policy\nA = 1\n", encoding="utf-8")

    # Proíbe leitura de conteúdo para provar 0 bytes lidos
    monkeypatch.setattr(Path, "read_bytes", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("read_bytes proibido")))
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("read_text proibido")))
    assert rra.is_existing_regular_file_within_root(readme, fast_git_repo) is True
    assert rra.is_existing_regular_file_within_root("sub/mod.py", fast_git_repo) is True
    assert rra.is_existing_regular_file_within_root("", fast_git_repo) is False
    assert rra.is_existing_regular_file_within_root(readme, "") is False
    assert rra.is_existing_regular_file_within_root(readme, readme) is False  # root não é diretório
    assert rra.is_existing_regular_file_within_root(fast_git_repo / "sub", fast_git_repo) is False  # alvo é diretório
    assert rra.is_existing_regular_file_within_root(fast_git_repo / "missing.py", fast_git_repo) is False
    assert rra.is_existing_regular_file_within_root(out_file, fast_git_repo) is False
    assert rra.is_existing_regular_file_within_root("../outside_dir/secret.py", fast_git_repo) is False

    ext_link, inner_link = fast_git_repo / "ext_junc", fast_git_repo / "inner_junc"
    _link_dir(outside, ext_link)
    _link_dir(fast_git_repo / "sub", inner_link)
    try:
        assert rra.is_existing_regular_file_within_root(ext_link / "secret.py", fast_git_repo) is False
        assert rra.is_existing_regular_file_within_root(inner_link / "mod.py", fast_git_repo) is False
    finally:
        _unlink_dir(inner_link)
        _unlink_dir(ext_link)
    monkeypatch.undo()

    # has_auto_checkpoint RO + curto-circuito zero-stat na 2ª edição
    store = PresenceStoreAdapter()
    jit_state = JitNotesStateAdapter(store)
    repo_key = rra.canonicalize_fs_path(fast_git_repo)
    assert jit_state.has_auto_checkpoint("", repo_key) is False
    assert jit_state.has_auto_checkpoint("sess-r2-cp", "") is False
    assert jit_state.has_auto_checkpoint("sess-r2-cp", repo_key) is False

    import subprocess

    def _fast_git_runner(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        sub = argv[1] if len(argv) > 1 else ""
        if sub == "rev-parse":
            out = f"{fast_git_repo}\n" if "--show-toplevel" in argv else ("1" * 40 + "\n")
            return subprocess.CompletedProcess(argv, 0, out, "")
        if sub in {"write-tree", "commit-tree"}:
            return subprocess.CompletedProcess(argv, 0, ("2" if sub == "write-tree" else "3") * 40 + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    payload = {"conversationId": "sess-r2-cp", "workspacePaths": [str(fast_git_repo)], "toolCall": {"name": "edit_file", "args": {"Path": str(readme)}}}
    first = cps.ensure_session_auto_checkpoint(payload, store=store, runner=_fast_git_runner)
    assert first["ok"] is True and first.get("created") is True
    assert jit_state.has_auto_checkpoint("sess-r2-cp", repo_key) is True

    monkeypatch.setattr(cps, "is_existing_regular_file_within_root", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("stat proibido na 2a edicao")))
    second = cps.ensure_session_auto_checkpoint(payload, store=store, runner=_fast_git_runner)
    assert second == {"ok": True, "skipped": True, "reason": "already_taken"}
    with closing(store.connect()) as conn:
        assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"] and conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_r3_background_workflow_envelope_boundaries_mcp_content_and_stop_gate_e2e(
    tmp_path: Path,
) -> None:
    """0026-c4 (R3): dados de domínio sem status no topo nunca viram background; valida MCP content, depth=1..3, precedência terminal e Stop Gate."""
    assert tmp_path.is_dir()
    # Dados de domínio sem status terminal no topo NÃO disparam falso background
    for domain_payload in (
        {"toolResponse": {"findings": [{"status": "running"}]}},
        {"toolResult": {"tasks": [{"status": "queued"}]}},
        {"toolResult": {"items": [{"config": {"async": True}}]}},
        {"toolResult": [{"status": "running"}]},
        {"toolResult": {"content": [{"type": "image", "text": "Running as a background task with task ID wf-1"}]}},
        {"toolResult": {"content": "Completed ok"}},
        {"toolResult": {"content": [{"type": "text", "text": "Completed ok"}]}},
        {"toolResult": {"workflow": {"task": {"result": {"status": "running"}}}}},  # depth=3 -> False
        {"output": {"status": "running"}, "toolResult": {"status": "completed"}},  # terminal entre irmãs vence
        {"toolResult": {"text": "Running as a background task.", "task": {"status": "completed"}}},
    ):
        assert is_background_workflow_launch(domain_payload) is False, f"Esperado False: {domain_payload}"

    # Contratos positivos: MCP content type=text, lista rasa de banners curtos e sub-envelopes depth=1 e depth=2
    for bg_payload in (
        {"toolResult": {"content": [{"type": "text", "text": "Running as a background task with task ID wf-1"}]}},
        {"toolResult": {"content": [{"text": "Running as a background task."}]}},
        {"toolResult": ["Running as a background task with task ID wf-2"]},
        {"toolResult": {"content": "Running as a background task."}},
        {"toolResult": {"task": {"status": "running"}}},
        {"toolResult": {"workflow": {"task": {"status": "queued"}}}},
    ):
        assert is_background_workflow_launch(bg_payload) is True, f"Esperado True: {bg_payload}"

    # E2E: workflow síncrono sem status no topo retornando findings com status='running' limpa spawns, desarma async_wait e Stop Gate bloqueia
    ws = tmp_path / "ws_r3_stop"
    ws.mkdir()
    src_f = ws / "mod.py"
    src_f.write_text("# Role: policy\nX = 1\n", encoding="utf-8")
    root_id = "orch-r3-stop"
    base = {"conversationId": root_id, "workspacePaths": [str(ws)], "lastUserInput": "Auditar e finalizar"}
    dispatch_hook_event("session-start", base)
    assert dispatch_hook_event("pre-tool", {**base, "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "X = 1", "Replacement": "X = 2"}}})["decision"] == "allow"
    assert dispatch_hook_event("pre-tool", {**base, "toolCall": {"name": "run_workflow", "args": {}}})["decision"] == "allow"

    domain_post = {**base, "toolCall": {"name": "run_workflow", "args": {}}, "toolResponse": {"findings": [{"status": "running"}]}}
    assert dispatch_hook_event("post-tool", domain_post) == {}
    store = PresenceStoreAdapter()
    with closing(store.connect()) as conn:
        spawns_left = int(conn.execute("SELECT COUNT(*) FROM subagent_spawns WHERE parent_id = ?;", (root_id,)).fetchone()[0])
        vt = conn.execute("SELECT dirty_code, async_wait_ts FROM verification_trees WHERE root_session_id = ?;", (root_id,)).fetchone()
    assert spawns_left == 0 and vt is not None and int(vt["dirty_code"]) == 1 and float(vt["async_wait_ts"]) == 0.0

    stop_res = dispatch_hook_event("stop", {**base, "terminationReason": "NO_TOOL_CALL"})
    assert stop_res["decision"] == "continue" and "verify" in str(stop_res.get("reason") or "").lower()

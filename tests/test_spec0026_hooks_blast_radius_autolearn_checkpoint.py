# Role: adapter
"""Testes TDD da Spec 0026 (Parte 1): [BLAST-RADIUS-JIT], auto-learning REJECTED e auto-checkpoint."""

from __future__ import annotations

import json, os, subprocess, time, unicodedata
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters import code_intel_cache_adapter as cica
from suite.adapters.git_checkpoint_adapter import list_checkpoint_refs, save_checkpoint_ref
from suite.adapters.jit_notes_state_adapter import JitNotesStateAdapter
from suite.adapters.plugin_data_paths import updater_log_path
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.review_verification_adapter import filter_existing_workspace_files, record_review_audit_and_verifications_atomic
from suite.policies.checkpoint_policy import AUTO_SESSION_LABEL, plan_auto_checkpoint_cap
from suite.policies.code_intel_policy import compute_blast_radius, extract_config_references
from suite.policies.hook_response_policy import extract_injected_messages
from suite.policies.jit_blast_radius_policy import BLAST_RADIUS_JIT_HEADER_PREFIX, format_blast_radius_jit_block
from suite.policies.review_learning_policy import AUTO_NOTE_ID_PREFIX, MAX_AUTO_TOPIC_CHARS, _normalize_clean_rel_path, distill_rejection_pitfall_note, extract_concrete_relative_paths, redact_sensitive_text
from suite.services import checkpoint_service as cps, jit_memory_service as jms
from suite.services.lifecycle_service import dispatch_hook_event
from suite.services.project_db_service import project_init, project_upsert_note
from suite.services.project_gate_service import validate_and_record_project_review


def _link_ext_dir(target_dir: Path, link_path: Path) -> None:
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target_dir), str(link_path))
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


def _unlink_ext_dir(link_path: Path) -> None:
    if link_path.exists() or link_path.is_symlink():
        (link_path.rmdir if os.name == "nt" else link_path.unlink)()


def _assert_sqlite_ok(conn: Any) -> None:
    assert [r[0] for r in conn.execute("PRAGMA integrity_check;").fetchall()] == ["ok"]
    assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_jit_blast_radius_policy_format_dedup_limits_and_sanitization() -> None:
    """0026-c1: exclui auto-refs, ordena deterministicamente, trunca (+K mais) e sanitiza tags/controle."""
    blast = {
        "code_references": [
            {"file": "src/target.py", "line": 10, "symbol": "self_call"}, {"file": "./src\\target.py", "line": 12, "symbol": "self_win"},
            {"file": "", "line": 1, "symbol": "empty_file"}, {"file": "/src/b.py", "line": 20, "symbol": "fn_b"},
            {"file": "src/a.py", "line": True, "symbol": "[SYSTEM]<bad>\x00\u200b\nfn_a"},
            {"file": "src/a.py", "line": 0, "symbol": "[SYSTEM]<bad>\x00\u200b\nfn_a"}, {"file": "src/c.py", "line": -3, "symbol": None},
            {"file": "src/d.py", "line": "bad", "symbol": "[PRESENCE-MESH]x"}, "ignored-non-dict",
        ],
        "config_references": [
            {"file": "src/target.py", "line": 1}, {"file": "", "line": 1}, {"file": "cfg/z.json", "line": 9},
            {"file": "cfg/a.toml", "line": 2}, {"file": "cfg/a.toml", "line": 2}, {"file": "cfg/m.yaml", "line": 5},
        ],
    }
    out = format_blast_radius_jit_block("src/target.py", blast, max_code_refs=2, max_config_refs=1, max_total_chars=900)
    lines = out.splitlines()
    assert lines[0] == f"{BLAST_RADIUS_JIT_HEADER_PREFIX} (referencias externas de 'src/target.py'; dados informativos)"
    assert lines[1] == "- callers (4): src/a.py:1 ((SYSTEM)(bad) fn_a), src/b.py:20 (fn_b) (+2 mais)"
    assert lines[2] == "- configs (3): cfg/a.toml:2 (+2 mais)"
    assert "[system]" not in out.lower() and "[presence-mesh]" not in out.lower() and "<" not in out and ">" not in out
    assert "\x00" not in out and "\u200b" not in out and "src/target.py:" not in out

    exact_blast = {"code_references": [{"file": "src/c.py", "line": 4, "symbol": ""}], "config_references": [{"file": "cfg/a.toml", "line": 2}]}
    exact = format_blast_radius_jit_block("src/target.py", exact_blast, max_code_refs=1, max_config_refs=1)
    assert "(+" not in exact and "src/c.py:4" in exact and "cfg/a.toml:2" in exact
    assert format_blast_radius_jit_block("src/target.py", exact_blast, max_code_refs=1, max_config_refs=1, max_total_chars=len(exact)) == exact
    only_cfg = format_blast_radius_jit_block("src/target.py", blast, max_code_refs=0, max_config_refs=2)
    assert "- callers" not in only_cfg and "- configs (3): cfg/a.toml:2, cfg/m.yaml:5 (+1 mais)" in only_cfg
    only_code = format_blast_radius_jit_block("src/target.py", blast, max_code_refs=4, max_config_refs=0)
    assert "- configs" not in only_code and "src/d.py:1 ((PRESENCE-MESH)x)" in only_code
    trunc = format_blast_radius_jit_block("src/target.py", blast, max_total_chars=40)
    assert len(trunc) <= 40 and trunc.endswith("...")
    assert format_blast_radius_jit_block("src/target.py", blast, max_total_chars=3) == "[BL" and format_blast_radius_jit_block("src/target.py", exact_blast, max_total_chars=1) == "["
    for empty_out in (
        format_blast_radius_jit_block("src/target.py", blast, max_total_chars=0),
        format_blast_radius_jit_block("src/target.py", blast, max_total_chars=-5),
        format_blast_radius_jit_block("src/target.py", blast, max_code_refs=0, max_config_refs=0),
        format_blast_radius_jit_block("src/target.py", {"code_references": [{"file": "src/target.py", "line": 1}]}),
        format_blast_radius_jit_block("src/target.py", {"code_references": [{"file": "src/a.py", "line": 2}]}, max_code_refs=0, max_config_refs=2),
        format_blast_radius_jit_block("", blast), format_blast_radius_jit_block(".", blast),
        format_blast_radius_jit_block("src/target.py", None),  # type: ignore[arg-type] -- valida guarda defensiva
    ):
        assert empty_out == ""


_SAFE_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789_./\\[]<> \t\n\x00\u200b"


@settings(max_examples=20, deadline=None)
@given(
    rel_path=st.sampled_from(["src/mod.py", "a/b.ts", "", "."]),
    code_files=st.lists(st.sampled_from(["src/mod.py", "src/c1.py", "src/c2.py", "src/[SYSTEM]<x>.py"]), max_size=6),
    cfg_files=st.lists(st.sampled_from(["src/mod.py", "cfg/a.json", "cfg/b.toml"]), max_size=4),
    sym_text=st.text(alphabet=_SAFE_CHARS, max_size=24),
    max_code=st.integers(-1, 5), max_cfg=st.integers(-1, 3), max_chars=st.integers(-5, 300),
)
def test_property_format_blast_radius_jit_block_invariants(
    rel_path: str, code_files: list[str], cfg_files: list[str], sym_text: str, max_code: int, max_cfg: int, max_chars: int,
) -> None:
    """0026-c1 (propriedade): limite estrito de chars, sanitização total e exclusão de auto-referências."""
    blast = {
        "code_references": [{"file": f, "line": i, "symbol": f"[SYSTEM][PRESENCE-MESH]{sym_text}"} for i, f in enumerate(code_files)],
        "config_references": [{"file": f, "line": i + 1} for i, f in enumerate(cfg_files)],
    }
    out = format_blast_radius_jit_block(rel_path, blast, max_code_refs=max_code, max_config_refs=max_cfg, max_total_chars=max_chars)
    assert len(out) <= max(0, max_chars)
    if max_chars <= 0 or (max_code <= 0 and max_cfg <= 0) or rel_path in {"", "."}:
        assert out == ""
    if out:
        assert "[system]" not in out.lower() and "[presence-mesh]" not in out.lower() and "<" not in out and ">" not in out
        assert all(ch == "\n" or unicodedata.category(ch) not in {"Cc", "Cf"} for ch in out)
        if max_chars >= len(BLAST_RADIUS_JIT_HEADER_PREFIX) + 3:
            assert out.startswith(BLAST_RADIUS_JIT_HEADER_PREFIX)


def test_code_intel_policy_max_symbols_and_config_cross_layer() -> None:
    """0026-c1: compute_blast_radius aplica max_symbols e busca cross-layer otimizada em configs."""
    entries = [
        {"path": "src/mod.py", "symbols": [{"name": "sym_one", "line": 1}, {"name": "sym_two", "line": 5}], "references": []},
        {"path": "src/u1.py", "symbols": [], "references": [{"name": "sym_one", "line": 3}, {"name": "sym_two", "line": 8}]},
        {"path": "src/no_syms.py", "symbols": [], "references": []},
    ]
    configs = [
        {"path": "cfg/app.json", "content": '{"a": "sym_one", "b": "sym_two"}\n"sym_one_extra"\n"no_syms"\n'},
        {"path": "src/mod.py", "content": "sym_one\n"},
    ]
    limited = compute_blast_radius("", entries, configs, file_path="src/mod.py", max_symbols=1)
    assert [d["symbol"] for d in limited["definitions"]] == ["sym_one"] and [(r["file"], r["symbol"]) for r in limited["code_references"]] == [("src/u1.py", "sym_one")]
    assert [(r["file"], r["line"]) for r in limited["config_references"]] == [("cfg/app.json", 1)]
    full = compute_blast_radius("", entries, configs, file_path="src/mod.py", max_symbols=None)
    assert [d["symbol"] for d in full["definitions"]] == ["sym_one", "sym_two"] and len(full["code_references"]) == 2 and len(full["config_references"]) == 1
    zero = compute_blast_radius("", entries, configs, file_path="src/mod.py", max_symbols=0)
    assert zero["definitions"] == [] and zero["code_references"] == [] and zero["config_references"] == []
    assert compute_blast_radius("", entries, configs, file_path="src/no_syms.py")["config_references"] == [{"file": "cfg/app.json", "line": 3, "location": "cfg/app.json:3", "snippet": '"no_syms"'}]
    assert extract_config_references("cfg/app.json", '{"a": "sym_one"}\n"sym_one_extra"\n', "sym_one") == [{"file": "cfg/app.json", "line": 1, "location": "cfg/app.json:1", "snippet": '{"a": "sym_one"}'}]
    assert extract_config_references("cfg/app.json", "sym_one", "   ") == []


def test_code_intel_cache_adapter_jit_fast_warm_cold_legacy_and_security(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0026-c1: warm-cache zero os.walk, re-parse só do alvo, legado v1, limites frios e anti-traversal/symlink."""
    ws = tmp_path / "ws_fast"
    (ws / "src").mkdir(parents=True)
    (ws / "cfg").mkdir(parents=True)
    (ws / ".venv").mkdir(parents=True)
    (ws / ".venv" / "ignored.py").write_text("IGNORED = 1\n", encoding="utf-8")
    (ws / "sub_mod").mkdir(parents=True)
    (ws / "sub_mod" / "sub.py").write_text("SUB = 1\n", encoding="utf-8")
    alpha, caller, cfg = ws / "src" / "alpha.py", ws / "src" / "caller.py", ws / "cfg" / "routes.json"
    alpha.write_text("# Role: policy\ndef calc_alpha():\n    return 1\n", encoding="utf-8")
    caller.write_text("# Role: service\nfrom alpha import calc_alpha\nval = calc_alpha()\n", encoding="utf-8")
    cfg.write_text('{"handler": "calc_alpha"}\n', encoding="utf-8")
    data_dir = str(isolated_plugin_data)
    in_link = ws / "src" / "sub_alias"
    _link_ext_dir(ws / "sub_mod", in_link)
    try:
        cold = cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, time_budget_sec=2.0)
        assert cold is not None and cold["cache_hit"] is False
        assert {e["path"] for e in cold["entries"]} == {"src/alpha.py", "src/caller.py", "sub_mod/sub.py", "src/sub_alias/sub.py"}
        assert [c["path"] for c in cold["config_files"]] == ["cfg/routes.json"]
        full_hit = cica.load_or_update_index(str(ws), data_dir=data_dir)
        assert full_hit["cache_hit"] is True and full_hit["cached_files"] == 4 and full_hit["parsed_files"] == 0
    finally:
        _unlink_ext_dir(in_link)

    def _forbid_walk(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("os.walk não pode rodar no warm-cache")

    monkeypatch.setattr(cica.os, "walk", _forbid_walk)
    warm = cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, time_budget_sec=2.0)
    assert warm is not None and warm["cache_hit"] is True and len(warm["config_files"]) == 1
    warm_nocfg = cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, max_config_files=0, time_budget_sec=2.0)
    assert warm_nocfg is not None and warm_nocfg["config_files"] == []
    alpha.write_text("# Role: policy\ndef calc_alpha():\n    return 1\ndef calc_beta():\n    return 2\n", encoding="utf-8")
    warm_mod = cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, time_budget_sec=2.0)
    assert warm_mod is not None and {s["name"] for s in next(e for e in warm_mod["entries"] if e["path"] == "src/alpha.py")["symbols"]} == {"calc_alpha", "calc_beta"}

    cache_file = cica.workspace_cache_path(str(ws), data_dir=data_dir)
    raw_cache = json.loads(cache_file.read_text(encoding="utf-8"))
    raw_cache.pop("config_paths", None)
    cache_file.write_text(json.dumps(raw_cache), encoding="utf-8")
    legacy = cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, time_budget_sec=2.0)
    assert legacy is not None and legacy["cache_hit"] is True and legacy["config_files"] == []

    (ws / "src" / "huge.py").write_bytes(b"x = 1\n" * ((cica.MAX_FILE_BYTES // 6) + 20))
    (ws / "~tilde_mod.py").write_text("X = 1\n", encoding="utf-8")
    for bad in ("../escape.py", "/etc/passwd.py", "C:\\abs.py", "~tilde_mod.py", "src/a\x00b.py", "cfg/routes.json", "src/missing.py", "src/huge.py"):
        assert cica.load_index_for_jit_fast(str(ws), bad, data_dir=data_dir, time_budget_sec=2.0) is None
    assert cica.load_index_for_jit_fast(str(tmp_path / "nonexistent_ws"), "src/alpha.py", data_dir=data_dir) is None

    ext_dir = tmp_path / "outside_secret"
    ext_dir.mkdir()
    (ext_dir / "leak.py").write_text("SECRET = 1\n", encoding="utf-8")
    link_dir = ws / "src" / "ext_link"
    _link_ext_dir(ext_dir, link_dir)
    try:
        assert cica.load_index_for_jit_fast(str(ws), "src/ext_link/leak.py", data_dir=data_dir, time_budget_sec=2.0) is None
    finally:
        _unlink_ext_dir(link_dir)

    monkeypatch.undo()
    cache_file.unlink()
    assert cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, max_scan_files=0, time_budget_sec=2.0) is None
    assert cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, max_scan_files=1, time_budget_sec=2.0) is None
    assert cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, max_scan_files=50, time_budget_sec=0.0) is None
    ticks = iter([100.0, 100.5, 101.0])
    monkeypatch.setattr(cica.time, "monotonic", lambda: next(ticks, 102.0))
    assert cica.load_index_for_jit_fast(str(ws), "src/alpha.py", data_dir=data_dir, max_scan_files=50, time_budget_sec=0.05) is None
    assert not cache_file.exists()


def test_blast_radius_jit_e2e_lifecycle_dedup_timing_release_and_fail_open(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """0026-c1 E2E: injeta 1x/arquivo/sessão em <80ms (cache quente), libera claim se novo, ignora read/deny e fail-open."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_e2e_blast"
    (ws / "src").mkdir(parents=True)
    (ws / "cfg").mkdir(parents=True)
    mod, user, cfg = ws / "src" / "pricing.py", ws / "src" / "checkout.py", ws / "cfg" / "hooks.json"
    mod.write_text("# Role: policy\ndef calc_discount(x):\n    return x\n", encoding="utf-8")
    user.write_text("# Role: service\nfrom pricing import calc_discount\nOUT = calc_discount(5)\n", encoding="utf-8")
    cfg.write_text('{"fn": "calc_discount"}\n', encoding="utf-8")
    cica.load_or_update_index(str(ws))

    sess = "sess-blast-e2e"
    dispatch_hook_event("session-start", {"conversationId": sess, "workspacePaths": [str(ws)], "lastUserInput": "Editar pricing"})
    edit_p = {"conversationId": sess, "workspacePaths": [str(ws)], "toolCall": {"name": "edit_file", "args": {"Path": str(mod), "Target": "return x", "Replacement": "return x + 1"}}}
    first = dispatch_hook_event("pre-tool", edit_p)
    inv1 = dispatch_hook_event("pre-invocation", {"conversationId": sess, "workspacePaths": [str(ws)]})
    ctx = "\n".join(extract_injected_messages(inv1))
    assert first == {"decision": "allow"} and set(inv1.keys()) == {"injectSteps"} and "[BLAST-RADIUS-JIT]" in ctx and "src/checkout.py" in ctx and "cfg/hooks.json" in ctx and "src/pricing.py:" not in ctx
    t0 = time.perf_counter()
    timed = jms.attach_pre_tool_jit_notes({**edit_p, "conversationId": "sess-blast-timing"}, {"decision": "allow"})
    assert timed == {"decision": "allow"} and ((time.perf_counter() - t0) * 1000.0) < 80.0 and "[BLAST-RADIUS-JIT]" in "\n".join(jms.drain_pre_invocation_jit_blocks({"conversationId": "sess-blast-timing"}))
    second = dispatch_hook_event("pre-tool", edit_p)
    assert second == {"decision": "allow"} and "[BLAST-RADIUS-JIT]" not in "\n".join(extract_injected_messages(dispatch_hook_event("pre-invocation", {"conversationId": sess, "workspacePaths": [str(ws)]})))

    read_p = {"conversationId": "sess-read", "workspacePaths": [str(ws)], "toolCall": {"name": "read_file", "args": {"Path": str(mod)}}}
    assert dispatch_hook_event("pre-tool", read_p) == {"decision": "allow"} and jms.drain_pre_invocation_jit_blocks(read_p) == []
    assert jms.attach_pre_tool_jit_notes({**read_p, "conversationId": "sess-read-direct"}, {"decision": "allow"}) == {"decision": "allow"} and jms.drain_pre_invocation_jit_blocks({"conversationId": "sess-read-direct"}) == []
    deny_out = jms.attach_pre_tool_jit_notes({**edit_p, "conversationId": "sess-deny"}, {"decision": "deny"})
    assert deny_out["decision"] == "deny" and bool(deny_out.get("reason")) and "additionalContext" not in deny_out and jms.drain_pre_invocation_jit_blocks({"conversationId": "sess-deny"}) == []
    assert jms.attach_pre_tool_jit_notes({**edit_p, "conversationId": "sess-art", "artifactDirectoryPath": str(ws / "src")}, {"decision": "allow"}) == {"decision": "allow"} and jms.drain_pre_invocation_jit_blocks({"conversationId": "sess-art"}) == []

    brand_new = ws / "src" / "fresh.py"
    new_p = {"conversationId": sess, "workspacePaths": [str(ws)], "toolCall": {"name": "write_file", "args": {"Path": str(brand_new), "Content": "# Role: policy\ndef fresh_op():\n    return 1\n"}}}
    custom_store = PresenceStoreAdapter(tmp_path / "custom_blast_store.db")
    assert jms.attach_pre_tool_jit_notes(new_p, {"decision": "allow"}, store=custom_store) == {"decision": "allow"} and jms.drain_pre_invocation_jit_blocks(new_p, store=custom_store) == []
    brand_new.write_text("# Role: policy\ndef fresh_op():\n    return 1\n", encoding="utf-8")
    (ws / "src" / "fresh_user.py").write_text("# Role: service\nfrom fresh import fresh_op\nX = fresh_op()\n", encoding="utf-8")
    cica.load_or_update_index(str(ws))
    assert jms.attach_pre_tool_jit_notes(new_p, {"decision": "allow"}, store=custom_store) == {"decision": "allow"}
    drained_new = "\n".join(jms.drain_pre_invocation_jit_blocks(new_p, store=custom_store))
    assert "[BLAST-RADIUS-JIT]" in drained_new and "src/fresh_user.py" in drained_new
    with closing(custom_store.connect()) as cconn:
        assert int(cconn.execute("SELECT COUNT(*) FROM session_injected_blast_radius;").fetchone()[0]) == 1

    monkeypatch.setattr(jms, "load_index_for_jit_fast", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("blast_cache_boom")))
    assert jms.attach_pre_tool_jit_notes({**edit_p, "conversationId": "sess-fail-open"}, {"decision": "allow"}) == {"decision": "allow"}
    assert "blast_cache_boom" in updater_log_path().read_text(encoding="utf-8")
    assert jms._preserve_rel_case("Src/App.py", "src/app.py") == "Src/App.py" and jms._preserve_rel_case("/ws/Src/App.py", "src/app.py") == "Src/App.py"
    assert jms._preserve_rel_case("/ws/xSrc/App.py", "src/app.py") == "src/app.py" and jms._preserve_rel_case("/ws/Other.py", "src/app.py") == "src/app.py" and jms._preserve_rel_case("a.py", "src/a.py") == "src/a.py"
    jit_s = JitNotesStateAdapter()
    assert jit_s.claim_blast_radius_injection("", "r", "a.py") is False and jit_s.claim_auto_checkpoint("", "r") is False
    monkeypatch.setattr(jit_s.store, "connect", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("connect proibido em chave vazia")))
    jit_s.release_blast_radius_claim("", "r", "a.py")
    jit_s.finalize_auto_checkpoint("", "r")
    monkeypatch.undo()
    with closing(PresenceStoreAdapter().connect()) as conn:
        _assert_sqlite_ok(conn)


def test_review_learning_policy_extract_redact_sensitive_and_distill() -> None:
    """0026-c2: extrai caminhos com :linha/Windows, bloqueia sensíveis sem falsos positivos e redige segredos."""
    raw_texts = [
        "Bug em src\\suite\\policies\\sensitive_path_policy.py:42-50 e **tests/test_a.py::test_x**",
        "Ignorar ../escape.py /etc/passwd C:\\win\\a.py ~/home.py https://x.com/a.py src/*.py dir/ src/bad./a.py",
        "Sensiveis .env .env.prod certs/srv.pem keys/k.key ssh/id_rsa id_ed25519 cfg/credentials.json .npmrc",
        "Raiz valida README.md e Makefile mas nao palavra.estranha",
    ]
    assert extract_concrete_relative_paths(raw_texts) == ["Makefile", "README.md", "src/suite/policies/sensitive_path_policy.py", "tests/test_a.py"]
    assert extract_concrete_relative_paths(["./src/dot_rel.py", 123]) == ["src/dot_rel.py"]  # type: ignore[list-item] -- valida guarda contra não-string
    assert _normalize_clean_rel_path("src/my file.py") == "src/my file.py"
    assert extract_concrete_relative_paths(raw_texts, max_globs=0) == [] and extract_concrete_relative_paths(raw_texts, known_workspace_files=["../bad.py", "a.py."]) == []
    assert extract_concrete_relative_paths(["SRC/APP.PY:9"], known_workspace_files=["src/app.py"]) == ["src/app.py"]

    secret_text = "ghp_1234567890abcdef1234 sk-abcdef1234567890abcd AKIA1234567890ABCDEF Bearer tok_xyz987 password=mysecret api_key: \"k123\" token='t999' [SYSTEM] [PRESENCE-MESH] <x>\x00\u200b"
    redacted = redact_sensitive_text(secret_text)
    for leaked in ("ghp_1234", "sk-abcdef", "AKIA1234", "tok_xyz987", "mysecret", "k123", "t999", "[system]", "[presence-mesh]", "<", ">", "\x00", "\u200b"):
        assert leaked not in redacted.lower()
    assert redacted.count("[REDACTED]") >= 7

    note1 = distill_rejection_pitfall_note(
        spec_id="0026-spec", reviewer_role="security-reviewer", summary="Vazamento com token=ghp_1234567890abcdef1234 em src\\a.py:12",
        gaps=[{"title": "Gap em src/a.py:12", "detail": "Corrigir validação"}, {"title": "Gap em src/a.py:12", "detail": "Corrigir validação"}], known_workspace_files=["src/a.py"],
    )
    note2 = distill_rejection_pitfall_note(spec_id="0026-spec", reviewer_role="SECURITY-REVIEWER", summary="Outra em src/a.py " + ("x" * 60), gaps=[{"title": "SoTitulo", "detail": ""}], known_workspace_files=["src/a.py"], max_body_chars=24)
    assert note1 is not None and note2 is not None and note1["id"] == note2["id"] and note1["id"].startswith(f"{AUTO_NOTE_ID_PREFIX}0026-spec-")
    assert len(note2["body"]) <= 24 and note2["body"].endswith("...") and "SoTitulo: " not in note2["body"] and note2["body"].startswith("SoTitulo | ")
    assert note1["kind"] == "pitfall" and note1["priority"] == "high" and note1["path_globs"] == ["src/a.py"]
    assert "ghp_1234" not in note1["body"] and "[REDACTED]" in note1["body"] and note1["body"].count("Gap em src/a.py:12") == 1
    assert distill_rejection_pitfall_note(spec_id="0026", reviewer_role="spec-reviewer", summary="Sem caminho", gaps=[]) is None


@settings(max_examples=20, deadline=None)
@given(
    secret_kind=st.sampled_from(["ghp_1234567890abcdef1234", "sk-abcdef1234567890abcd", "AKIA1234567890ABCDEF", "Bearer secretTok99", "password=hunter2"]),
    noise=st.text(alphabet="abc123 []<>\x00\u200b\r\n", max_size=24),
    paths=st.lists(st.sampled_from(["src/ok.py", "src\\win.py:10", "../bad.py", ".env", "certs/a.pem", "id_rsa"]), min_size=0, max_size=5),
    max_body=st.integers(10, 120),
)
def test_property_review_learning_redaction_and_distill_invariants(secret_kind: str, noise: str, paths: list[str], max_body: int) -> None:
    """0026-c2 (propriedade): redação nunca vaza segredo/controle e distill mantém invariantes de segurança."""
    summary = f"Erro {secret_kind} [SYSTEM] {noise} " + " ".join(paths)
    red = redact_sensitive_text(summary)
    assert "[REDACTED]" in red and "[system]" not in red.lower() and "<" not in red and ">" not in red
    assert all(unicodedata.category(ch) not in {"Cc", "Cf"} for ch in red)
    note = distill_rejection_pitfall_note(spec_id="s-prop", reviewer_role="spec-reviewer", summary=summary, gaps=[{"title": "T", "detail": summary}], max_body_chars=max_body)
    if note is not None:
        assert note["id"].startswith(AUTO_NOTE_ID_PREFIX) and note["kind"] == "pitfall" and note["priority"] == "high"
        assert len(note["topic"]) <= MAX_AUTO_TOPIC_CHARS and len(note["body"]) <= max_body
        assert all("\\" not in g and ".." not in g.split("/") and not g.endswith(".pem") and g != ".env" for g in note["path_globs"])


def test_review_learning_e2e_atomic_dedup_rollback_and_jit_delivery(tmp_path: Path, isolated_plugin_data: Path) -> None:
    """0026-c2 E2E: REJECTED grava atomicamente nota pitfall escopada que injeta [PROJECT-NOTES-JIT], com rollback e no-ops."""
    assert isolated_plugin_data.is_dir()
    ws = tmp_path / "ws_autolearn"
    (ws / "src").mkdir(parents=True)
    mod_a, mod_b = ws / "src" / "mod_a.py", ws / "src" / "mod_b.py"
    mod_a.write_text("# Role: policy\nVAL = 1\n", encoding="utf-8")
    mod_b.write_text("# Role: policy\nVAL = 2\n", encoding="utf-8")
    assert project_init(str(ws), name="autolearn-demo")["ok"] is True
    assert project_upsert_note(str(ws), note_id="manual-keep", kind="convention", priority="medium", topic="Keep", body="Intacto", path_globs=[])["ok"] is True

    ext_dir = tmp_path / "ext_rev"
    ext_dir.mkdir()
    (ext_dir / "out.py").write_text("X = 1\n", encoding="utf-8")
    (ws / "~tilde.py").write_text("T = 1\n", encoding="utf-8")
    link_dir, inner_link = ws / "src" / "linked_ext", ws / "src" / "inner_link"
    _link_ext_dir(ext_dir, link_dir)
    _link_ext_dir(ws / "src", inner_link)
    try:
        assert filter_existing_workspace_files(ws, ["src/mod_a.py", "src\\mod_a.py", "src/ghost.py", "../escape.py", "/abs.py", "src", "src/linked_ext/out.py", "bad\x00.py", 123]) == ["src/mod_a.py"]  # type: ignore[list-item] -- valida guarda não-string
        assert filter_existing_workspace_files(ws, ["~tilde.py", "src//mod_a.py", "src/inner_link/mod_a.py"]) == []
    finally:
        _unlink_ext_dir(inner_link)
        _unlink_ext_dir(link_dir)

    ok1, _, meta1 = validate_and_record_project_review(
        workspace=str(ws), spec_id=None, files_digest="d1", reviewer_role="security-reviewer", reviewer_conv_id="rev-1", verdict="REJECTED", evidence={"orphans_checked": True},
        summary="Token vazado ghp_1234567890abcdef1234 em src/ghost.py",
        gaps=[{"id": "gap-1", "title": "Bug em src/mod_b.py:1", "detail": "Sanitizar entrada em src\\mod_a.py:1", "blocking": True}],
    )
    assert ok1 is True and str(meta1.get("auto_learned_note_id", "")).startswith(AUTO_NOTE_ID_PREFIX)
    note_id = str(meta1["auto_learned_note_id"])
    ok2, _, meta2 = validate_and_record_project_review(
        workspace=str(ws), spec_id=None, files_digest="d2", reviewer_role="security-reviewer", reviewer_conv_id="rev-2", verdict="REJECTED", evidence=None,
        summary="Reincidencia em src/mod_a.py", gaps=[{"id": "gap-1", "title": "Ainda quebrado em src/mod_b.py", "detail": "sem caminho"}],
    )
    assert ok2 is True and meta2.get("auto_learned_note_id") == note_id

    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        _assert_sqlite_ok(conn)
        auto_rows = conn.execute("SELECT id, kind, priority, body, path_globs FROM knowledge_notes WHERE id LIKE 'auto-reject-%';").fetchall()
        assert len(auto_rows) == 1 and auto_rows[0]["id"] == note_id and auto_rows[0]["kind"] == "pitfall" and auto_rows[0]["priority"] == "high"
        assert json.loads(auto_rows[0]["path_globs"]) == ["src/mod_a.py", "src/mod_b.py"] and "ghp_1234" not in auto_rows[0]["body"]
        assert conn.execute("SELECT body FROM knowledge_notes WHERE id = 'manual-keep';").fetchone()["body"] == "Intacto"
        audits_before = int(conn.execute("SELECT COUNT(*) FROM review_audits;").fetchone()[0])
        assert [int(r[0]) for r in conn.execute("SELECT orphans_checked FROM review_audits ORDER BY id;").fetchall()] == [1, 0]
        gaps_before = int(conn.execute("SELECT COUNT(*) FROM reachability_gaps;").fetchone()[0])

    jit_res = dispatch_hook_event("pre-tool", {"conversationId": "sess-after-rej", "workspacePaths": [str(ws)], "toolCall": {"name": "edit_file", "args": {"Path": str(mod_a)}}})
    inv_rej = "\n".join(extract_injected_messages(dispatch_hook_event("pre-invocation", {"conversationId": "sess-after-rej", "workspacePaths": [str(ws)]})))
    assert jit_res == {"decision": "allow"} and "[PROJECT-NOTES-JIT]" in inv_rej and "Rejeicao security-reviewer" in inv_rej

    with pytest.raises(ValueError):
        record_review_audit_and_verifications_atomic(
            ws, spec_id=None, target_spec_id=None, files_digest="d-err", reviewer_role="security-reviewer", reviewer_conv_id="rev-err",
            verdict="REJECTED", evidence=None, summary="Falha atomica", gaps=[{"id": "gap-rb", "title": "Gap rollback", "detail": "d"}],
            auto_note={"id": "auto-reject-bad", "kind": "invalid_kind", "priority": "high", "topic": "T", "body": "B", "path_globs": ["src/mod_a.py"]},
        )
    with closing(ProjectDbCoreAdapter.connect_ro(ws)) as conn:
        assert int(conn.execute("SELECT COUNT(*) FROM review_audits;").fetchone()[0]) == audits_before
        assert int(conn.execute("SELECT COUNT(*) FROM reachability_gaps;").fetchone()[0]) == gaps_before

    ok_app, _, meta_app = validate_and_record_project_review(workspace=str(ws), spec_id=None, files_digest="d3", reviewer_role="security-reviewer", reviewer_conv_id="rev-3", verdict="APPROVED", evidence=None, summary="Tudo ok em src/mod_a.py", gaps=[])
    ok_ghost, _, meta_ghost = validate_and_record_project_review(workspace=str(ws), spec_id=None, files_digest="d4", reviewer_role="security-reviewer", reviewer_conv_id="rev-4", verdict="REJECTED", evidence=None, summary="Somente inexistente src/nao_existe.py", gaps=[])
    partial_res, _ = record_review_audit_and_verifications_atomic(
        ws, spec_id=None, target_spec_id=None, files_digest="d5", reviewer_role="security-reviewer", reviewer_conv_id="rev-5",
        verdict="REJECTED", evidence=None, summary="Auto note incompleta", gaps=[], auto_note={"id": "n-no-topic", "topic": "", "body": "B"},
    )
    assert ok_app is True and "auto_learned_note_id" not in meta_app and ok_ghost is True and "auto_learned_note_id" not in meta_ghost and "auto_learned_note_id" not in partial_res


def test_checkpoint_policy_plan_auto_checkpoint_cap_boundaries() -> None:
    """0026-c3: plan_auto_checkpoint_cap respeita teto exato, ignora labels manuais e protege sessões ativas."""
    refs = [
        {"ref": "refs/suite-checkpoints/s-old-act/auto-session", "session_id": "s-old-act", "label": AUTO_SESSION_LABEL, "created_ts": 100.0},
        {"ref": "refs/suite-checkpoints/s-none/auto-session", "session_id": "s-none", "label": AUTO_SESSION_LABEL, "created_ts": None},
        {"ref": "refs/suite-checkpoints/s-tie-b/auto-session", "session_id": "s-tie-b", "label": AUTO_SESSION_LABEL, "created_ts": 200.0},
        {"ref": "refs/suite-checkpoints/s-tie-a/auto-session", "session_id": "s-tie-a", "label": AUTO_SESSION_LABEL, "created_ts": 200.0},
        {"ref": "refs/suite-checkpoints/s-new/auto-session", "session_id": "s-new", "label": AUTO_SESSION_LABEL, "created_ts": 300.0},
        {"ref": "refs/suite-checkpoints/s-manual/pre-wave", "session_id": "s-manual", "label": "pre-wave", "created_ts": 10.0},
    ]
    assert plan_auto_checkpoint_cap(refs, max_auto_refs=5, active_session_ids={"s-old-act"}) == []
    assert [i["session_id"] for i in plan_auto_checkpoint_cap(refs, max_auto_refs=4, active_session_ids={"s-old-act"})] == ["s-none"]
    assert [i["session_id"] for i in plan_auto_checkpoint_cap(refs, max_auto_refs=2, active_session_ids={"s-old-act"})] == ["s-none", "s-tie-a", "s-tie-b"]
    assert len(plan_auto_checkpoint_cap(refs, max_auto_refs=0, active_session_ids={"s-old-act"})) == 4


@settings(max_examples=20, deadline=None)
@given(
    sids=st.lists(st.sampled_from(["s1", "s2", "s3", "s4", "s5", "s6"]), min_size=0, max_size=6, unique=True),
    active=st.sets(st.sampled_from(["s1", "s2", "s3"]), max_size=3),
    max_refs=st.integers(-2, 8),
)
def test_property_plan_auto_checkpoint_cap_invariants(sids: list[str], active: set[str], max_refs: int) -> None:
    """0026-c3 (propriedade): nunca poda sessões ativas nem labels manuais e mantém ordem cronológica."""
    refs = [{"ref": f"refs/suite-checkpoints/{sid}/auto-session", "session_id": sid, "label": AUTO_SESSION_LABEL, "created_ts": float(1000 - i * 10)} for i, sid in enumerate(sids)]
    refs.append({"ref": "refs/suite-checkpoints/man/manual", "session_id": "man", "label": "manual", "created_ts": 1.0})
    pruned = plan_auto_checkpoint_cap(refs, max_auto_refs=max_refs, active_session_ids=active)
    assert all(item["label"] == AUTO_SESSION_LABEL for item in pruned) and not ({item["session_id"] for item in pruned} & active)
    assert len(pruned) <= max(0, len(sids) - max(1, max_refs))
    assert [float(item["created_ts"]) for item in pruned] == sorted(float(item["created_ts"]) for item in pruned)


def test_auto_checkpoint_e2e_real_git_lifecycle_cap_and_fail_open(tmp_path: Path, fast_git_repo: Path, isolated_plugin_data: Path) -> None:
    """0026-c3 E2E: cria auto-session 1x em repo Git real sem alterar HEAD/index, poda excedentes e degrada fail-open."""
    assert isolated_plugin_data.is_dir()
    readme = fast_git_repo / "README.md"
    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(fast_git_repo), check=True, capture_output=True, text=True).stdout.strip()
    status_before = subprocess.run(["git", "status", "--porcelain"], cwd=str(fast_git_repo), check=True, capture_output=True, text=True).stdout
    store = PresenceStoreAdapter()
    store.upsert_session("sess-keep", str(fast_git_repo), str(fast_git_repo), "m", "keep", "ACTIVE", time.time())
    assert save_checkpoint_ref(str(fast_git_repo), "sess-old-1", AUTO_SESSION_LABEL)["ok"] is True
    assert save_checkpoint_ref(str(fast_git_repo), "sess-keep", AUTO_SESSION_LABEL)["ok"] is True

    edit_p = {"conversationId": "sess-main", "workspacePaths": [str(fast_git_repo)], "toolCall": {"name": "edit_file", "args": {"Path": str(readme), "Target": "hello", "Replacement": "world"}}}
    assert dispatch_hook_event("pre-tool", edit_p)["decision"] == "allow"
    assert subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(fast_git_repo), check=True, capture_output=True, text=True).stdout.strip() == head_before
    assert subprocess.run(["git", "status", "--porcelain", "--", "README.md"], cwd=str(fast_git_repo), check=True, capture_output=True, text=True).stdout == status_before
    assert subprocess.run(["git", "diff", "--cached"], cwd=str(fast_git_repo), check=True, capture_output=True, text=True).stdout == ""
    assert subprocess.run(["git", "stash", "list"], cwd=str(fast_git_repo), check=True, capture_output=True, text=True).stdout == ""
    assert any(r["ref"] == "refs/suite-checkpoints/sess-main/auto-session" for r in list_checkpoint_refs(str(fast_git_repo)))

    assert cps.ensure_session_auto_checkpoint(edit_p, store=store) == {"ok": True, "skipped": True, "reason": "already_taken"}
    assert cps.ensure_session_auto_checkpoint({"conversationId": "sess-main", "workspacePaths": ["   ", str(fast_git_repo)], "tool_call": {"name": "edit_file", "args": {"path": "README.md"}}}, store=store) == {"ok": True, "skipped": True, "reason": "already_taken"}
    assert cps.ensure_session_auto_checkpoint({"conversationId": "sess-main", "toolCall": {"name": "edit_file", "args": {"Path": str(readme)}}}, store=store) == {"ok": True, "skipped": True, "reason": "already_taken"}
    other_long = tmp_path / "zzzz_unrelated_long_dir"
    other_long.mkdir()
    assert cps.ensure_session_auto_checkpoint({"conversationId": "sess-main", "workspacePaths": [str(fast_git_repo), str(other_long)], "toolCall": {"name": "edit_file", "args": {"Path": str(readme)}}}, store=store) == {"ok": True, "skipped": True, "reason": "already_taken"}
    sub_ws = fast_git_repo / "sub_ws"
    sub_ws.mkdir()
    assert cps.ensure_session_auto_checkpoint({"conversationId": "sess-trav", "workspacePaths": [str(sub_ws)], "toolCall": {"name": "edit_file", "args": {"Path": "../README.md"}}}, store=store)["reason"] == "not_eligible"
    with closing(store.connect()) as conn:
        cp_row = conn.execute("SELECT ref_name, status FROM session_auto_checkpoints WHERE root_session_id = 'sess-main';").fetchone()
    assert cp_row is not None and cp_row["ref_name"] == "refs/suite-checkpoints/sess-main/auto-session" and cp_row["status"] == "saved"
    prune_res = cps.ensure_session_auto_checkpoint({**edit_p, "conversationId": "sess-cap"}, store=store, max_auto_refs=2)
    assert prune_res["ok"] is True and prune_res["created"] is True and prune_res["pruned"] >= 1
    rem_sids = {r["session_id"] for r in list_checkpoint_refs(str(fast_git_repo)) if r["label"] == AUTO_SESSION_LABEL}
    assert "sess-keep" in rem_sids and "sess-cap" in rem_sids and "sess-old-1" not in rem_sids

    new_p = {"conversationId": "sess-newfile", "workspacePaths": [str(fast_git_repo)], "toolCall": {"name": "write_file", "args": {"Path": str(fast_git_repo / "brand_new.py")}}}
    assert cps.ensure_session_auto_checkpoint(new_p, store=store) == {"ok": True, "skipped": True, "reason": "new_file"}
    assert cps.ensure_session_auto_checkpoint({**edit_p, "toolCall": {"name": "read_file", "args": {"Path": str(readme)}}}, store=store)["reason"] == "not_eligible"
    assert cps.ensure_session_auto_checkpoint({**edit_p, "artifactDirectoryPath": str(fast_git_repo)}, store=store)["reason"] == "not_eligible"

    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    plain_f = non_git / "a.py"
    plain_f.write_text("X = 1\n", encoding="utf-8")
    assert cps.ensure_session_auto_checkpoint(
        {"conversationId": "sess-nogit", "workspacePaths": [str(non_git)], "toolCall": {"name": "edit_file", "args": {"Path": str(plain_f)}}},
        store=store, runner=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("runner não pode rodar fora de Git")),
    ) == {"ok": True, "skipped": True, "reason": "not_git_repo"}

    def _unborn(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, f"{fast_git_repo}\n", "") if ("rev-parse" in argv and "--show-toplevel" in argv) else subprocess.CompletedProcess(argv, 128, "", "fatal: Needed a single revision")

    unborn = cps.ensure_session_auto_checkpoint({**edit_p, "conversationId": "sess-unborn"}, store=store, runner=_unborn)
    assert unborn["ok"] is False and unborn["skipped"] is True
    boom = cps.ensure_session_auto_checkpoint({**edit_p, "conversationId": "sess-boom"}, store=store, runner=lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("git_runner_boom")))
    assert boom["ok"] is False and "git_runner_boom" in str(boom.get("error", "")) and "git_runner_boom" in updater_log_path().read_text(encoding="utf-8")
    assert "sess-keep" in JitNotesStateAdapter(store).list_active_root_session_ids()
    with closing(store.connect()) as conn:
        _assert_sqlite_ok(conn)

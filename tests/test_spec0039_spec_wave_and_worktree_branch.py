# Role: adapter
"""Testes TDD da Spec 0039 (t39-03): spec_wave_policy, branch feat/<spec_id> em worktree_ensure e spec_wave.py."""

from __future__ import annotations

import argparse, ast, asyncio, importlib, importlib.util, inspect, itertools, json, os, shutil, sys, tempfile
from pathlib import Path
from subprocess import CompletedProcess as _CP, run as _sp_run
from typing import Any, Callable

import pytest
from hypothesis import given, settings, strategies as st

from suite.adapters.git_worktree_adapter import ensure_session_worktree
from suite.controllers.checkpoint_cli_controller import dispatch_checkpoint_cli, register_checkpoint_subparser
from suite.policies.checkpoint_policy import build_worktree_spec
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.workspace_mcp_tools_catalog import WORKSPACE_TOOLS_CATALOG
from suite.services.checkpoint_service import dispatch_checkpoint_tool

ROOT_DIR = Path(__file__).resolve().parent.parent
SPEC_WAVE_SCRIPT = ROOT_DIR / "skills" / "parallel-execution" / "scripts" / "spec_wave.py"
SAFE_SPEC_ID = st.builds(lambda h, t: h + t, st.sampled_from("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"), st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-", max_size=24))


def _read_spec_wave_source() -> str:
    spec = importlib.util.find_spec(SPEC_WAVE_SCRIPT.stem)
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        return Path(spec.origin).read_text(encoding="utf-8")
    return SPEC_WAVE_SCRIPT.read_text(encoding="utf-8")


_SPEC_WAVE_GUARD_CHECKED = False


def _exec_spec_wave(
    args_dict: dict[str, Any], agent_handler: Callable[[str, dict[str, Any]], Any], *,
    call_tool_fn: Callable[[str, dict[str, Any]], Any] | None = None, workspaces: list[str] | None = None, include_file: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    global _SPEC_WAVE_GUARD_CHECKED
    assert SPEC_WAVE_SCRIPT.is_file(), f"Workflow ausente: {SPEC_WAVE_SCRIPT}"
    src = _read_spec_wave_source()
    if not _SPEC_WAVE_GUARD_CHECKED:
        lines = src.splitlines()
        assert len(lines) <= 300, f"spec_wave.py excedeu 300 linhas ({len(lines)})"
        assert any("# Role: controller" in ln for ln in lines[:5])
        assert validate_python_ast_guard("skills/parallel-execution/scripts/spec_wave.py", src) == []
        _SPEC_WAVE_GUARD_CHECKED = True
    calls: list[dict[str, Any]] = []
    logs: list[str] = []

    def fake_phase(name: str) -> None:
        assert isinstance(name, str) and name.strip()

    async def fake_parallel(items: Any, fn: Callable[[Any], Any]) -> list[Any]:
        return list(await asyncio.gather(*(fn(x) for x in items)))

    async def fake_agent(prompt: str | None = None, schema: dict[str, Any] | None = None, role: str | None = None, type_name: str = "self", workspace: str = "inherit", model: str | None = None) -> Any:
        kw = {"schema": schema, "role": role, "type_name": type_name, "workspace": workspace, "model": model}
        calls.append({"prompt": prompt or "", **kw})
        out = agent_handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out

    ns: dict[str, Any] = {
        "__name__": "__workflow__", "agent": fake_agent, "parallel": fake_parallel, "phase": fake_phase,
        "log": lambda *parts: logs.append(" ".join(str(p) for p in parts)), "args": args_dict,
        "WORKSPACES": ["/ws"] if workspaces is None else workspaces,
    }
    if include_file:
        ns["__file__"] = str(SPEC_WAVE_SCRIPT)
    if call_tool_fn is not None:
        ns["call_tool"] = call_tool_fn
    maybe_coro = eval(compile(src, str(SPEC_WAVE_SCRIPT), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT), ns)
    if inspect.iscoroutine(maybe_coro):
        asyncio.run(maybe_coro)
    return ns, calls, logs


def test_spec_wave_policy_max_parallel_and_branch_normalization() -> None:
    """Valida max_parallel_specs (None->2, 1..3 válidos, fora/bool/str rejeitados) e normalize_spec_branch."""
    from suite.policies.spec_wave_policy import (
        DEFAULT_MAX_PARALLEL_SPECS,
        HARD_MAX_PARALLEL_SPECS,
        SPEC_BRANCH_PREFIX,
        normalize_spec_branch,
        validate_max_parallel_specs,
    )

    assert DEFAULT_MAX_PARALLEL_SPECS == 2
    assert HARD_MAX_PARALLEL_SPECS == 3
    assert SPEC_BRANCH_PREFIX == "feat/"

    assert validate_max_parallel_specs(None) == 2
    assert validate_max_parallel_specs(1) == 1
    assert validate_max_parallel_specs(2) == 2
    assert validate_max_parallel_specs(3) == 3

    for bad in (0, -1, 4, 10, True, False, "2", 2.0, [], {}):
        with pytest.raises(ValueError):
            validate_max_parallel_specs(bad)

    assert normalize_spec_branch("0039-demo") == "feat/0039-demo"
    assert normalize_spec_branch("spec_v1.2") == "feat/spec_v1.2"
    assert normalize_spec_branch("0039-demo", "feat/custom-01") == "feat/custom-01"
    assert normalize_spec_branch("0039-demo", "release/v2.0") == "release/v2.0"

    for bad_spec in ("", "  ", "..", "a..b", "bad space", "a/b", "a\\b", ".hidden", "a.", "a.lock", "-flag", "a\nb", 123):
        with pytest.raises(ValueError):
            normalize_spec_branch(bad_spec)  # type: ignore[arg-type] -- teste negativo de tipo

    for bad_br in ("", " ", "../evil", "feat/a..b", "feat//b", "/abs", "feat/", "-bad", "feat/.h", "feat/a.lock", "feat/a b", "feat/a;rm", "feat/a@{0}", "feat/a\nb", "a" * 129, 99):
        with pytest.raises(ValueError):
            normalize_spec_branch("0039-demo", bad_br)  # type: ignore[arg-type] -- teste negativo de tipo


def test_spec_wave_policy_cycle_detection_and_plan_validation() -> None:
    """Valida ciclos determinísticos, deps pendentes, conflitos de globs/paths e normalização do plano."""
    from suite.policies.spec_wave_policy import detect_spec_dependency_cycles, validate_spec_wave_plan

    assert detect_spec_dependency_cycles({}) == []
    assert detect_spec_dependency_cycles({"s2": ["s1"], "s3": ["s2", "s1"], "s1": []}) == []
    assert detect_spec_dependency_cycles({"s1": ["s1"]}) == ["s1"]
    assert detect_spec_dependency_cycles({"s1": ["s2"], "s2": ["s1"]}) == ["s1", "s2"]
    assert detect_spec_dependency_cycles({"s1": ["s2"], "s2": ["s3"], "s3": ["s1"]}) == ["s1", "s2", "s3"]
    assert detect_spec_dependency_cycles({"c": ["a"], "a": ["b", "d"], "b": ["a"], "d": []}) == ["a", "b"]
    with pytest.raises(ValueError):
        detect_spec_dependency_cycles(["s1"])  # type: ignore[arg-type] -- teste negativo de tipo

    plan = validate_spec_wave_plan(
        [
            {"spec_id": "s1", "prompt": "Impl A", "depends_on_specs": ["s0"], "target_globs": ["src/a/**"]},
            {"spec_id": "s2", "title": "Impl B", "target_paths": ["src/b/mod.py"]},
        ],
        max_parallel_specs=2,
        completed_specs={"s0"},
        db_dependencies={"s2": ["s0"]},
    )
    assert plan["ok"] is True
    assert plan["max_parallel_specs"] == 2
    assert plan["spec_ids"] == ["s1", "s2"]
    assert plan["branches"] == ["feat/s1", "feat/s2"]
    assert plan["specs"] == [
        {"spec_id": "s1", "branch": "feat/s1", "prompt": "Impl A", "target_globs": ["src/a/**"]},
        {"spec_id": "s2", "branch": "feat/s2", "prompt": "Impl B", "target_globs": ["src/b/mod.py"]},
    ]

    # Disjuntos válidos (incluindo prefixo parcial de nome, extensões distintas e diretórios wildcard disjuntos).
    ok_disjoint = validate_spec_wave_plan(
        [
            {"spec_id": "s1", "target_globs": ["src/a", "src/x/*.py", "src/y/foo_*.py", "src/mod_*"]},
            {"spec_id": "s2", "target_globs": ["src/ab", "src/x/*.md", "src/y/bar_*.py", "src/other/foo.py"]},
            {"spec_id": "s3", "target_globs": ["src/x/sub/nested.py"]},
        ],
        max_parallel_specs=3,
    )
    assert len(ok_disjoint["specs"]) == 3
    assert validate_spec_wave_plan([{"spec_id": "q1", "target_globs": ["src/mod_?"]}, {"spec_id": "q2", "target_paths": ["src/mod_ab/foo.py"]}])["ok"] is True

    # Rejeições fail-closed: lista vazia, > max_parallel, duplicada, já concluída, branch duplicada.
    with pytest.raises(ValueError):
        validate_spec_wave_plan([])
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1"}, {"spec_id": "s2"}, {"spec_id": "s3"}], max_parallel_specs=2)
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1"}, {"spec_id": "s1"}])
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1"}], completed_specs={"s1"})
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1", "branch": "feat/same"}, {"spec_id": "s2", "branch": "feat/same"}])

    # Dependências não concluídas, intra-onda e ciclos (declarados ou no DB).
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1", "depends_on_specs": ["s0"]}])
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1"}, {"spec_id": "s2", "depends_on_specs": ["s1"]}])
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1"}, {"spec_id": "s2"}], db_dependencies={"s1": ["s2"], "s2": ["s1"]})
    with pytest.raises(ValueError):
        validate_spec_wave_plan([{"spec_id": "s1"}], db_dependencies={"s1": ["s0"]})

    # Conflitos de target_globs / target_paths (incluindo diretório com wildcard sem '/**' como src/mod_* vs src/mod_a/foo.py).
    conflict_pairs = (
        (["src/a/**"], ["src/a/foo.py"]), (["src/a/**"], ["src/a/**"]), (["src/a/**"], ["src/a/sub/bar.py"]),
        (["src/a"], ["src/a/foo.py"]), (["src/a"], ["src/a/*.py"]), (["src\\A\\Foo.py"], ["src/a/foo.py"]),
        (["src/a/*.py"], ["src/a/foo.py"]), (["src/a/*.py"], ["src/a/foo*"]), (["src/a/f[ab].py"], ["src/a/f[bc].py"]),
        (["."], ["src/b.py"]), (["src/mod_*"], ["src/mod_a/foo.py"]), (["src/mod_a/foo.py"], ["src/mod_*"]),
        (["src/mod_?"], ["src/mod_a/foo.py"]), (["src/mod_*"], ["src/mod_a/sub/bar.py"]),
    )
    for g1, g2 in conflict_pairs:
        with pytest.raises(ValueError):
            validate_spec_wave_plan([{"spec_id": "s1", "target_globs": g1}, {"spec_id": "s2", "target_paths": g2}])

    for bad_glob in ("../escape", "", "src/a\nb"):
        with pytest.raises(ValueError):
            validate_spec_wave_plan([{"spec_id": "s1", "target_globs": [bad_glob]}])


def test_evaluate_two_level_integration_reviews_all_32_combinations() -> None:
    """Verifica todas as 32 combinações booleanas de evaluate_two_level_integration_reviews (fail-closed)."""
    from suite.policies.spec_wave_policy import evaluate_two_level_integration_reviews

    skip_true_count = 0
    for has_children, all_appr, clean_merge, has_wiring, verify_ok in itertools.product((False, True), repeat=5):
        res = evaluate_two_level_integration_reviews(
            has_child_sub_orchestrators=has_children, all_children_approved=all_appr, clean_merge_verified=clean_merge,
            has_new_wiring_or_conflict_edits=has_wiring, integration_verify_valid=verify_ok,
        )
        expected_skip = has_children and all_appr and clean_merge and (not has_wiring) and verify_ok
        assert res["skip_topo_reviews"] is expected_skip
        assert isinstance(res["reason"], str) and len(res["reason"]) > 0
        if expected_skip:
            skip_true_count += 1
            assert res["reason"] == "clean_merge_of_approved_sub_orchestrators"
        else:
            assert res["reason"] != "clean_merge_of_approved_sub_orchestrators"
    assert skip_true_count == 1
    non_bool = evaluate_two_level_integration_reviews(
        has_child_sub_orchestrators=True, all_children_approved=True, clean_merge_verified=True,
        has_new_wiring_or_conflict_edits=None, integration_verify_valid=True,  # type: ignore[arg-type] -- teste fail-closed
    )
    assert non_bool["skip_topo_reviews"] is False


@settings(max_examples=20, deadline=None)
@given(raw_max=st.one_of(st.none(), st.integers(-5, 10), st.booleans(), st.text(alphabet="0123456789abc -", max_size=4)))
def test_property_validate_max_parallel_specs(raw_max: Any) -> None:
    """Propriedade @given: somente None ou int estrito em 1..3 são aceitos."""
    from suite.policies.spec_wave_policy import validate_max_parallel_specs

    if raw_max is None:
        assert validate_max_parallel_specs(raw_max) == 2
    elif type(raw_max) is int and 1 <= raw_max <= 3:
        assert validate_max_parallel_specs(raw_max) == raw_max
    else:
        with pytest.raises(ValueError):
            validate_max_parallel_specs(raw_max)


@settings(max_examples=20, deadline=None)
@given(s1=SAFE_SPEC_ID, s2=SAFE_SPEC_ID)
def test_property_normalize_branch_and_acyclic_dag(s1: str, s2: str) -> None:
    """Propriedade @given: branch feat/<spec_id> sempre segura e DAG/ciclo determinísticos."""
    from suite.policies.spec_wave_policy import detect_spec_dependency_cycles, normalize_spec_branch, validate_spec_wave_plan

    br1 = normalize_spec_branch(s1)
    assert br1 == f"feat/{s1}" and ".." not in br1 and " " not in br1
    if s1 != s2:
        assert detect_spec_dependency_cycles({s1: [], s2: [s1]}) == []
        assert detect_spec_dependency_cycles({s1: [s2], s2: [s1]}) == sorted([s1, s2])
        wave = [
            {"spec_id": s1, "target_globs": [f"src/{s1}/**"]},
            {"spec_id": s2, "target_globs": [f"src/{s2}/**"]},
        ]
        if s1.casefold() != s2.casefold():
            plan = validate_spec_wave_plan(wave, max_parallel_specs=2)
            assert plan["branches"] == [f"feat/{s1}", f"feat/{s2}"]
        else:
            with pytest.raises(ValueError):
                validate_spec_wave_plan(wave, max_parallel_specs=2)


def test_worktree_ensure_custom_branch_feat_spec_id_and_backcompat(fast_git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Testa branch feat/<spec_id> em repo Git real via dispatch_checkpoint_tool + retrocompatibilidade e catálogo MCP."""
    ws, pdata = fast_git_repo, Path(os.environ["PLUGIN_DATA"])

    # Política pura build_worktree_spec com e sem branch_name.
    default_spec = build_worktree_spec("a1b2c3d4", "sess-1")
    assert default_spec["branch"] == "suite/wt-a1b2c3d4-sess-1"
    feat_spec = build_worktree_spec("a1b2c3d4", "spec-demo", branch_name="feat/spec-demo")
    assert feat_spec["branch"] == "feat/spec-demo" and feat_spec["rel_dir"] == "a1b2c3d4/spec-demo"
    for bad_br in ("../evil", "feat/a..b", "feat/bad space", "feat/a;rm", "-flag", "feat/a.lock"):
        with pytest.raises(ValueError): build_worktree_spec("a1b2c3d4", "spec-demo", branch_name=bad_br)

    # Repo Git real: spec_id -> cria branch feat/spec-demo.
    res_feat = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "spec-demo", "spec_id": "spec-demo"}, data_dir=pdata)
    assert res_feat["ok"] is True and res_feat["reused"] is False and res_feat["detached"] is False and res_feat["branch"] == "feat/spec-demo"
    wt_feat = Path(res_feat["worktree_path"]).resolve()
    assert wt_feat.is_dir() and wt_feat.is_relative_to((pdata / "worktrees").resolve())
    gitdir_ptr = (wt_feat / ".git").read_text(encoding="utf-8").split(":", 1)[1].strip()
    assert (Path(gitdir_ptr) / "HEAD").read_text(encoding="utf-8").strip().removeprefix("ref: refs/heads/") == "feat/spec-demo"

    # Reutilização preserva actual_branch (inclusive com branch_name='') e rejeita fail-closed divergência de branch explícita.
    res_reused = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "spec-demo", "spec_id": "spec-demo"}, data_dir=pdata)
    assert res_reused["ok"] is True and res_reused["reused"] is True and res_reused["branch"] == "feat/spec-demo"
    res_adp = ensure_session_worktree(str(ws), "spec-demo", data_dir=pdata, branch_name="feat/spec-demo")
    assert res_adp["ok"] is True and res_adp["reused"] is True and res_adp["branch"] == "feat/spec-demo"
    res_reuse_empty = ensure_session_worktree(str(ws), "spec-demo", data_dir=pdata, branch_name="")
    assert res_reuse_empty["ok"] is True and res_reuse_empty["reused"] is True and res_reuse_empty["branch"] == "feat/spec-demo"
    res_mismatch = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "spec-demo", "branch": "feat/other"}, data_dir=pdata)
    assert res_mismatch["ok"] is False and res_mismatch.get("skipped") is False
    assert ensure_session_worktree(str(ws), "spec-demo", data_dir=pdata, branch_name="feat/other")["ok"] is False

    # Branch explícito sobrescreve spec_id; retrocompatibilidade sem spec_id/branch ou spec_id=""; spec_id não-str rejeitado.
    def _fast_wt_runner(argv: list[str], **_kw: Any) -> Any:
        if argv[1:3] == ["rev-parse", "--show-toplevel"]: return _CP(argv, 0, stdout=str(ws) + "\n", stderr="")
        if argv[1:3] == ["rev-parse", "--verify"]: return _CP(argv, 0, stdout="a" * 40 + "\n", stderr="")
        if argv[1:3] == ["show-ref", "--verify"]: return _CP(argv, 1, stdout="", stderr="")
        return _CP(argv, 0, stdout="", stderr="")
    res_custom = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "spec-custom", "spec_id": "ignored", "branch": "feat/custom-br"}, data_dir=pdata, runner=_fast_wt_runner)
    assert res_custom["ok"] is True and res_custom["branch"] == "feat/custom-br"
    res_legacy = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "legacy-sess"}, data_dir=pdata, runner=_fast_wt_runner)
    assert res_legacy["ok"] is True and res_legacy["branch"].startswith("suite/wt-")
    res_empty_sp = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "legacy-sess", "spec_id": ""}, data_dir=pdata, runner=_fast_wt_runner)
    assert res_empty_sp["ok"] is True and res_empty_sp["branch"].startswith("suite/wt-")
    assert dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "spec-int-bad", "spec_id": 123}, data_dir=pdata)["ok"] is False

    # Branch / spec_id malicioso falha fechado sem criar worktree.
    res_bad = dispatch_checkpoint_tool({"action": "worktree_ensure", "workspace": str(ws), "session_id": "spec-bad", "branch": "../escape"}, data_dir=pdata)
    assert res_bad["ok"] is False and res_bad.get("skipped") is False

    # Branch feat/<spec_id> pré-existente com commits é preservada sem -B destrutivo; reuso com actual_branch='' falha fechado.
    keep_tpl, ws_keep = Path(tempfile.gettempdir()) / "suite_spec39_keep_br_tpl_v1", ws.parent / "repo_keep_br"
    if (keep_tpl / ".git" / "refs" / "heads" / "feat" / "keep-commits").is_file(): shutil.copytree(keep_tpl, ws_keep)
    else:
        shutil.copytree(ws, ws_keep); _sp_run(["git", "checkout", "-q", "-b", "feat/keep-commits"], cwd=str(ws_keep), check=True)
        (ws_keep / "keep_commit.txt").write_text("preserved\n", encoding="utf-8")
        _sp_run(["git", "add", "keep_commit.txt"], cwd=str(ws_keep), check=True); _sp_run(["git", "commit", "-q", "-m", "keep commit on feat"], cwd=str(ws_keep), check=True); _sp_run(["git", "checkout", "-q", "main"], cwd=str(ws_keep), check=True)
        st_k = Path(tempfile.gettempdir()) / f"suite_spec39_keep_stage_{os.getpid()}"
        try: shutil.rmtree(st_k, ignore_errors=True); shutil.copytree(ws_keep, st_k); os.replace(st_k, keep_tpl)
        except OSError: shutil.rmtree(st_k, ignore_errors=True)
    kept_sha = (ws_keep / ".git" / "refs" / "heads" / "feat" / "keep-commits").read_text(encoding="utf-8").strip()
    res_keep = ensure_session_worktree(str(ws_keep), "keep-commits", data_dir=pdata, branch_name="feat/keep-commits")
    assert res_keep["ok"] is True and res_keep["reused"] is False and res_keep["branch"] == "feat/keep-commits"
    wt_keep = Path(res_keep["worktree_path"]).resolve()
    assert (ws_keep / ".git" / "refs" / "heads" / "feat" / "keep-commits").read_text(encoding="utf-8").strip() == kept_sha; assert (wt_keep / "keep_commit.txt").read_text(encoding="utf-8") == "preserved\n"
    (wt_keep / ".git").unlink(); (wt_keep / ".git").write_text("corrupt-gitdir\n", encoding="utf-8")
    res_empty_actual = ensure_session_worktree(str(ws_keep), "keep-commits", data_dir=pdata, branch_name="feat/keep-commits")
    assert res_empty_actual["ok"] is False and res_empty_actual.get("skipped") is False

    # Paridade CLI: checkpoint worktree-ensure --spec-id e --branch repassam ao dispatch_checkpoint_tool (reuso imediato + spy exato).
    cli_parser = argparse.ArgumentParser(prog="suite-cli")
    register_checkpoint_subparser(cli_parser.add_subparsers(dest="cmd", required=True))
    cli_sp = dispatch_checkpoint_cli(cli_parser.parse_args(["checkpoint", "worktree-ensure", "--workspace", str(ws), "--session-id", "spec-demo", "--spec-id", "spec-demo"]))
    assert cli_sp["ok"] is True and cli_sp["branch"] == "feat/spec-demo"
    cli_br = dispatch_checkpoint_cli(cli_parser.parse_args(["checkpoint", "worktree-ensure", "--workspace", str(ws), "--session-id", "spec-demo", "--spec-id", "ignored", "--branch", "feat/spec-demo"]))
    assert cli_br["ok"] is True and cli_br["branch"] == "feat/spec-demo"
    seen_cli: list[dict[str, Any]] = []
    monkeypatch.setattr("suite.services.checkpoint_service.dispatch_checkpoint_tool", lambda pl, **_kw: seen_cli.append(dict(pl)) or {"ok": True})
    dispatch_checkpoint_cli(cli_parser.parse_args(["checkpoint", "worktree-ensure", "--workspace", str(ws), "--session-id", "s1", "--spec-id", "sp-1"]))
    dispatch_checkpoint_cli(cli_parser.parse_args(["checkpoint", "worktree-ensure", "--workspace", str(ws), "--session-id", "s1", "--branch", "feat/b1"]))
    dispatch_checkpoint_cli(argparse.Namespace(checkpoint_cmd="worktree-ensure", workspace=str(ws), session_id="s1", spec_id=None, branch=None))
    assert seen_cli[0].get("spec_id") == "sp-1" and "branch" not in seen_cli[0]
    assert seen_cli[1].get("branch") == "feat/b1" and "spec_id" not in seen_cli[1]
    assert "spec_id" not in seen_cli[2] and "branch" not in seen_cli[2]

    # Catálogo MCP mantém exatamente 30 tools e documenta spec_id e branch.
    assert len(TOOLS_CATALOG) == 30
    props = WORKSPACE_TOOLS_CATALOG[0]["inputSchema"]["properties"]
    assert props["spec_id"]["type"] == "string" and props["branch"]["type"] == "string"


def test_spec_wave_workflow_parallel_happy_path_and_db_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Executa spec_wave.py com 2 specs paralelas aprovadas, worktree_ensure feat/<spec_id> e consulta DB."""
    monkeypatch.syspath_prepend(str(SPEC_WAVE_SCRIPT.parent))
    with pytest.raises(SyntaxError):
        importlib.import_module("spec_wave")
    tool_calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call_tool(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        tool_calls.append((tool_name, dict(payload)))
        if tool_name == "project_query":
            sql = str(payload.get("sql") or "").lower()
            if "spec_dependencies" in sql:
                return {"ok": True, "rows": [{"spec_id": "s1", "depends_on_spec_id": "s0"}]}
            return {"ok": True, "rows": [{"id": "s0"}]}
        if tool_name == "workspace_checkpoint":
            br = str(payload["branch"])
            sid = str(payload["session_id"])
            return {"ok": True, "reused": False, "detached": False, "worktree_path": f"/wt/{sid}", "branch": br}
        raise AssertionError(f"Tool inesperada: {tool_name}")

    def fake_handler(prompt: str, kw: dict[str, Any]) -> dict[str, Any]:
        assert kw["role"] == "orchestrator" and kw["type_name"] == "orchestrator"
        assert kw["workspace"] == "inherit" and kw["model"] == "inherit"
        assert isinstance(kw["schema"], dict) and "verified_ok" in kw["schema"]["properties"]
        assert "max_depth=1" in prompt and "blind_review_gate.py" in prompt and "git push" in prompt
        spec_id = "s1" if "`s1`" in prompt else "s2"
        assert f"/wt/spec-{spec_id}" in prompt and f"feat/{spec_id}" in prompt
        return {"status": "completed", "spec_id": spec_id, "branch": f"feat/{spec_id}", "worktree_path": f"/wt/spec-{spec_id}", "commit_sha": "abc1234", "verified_ok": True, "reviews_approved": True, "summary": f"{spec_id} concluída"}

    wave_args = {"workspace": "/repo", "max_parallel_specs": 2, "specs": [{"spec_id": "s1", "prompt": "Feature 1", "target_globs": ["src/s1/**"]}, {"spec_id": "s2", "prompt": "Feature 2", "target_globs": ["src/s2/**"]}]}
    ns, calls, _ = _exec_spec_wave(wave_args, fake_handler, call_tool_fn=fake_call_tool)
    res = ns["result"]
    assert len(calls) == 2
    assert [p for name, p in tool_calls if name == "workspace_checkpoint"] == [
        {"workspace": "/repo", "action": "worktree_ensure", "session_id": "spec-s1", "branch": "feat/s1"},
        {"workspace": "/repo", "action": "worktree_ensure", "session_id": "spec-s2", "branch": "feat/s2"},
    ]
    assert res["workspace"] == "/repo"
    assert res["max_parallel_specs"] == 2
    assert res["wave_specs"] == ["s1", "s2"]
    assert len(res["completed"]) == 2 and res["failed"] == []
    assert res["ready_for_integration"] is True
    assert res["merge_branches"] == ["feat/s1", "feat/s2"]
    assert json.loads(json.dumps(res)) == res


def test_spec_wave_workflow_isolated_failure_unapproved_and_fail_closed() -> None:
    """Cobre falha isolada em 1 spec (try/except), spec sem aprovação, falha de worktree e bloqueios fail-closed."""
    # 1) Falha isolada em s2 mantém s1 concluída e marca ready_for_integration=False.
    def _fail_s2(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        if "`s2`" in prompt:
            raise RuntimeError("falha simulada s2")
        return {"status": "ok", "verified_ok": True, "reviews_approved": True, "summary": "s1 ok"}

    ns_fail, calls_fail, logs_fail = _exec_spec_wave({"workspace": "/repo", "auto_worktree": False, "check_db_deps": False, "specs": [{"spec_id": "s1", "prompt": "A"}, {"spec_id": "s2", "prompt": "B"}]}, _fail_s2)
    res_fail = ns_fail["result"]
    assert len(calls_fail) == 2 and len(logs_fail) >= 1; assert [c["spec_id"] for c in res_fail["completed"]] == ["s1"]; assert [f["spec_id"] for f in res_fail["failed"]] == ["s2"]
    assert res_fail["ready_for_integration"] is False; assert res_fail["merge_branches"] == ["feat/s1"]

    # 2) Spec concluída sem reviews_approved=True bloqueia ready_for_integration; execução inline sem __file__ + status="failed" falha isolada.
    ns_unappr, _, _ = _exec_spec_wave({"workspace": "/repo", "auto_worktree": False, "check_db_deps": False, "specs": [{"spec_id": "s1", "prompt": "A"}]}, lambda _p, _kw: {"status": "ok", "verified_ok": True, "reviews_approved": False, "summary": "pendente"}, include_file=False)
    assert ns_unappr["result"]["ready_for_integration"] is False and ns_unappr["result"]["merge_branches"] == []
    ns_bad_st, _, _ = _exec_spec_wave({"workspace": "/repo", "auto_worktree": False, "check_db_deps": False, "specs": [{"spec_id": "s1", "prompt": "A"}]}, lambda _p, _kw: {"status": "failed", "verified_ok": False, "reviews_approved": False, "summary": "falhou"}, include_file=False)
    assert len(ns_bad_st["result"]["failed"]) == 1 and ns_bad_st["result"]["completed"] == []
    assert str((ROOT_DIR / "src").resolve()) in [str(Path(p).resolve()) for p in sys.path if p]

    # 3) Falha no provisionamento de worktree isola a spec sem disparar Sub-Orchestrator no repo principal.
    def _wt_fail(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "workspace_checkpoint" and payload["session_id"] == "spec-s2": return {"ok": False, "error": "branch em uso"}
        if tool_name == "workspace_checkpoint": return {"ok": True, "detached": False, "worktree_path": "/wt/s1", "branch": payload["branch"]}
        return {"ok": True, "rows": []}

    ns_wt, calls_wt, _ = _exec_spec_wave({"workspace": "/repo", "specs": [{"spec_id": "s1", "prompt": "A"}, {"spec_id": "s2", "prompt": "B"}]}, lambda _p, _kw: {"status": "ok", "verified_ok": True, "reviews_approved": True, "summary": "ok"}, call_tool_fn=_wt_fail)
    assert len(calls_wt) == 1 and ns_wt["result"]["ready_for_integration"] is False; assert [f["spec_id"] for f in ns_wt["result"]["failed"]] == ["s2"]

    # 4) Rejeições fail-closed antes de qualquer chamada a agent().
    def _ok_agent(_p: str, _kw: dict[str, Any]) -> dict[str, Any]: return {"status": "ok", "verified_ok": True, "reviews_approved": True, "summary": "ok"}

    for bad in ({"workspace": "/repo", "check_db_deps": False, "max_parallel_specs": 4, "specs": [{"spec_id": "s1"}]}, {"workspace": "/repo", "check_db_deps": False, "specs": [{"spec_id": "s1", "depends_on_specs": ["s0"]}]}, {"workspace": "/repo", "check_db_deps": False, "specs": [{"spec_id": "s1", "target_globs": ["src/a/**"]}, {"spec_id": "s2", "target_globs": ["src/a/foo.py"]}]}, {"workspace": "/repo\nINJECT", "specs": [{"spec_id": "s1"}]}):
        with pytest.raises(ValueError): _exec_spec_wave(bad, _ok_agent)

    # 5) Dependência pendente vinda do DB bloqueia antes de provisionar worktree ou invocar agent().
    db_tools_seen: list[str] = []
    def _db_pending(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        db_tools_seen.append(tool_name)
        return {"ok": True, "rows": [{"spec_id": "s1", "depends_on": "s0"}]} if (tool_name == "project_query" and "spec_dependencies" in str(payload.get("sql") or "").lower()) else {"ok": True, "rows": []}
    with pytest.raises(ValueError): _exec_spec_wave({"workspace": "/repo", "specs": [{"spec_id": "s1"}]}, _ok_agent, call_tool_fn=_db_pending)
    assert "workspace_checkpoint" not in db_tools_seen

    # 6) _load_db_state fail-closed (ok=False, truncated=True, exceção) e auto_worktree=True sem call_tool (RuntimeError).
    def _raise_db(_t: str, _p: dict[str, Any]) -> dict[str, Any]: raise OSError("db offline")
    for bad_db in (
        lambda _t, _p: {"ok": False, "error": "falha db"}, lambda _t, _p: {"ok": True, "rows": [], "truncated": True},
        lambda _t, p: {"ok": False, "error": "deps erro"} if "spec_dependencies" in str(p.get("sql") or "") else {"ok": True, "rows": []},
        lambda _t, p: {"ok": True, "rows": [], "truncated": True} if "spec_dependencies" in str(p.get("sql") or "") else {"ok": True, "rows": []}, _raise_db,
    ):
        with pytest.raises(RuntimeError): _exec_spec_wave({"workspace": "/repo", "specs": [{"spec_id": "s1"}]}, _ok_agent, call_tool_fn=bad_db)
    with pytest.raises(RuntimeError, match="ok.*False"):
        _exec_spec_wave({"workspace": "/repo", "specs": [{"spec_id": "s1"}]}, _ok_agent, call_tool_fn=lambda _t, p: {"ok": False, "error": ""} if "spec_dependencies" in str(p.get("sql") or "") else {"ok": True, "rows": []})

    invoked_without_tool: list[str] = []
    for no_tool_args in ({"workspace": "/repo", "auto_worktree": True, "check_db_deps": True, "specs": [{"spec_id": "s1"}]}, {"workspace": "/repo", "auto_worktree": False, "check_db_deps": True, "specs": [{"spec_id": "s1"}]}):
        with pytest.raises(RuntimeError): _exec_spec_wave(no_tool_args, lambda p, kw: invoked_without_tool.append(p) or _ok_agent(p, kw))
    ns_no_wt, calls_no_wt, _ = _exec_spec_wave({"workspace": "/repo", "auto_worktree": True, "check_db_deps": False, "specs": [{"spec_id": "s1"}]}, lambda p, kw: invoked_without_tool.append(p) or _ok_agent(p, kw))
    assert calls_no_wt == [] and invoked_without_tool == []
    assert ns_no_wt["result"]["ready_for_integration"] is False and [f["spec_id"] for f in ns_no_wt["result"]["failed"]] == ["s1"]

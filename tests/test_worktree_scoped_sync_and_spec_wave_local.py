# Role: adapter
"""Testes TDD (Fase Red) para sync incremental escopado em worktrees e fallback local de spec_wave.py."""

from __future__ import annotations

import ast, asyncio, importlib, importlib.util, inspect, os, re, subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.project_db_write_adapter import ProjectDbWriteAdapter
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.services import project_db_service
from suite.services.project_db_service import (
    _collect_worktree_changed_paths,
    project_init,
    project_query,
    project_sync_modules,
    project_upsert_spec,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
SPEC_WAVE_SCRIPT = ROOT_DIR / "skills" / "parallel-execution" / "scripts" / "spec_wave.py"
_WT_PROMPT_RE = re.compile(r"Worktree isolado obrigatório: `([^`]+)`")
_GIT_ENV = {**os.environ, "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), env=_GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def _write_py_module(path: Path, line_count: int, *, role: str = "policy", label: str = "M") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = [f"# Role: {role}", f'"""Modulo {label}."""']
    body = [f"{label}_{idx} = {idx}" for idx in range(1, max(1, line_count - len(header)) + 1)]
    path.write_text("\n".join((header + body)[:line_count]) + "\n", encoding="utf-8")


def _modules_by_path(workspace: Path) -> dict[str, dict[str, Any]]:
    res = project_query(str(workspace), sql="SELECT path, role, line_count, summary FROM modules ORDER BY path")
    assert res["ok"] is True
    return {str(r["path"]): dict(r) for r in res["rows"]}


def _read_spec_wave_source() -> str:
    spec = importlib.util.find_spec(SPEC_WAVE_SCRIPT.stem)
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        return Path(spec.origin).read_text(encoding="utf-8")
    return SPEC_WAVE_SCRIPT.read_text(encoding="utf-8")


def _exec_spec_wave(
    args_dict: dict[str, Any], agent_handler: Callable[[str, dict[str, Any]], Any], *,
    call_tool_fn: Callable[[str, dict[str, Any]], Any] | None = None, workspaces: list[str] | None = None, include_file: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    assert SPEC_WAVE_SCRIPT.is_file(), f"Workflow ausente: {SPEC_WAVE_SCRIPT}"
    src = _read_spec_wave_source()
    lines = src.splitlines()
    assert len(lines) <= 300, f"spec_wave.py excedeu 300 linhas ({len(lines)})"
    assert any("# Role: controller" in ln for ln in lines[:5])
    assert validate_python_ast_guard("skills/parallel-execution/scripts/spec_wave.py", src) == []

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


def test_worktree_project_sync_modules_does_not_clobber_sibling_worktree_line_counts_or_summaries(
    fast_git_repo: Path, tmp_path: Path, isolated_plugin_data: Path
) -> None:
    """Sync em worktree B nao sobrescreve line_count/summary do worktree A; diff merge-base..HEAD continua sincronizado."""
    # Arrange: seed inicial em main com 2 modulos de 3 linhas e project.db inicializado.
    _write_py_module(fast_git_repo / "src" / "alpha.py", 3, label="ALPHA")
    _write_py_module(fast_git_repo / "src" / "beta.py", 3, label="BETA")
    assert project_init(str(fast_git_repo), name="wt-sync", source_roots=["src"])["ok"] is True
    assert project_sync_modules(str(fast_git_repo))["ok"] is True
    _git(fast_git_repo, "add", ".")
    _git(fast_git_repo, "commit", "-q", "-m", "seed alpha and beta")

    wt_a, wt_b = tmp_path / "wt_a", tmp_path / "wt_b"
    _git(fast_git_repo, "worktree", "add", "-q", "-b", "feat/spec-a", str(wt_a), "main")
    _git(fast_git_repo, "worktree", "add", "-q", "-b", "feat/spec-b", str(wt_b), "main")

    # Act 1: wt_a expande alpha (10L), cria new_a (5L) e sincroniza com summary explicito.
    _write_py_module(wt_a / "src" / "alpha.py", 10, label="ALPHA")
    _write_py_module(wt_a / "src" / "new_a.py", 5, label="NEW_A")
    res_a = project_sync_modules(str(wt_a), summaries={"src/alpha.py": "Alpha expandido em wt_a"})
    assert res_a["ok"] is True and res_a["incremental"] is True

    after_a = _modules_by_path(fast_git_repo)
    assert after_a["src/alpha.py"]["line_count"] == 10
    assert after_a["src/alpha.py"]["summary"] == "Alpha expandido em wt_a"
    assert after_a["src/new_a.py"]["line_count"] == 5

    # Act 2: wt_b (ainda com alpha=3L de main!) expande beta (8L), cria new_b (4L) e sincroniza.
    _write_py_module(wt_b / "src" / "beta.py", 8, label="BETA")
    _write_py_module(wt_b / "src" / "new_b.py", 4, label="NEW_B")
    res_b = project_sync_modules(str(wt_b), summaries={"src/beta.py": "Beta expandido em wt_b"})
    assert res_b["ok"] is True and res_b["incremental"] is True

    # Assert 2 (non-clobber): alpha e new_a de wt_a permanecem intactos no DB central.
    after_b = _modules_by_path(fast_git_repo)
    assert after_b["src/alpha.py"]["line_count"] == 10
    assert after_b["src/alpha.py"]["summary"] == "Alpha expandido em wt_a"
    assert after_b["src/new_a.py"]["line_count"] == 5
    assert after_b["src/beta.py"]["line_count"] == 8
    assert after_b["src/beta.py"]["summary"] == "Beta expandido em wt_b"
    assert after_b["src/new_b.py"]["line_count"] == 4

    # Act 3: apos git commit em wt_a (working tree limpo), diff merge-base..HEAD ainda reconhece alpha sem clobber em beta.
    _write_py_module(wt_a / "src" / "alpha.py", 12, label="ALPHA")
    _git(wt_a, "add", "src/alpha.py", "src/new_a.py")
    _git(wt_a, "commit", "-q", "-m", "commit spec-a changes")
    assert _git(wt_a, "status", "--porcelain") == ""

    res_a_committed = project_sync_modules(str(wt_a), summaries={"src/alpha.py": "Alpha commitado em wt_a"})
    assert res_a_committed["ok"] is True and res_a_committed["incremental"] is True

    after_commit = _modules_by_path(fast_git_repo)
    assert after_commit["src/alpha.py"]["line_count"] == 12
    assert after_commit["src/alpha.py"]["summary"] == "Alpha commitado em wt_a"
    assert after_commit["src/beta.py"]["line_count"] == 8
    assert after_commit["src/beta.py"]["summary"] == "Beta expandido em wt_b"
    assert after_commit["src/new_b.py"]["line_count"] == 4


def test_sync_modules_scoped_paths_preserves_existing_and_inserts_unregistered_modules(
    tmp_path: Path, isolated_plugin_data: Path
) -> None:
    """ProjectDbWriteAdapter.sync_modules com scoped_paths preserva existentes fora do escopo e insere modulos novos."""
    # Arrange
    assert project_init(str(tmp_path), name="scoped-sync")["ok"] is True
    writer = ProjectDbWriteAdapter(ProjectDbCoreAdapter())
    writer.sync_modules(
        tmp_path,
        [{"path": "src/alpha.py", "role": "policy", "line_count": 40, "summary": "Alpha preservado"},
         {"path": "src/beta.py", "role": "service", "line_count": 20, "summary": "Beta antigo"}],
        prune_missing=True,
    )

    # Act
    res = writer.sync_modules(
        tmp_path,
        [{"path": "src/alpha.py", "role": "policy", "line_count": 3, "summary": "Alpha regressivo"},
         {"path": "src/beta.py", "role": "service", "line_count": 35, "summary": "Beta atualizado"},
         {"path": "src/brand_new.py", "role": "adapter", "line_count": 12, "summary": "Modulo recem criado"}],
        summaries={"src/alpha.py": "Tentativa de overwrite", "src/beta.py": "Beta atualizado"},
        prune_missing=False,
        scoped_paths={"src/beta.py"},
    )

    # Assert
    assert res["ok"] is True and res["incremental"] is True
    mods = _modules_by_path(tmp_path)
    assert mods["src/alpha.py"]["line_count"] == 40
    assert mods["src/alpha.py"]["summary"] == "Alpha preservado"
    assert mods["src/beta.py"]["line_count"] == 35
    assert mods["src/beta.py"]["summary"] == "Beta atualizado"
    assert mods["src/brand_new.py"]["line_count"] == 12
    assert mods["src/brand_new.py"]["role"] == "adapter"
    assert mods["src/brand_new.py"]["summary"] == "Modulo recem criado"


def test_spec_wave_runs_without_call_tool_using_local_suite_services_e2e(
    fast_git_repo: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """spec_wave.py roda sem call_tool e sem __file__, consulta project.db local, provisiona worktrees reais e falha fechado."""
    # Arrange: confirma contrato de workflow top-level await e registra referencia AST para spec_wave.py.
    with monkeypatch.context() as mp:
        mp.syspath_prepend(str(SPEC_WAVE_SCRIPT.parent))
        with pytest.raises(SyntaxError):
            importlib.import_module("spec_wave")
    monkeypatch.setenv("SUITE_PLUGIN_ROOT", str(ROOT_DIR))
    assert project_init(str(fast_git_repo), name="wave-local")["ok"] is True
    assert project_upsert_spec(str(fast_git_repo), spec_id="spec-0", title="Base", scope_kind="foundation_scope", status="completed")["ok"] is True
    assert project_upsert_spec(str(fast_git_repo), spec_id="spec-1", title="Spec 1", scope_kind="foundation_scope", status="active", depends_on_specs=["spec-0"])["ok"] is True
    assert project_upsert_spec(str(fast_git_repo), spec_id="spec-2", title="Spec 2", scope_kind="foundation_scope", status="active")["ok"] is True

    seen_wt: dict[str, Path] = {}

    def _ok_handler(prompt: str, kw: dict[str, Any]) -> dict[str, Any]:
        assert kw["role"] == "orchestrator" and kw["type_name"] == "orchestrator"
        sid = "spec-1" if "`spec-1`" in prompt else "spec-2"
        match = _WT_PROMPT_RE.search(prompt)
        assert match is not None, f"worktree_path ausente no prompt: {prompt}"
        wt_path = Path(match.group(1))
        assert wt_path.is_dir() and (wt_path / ".git").exists()
        assert wt_path.resolve() != fast_git_repo.resolve()
        seen_wt[sid] = wt_path
        return {"status": "completed", "spec_id": sid, "branch": f"feat/{sid}", "worktree_path": str(wt_path), "commit_sha": "abc1234", "verified_ok": True, "reviews_approved": True, "summary": f"{sid} concluida"}

    wave_args = {
        "workspace": str(fast_git_repo), "max_parallel_specs": 2, "auto_worktree": True, "check_db_deps": True,
        "specs": [{"spec_id": "spec-1", "prompt": "Executar spec-1", "target_globs": ["src/s1/**"]},
                  {"spec_id": "spec-2", "prompt": "Executar spec-2", "target_globs": ["src/s2/**"]}],
    }

    # Act & Assert 1: fluxo feliz completo sem call_tool e sem __file__.
    ns, calls, _ = _exec_spec_wave(wave_args, _ok_handler, call_tool_fn=None, include_file=False)
    res = ns["result"]
    assert len(calls) == 2
    assert set(seen_wt.keys()) == {"spec-1", "spec-2"}
    assert res["failed"] == []
    assert res["ready_for_integration"] is True
    assert res["merge_branches"] == ["feat/spec-1", "feat/spec-2"]
    assert all(Path(item["worktree_path"]).is_dir() for item in res["completed"])

    # Act & Assert 2: dependencia pendente 'spec-missing' no DB bloqueia fail-closed antes de chamar agent().
    assert project_upsert_spec(str(fast_git_repo), spec_id="spec-missing", title="Pendente", scope_kind="foundation_scope", status="active")["ok"] is True
    assert project_upsert_spec(str(fast_git_repo), spec_id="spec-1", title="Spec 1", scope_kind="foundation_scope", status="active", depends_on_specs=["spec-0", "spec-missing"])["ok"] is True
    invoked_blocked: list[str] = []
    with pytest.raises(ValueError, match="spec-missing"):
        _exec_spec_wave(wave_args, lambda p, kw: invoked_blocked.append(p) or _ok_handler(p, kw), call_tool_fn=None, include_file=False)
    assert invoked_blocked == []

    # Act & Assert 3: workspace inexistente com check_db_deps=True sem call_tool falha fechado (RuntimeError).
    invoked_missing_ws: list[str] = []
    with pytest.raises(RuntimeError):
        _exec_spec_wave(
            {"workspace": "/nonexistent_spec_wave_dir_xyz", "auto_worktree": True, "check_db_deps": True, "specs": [{"spec_id": "spec-1"}]},
            lambda p, kw: invoked_missing_ws.append(p) or _ok_handler(p, kw), call_tool_fn=None, include_file=False,
        )
    assert invoked_missing_ws == []
    assert len(SPEC_WAVE_SCRIPT.read_text(encoding="utf-8").splitlines()) <= 300


def test_spec_wave_supports_preprovisioned_worktree_path_and_rejects_invalid_one(
    fast_git_repo: Path, tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """worktree_path pre-provisionado valido (inclusive com espaco) e reutilizado; invalidos isolam falha sem chamar agent()."""
    # Arrange: diretorio valido contendo espaco (ord(' ') == 32) valida fronteira estrita ord(ch) < 32 em _has_ctrl.
    monkeypatch.setenv("SUITE_PLUGIN_ROOT", str(ROOT_DIR))
    pre_wt = tmp_path / "preprovisioned wt spec1"
    pre_wt.mkdir(parents=True, exist_ok=True)

    def _ok_agent(prompt: str, kw: dict[str, Any]) -> dict[str, Any]:
        assert kw["role"] == "orchestrator"
        return {"status": "completed", "spec_id": "spec-pre", "branch": "feat/spec-pre", "worktree_path": str(pre_wt), "commit_sha": "beef123", "verified_ok": True, "reviews_approved": True, "summary": "reutilizado"}

    # Act & Assert 1: worktree_path valido pre-provisionado com espaco reutilizado sem criar novo worktree.
    ns_ok, calls_ok, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "auto_worktree": True, "check_db_deps": False, "specs": [{"spec_id": "spec-pre", "prompt": "Usar worktree pronto", "worktree_path": str(pre_wt)}]},
        _ok_agent, call_tool_fn=None, include_file=False,
    )
    res_ok = ns_ok["result"]
    assert len(calls_ok) == 1
    assert str(pre_wt) in calls_ok[0]["prompt"]
    assert res_ok["ready_for_integration"] is True
    assert res_ok["failed"] == []
    assert res_ok["completed"][0]["worktree_path"] == str(pre_wt)
    assert not list(isolated_plugin_data.rglob("worktrees"))
    assert ns_ok["_has_ctrl"]("path with space") is False
    assert ns_ok["_has_ctrl"]("ctrl\x1fchar") is True
    assert ns_ok["_has_ctrl"]("del\x7fchar") is True

    # Act & Assert 2: cada ramo de validacao (inexistente, controle em path existente, espaco em branco) falha fechado sem chamar agent().
    bad_calls: list[str] = []
    ns_bad, calls_bad, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "max_parallel_specs": 3, "auto_worktree": True, "check_db_deps": False,
         "specs": [{"spec_id": "spec-nonexistent", "worktree_path": str(tmp_path / "does_not_exist_wt")},
                   {"spec_id": "spec-ctrl", "worktree_path": f"{pre_wt}\n"},
                   {"spec_id": "spec-blank", "worktree_path": "   "}]},
        lambda p, kw: bad_calls.append(p) or _ok_agent(p, kw), call_tool_fn=None, include_file=False,
    )
    res_bad = ns_bad["result"]
    assert calls_bad == [] and bad_calls == []
    assert res_bad["completed"] == []
    assert res_bad["ready_for_integration"] is False
    failed_by_id = {item["spec_id"]: item["error"] for item in res_bad["failed"]}
    assert list(failed_by_id.keys()) == ["spec-nonexistent", "spec-ctrl", "spec-blank"]
    assert "inexistente" in failed_by_id["spec-nonexistent"]
    assert "ValueError" in failed_by_id["spec-ctrl"] and "inválido" in failed_by_id["spec-ctrl"]
    assert "ValueError" in failed_by_id["spec-blank"] and "inválido" in failed_by_id["spec-blank"]

    # Act & Assert 3: worktree_path nao-string (int) produz ValueError explicito (nao AttributeError).
    ns_int, calls_int, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "max_parallel_specs": 1, "auto_worktree": True, "check_db_deps": False,
         "specs": [{"spec_id": "spec-int", "worktree_path": 123}]},
        lambda p, kw: bad_calls.append(p) or _ok_agent(p, kw), call_tool_fn=None, include_file=False,
    )
    assert calls_int == [] and bad_calls == []
    assert len(ns_int["result"]["failed"]) == 1
    assert "ValueError" in ns_int["result"]["failed"][0]["error"]
    assert "inválido" in ns_int["result"]["failed"][0]["error"]


def test_spec_wave_local_call_tool_limit_fallback_and_unknown_tool(
    fast_git_repo: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_local_call_tool respeita limit explicito, usa fallback 200 quando omitido e falha fechado para tool desconhecida."""
    # Arrange
    monkeypatch.setenv("SUITE_PLUGIN_ROOT", str(ROOT_DIR))
    assert project_init(str(fast_git_repo), name="local-tool-test")["ok"] is True
    assert project_upsert_spec(str(fast_git_repo), spec_id="spec-a", title="A", scope_kind="foundation_scope", status="active")["ok"] is True
    assert project_upsert_spec(str(fast_git_repo), spec_id="spec-b", title="B", scope_kind="foundation_scope", status="active")["ok"] is True

    ns, _, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "auto_worktree": False, "check_db_deps": False, "specs": [{"spec_id": "spec-a"}]},
        lambda _p, _kw: {"status": "completed", "spec_id": "spec-a", "branch": "feat/spec-a", "worktree_path": str(fast_git_repo), "commit_sha": "abc", "verified_ok": True, "reviews_approved": True, "summary": "ok"},
        call_tool_fn=None,
        include_file=False,
    )
    local_call_tool = ns["_local_call_tool"]

    # Act & Assert 1: limit omitido usa default exato 200 (retorna todas as 2 specs sem truncar).
    res_default = local_call_tool("project_query", {"workspace": str(fast_git_repo), "sql": "SELECT id FROM specs ORDER BY id"})
    assert res_default["ok"] is True
    assert [r["id"] for r in res_default["rows"]] == ["spec-a", "spec-b"]
    assert res_default["truncated"] is False
    seen_limits: list[Any] = []
    with monkeypatch.context() as mp:
        mp.setattr(project_db_service, "project_query", lambda ws, *, sql="", limit=200, **_kw: seen_limits.append(limit) or {"ok": True, "rows": []})
        local_call_tool("project_query", {"workspace": str(fast_git_repo), "sql": "SELECT 1"})
    assert seen_limits == [200]

    # Act & Assert 2: limit=1 e limit=0 explicitos sao repassados (limit=0 nao e engolido para 200; bool e rejeitado).
    res_limited = local_call_tool("project_query", {"workspace": str(fast_git_repo), "sql": "SELECT id FROM specs ORDER BY id", "limit": 1})
    assert res_limited["ok"] is True
    assert [r["id"] for r in res_limited["rows"]] == ["spec-a"]
    assert res_limited["truncated"] is True

    res_zero = local_call_tool("project_query", {"workspace": str(fast_git_repo), "sql": "SELECT id FROM specs ORDER BY id", "limit": 0})
    assert res_zero["ok"] is True
    assert [r["id"] for r in res_zero["rows"]] == ["spec-a"]
    assert res_zero["truncated"] is True

    for bad_bool in (False, True):
        with pytest.raises(ValueError, match="limit inválido"):
            local_call_tool("project_query", {"workspace": str(fast_git_repo), "sql": "SELECT 1", "limit": bad_bool})

    # Act & Assert 3: tool desconhecida falha fechado com RuntimeError.
    with pytest.raises(RuntimeError, match="não suportada"):
        local_call_tool("nonexistent_tool_xyz", {"workspace": str(fast_git_repo)})


def test_spec_wave_preprovisioned_with_auto_worktree_false_and_uniqueness_guards(
    fast_git_repo: Path, tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """auto_worktree=False respeita worktree_path pre-provisionado; relativo, alias de workspace e duplicados sao rejeitados."""
    monkeypatch.setenv("SUITE_PLUGIN_ROOT", str(ROOT_DIR))
    pre_wt = tmp_path / "wt_manual_1"
    pre_wt.mkdir(parents=True, exist_ok=True)

    def _ok_agent(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        sid = "spec-1" if "`spec-1`" in prompt else "spec-2"
        return {"status": "completed", "spec_id": sid, "branch": f"feat/{sid}", "worktree_path": str(pre_wt), "commit_sha": "abc", "verified_ok": True, "reviews_approved": True, "summary": "ok"}

    # 1) auto_worktree=False + worktree_path pre-provisionado usa pre_wt (nao sobrescreve com _workspace).
    ns_ok, calls_ok, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "auto_worktree": False, "check_db_deps": False,
         "specs": [{"spec_id": "spec-1", "worktree_path": str(pre_wt)}]},
        _ok_agent, call_tool_fn=None, include_file=False,
    )
    assert len(calls_ok) == 1 and str(pre_wt) in calls_ok[0]["prompt"]
    assert ns_ok["result"]["ready_for_integration"] is True
    assert ns_ok["result"]["completed"][0]["worktree_path"] == str(pre_wt)

    # 2) auto_worktree=False rejeita caminho relativo e alias igual ao workspace principal.
    ns_bad, calls_bad, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "max_parallel_specs": 2, "auto_worktree": False, "check_db_deps": False,
         "specs": [{"spec_id": "spec-rel", "worktree_path": "rel/wt"},
                   {"spec_id": "spec-main-alias", "worktree_path": str(fast_git_repo / ".")}]},
        _ok_agent, call_tool_fn=None, include_file=False,
    )
    assert calls_bad == [] and ns_bad["result"]["ready_for_integration"] is False
    bad_errs = {f["spec_id"]: f["error"] for f in ns_bad["result"]["failed"]}
    assert "ValueError" in bad_errs["spec-rel"] and "absoluto" in bad_errs["spec-rel"]
    assert "ValueError" in bad_errs["spec-main-alias"] and "não-isolado/duplicado" in bad_errs["spec-main-alias"]

    # 3) auto_worktree=False rejeita worktree_path duplicado entre 2 specs via alias para o mesmo diretorio.
    ns_dup, calls_dup, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "max_parallel_specs": 2, "auto_worktree": False, "check_db_deps": False,
         "specs": [{"spec_id": "spec-1", "worktree_path": str(pre_wt)},
                   {"spec_id": "spec-2", "worktree_path": str(pre_wt / ".")}]},
        _ok_agent, call_tool_fn=None, include_file=False,
    )
    assert len(calls_dup) == 1 and [c["spec_id"] for c in ns_dup["result"]["completed"]] == ["spec-1"]
    assert [f["spec_id"] for f in ns_dup["result"]["failed"]] == ["spec-2"]
    assert "ValueError" in ns_dup["result"]["failed"][0]["error"] and "não-isolado/duplicado" in ns_dup["result"]["failed"][0]["error"]
    assert ns_dup["result"]["ready_for_integration"] is False

    # 4) auto_worktree=True com worktree_ensure retornando workspace principal ou duplicado falha fechado em _failed.
    def _bad_wt_tool(tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        assert tool_name == "workspace_checkpoint"
        wt = str(fast_git_repo) if payload["session_id"] == "spec-main" else "/wt/shared-dup"
        return {"ok": True, "detached": False, "worktree_path": wt, "branch": payload["branch"]}

    ns_wt, calls_wt, _ = _exec_spec_wave(
        {"workspace": str(fast_git_repo), "max_parallel_specs": 3, "auto_worktree": True, "check_db_deps": False,
         "specs": [{"spec_id": "spec-1"}, {"spec_id": "spec-2"}, {"spec_id": "spec-main"}]},
        _ok_agent, call_tool_fn=_bad_wt_tool, include_file=False,
    )
    assert len(calls_wt) == 1 and [c["spec_id"] for c in ns_wt["result"]["completed"]] == ["spec-1"]
    wt_errs = {f["spec_id"]: f["error"] for f in ns_wt["result"]["failed"]}
    assert set(wt_errs.keys()) == {"spec-2", "spec-main"}
    assert all("RuntimeError" in err and "não-isolado/duplicado" in err for err in wt_errs.values())


def test_collect_worktree_changed_paths_returns_none_on_git_error_or_oserror(
    tmp_path: Path, isolated_plugin_data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_collect_worktree_changed_paths retorna None e registra diagnostico em HEAD ausente, merge-base/SHA invalido, diff ou OSError."""
    log_file = isolated_plugin_data / "logs" / "updater.log"

    # 1) read_git_head_sha retorna "" -> None + log.
    monkeypatch.setattr(project_db_service, "read_git_head_sha", lambda _root: "")
    assert _collect_worktree_changed_paths(str(tmp_path)) is None
    assert "[project_sync_modules]" in log_file.read_text(encoding="utf-8") and "HEAD principal" in log_file.read_text(encoding="utf-8")

    # 2) merge-base retorna returncode=1 -> None + log.
    monkeypatch.setattr(project_db_service, "read_git_head_sha", lambda _root: "a" * 40)
    monkeypatch.setattr(
        project_db_service, "run_silent",
        lambda cmd, timeout=10.0: subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="fatal: no merge base"),
    )
    assert _collect_worktree_changed_paths(str(tmp_path)) is None
    assert "fatal: no merge base" in log_file.read_text(encoding="utf-8")

    # 3) merge-base retorna SHA invalido (len != 40 [<40 ou >40] ou nao-hex) -> None + log.
    for bad_sha in ("a" * 39, "a" * 41, "g" * 40):
        monkeypatch.setattr(
            project_db_service, "run_silent",
            lambda cmd, timeout=10.0, s=bad_sha: subprocess.CompletedProcess(args=cmd, returncode=0, stdout=f"{s}\n", stderr=""),
        )
        assert _collect_worktree_changed_paths(str(tmp_path)) is None
        assert bad_sha in log_file.read_text(encoding="utf-8")

    # 4) diff <mb>..HEAD falha com returncode=1 -> None + log.
    mb_valid = "b" * 40
    def _fail_diff_mb(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
        if "merge-base" in cmd:
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=f"{mb_valid}\n", stderr="")
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="fatal: bad diff mb")

    monkeypatch.setattr(project_db_service, "run_silent", _fail_diff_mb)
    assert _collect_worktree_changed_paths(str(tmp_path)) is None
    assert "fatal: bad diff mb" in log_file.read_text(encoding="utf-8")

    # 5) subprocess lanca OSError -> None + log.
    def _raise_oserror(cmd: list[str], timeout: float = 10.0) -> Any:
        raise OSError("git executable unavailable")

    monkeypatch.setattr(project_db_service, "run_silent", _raise_oserror)
    assert _collect_worktree_changed_paths(str(tmp_path)) is None
    assert "git executable unavailable" in log_file.read_text(encoding="utf-8")


def test_spec_wave_query_db_rows_rejects_partial_failure_payloads(tmp_path: Path) -> None:
    """_query_db_rows falha fechado se ok!=True mesmo com rows=[] ou se rows nao for lista mesmo com ok=True."""
    base_args = {"workspace": str(tmp_path), "auto_worktree": False, "check_db_deps": True, "specs": [{"spec_id": "spec-1"}]}
    for bad_payload in ({"ok": False, "rows": [], "error": "db locked"}, {"ok": True, "rows": "not-a-list"}):
        invoked: list[str] = []
        with pytest.raises(RuntimeError, match=r"project_query \(specs\) falhou"):
            _exec_spec_wave(
                base_args,
                lambda p, _kw: invoked.append(p) or {},
                call_tool_fn=lambda _name, _payload, resp=bad_payload: resp,
                include_file=False,
            )
        assert invoked == []

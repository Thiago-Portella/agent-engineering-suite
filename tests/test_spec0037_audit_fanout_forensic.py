# Role: adapter
"""Testes TDD da Spec 0037 (c0037-02): checklist forense, schema opcional e resumo em audit_fanout.py."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import inspect
import json
from pathlib import Path
from typing import Any, Callable

import pytest

from suite.policies.python_ast_guard import validate_python_ast_guard

ROOT_DIR = Path(__file__).resolve().parent.parent
AUDIT_FANOUT_SCRIPT = ROOT_DIR / "skills" / "context-discovery" / "scripts" / "audit_fanout.py"
OPTIONAL_FIELDS = ("category", "symbol", "evidence", "recommendation")


def _resolve_script_source(script_path: Path) -> str:
    spec = importlib.util.find_spec(script_path.stem)
    if spec is not None and spec.origin and Path(spec.origin).is_file():
        return Path(spec.origin).read_text(encoding="utf-8")
    return script_path.read_text(encoding="utf-8")


def _exec_audit_fanout(
    args_dict: dict[str, Any],
    agent_handler: Callable[[str, dict[str, Any]], Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str], list[str]]:
    src = _resolve_script_source(AUDIT_FANOUT_SCRIPT)
    calls: list[dict[str, Any]] = []
    printed: list[str] = []
    logs: list[str] = []

    def fake_phase(name: str) -> None:
        assert isinstance(name, str) and name.strip()

    async def fake_parallel(items: list[Any], fn: Callable[[Any], Any]) -> list[Any]:
        return list(await asyncio.gather(*(fn(item) for item in items)))

    async def fake_agent(
        prompt: str | None = None,
        schema: dict[str, Any] | None = None,
        role: str | None = None,
        type_name: str = "self",
        workspace: str = "inherit",
        model: str | None = None,
    ) -> Any:
        kw = {
            "schema": schema,
            "role": role,
            "type_name": type_name,
            "workspace": workspace,
            "model": model,
        }
        calls.append({"prompt": prompt or "", **kw})
        out = agent_handler(prompt or "", kw)
        return await out if inspect.isawaitable(out) else out

    code = compile(src, str(AUDIT_FANOUT_SCRIPT), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ns: dict[str, Any] = {
        "__name__": "__workflow__",
        "__file__": str(AUDIT_FANOUT_SCRIPT),
        "agent": fake_agent,
        "parallel": fake_parallel,
        "phase": fake_phase,
        "log": lambda *p: logs.append(" ".join(str(x) for x in p)),
        "print": lambda *p: printed.append(" ".join(str(x) for x in p)),
        "args": args_dict,
        "WORKSPACES": ["/ws"],
    }
    maybe_coro = eval(code, ns)
    if inspect.iscoroutine(maybe_coro):
        asyncio.run(maybe_coro)
    return ns, calls, printed, logs


def test_audit_fanout_checklist_str_and_list_injected_in_all_partitions() -> None:
    partitions = ["src/a.py", {"name": "ui", "path": "src/ui.py"}, "src/c.py"]
    clean_handler = lambda _p, _kw: {"has_findings": False, "findings": []}

    ns_str, calls_str, _, _ = _exec_audit_fanout(
        {
            "workspace": "/ws",
            "goal": "Auditoria forense",
            "partitions": partitions,
            "checklist": "  Verificar clamp NaN com isfinite  ",
        },
        clean_handler,
    )
    assert len(calls_str) == 3
    for call in calls_str:
        prompt = call["prompt"]
        assert "Checklist obrigatório de auditoria:\n- Verificar clamp NaN com isfinite\n" in prompt
        assert "  Verificar clamp NaN" not in prompt
    assert ns_str["result"]["clean_partitions"] == 3
    assert ns_str["result"]["failed_partitions"] == 0

    checklist_items = ["  Checar foco real FindFocus  ", "Checar normalizacao NFD"]
    ns_list, calls_list, _, _ = _exec_audit_fanout(
        {
            "workspace": "/ws",
            "goal": "Auditoria forense lista",
            "partitions": partitions,
            "checklist": checklist_items,
        },
        clean_handler,
    )
    assert len(calls_list) == 3
    expected_block = (
        "Checklist obrigatório de auditoria:\n"
        "- Checar foco real FindFocus\n"
        "- Checar normalizacao NFD\n"
    )
    for call in calls_list:
        assert expected_block in call["prompt"]
    assert ns_list["result"]["partitions_audited"] == 3
    assert ns_list["result"]["clean_partitions"] == 3
    assert ns_list["result"]["failed_partitions"] == 0


@pytest.mark.parametrize(
    "bad_checklist",
    [
        123,
        {"a": 1},
        ["ok", 42],
        True,
        False,
        "",
        "   ",
        [],
        ["ok", ""],
        ["ok", "   "],
        [None],
        ("ok",),
    ],
)
def test_audit_fanout_rejects_invalid_checklist_fail_closed(bad_checklist: Any) -> None:
    called = False

    def _never_called(_p: str, _kw: dict[str, Any]) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"has_findings": False, "findings": []}

    with pytest.raises(ValueError, match="checklist"):
        _exec_audit_fanout(
            {
                "workspace": "/ws",
                "goal": "Auditar",
                "partitions": ["src/a.py"],
                "checklist": bad_checklist,
            },
            _never_called,
        )
    assert called is False


def test_audit_fanout_schema_optional_fields_preservation_and_clean_omission() -> None:
    raw_full = {
        "file": "src/calc.py",
        "line": 42,
        "severity": "high",
        "message": "Clamp silencioso de NaN",
        "category": "  nan-clamp  ",
        "symbol": " clamp_score ",
        "evidence": " max(0.0, val) ",
        "recommendation": " Validar math.isfinite(val) ",
    }
    raw_full_snapshot = dict(raw_full)

    def _handler(prompt: str, kw: dict[str, Any]) -> dict[str, Any]:
        schema = kw["schema"]
        assert isinstance(schema, dict)
        items_schema = schema["properties"]["findings"]["items"]
        for field in OPTIONAL_FIELDS:
            assert items_schema["properties"][field] == {"type": "string"}
            assert field not in items_schema["required"]
        assert items_schema["required"] == ["message"]

        if "src/full.py" in prompt:
            return {"has_findings": True, "findings": [raw_full]}
        if "src/minimal.py" in prompt:
            return {
                "has_findings": True,
                "findings": [{"file": "src/minimal.py", "severity": "low", "message": "Sem opcionais"}],
            }
        if "src/sparse.py" in prompt:
            return {
                "has_findings": True,
                "findings": [
                    {
                        "file": "src/sparse.py",
                        "message": "Opcionais parciais",
                        "category": "",
                        "symbol": "   ",
                        "evidence": None,
                        "recommendation": "Usar foco real",
                    },
                    {
                        "file": "src/sparse.py",
                        "message": "Tipo nao string descartado",
                        "category": 999,
                        "symbol": ["bad"],
                        "evidence": "linha 10",
                    },
                ],
            }
        return {"has_findings": True, "findings": ["item-nao-objeto"]}

    ns, _, printed, logs = _exec_audit_fanout(
        {
            "workspace": "/ws",
            "goal": "Checar schema",
            "partitions": ["src/full.py", "src/minimal.py", "src/sparse.py", "src/bad_item.py"],
        },
        _handler,
    )
    assert raw_full == raw_full_snapshot
    res = ns["result"]
    assert res["partitions_audited"] == 4
    assert res["clean_partitions"] == 0
    assert res["failed_partitions"] == 1
    assert len(res["errors"]) == 1 and res["errors"][0]["partition"] == "src/bad_item.py"
    assert "TypeError" in res["errors"][0]["error"]
    assert any("src/bad_item.py" in entry for entry in logs)

    assert res["findings"] == [
        {
            "file": "src/calc.py",
            "line": 42,
            "severity": "high",
            "message": "Clamp silencioso de NaN",
            "category": "nan-clamp",
            "symbol": "clamp_score",
            "evidence": "max(0.0, val)",
            "recommendation": "Validar math.isfinite(val)",
        },
        {
            "file": "src/minimal.py",
            "severity": "low",
            "message": "Sem opcionais",
        },
        {
            "file": "src/sparse.py",
            "message": "Opcionais parciais",
            "recommendation": "Usar foco real",
        },
        {
            "file": "src/sparse.py",
            "message": "Tipo nao string descartado",
            "evidence": "linha 10",
        },
    ]
    for field in OPTIONAL_FIELDS:
        assert field not in res["findings"][1]
    assert json.loads(printed[-1]) == res


def test_audit_fanout_clean_and_failed_partitions_exact_counts() -> None:
    partitions = [
        "src/clean_1.py",
        "src/findings_multi.py",
        "src/err_runtime.py",
        "src/clean_2.py",
        "src/findings_one.py",
        "src/err_contradict.py",
    ]

    def _handler(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        if "src/err_runtime.py" in prompt:
            raise RuntimeError("timeout simulado")
        if "src/err_contradict.py" in prompt:
            return {"has_findings": True, "findings": []}
        if "src/findings_multi.py" in prompt:
            return {
                "has_findings": True,
                "findings": [
                    {"file": "src/findings_multi.py", "message": "bug 1", "category": "ui"},
                    {"file": "src/findings_multi.py", "message": "bug 2", "symbol": "on_key"},
                ],
            }
        if "src/findings_one.py" in prompt:
            return {
                "has_findings": True,
                "findings": [{"file": "src/findings_one.py", "message": "bug 3"}],
            }
        return {"has_findings": False, "findings": []}

    ns, calls, printed, _ = _exec_audit_fanout(
        {"workspace": "/ws", "goal": "Mix de particoes", "partitions": partitions},
        _handler,
    )
    assert len(calls) == 6
    res = ns["result"]
    assert res["partitions_audited"] == 6
    assert res["clean_partitions"] == 2
    assert res["failed_partitions"] == 2
    assert len(res["findings"]) == 3
    assert len(res["errors"]) == 2
    assert {err["partition"] for err in res["errors"]} == {"src/err_runtime.py", "src/err_contradict.py"}
    parsed = json.loads(printed[-1])
    assert parsed["clean_partitions"] == 2
    assert parsed["failed_partitions"] == 2
    assert parsed["partitions_audited"] == 6

    ns_empty, calls_empty, _, _ = _exec_audit_fanout(
        {"workspace": "/ws", "goal": "Vazio", "partitions": []},
        _handler,
    )
    assert calls_empty == []
    assert ns_empty["result"]["partitions_audited"] == 0
    assert ns_empty["result"]["clean_partitions"] == 0
    assert ns_empty["result"]["failed_partitions"] == 0
    assert ns_empty["result"]["findings"] == []
    assert ns_empty["result"]["errors"] == []


def test_audit_fanout_backward_compatibility_without_checklist_and_u7_gates() -> None:
    src = AUDIT_FANOUT_SCRIPT.read_text(encoding="utf-8")
    lines = src.splitlines()
    assert len(lines) <= 350
    assert any("# Role: controller" in ln for ln in lines[:5])
    assert validate_python_ast_guard("skills/context-discovery/scripts/audit_fanout.py", src) == []

    def _legacy_handler(prompt: str, _kw: dict[str, Any]) -> dict[str, Any]:
        if "src/legacy_bug.py" in prompt:
            return {"has_findings": True, "findings": [{"file": "src/legacy_bug.py", "message": "achado legado"}]}
        return {"has_findings": False, "findings": []}

    for extra_args in ({}, {"checklist": None}):
        ns, calls, printed, _ = _exec_audit_fanout(
            {
                "workspace": "/ws",
                "goal": "Auditoria legada",
                "partitions": ["src/legacy_ok.py", "src/legacy_bug.py"],
                **extra_args,
            },
            _legacy_handler,
        )
        assert len(calls) == 2
        assert all(c["model"] == "flash" for c in calls)
        assert all("Checklist obrigatório de auditoria:" not in c["prompt"] for c in calls)
        res = ns["result"]
        assert "status" not in res
        assert res == {
            "workspace": "/ws",
            "model": "flash",
            "max_concurrency": 8,
            "partitions_audited": 2,
            "clean_partitions": 1,
            "failed_partitions": 0,
            "findings": [{"file": "src/legacy_bug.py", "message": "achado legado"}],
            "errors": [],
        }
        assert json.loads(printed[-1]) == res

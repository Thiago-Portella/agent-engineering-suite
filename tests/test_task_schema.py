# Role: adapter
"""Testes determinísticos e de propriedades para validação do Schema v2 de subtarefas."""

from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.policies.task_schema_policy import (
    validate_context_entry,
    validate_subtask_schema_v2,
    validate_subtasks_schema_v2,
)


def _valid_subtask(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "01",
        "title": "Criar política",
        "status": "pending",
        "depends_on": [],
        "files": ["src/suite/policies/task_schema_policy.py"],
        "parallel": True,
        "suggested_agent": "coder",
        "agent_id": None,
        "context_files": [
            {"path": "docs/ARCHITECTURE.md", "lines": "10-40", "reason": "Mapa de papéis"},
        ],
        "reference_files": [
            {"path": "specs/0007-behaviour.md", "lines": "42", "reason": "Cenário principal"},
        ],
    }
    base.update(overrides)
    return base


def test_validate_context_entry_valid_single_line_range_and_posix_normalization() -> None:
    entry_single, err_single = validate_context_entry(
        {"path": ".\\docs\\ARCHITECTURE.md", "lines": "42", "reason": "Contrato"},
        "context_files",
        0,
    )
    assert err_single is None
    assert entry_single == {
        "path": "docs/ARCHITECTURE.md",
        "lines": "42",
        "reason": "Contrato",
    }

    entry_range, err_range = validate_context_entry(
        {"path": "./src\\suite\\policies\\a.py", "lines": "1-1", "reason": "Fronteira igual"},
        "reference_files",
        1,
    )
    assert err_range is None
    assert entry_range == {
        "path": "src/suite/policies/a.py",
        "lines": "1-1",
        "reason": "Fronteira igual",
    }

    entry_span, err_span = validate_context_entry(
        {"path": "docs/ARCHITECTURE.md", "lines": "10-40", "reason": "Intervalo válido"},
        "context_files",
        2,
    )
    assert err_span is None
    assert entry_span == {
        "path": "docs/ARCHITECTURE.md",
        "lines": "10-40",
        "reason": "Intervalo válido",
    }


@pytest.mark.parametrize(
    "bad_entry",
    [
        "docs/ARCHITECTURE.md",
        123,
        None,
        {},
        {"path": "", "lines": "10", "reason": "ok"},
        {"path": "   ", "lines": "10", "reason": "ok"},
        {"path": "../segredo.md", "lines": "10", "reason": "ok"},
        {"path": "docs/../../segredo.md", "lines": "10", "reason": "ok"},
        {"path": "/etc/passwd", "lines": "10", "reason": "ok"},
        {"path": "\\Windows\\System32\\cmd.exe", "lines": "10", "reason": "ok"},
        {"path": "C:\\temp\\segredo.md", "lines": "10", "reason": "ok"},
        {"path": "D:/segredo.md", "lines": "10", "reason": "ok"},
        {"path": ".", "lines": "10", "reason": "ok"},
        {"path": "./", "lines": "10", "reason": "ok"},
        {"path": "docs/a.md", "lines": "", "reason": "ok"},
        {"path": "docs/a.md", "lines": "0", "reason": "ok"},
        {"path": "docs/a.md", "lines": "0-10", "reason": "ok"},
        {"path": "docs/a.md", "lines": "10-5", "reason": "ok"},
        {"path": "docs/a.md", "lines": "abc", "reason": "ok"},
        {"path": "docs/a.md", "lines": "-1-10", "reason": "ok"},
        {"path": "docs/a.md", "lines": "10-20-30", "reason": "ok"},
        {"path": "docs/a.md", "lines": "10", "reason": ""},
        {"path": "docs/a.md", "lines": "10", "reason": "   "},
        {"path": "docs/a.md", "lines": 10, "reason": "ok"},
    ],
)
def test_validate_context_entry_rejects_invalid_shapes_paths_lines_and_reasons(bad_entry: Any) -> None:
    normalized, error = validate_context_entry(bad_entry, "context_files", 0)
    assert normalized is None
    assert isinstance(error, str) and len(error) > 0


@pytest.mark.parametrize("bad_agent", [None, "", "   ", 42, ["coder"]])
def test_validate_subtask_schema_v2_rejects_invalid_suggested_agent(bad_agent: Any) -> None:
    sub = _valid_subtask(suggested_agent=bad_agent)
    res = validate_subtask_schema_v2(sub)
    assert res["ok"] is False
    assert len(res["errors"]) >= 1
    assert any("suggested_agent" in err for err in res["errors"])


def test_validate_subtask_schema_v2_rejects_missing_suggested_agent_and_legacy_lists() -> None:
    missing = _valid_subtask()
    missing.pop("suggested_agent")
    res_missing = validate_subtask_schema_v2(missing)
    assert res_missing["ok"] is False
    assert any("suggested_agent" in err for err in res_missing["errors"])

    legacy_ctx = _valid_subtask(context_files=["docs/ARCHITECTURE.md"])
    res_ctx = validate_subtask_schema_v2(legacy_ctx)
    assert res_ctx["ok"] is False
    assert any("context_files" in err for err in res_ctx["errors"])

    legacy_ref = _valid_subtask(reference_files=["specs/0007-behaviour.md"])
    res_ref = validate_subtask_schema_v2(legacy_ref)
    assert res_ref["ok"] is False
    assert any("reference_files" in err for err in res_ref["errors"])

    non_list_ctx = _valid_subtask(context_files="docs/ARCHITECTURE.md")
    res_non_list = validate_subtask_schema_v2(non_list_ctx)
    assert res_non_list["ok"] is False
    assert any("context_files" in err for err in res_non_list["errors"])


def test_validate_subtask_schema_v2_defaults_empty_lists_and_agent_id_rules() -> None:
    minimal = {
        "id": "02",
        "status": "pending",
        "depends_on": [],
        "files": ["a.py"],
        "suggested_agent": " test-engineer ",
    }
    res_min = validate_subtask_schema_v2(minimal)
    assert res_min["ok"] is True
    assert res_min["errors"] == []
    assert res_min["normalized"]["suggested_agent"] == "test-engineer"
    assert res_min["normalized"]["context_files"] == []
    assert res_min["normalized"]["reference_files"] == []
    assert res_min["normalized"]["agent_id"] is None

    with_id = _valid_subtask(agent_id="coder-wave1", context_files=[], reference_files=[])
    res_id = validate_subtask_schema_v2(with_id)
    assert res_id["ok"] is True
    assert res_id["normalized"]["agent_id"] == "coder-wave1"
    assert res_id["normalized"]["context_files"] == []
    assert res_id["normalized"]["reference_files"] == []

    for bad_aid in ("", "   ", 99, ["x"]):
        res_bad = validate_subtask_schema_v2(_valid_subtask(agent_id=bad_aid))
        assert res_bad["ok"] is False
        assert any("agent_id" in err for err in res_bad["errors"])


def test_validate_subtasks_schema_v2_aggregates_errors_and_normalizes_all() -> None:
    ok_sub = _valid_subtask(
        id="01",
        context_files=[{"path": ".\\docs\\ARCHITECTURE.md", "lines": "1-20", "reason": "Guia"}],
    )
    bad_sub = _valid_subtask(id="02", suggested_agent="", reference_files=["legacy.md"])
    res_mixed = validate_subtasks_schema_v2([ok_sub, bad_sub])
    assert res_mixed["ok"] is False
    assert len(res_mixed["schema_errors"]) == 1
    assert res_mixed["schema_errors"][0]["id"] == "02"
    assert len(res_mixed["schema_errors"][0]["errors"]) >= 2

    res_all_ok = validate_subtasks_schema_v2([ok_sub])
    assert res_all_ok["ok"] is True
    assert res_all_ok["schema_errors"] == []
    assert res_all_ok["normalized_subtasks"][0]["context_files"][0]["path"] == "docs/ARCHITECTURE.md"

    res_empty = validate_subtasks_schema_v2([])
    assert res_empty["ok"] is True
    assert res_empty["schema_errors"] == []
    assert res_empty["normalized_subtasks"] == []


@settings(max_examples=20, deadline=None)
@given(
    start=st.integers(min_value=1, max_value=500),
    span=st.integers(min_value=0, max_value=200),
    single_mode=st.booleans(),
    prefix=st.sampled_from(["", "./", ".\\"]),
    sep=st.sampled_from(["/", "\\"]),
)
def test_property_valid_lines_and_paths_always_pass_and_normalize(
    start: int,
    span: int,
    single_mode: bool,
    prefix: str,
    sep: str,
) -> None:
    end = start + span
    lines_spec = f"{start}" if single_mode else f"{start}-{end}"
    raw_path = f"{prefix}docs{sep}specs{sep}file.md"
    sub = _valid_subtask(
        context_files=[{"path": raw_path, "lines": lines_spec, "reason": "Regra"}],
        reference_files=[],
    )
    res = validate_subtask_schema_v2(sub)
    assert res["ok"] is True
    assert res["errors"] == []
    assert res["normalized"]["context_files"][0]["path"] == "docs/specs/file.md"
    assert res["normalized"]["context_files"][0]["lines"] == lines_spec


@settings(max_examples=20, deadline=None)
@given(
    start=st.integers(min_value=2, max_value=500),
    delta=st.integers(min_value=1, max_value=200),
)
def test_property_inverted_line_ranges_always_fail(start: int, delta: int) -> None:
    end = max(1, start - delta)
    if end >= start:
        end = start - 1
    normalized, error = validate_context_entry(
        {"path": "docs/a.md", "lines": f"{start}-{end}", "reason": "Invertido"},
        "context_files",
        0,
    )
    assert normalized is None
    assert isinstance(error, str) and len(error) > 0

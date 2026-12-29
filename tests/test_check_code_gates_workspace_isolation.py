"""Testes de isolamento de workspace para check_code_gates e resolve_workspace_relative_path."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from suite.adapters.project_scale_config_adapter import normalize_and_contain_gate_target, resolve_workspace_relative_path
from suite.controllers import mcp_server, suite_cli
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG

PLUGIN_ROOT = Path(mcp_server.__file__).resolve().parents[3]

_TARGET_DEV_BASE = (
    "# Role: controller\n"
    '"""Runner simplificado do projeto alvo."""\n\n'
    "def run_custom_checks() -> int:\n"
    "    return 0\n"
)

_TARGET_DEV_ADDITIVE = (
    _TARGET_DEV_BASE
    + "\ndef run_extra_step() -> int:\n"
    + "    return 0\n"
)

_TARGET_DEV_WITH_CHECK_ROLES = (
    "# Role: controller\n"
    '"""Runner do projeto alvo com check_roles."""\n\n'
    "def check_roles() -> list[str]:\n"
    "    return []\n"
)

_TARGET_DEV_SILENT_EXCEPT = (
    "# Role: controller\n"
    '"""Runner do projeto alvo com except silencioso."""\n\n'
    "def run_custom_checks() -> int:\n"
    "    try:\n"
    "        return 1\n"
    "    except RuntimeError:\n"
    "        pass\n"
    "    return 0\n"
)


def _write_target_dev(ws: Path, content: str) -> Path:
    dev_file = ws / "tools" / "dev.py"
    dev_file.parent.mkdir(parents=True, exist_ok=True)
    dev_file.write_text(content, encoding="utf-8")
    return dev_file


def test_check_code_gates_schema_declares_workspace_and_preserves_catalog_size() -> None:
    assert len(TOOLS_CATALOG) == 30
    matches = [tool for tool in TOOLS_CATALOG if tool["name"] == "check_code_gates"]
    assert len(matches) == 1
    tool = matches[0]
    props = tool["inputSchema"]["properties"]
    assert "workspace" in tool["description"].lower()
    assert props["workspace"] == {"type": "string", "default": ""}
    assert tool["inputSchema"]["required"] == ["file_path"]
    assert {"file_path", "content", "is_new_file", "workspace"}.issubset(props.keys())


def test_resolve_workspace_relative_path_prefers_workspace_over_plugin_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    assert (PLUGIN_ROOT / "tools" / "dev.py").is_file()
    target_ws = tmp_path / "target_project"
    expected = str(target_ws / "tools" / "dev.py")

    resolved_from_path = resolve_workspace_relative_path(target_ws, "tools/dev.py")
    resolved_from_str = resolve_workspace_relative_path(str(target_ws), "tools/dev.py")
    assert resolved_from_path == expected
    assert resolved_from_path != "tools/dev.py"
    assert resolved_from_str == expected

    abs_path = str(tmp_path / "external" / "tools" / "dev.py")
    assert resolve_workspace_relative_path(target_ws, abs_path) == abs_path
    assert resolve_workspace_relative_path("", "tools/dev.py") == "tools/dev.py"
    assert resolve_workspace_relative_path("   ", "tools/dev.py") == "tools/dev.py"
    assert resolve_workspace_relative_path(target_ws, "") == ""


@pytest.mark.parametrize("ws_args", [{}, {"workspace": "."}, {"workspace": "  "}])
def test_check_code_gates_blocks_relative_path_in_plugin_root_without_workspace(
    ws_args: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    payload = {"file_path": "tools/dev.py", "content": _TARGET_DEV_ADDITIVE, **ws_args}

    with pytest.raises(ValueError) as exc_info:
        mcp_server.dispatch_mcp_tool("check_code_gates", payload)

    msg = str(exc_info.value)
    assert "workspace" in msg.lower()
    assert str(PLUGIN_ROOT) in msg or "plugin" in msg.lower()


def test_check_code_gates_isolated_workspace_avoids_plugin_judge_lock_false_positives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "target_project"
    _write_target_dev(target_ws, _TARGET_DEV_BASE)

    result = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"workspace": str(target_ws), "file_path": "tools/dev.py", "content": _TARGET_DEV_ADDITIVE},
    )

    assert result["ok"] is True
    assert result["violations"] == []
    assert result["file_path"] == "tools/dev.py"


def test_check_code_gates_enforces_real_judge_lock_in_target_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "target_with_judge"
    _write_target_dev(target_ws, _TARGET_DEV_WITH_CHECK_ROLES)

    result = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"workspace": str(target_ws), "file_path": "tools/dev.py", "content": _TARGET_DEV_BASE},
    )

    assert result["ok"] is False
    assert len(result["violations"]) == 1
    assert "Judge Lock" in result["violations"][0]
    assert "check_roles" in result["violations"][0]


def test_check_code_gates_rejects_path_traversal_outside_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "target_ws"
    target_ws.mkdir()
    (tmp_path / "outside.py").write_text("# Role: policy\nVALUE = 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Caminho fora do workspace informado."):
        mcp_server.dispatch_mcp_tool(
            "check_code_gates",
            {"workspace": str(target_ws), "file_path": "../outside.py", "content": "# Role: policy\nVALUE = 2\n"},
        )

    with pytest.raises(ValueError, match="Caminho fora do workspace informado."):
        mcp_server.dispatch_mcp_tool(
            "check_code_gates",
            {"workspace": str(target_ws), "file_path": "../outside.py", "content": None},
        )


def test_check_code_gates_allows_absolute_file_path_without_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "target_abs"
    dev_file = _write_target_dev(target_ws, _TARGET_DEV_BASE)

    result = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"file_path": str(dev_file), "content": _TARGET_DEV_ADDITIVE},
    )

    assert result["ok"] is True
    assert result["violations"] == []


def test_check_code_gates_reads_target_disk_content_when_content_is_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "target_disk"
    _write_target_dev(target_ws, _TARGET_DEV_SILENT_EXCEPT)

    result = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"workspace": str(target_ws), "file_path": "tools/dev.py", "content": None},
    )

    assert result["ok"] is False
    assert any("except" in violation.lower() for violation in result["violations"])


def test_check_code_gates_resolves_relative_path_when_cwd_is_external_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_ws = tmp_path / "external_cwd_project"
    _write_target_dev(target_ws, _TARGET_DEV_BASE)
    monkeypatch.chdir(target_ws)

    result = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"file_path": "tools/dev.py", "content": _TARGET_DEV_ADDITIVE},
    )

    assert result["ok"] is True
    assert result["violations"] == []


def test_check_code_gates_blocks_dotdot_hygiene_bypass_in_relative_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "target_dotdot_rel"
    target_ws.mkdir()
    bad_code = (
        "def run_bad() -> int:\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        pass\n"
        "    return 0\n"
    )
    utils_code = "def helper(x: int) -> int:\n    return x + 1\n"

    res_dist = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"workspace": str(target_ws), "file_path": "dist/../src/bad.py", "content": bad_code, "is_new_file": True},
    )
    assert res_dist["ok"] is False
    assert res_dist["file_path"] == "src/bad.py"
    assert any("except" in v.lower() for v in res_dist["violations"])
    assert any("role" in v.lower() for v in res_dist["violations"])

    res_tests = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"workspace": str(target_ws), "file_path": "tests/../src/utils.py", "content": utils_code, "is_new_file": True},
    )
    assert res_tests["ok"] is False
    assert res_tests["file_path"] == "src/utils.py"
    assert any("role" in v.lower() for v in res_tests["violations"])
    assert any("proibido" in v.lower() or "utils" in v.lower() for v in res_tests["violations"])


def test_check_code_gates_blocks_dotdot_hygiene_bypass_in_absolute_path_without_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "target_dotdot_abs"
    target_ws.mkdir()
    bad_code = (
        "def run_bad() -> int:\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        pass\n"
        "    return 0\n"
    )
    abs_bypass = str(target_ws / "dist" / ".." / "src" / "bad.py")

    result = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"file_path": abs_bypass, "content": bad_code, "is_new_file": True},
    )

    assert result["ok"] is False
    assert ".." not in Path(result["file_path"]).parts
    assert any("except" in v.lower() for v in result["violations"])
    assert any("role" in v.lower() for v in result["violations"])


def test_check_code_gates_rejects_absolute_file_path_outside_explicit_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "contained_ws"
    target_ws.mkdir()
    outside_file = tmp_path / "outside_dir" / "secret.py"
    outside_file.parent.mkdir(parents=True, exist_ok=True)
    outside_file.write_text("# Role: policy\nVALUE = 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Caminho fora do workspace informado."):
        mcp_server.dispatch_mcp_tool(
            "check_code_gates",
            {"workspace": str(target_ws), "file_path": str(outside_file), "content": "# Role: policy\nVALUE = 2\n"},
        )

    with pytest.raises(ValueError, match="Caminho fora do workspace informado."):
        mcp_server.dispatch_mcp_tool(
            "check_code_gates",
            {"workspace": str(target_ws), "file_path": str(outside_file), "content": None},
        )


def test_check_code_gates_normalizes_absolute_file_path_inside_explicit_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "inside_abs_ws"
    dev_file = _write_target_dev(target_ws, _TARGET_DEV_BASE)

    res_ok = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"workspace": str(target_ws), "file_path": str(dev_file), "content": _TARGET_DEV_ADDITIVE},
    )
    assert res_ok["ok"] is True
    assert res_ok["violations"] == []
    assert res_ok["file_path"] == "tools/dev.py"

    bad_file = target_ws / "src" / "bad_mod.py"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text(_TARGET_DEV_SILENT_EXCEPT, encoding="utf-8")

    res_bad = mcp_server.dispatch_mcp_tool(
        "check_code_gates",
        {"workspace": str(target_ws), "file_path": str(bad_file), "content": None},
    )
    assert res_bad["ok"] is False
    assert res_bad["file_path"] == "src/bad_mod.py"
    assert any("except" in v.lower() for v in res_bad["violations"])


@pytest.mark.parametrize("bad_file_path", [None, "", "   ", 123, "tools/dev\x00.py"])
def test_check_code_gates_rejects_invalid_file_path_values(
    bad_file_path: object,
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="Caminho inválido para check_code_gates."):
        mcp_server.dispatch_mcp_tool(
            "check_code_gates",
            {"workspace": str(tmp_path), "file_path": bad_file_path},
        )


def _run_cli_check_gates(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    rc = suite_cli.main(["check-gates", *argv])
    return rc, json.loads(capsys.readouterr().out)


def test_cli_mcp_check_gates_exact_payload_parity_relative_and_internal_abs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "parity_ws"
    dev_file = _write_target_dev(target_ws, _TARGET_DEV_BASE)

    assert normalize_and_contain_gate_target("tools/dev.py", workspace=str(target_ws)) == "tools/dev.py"
    assert normalize_and_contain_gate_target(str(dev_file), workspace=str(target_ws)) == "tools/dev.py"

    rc_rel, cli_rel = _run_cli_check_gates(["--workspace", str(target_ws), "--file-path", "tools/dev.py"], capsys)
    mcp_rel = mcp_server.dispatch_mcp_tool("check_code_gates", {"workspace": str(target_ws), "file_path": "tools/dev.py"})
    assert rc_rel == 0
    assert cli_rel == mcp_rel
    assert cli_rel["ok"] is True
    assert cli_rel["file_path"] == "tools/dev.py"

    rc_abs, cli_abs = _run_cli_check_gates(["--workspace", str(target_ws), "--file-path", str(dev_file)], capsys)
    mcp_abs = mcp_server.dispatch_mcp_tool("check_code_gates", {"workspace": str(target_ws), "file_path": str(dev_file)})
    assert rc_abs == 0
    assert cli_abs == mcp_abs
    assert cli_abs == cli_rel
    assert cli_abs["file_path"] == "tools/dev.py"


def test_cli_check_gates_blocks_dotdot_hygiene_bypass_with_and_without_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target_ws = tmp_path / "cli_dotdot_ws"
    bad_file = target_ws / "src" / "bad.py"
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text(
        "def run_bad() -> int:\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        pass\n"
        "    return 0\n",
        encoding="utf-8",
    )
    abs_bypass = str(target_ws / "dist" / ".." / "src" / "bad.py")

    # Sem --workspace: relativo (CWD=target_ws) e absoluto com '..'
    monkeypatch.chdir(target_ws)
    for fp_no_ws in ("dist/../src/bad.py", abs_bypass):
        rc, out = _run_cli_check_gates(["--file-path", fp_no_ws, "--new-file"], capsys)
        assert rc == 1
        assert out["ok"] is False
        assert ".." not in Path(str(out["file_path"])).parts
        violations = [str(v).lower() for v in out["violations"]]
        assert any("role" in v for v in violations)
        assert any("except" in v for v in violations)

    # Com --workspace: relativo e absoluto interno com '..' (CWD=PLUGIN_ROOT)
    monkeypatch.chdir(PLUGIN_ROOT)
    for fp_with_ws in ("dist/../src/bad.py", abs_bypass):
        rc, out = _run_cli_check_gates(["--workspace", str(target_ws), "--file-path", fp_with_ws, "--new-file"], capsys)
        assert rc == 1
        assert out["ok"] is False
        assert out["file_path"] == "src/bad.py"
        violations = [str(v).lower() for v in out["violations"]]
        assert any("role" in v for v in violations)
        assert any("except" in v for v in violations)


def test_cli_check_gates_rejects_absolute_path_outside_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(PLUGIN_ROOT)
    target_ws = tmp_path / "cli_contained_ws"
    target_ws.mkdir()
    outside = tmp_path / "outside_cli" / "secret.py"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("# Role: policy\nVALUE = 1\n", encoding="utf-8")

    rc, out = _run_cli_check_gates(["--workspace", str(target_ws), "--file-path", str(outside)], capsys)
    assert rc == 1
    assert out["ok"] is False
    assert "fora do workspace" in str(out["error"]).lower()


@pytest.mark.parametrize("bad_file_path", ["", "   ", "tools/dev\x00.py"])
def test_cli_check_gates_rejects_invalid_file_path_values(
    bad_file_path: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, out = _run_cli_check_gates(["--workspace", str(tmp_path), "--file-path", bad_file_path], capsys)
    assert rc == 1
    assert out["ok"] is False
    assert "inválido" in str(out["error"]).lower()

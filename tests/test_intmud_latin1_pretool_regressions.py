# Role: adapter
"""Regressões cross-layer de leitura Latin-1 (.int IntMUD) no snapshot PreToolUse e coletor de testes."""

from __future__ import annotations

from pathlib import Path

from suite.adapters.verification_state_adapter import _collect_workspace_test_map, read_target_file_snapshot
from suite.policies.code_hygiene_policy import LATIN1_TEXT_EXTENSIONS
from suite.services.verification_service import process_pre_tool_gate


def test_read_target_file_snapshot_and_collect_test_map_latin1_boundaries(tmp_path: Path) -> None:
    assert ".int" in LATIN1_TEXT_EXTENSIONS
    ws = tmp_path / "int_snap_ws"
    (ws / "mud").mkdir(parents=True)
    (ws / "tests").mkdir(parents=True)

    latin_int = ws / "mud" / "econ.int"
    latin_int.write_bytes("# Role: service\r\n# módulo econômico: ação\r\n".encode("latin-1"))
    exists, text = read_target_file_snapshot(str(latin_int))
    assert exists is True and text == "# Role: service\n# módulo econômico: ação\n"
    assert "\ufffd" not in text and "\r" not in text

    bad_py = ws / "mud" / "bad.py"
    bad_py.write_bytes(b"# Role: service\r\n# \xff\r\n")
    assert read_target_file_snapshot(str(bad_py)) == (True, "# Role: service\n# \ufffd\n")

    utf8_int = ws / "mud" / "utf8.int"
    utf8_int.write_bytes("# Role: service\r\n# módulo econômico: ação\r\n".encode("utf-8"))
    assert read_target_file_snapshot(str(utf8_int)) == (True, "# Role: service\n# módulo econômico: ação\n")
    assert read_target_file_snapshot(str(ws / "mud" / "ausente.int")) == (False, "")

    test_mud = ws / "tests" / "test_mud.int"
    test_mud.write_bytes("# asserção econômica: módulo\r\n".encode("latin-1"))
    test_bad_py = ws / "tests" / "test_bad_utf8.py"
    test_bad_py.write_bytes(b"# x\xffy\r\n")
    tmap = _collect_workspace_test_map(ws)
    assert tmap[test_mud] == "# asserção econômica: módulo\n"
    assert tmap[test_bad_py] == "# xy\n"


def test_pre_tool_gate_latin1_int_blocks_bypass_and_allows_legacy_role_fix(tmp_path: Path) -> None:
    ws = tmp_path / "int_gate_ws"
    (ws / "mud").mkdir(parents=True)

    big_int = ws / "mud" / "economia.int"
    body = ["# Role: service", *(f"const l{i} = {i}" for i in range(346)), "# seção final econômica"]
    assert len(body) == 348
    big_int.write_bytes(("\r\n".join(body) + "\r\n").encode("latin-1"))

    grow_rep = "\n".join(["# seção final econômica", *(f"const extra{i} = {i}" for i in range(12))])
    res_grow = process_pre_tool_gate({
        "conversationId": "c-int-grow", "workspacePaths": [str(ws)],
        "toolCall": {
            "name": "multi_replace_file_content",
            "args": {"TargetFile": str(big_int), "ReplacementChunks": [{"TargetContent": "# seção final econômica", "ReplacementContent": grow_rep}]},
        },
    })
    assert res_grow["decision"] == "deny" and "348 -> 360" in res_grow["reason"]

    res_log = process_pre_tool_gate({
        "conversationId": "c-int-log", "workspacePaths": [str(ws)],
        "toolCall": {
            "name": "edit_file",
            "args": {"Path": str(big_int), "Target": "# seção final econômica", "Replacement": "# seção final econômica\n# mudou no PR"},
        },
    })
    assert res_log["decision"] == "deny" and "histórico de diff/PR" in res_log["reason"]

    legacy_int = ws / "mud" / "legado.int"
    legacy_int.write_bytes("# módulo legado econômico\r\nconst v = 1\r\n".encode("latin-1"))
    res_fix = process_pre_tool_gate({
        "conversationId": "c-int-fix", "workspacePaths": [str(ws)],
        "toolCall": {
            "name": "edit_file",
            "args": {"Path": str(legacy_int), "Target": "# módulo legado econômico", "Replacement": "# Role: service\n# módulo legado econômico"},
        },
    })
    assert res_fix == {"decision": "allow"}

# Role: adapter
"""Testes TDD da Spec 0027: dieta cognitiva com trava de bytes, Modo Leve e protocolo de QA Real."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from suite.policies.context_mvi_policy import audit_plugin_catalog_sync
from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG

ROOT = Path(__file__).resolve().parent.parent


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _load_tools_dev() -> Any:
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    from tools import dev as tools_dev

    return tools_dev


def _collect_disk_prompt_files() -> dict[str, str]:
    prompt_files: dict[str, str] = {"rules/AGENTS.md": _read("rules/AGENTS.md")}
    for pattern in ("agents/*.md", "skills/*/SKILL.md"):
        for path in sorted(ROOT.glob(pattern)):
            prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
    return prompt_files


def test_audit_prompt_budget_two_arg_backwards_compatibility_and_fields() -> None:
    prompts = {"rules/AGENTS.md": "ação 🚀\nlinha 2\n", "agents/coder.md": "olá\n"}
    res = audit_prompt_budget(prompts, {"rules": 5, "agents": 5})

    expected_rules_bytes = len(prompts["rules/AGENTS.md"].encode("utf-8"))
    expected_agents_bytes = len(prompts["agents/coder.md"].encode("utf-8"))
    assert expected_rules_bytes > len(prompts["rules/AGENTS.md"])
    assert res["ok"] is True
    assert res["violations"] == []
    assert res["total_lines"] == 3
    assert res["total_bytes"] == expected_rules_bytes + expected_agents_bytes
    assert res["category_bytes"] == {"agents": expected_agents_bytes, "rules": expected_rules_bytes}
    assert res["files"]["rules/AGENTS.md"]["bytes"] == expected_rules_bytes
    assert res["files"]["rules/AGENTS.md"]["max_bytes"] is None
    assert res["files"]["agents/coder.md"]["bytes"] == expected_agents_bytes
    assert res["files"]["agents/coder.md"]["max_bytes"] is None
    assert res["files"]["rules/AGENTS.md"]["max_lines"] == 5

    empty = audit_prompt_budget({}, {"agents": 10})
    assert empty["ok"] is True
    assert empty["total_bytes"] == 0
    assert empty["category_bytes"] == {}
    assert empty["files"] == {}
    assert empty["violations"] == []


def test_audit_prompt_budget_utf8_byte_boundaries_zero_limit_and_precedence() -> None:
    # "é" * 5 = 5 chars / 10 bytes UTF-8; "🚀" * 2 = 2 chars / 8 bytes UTF-8
    accent_text, emoji_text = "é" * 5, "🚀" * 2
    assert len(accent_text) == 5 and len(accent_text.encode("utf-8")) == 10
    assert len(emoji_text) == 2 and len(emoji_text.encode("utf-8")) == 8

    at_limit = audit_prompt_budget(
        {"rules/AGENTS.md": accent_text, "agents/orchestrator.md": emoji_text},
        {"rules": 10, "agents": 10},
        max_bytes_map={"rules/AGENTS.md": 10, "agents/orchestrator.md": 8},
    )
    assert at_limit["ok"] is True
    assert at_limit["violations"] == []
    assert at_limit["files"]["rules/AGENTS.md"]["max_bytes"] == 10
    assert at_limit["files"]["agents/orchestrator.md"]["max_bytes"] == 8

    over_by_one = audit_prompt_budget(
        {"rules/AGENTS.md": accent_text, "agents/orchestrator.md": emoji_text},
        {"rules": 10, "agents": 10},
        max_bytes_map={"rules/AGENTS.md": 9, "agents/orchestrator.md": 7},
    )
    assert over_by_one["ok"] is False
    assert len(over_by_one["violations"]) == 2
    assert any("rules/AGENTS.md" in v and "10 bytes > máximo 9" in v for v in over_by_one["violations"])
    assert any("agents/orchestrator.md" in v and "8 bytes > máximo 7" in v for v in over_by_one["violations"])

    # Limite 0 nunca pode ser engolido por fallback de categoria (0 != None)
    zero_fail = audit_prompt_budget(
        {"agents/zero.md": "x", "agents/coder.md": "ok"},
        {"agents": 10},
        max_bytes_map={"agents": 100, "agents/zero.md": 0},
    )
    assert zero_fail["ok"] is False
    assert zero_fail["files"]["agents/zero.md"]["max_bytes"] == 0
    assert zero_fail["files"]["agents/coder.md"]["max_bytes"] == 100
    assert len(zero_fail["violations"]) == 1
    assert "agents/zero.md" in zero_fail["violations"][0]
    assert "1 bytes > máximo 0" in zero_fail["violations"][0]

    zero_empty_ok = audit_prompt_budget(
        {"agents/zero.md": ""}, {"agents": 10}, max_bytes_map={"agents": 100, "agents/zero.md": 0}
    )
    assert zero_empty_ok["ok"] is True
    assert zero_empty_ok["files"]["agents/zero.md"]["bytes"] == 0
    assert zero_empty_ok["files"]["agents/zero.md"]["max_bytes"] == 0

    # Precedência norm_path > category com normalização POSIX (./ e \) e non-clobber de irmão
    norm_res = audit_prompt_budget(
        {"./agents/orchestrator.md": "a" * 13, "agents\\coder.md": "b" * 40, "rules/AGENTS.md": "c" * 6},
        {"agents": 10, "rules": 10},
        max_bytes_map={".": 1, "agents": 50, ".\\agents\\orchestrator.md": 12, "./rules/AGENTS.md": 6},
    )
    assert norm_res["ok"] is False
    assert norm_res["files"]["agents/orchestrator.md"]["max_bytes"] == 12
    assert norm_res["files"]["agents/coder.md"]["max_bytes"] == 50
    assert norm_res["files"]["rules/AGENTS.md"]["max_bytes"] == 6
    assert len(norm_res["violations"]) == 1
    assert "agents/orchestrator.md" in norm_res["violations"][0]


def test_audit_prompt_budget_category_total_bytes_boundaries_and_normalization() -> None:
    # "ação" = 6 bytes UTF-8; "🚀" = 4 bytes UTF-8 -> soma agents = 10 bytes
    base_prompts = {"agents/a.md": "ação", "agents/b.md": "🚀", "rules/AGENTS.md": "r" * 20}
    exact_ok = audit_prompt_budget(
        base_prompts,
        {"agents": 10, "rules": 10},
        max_category_total_bytes_map={"./Agents/": 10, "RULES": 20, "skills": 0, ".": 0},
    )
    assert exact_ok["ok"] is True
    assert exact_ok["violations"] == []
    assert exact_ok["category_bytes"] == {"agents": 10, "rules": 20}
    assert exact_ok["total_bytes"] == 30

    over_cat = audit_prompt_budget(
        {**base_prompts, "agents/b.md": "🚀!"},
        {"agents": 10, "rules": 10},
        max_category_total_bytes_map={"./Agents/": 10, "RULES": 20, "skills": 0},
    )
    assert over_cat["ok"] is False
    assert over_cat["category_bytes"] == {"agents": 11, "rules": 20}
    assert len(over_cat["violations"]) == 1
    assert "Categoria 'agents'" in over_cat["violations"][0]
    assert "11 bytes > máximo 10" in over_cat["violations"][0]

    # Combinação de violação por arquivo + por categoria sem sobrescrever (non-clobber)
    both_over = audit_prompt_budget(
        {"agents/a.md": "ação", "agents/b.md": "🚀!"},
        {"agents": 10},
        max_bytes_map={"agents/a.md": 5},
        max_category_total_bytes_map={"agents": 10},
    )
    assert both_over["ok"] is False
    assert len(both_over["violations"]) == 2
    assert any("Prompt 'agents/a.md'" in v and "6 bytes > máximo 5" in v for v in both_over["violations"])
    assert any("Categoria 'agents'" in v and "11 bytes > máximo 10" in v for v in both_over["violations"])


@settings(max_examples=20, deadline=None)
@given(
    agent_a=st.text(alphabet="abcéã🚀\n", min_size=0, max_size=24),
    agent_b=st.text(alphabet="xyzçõ🔥\n", min_size=0, max_size=24),
    rule_txt=st.text(alphabet="012áí\n", min_size=0, max_size=20),
    file_limit=st.integers(min_value=0, max_value=40),
    cat_limit=st.integers(min_value=0, max_value=80),
    line_limit=st.integers(min_value=1, max_value=20),
)
def test_property_audit_prompt_budget_byte_and_category_invariants(
    agent_a: str, agent_b: str, rule_txt: str, file_limit: int, cat_limit: int, line_limit: int
) -> None:
    prompts = {"agents/a.md": agent_a, "agents/b.md": agent_b, "rules/AGENTS.md": rule_txt}
    res = audit_prompt_budget(
        prompts,
        {"agents": line_limit, "rules": line_limit},
        max_bytes_map={"agents/a.md": file_limit},
        max_category_total_bytes_map={"agents": cat_limit},
    )
    bytes_a, bytes_b, bytes_r = (
        len(agent_a.encode("utf-8")),
        len(agent_b.encode("utf-8")),
        len(rule_txt.encode("utf-8")),
    )
    assert res["total_bytes"] == bytes_a + bytes_b + bytes_r
    assert res["total_bytes"] == sum(res["category_bytes"].values())
    assert res["total_bytes"] == sum(info["bytes"] for info in res["files"].values())
    assert res["category_bytes"] == {"agents": bytes_a + bytes_b, "rules": bytes_r}
    assert res["ok"] is (res["violations"] == [])

    expected_violations = (
        int(len(agent_a.splitlines()) > line_limit)
        + int(len(agent_b.splitlines()) > line_limit)
        + int(len(rule_txt.splitlines()) > line_limit)
        + int(bytes_a > file_limit)
        + int((bytes_a + bytes_b) > cat_limit)
    )
    assert len(res["violations"]) == expected_violations


def test_disk_prompt_byte_budgets_and_telemetry_reviewer_clean() -> None:
    rules_path, orch_path = ROOT / "rules" / "AGENTS.md", ROOT / "agents" / "orchestrator.md"
    agent_paths = sorted((ROOT / "agents").glob("*.md"))
    assert len(agent_paths) == 10

    rules_raw = len(rules_path.read_bytes())
    rules_utf8 = len(rules_path.read_text(encoding="utf-8").encode("utf-8"))
    assert 0 < rules_raw <= 8192 and 0 < rules_utf8 <= 8192
    assert rules_utf8 < 13355

    orch_raw = len(orch_path.read_bytes())
    orch_utf8 = len(orch_path.read_text(encoding="utf-8").encode("utf-8"))
    assert 0 < orch_raw <= 9216 and 0 < orch_utf8 <= 9216
    assert orch_utf8 < 14181

    agents_raw_sum = sum(len(p.read_bytes()) for p in agent_paths)
    agents_utf8_sum = sum(len(p.read_text(encoding="utf-8").encode("utf-8")) for p in agent_paths)
    assert 0 < agents_raw_sum <= 38000 and 0 < agents_utf8_sum <= 38000
    assert agents_utf8_sum < 49625

    tel_txt = _read("agents/telemetry-reviewer.md")
    assert "specs/" not in tel_txt
    assert "project_upsert_spec" in tel_txt
    assert ".agents/project.db" in tel_txt


def test_dev_check_manual_and_rigor_constants_and_clean_repo() -> None:
    tools_dev = _load_tools_dev()
    assert tools_dev.PROMPT_MAX_LINES == {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85}
    assert tools_dev.PROMPT_MAX_BYTES == {"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216}
    assert tools_dev.PROMPT_MAX_CATEGORY_BYTES == {"agents": 38000}
    full_snap = tools_dev._collect_repo_snapshot()
    this_test = Path(__file__).resolve().as_posix()
    policy_path = (ROOT / "src" / "suite" / "policies" / "markdown_link_policy.py").resolve().as_posix()
    scoped_snap = {
        **full_snap,
        "prod_map": {policy_path: full_snap["prod_map"][policy_path]},
        "test_map": {this_test: full_snap["test_map"][this_test]},
    }
    assert "prompt_files" not in scoped_snap
    assert tools_dev.check_manual_and_rigor(scoped_snap) == []


def test_dev_check_manual_and_rigor_blocks_simulated_byte_budget_violations(monkeypatch: pytest.MonkeyPatch) -> None:
    tools_dev = _load_tools_dev()
    monkeypatch.setattr(tools_dev, "audit_markdown_links", lambda _root: {"ok": True, "broken_links": []})
    base_snap = {**tools_dev._collect_repo_snapshot(), "prod_map": {}, "test_map": {}}

    # Fronteira exata dentro dos tetos (8192B, 9216B e soma agents == 38000B) deve passar
    exact_prompts = {
        "rules/AGENTS.md": "r" * 8192,
        "agents/orchestrator.md": "o" * 9216,
        "agents/a1.md": "a" * 7196,
        "agents/a2.md": "b" * 7196,
        "agents/a3.md": "c" * 7196,
        "agents/a4.md": "d" * 7196,
    }
    assert tools_dev.check_manual_and_rigor({**base_snap, "prompt_files": exact_prompts}) == []

    # 1) rules/AGENTS.md excede 8192B
    rules_errs = tools_dev.check_manual_and_rigor({**base_snap, "prompt_files": {**exact_prompts, "rules/AGENTS.md": "r" * 8193}})
    assert len(rules_errs) == 1
    assert "rules/AGENTS.md" in rules_errs[0] and "8193" in rules_errs[0] and "8192" in rules_errs[0]

    # 2) agents/orchestrator.md excede 9216B (mantendo soma de agents <= 38000B)
    over_orch = {**exact_prompts, "agents/orchestrator.md": "o" * 9217, "agents/a4.md": "d" * 7195}
    orch_errs = tools_dev.check_manual_and_rigor({**base_snap, "prompt_files": over_orch})
    assert len(orch_errs) == 1
    assert "agents/orchestrator.md" in orch_errs[0] and "9217" in orch_errs[0] and "9216" in orch_errs[0]

    # 3) soma de agents/* excede 38000B (sem estourar orchestrator individualmente)
    sum_errs = tools_dev.check_manual_and_rigor({**base_snap, "prompt_files": {**exact_prompts, "agents/a4.md": "d" * 7197}})
    assert len(sum_errs) == 1
    assert "Categoria 'agents'" in sum_errs[0] and "38001" in sum_errs[0] and "38000" in sum_errs[0]


def test_lightweight_mode_contract_across_rules_orchestrator_and_skill() -> None:
    for rel_path in ("rules/AGENTS.md", "agents/orchestrator.md", "skills/closed-loop-engineering/SKILL.md"):
        txt = _read(rel_path)
        low = txt.lower()
        assert "Modo Leve" in txt, f"{rel_path} deve documentar 'Modo Leve'"
        assert ("1–3" in txt or "1-3" in txt) and "< 4" in txt, f"{rel_path} deve delimitar 1-3 / < 4 arquivos"
        assert "Approach" in txt, f"{rel_path} deve citar 'Approach'"
        assert "sem spec formal" in low and "task-manager" in txt, f"{rel_path} deve dispensar spec formal e task-manager"
        assert "suite-cli verify" in txt, f"{rel_path} deve manter suite-cli verify obrigatório"
        assert "dupla revisão cega" in low, f"{rel_path} deve manter dupla revisão cega nos gatilhos reais"
        assert ">= 30" in txt and "configs críticas" in low and ">= 2" in txt and "módulo novo" in low


def test_real_qa_dogfooding_protocol_four_surfaces_in_all_four_targets() -> None:
    targets = (
        "agents/test-engineer.md",
        "agents/spec-reviewer.md",
        "skills/test-generation/SKILL.md",
        "skills/closed-loop-engineering/SKILL.md",
    )
    for rel_path in targets:
        txt = _read(rel_path)
        low = txt.lower()
        assert "QA Real" in txt and "Dogfooding" in txt, f"{rel_path} deve documentar QA Real / Dogfooding"
        assert "smoke-probe" in txt and "isolado" in low, f"{rel_path} deve cobrir superfície CLI (smoke-probe)"
        assert "127.0.0.1" in txt and "loopback" in low and "HTTP" in txt
        assert "chrome-devtools" in txt and "a11y" in low
        assert "screen-readers-mcp" in txt and "nvda-sandbox" in txt and "NVDA" in txt


def test_locked_catalog_10_15_30_and_prompt_budget_parity() -> None:
    tools_dev = _load_tools_dev()
    agents = {p.stem for p in (ROOT / "agents").glob("*.md")}
    skills = {p.parent.name for p in (ROOT / "skills").glob("*/SKILL.md")}
    assert len(agents) == 10
    assert len(skills) == 15
    assert len(TOOLS_CATALOG) == 30

    rtext, orch_txt, readme_txt = _read("rules/AGENTS.md"), _read("agents/orchestrator.md"), _read("README.md")
    manifest = json.loads(_read("plugin.json"))
    sync = audit_plugin_catalog_sync(agents, skills, rtext, orch_txt, manifest, readme_txt, tool_count=len(TOOLS_CATALOG))
    assert sync == {"ok": True, "violations": []}

    disk_prompts = _collect_disk_prompt_files()
    assert len(disk_prompts) == 26
    budget = audit_prompt_budget(
        disk_prompts,
        tools_dev.PROMPT_MAX_LINES,
        max_bytes_map=tools_dev.PROMPT_MAX_BYTES,
        max_category_total_bytes_map=tools_dev.PROMPT_MAX_CATEGORY_BYTES,
    )
    assert budget["ok"] is True
    assert budget["violations"] == []
    assert budget["files"]["rules/AGENTS.md"]["bytes"] <= 8192
    assert budget["files"]["rules/AGENTS.md"]["max_bytes"] == 8192
    assert budget["files"]["agents/orchestrator.md"]["bytes"] <= 9216
    assert budget["files"]["agents/orchestrator.md"]["max_bytes"] == 9216
    assert budget["category_bytes"]["agents"] <= 38000
    assert budget["total_bytes"] == sum(budget["category_bytes"].values())

    for token in ("8192", "9216", "38000", "Modo Leve", "Approach", "QA Real", "smoke-probe", "127.0.0.1", "chrome-devtools", "screen-readers-mcp", "nvda-sandbox"):
        assert token in readme_txt, f"README.md sem token de paridade Spec 0027: {token}"

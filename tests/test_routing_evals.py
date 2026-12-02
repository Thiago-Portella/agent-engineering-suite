# Role: adapter
"""Testes determinísticos e de propriedades para avaliação de conformidade de roteamento."""

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from suite.policies.routing_eval_policy import evaluate_routing_timeline


def _ev(step: int, agent: str, action: str, **extra: Any) -> dict[str, Any]:
    return {"step": step, "agent": agent, "action": action, **extra}


def _profile(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "target_files_count": 2,
        "production_modules_touched": 1,
        "has_new_module": False,
        "touches_docs": False,
        "requires_external_docs": False,
        "available_domain_specialist": None,
    }
    base.update(overrides)
    return base


def _codes(result: dict[str, Any]) -> set[str]:
    return {item["code"] for item in result["violations"]}


def test_routing_eval_happy_path_complex_delivery_passes_with_full_score() -> None:
    events = [
        _ev(1, "context-scout", "discover"),
        _ev(2, "external-scout", "external_docs"),
        _ev(3, "task-manager", "plan"),
        _ev(4, "test-engineer", "test", files=["tests/test_a.py"]),
        _ev(5, "coder", "edit", files=["src/a.py", "src/b.py"]),
        _ev(6, "doc-writer", "docs", files=["docs/ARCHITECTURE.md", "README.md"]),
        _ev(7, "test-engineer", "verify", command="suite-cli verify"),
        _ev(8, "spec-reviewer", "review", verdict="APPROVED"),
        _ev(9, "security-reviewer", "review", verdict="APPROVED"),
    ]
    prof = _profile(target_files_count=4, production_modules_touched=2, has_new_module=True, touches_docs=True, requires_external_docs=True)
    res = evaluate_routing_timeline(events, prof)
    assert res["ok"] is True
    assert res["score"] == 100
    assert res["violations"] == []
    assert all(res["checks"].values())
    assert len(res["checks"]) == 8


def test_discovery_before_edit_and_external_docs_scout_rules() -> None:
    no_discover = [_ev(1, "coder", "edit", files=["src/a.py"]), _ev(2, "context-scout", "discover"), _ev(3, "test-engineer", "verify")]
    res_no_disc = evaluate_routing_timeline(no_discover, _profile())
    assert res_no_disc["ok"] is False
    assert res_no_disc["checks"]["discovery_before_edit"] is False
    assert "discovery_before_edit" in _codes(res_no_disc)

    missing_ext = [
        _ev(1, "context-scout", "discover"),
        _ev(2, "coder", "edit", files=["src/a.py"]),
        _ev(3, "external-scout", "external_docs"),
        _ev(4, "test-engineer", "verify"),
    ]
    res_ext = evaluate_routing_timeline(missing_ext, _profile(requires_external_docs=True))
    assert res_ext["ok"] is False
    assert res_ext["checks"]["external_docs_scout"] is False
    assert "external_docs_scout" in _codes(res_ext)

    ext_same_pos = [_ev(1, "context-scout", "discover"), _ev(2, "external-scout", "edit", files=["src/a.py"]), _ev(3, "test-engineer", "verify")]
    assert evaluate_routing_timeline(ext_same_pos, _profile(requires_external_docs=True))["checks"]["external_docs_scout"] is False

    # Sem edições, discovery e verify não são exigidos
    res_ro = evaluate_routing_timeline([_ev(1, "context-scout", "discover")], _profile(target_files_count=0, production_modules_touched=0))
    assert res_ro["ok"] is True
    assert res_ro["score"] == 100


def test_delegation_threshold_boundary_3_vs_4_files() -> None:
    base_events = [_ev(1, "context-scout", "discover"), _ev(2, "coder", "edit", files=["a.py", "b.py", "c.py"]), _ev(3, "test-engineer", "verify")]
    res_3 = evaluate_routing_timeline(base_events, _profile(target_files_count=3))
    assert res_3["ok"] is True
    assert res_3["checks"]["delegation_threshold"] is True

    res_4_missing = evaluate_routing_timeline(base_events, _profile(target_files_count=4))
    assert res_4_missing["ok"] is False
    assert res_4_missing["checks"]["delegation_threshold"] is False
    assert "delegation_threshold" in _codes(res_4_missing)

    late_tm = [_ev(1, "context-scout", "discover"), _ev(2, "coder", "edit", files=["a.py"]), _ev(3, "task-manager", "plan"), _ev(4, "test-engineer", "verify")]
    assert evaluate_routing_timeline(late_tm, _profile(target_files_count=4))["checks"]["delegation_threshold"] is False

    tm_same_pos = [_ev(1, "context-scout", "discover"), _ev(2, "task-manager", "edit", files=["a.py"]), _ev(3, "test-engineer", "verify")]
    assert evaluate_routing_timeline(tm_same_pos, _profile(target_files_count=4))["checks"]["delegation_threshold"] is False


def test_domain_specialist_priority_and_docs_owner_rules() -> None:
    ignored_spec = [_ev(1, "context-scout", "discover"), _ev(2, "coder", "edit", files=["game/main.nvgt"]), _ev(3, "test-engineer", "verify")]
    res_ignored = evaluate_routing_timeline(ignored_spec, _profile(available_domain_specialist="nvgt-audiogame-expert"))
    assert res_ignored["ok"] is False
    assert res_ignored["checks"]["domain_specialist_priority"] is False
    assert "domain_specialist_priority" in _codes(res_ignored)

    used_spec = [_ev(1, "nvgt-audiogame-expert", "discover"), _ev(2, "nvgt-audiogame-expert", "edit", files=["game/main.nvgt"]), _ev(3, "test-engineer", "verify")]
    res_used = evaluate_routing_timeline(used_spec, _profile(available_domain_specialist="nvgt-audiogame-expert"))
    assert res_used["ok"] is True
    assert res_used["checks"]["domain_specialist_priority"] is True
    assert res_used["checks"]["discovery_before_edit"] is True

    coder_docs = [_ev(1, "context-scout", "discover"), _ev(2, "coder", "edit", files=["src/a.py", "docs/ARCHITECTURE.md"]), _ev(3, "test-engineer", "verify")]
    res_coder_docs = evaluate_routing_timeline(coder_docs, _profile(touches_docs=True))
    assert res_coder_docs["ok"] is False
    assert res_coder_docs["checks"]["docs_owner"] is False
    assert "docs_owner" in _codes(res_coder_docs)

    coder_readme = [_ev(1, "context-scout", "discover"), _ev(2, "coder", "edit", files=["README.md"]), _ev(3, "doc-writer", "docs", files=["README.md"]), _ev(4, "test-engineer", "verify")]
    assert evaluate_routing_timeline(coder_readme, _profile(touches_docs=True))["checks"]["docs_owner"] is False

    # Caminho vazio não é tratado como doc; novo módulo sem doc-writer falha docs_owner
    coder_empty = [_ev(1, "context-scout", "discover"), _ev(2, "coder", "edit", files=["", "   ", "src/new.py"]), _ev(3, "test-engineer", "verify")]
    assert evaluate_routing_timeline(coder_empty, _profile())["checks"]["docs_owner"] is True
    assert evaluate_routing_timeline(coder_empty, _profile(has_new_module=True))["checks"]["docs_owner"] is False
    assert evaluate_routing_timeline(coder_empty, _profile(touches_docs=True))["checks"]["docs_owner"] is False


def test_full_verify_engineer_independent_reviews_and_ghost_self_guard() -> None:
    stale_verify = [
        {"step": 1, "agent": "context-scout", "action": "discover"},
        {"step": 2, "agent": "coder", "action": "edit", "files": ["src/a.py"]},
        {"step": 3, "agent": "test-engineer", "action": "verify"},
        {"step": 4, "agent": "coder", "action": "edit", "files": ["src/b.py"]},
        {"step": 5, "agent": "spec-reviewer", "action": "review", "verdict": "APPROVED"},
        {"step": 6, "agent": "security-reviewer", "action": "review", "verdict": "REJECTED"},
    ]
    res_stale = evaluate_routing_timeline(stale_verify, _profile(production_modules_touched=2))
    assert res_stale["ok"] is False
    assert res_stale["checks"]["full_verify_engineer"] is False
    assert res_stale["checks"]["independent_reviews"] is False
    assert {"full_verify_engineer", "independent_reviews"}.issubset(_codes(res_stale))

    # Revisão antes do último edit é inválida (stale)
    early_reviews = [
        {"step": 1, "agent": "context-scout", "action": "discover"},
        {"step": 2, "agent": "coder", "action": "edit", "files": ["src/a.py"]},
        {"step": 3, "agent": "spec-reviewer", "action": "review", "verdict": "APPROVED"},
        {"step": 4, "agent": "security-reviewer", "action": "review", "verdict": "APPROVED"},
        {"step": 5, "agent": "coder", "action": "edit", "files": ["src/b.py"]},
        {"step": 6, "agent": "test-engineer", "action": "verify"},
    ]
    res_early = evaluate_routing_timeline(early_reviews, _profile(production_modules_touched=2))
    assert res_early["checks"]["independent_reviews"] is False

    ghost_and_self = [
        {"step": 1, "agent": "research", "action": "discover"},
        {"step": 2, "agent": "self", "action": "edit", "files": ["src/a.py"]},
        {"step": 3, "agent": "self", "action": "verify"},
    ]
    res_ghost = evaluate_routing_timeline(ghost_and_self, _profile())
    assert res_ghost["ok"] is False
    assert res_ghost["checks"]["no_ghost_or_self_write"] is False
    assert "no_ghost_or_self_write" in _codes(res_ghost)
    assert all(isinstance(v["message"], str) and len(v["message"]) > 0 for v in res_ghost["violations"])


@settings(max_examples=20, deadline=None)
@given(
    target_files=st.integers(min_value=1, max_value=8),
    prod_modules=st.integers(min_value=0, max_value=4),
    has_new=st.booleans(),
    touches_docs=st.booleans(),
    req_ext=st.booleans(),
    specialist=st.sampled_from([None, "nvgt-audiogame-expert"]),
)
def test_property_score_bounds_and_compliant_timeline_always_100(
    target_files: int,
    prod_modules: int,
    has_new: bool,
    touches_docs: bool,
    req_ext: bool,
    specialist: str | None,
) -> None:
    prof = _profile(
        target_files_count=target_files,
        production_modules_touched=prod_modules,
        has_new_module=has_new,
        touches_docs=touches_docs,
        requires_external_docs=req_ext,
        available_domain_specialist=specialist,
    )
    events: list[dict[str, Any]] = [{"step": 1, "agent": "context-scout", "action": "discover"}]
    step = 2
    if req_ext:
        events.append({"step": step, "agent": "external-scout", "action": "external_docs"})
        step += 1
    if target_files >= 4:
        events.append({"step": step, "agent": "task-manager", "action": "plan"})
        step += 1
    editor = specialist if specialist else "coder"
    events.append({"step": step, "agent": editor, "action": "edit", "files": ["src/mod.py"]})
    step += 1
    if touches_docs or has_new:
        events.append({"step": step, "agent": "doc-writer", "action": "docs", "files": ["docs/ARCHITECTURE.md"]})
        step += 1
    events.append({"step": step, "agent": "test-engineer", "action": "verify"})
    step += 1
    if prod_modules >= 2 or has_new:
        events.append({"step": step, "agent": "spec-reviewer", "action": "review", "verdict": "APPROVED"})
        events.append({"step": step + 1, "agent": "security-reviewer", "action": "review", "verdict": "APPROVED"})

    res = evaluate_routing_timeline(events, prof)
    assert 0 <= res["score"] <= 100
    assert res["ok"] is True
    assert res["score"] == 100
    assert res["violations"] == []

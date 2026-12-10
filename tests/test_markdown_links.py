# Role: adapter
"""Testes determinísticos da política de links Markdown relativos, orçamento de prompts e serviço de auditoria."""

from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from suite.policies.markdown_link_policy import (
    audit_prompt_budget,
    extract_relative_markdown_links,
    find_broken_markdown_links,
)
from suite.services.task_workspace_service import audit_markdown_links


def test_extract_relative_markdown_links_filters_external_and_code() -> None:
    md = (
        "# Guia\n"
        "Veja [Doc](docs/guide.md) e [Sec](docs/guide.md#intro).\n"
        "Ignorar [Web](https://example.com/a.md), [Http](http://a.test), [Mail](mailto:a@b.c).\n"
        "Ignorar [File](file:///tmp/x.md) e [Ancora](#local-only).\n"
        "Inline `[Ignorado](inline/broken.md)` não conta, mas [Ativo](../README.md) conta.\n"
        "```markdown\n"
        "[DentroBacktick](fenced/one.md)\n"
        "~~~\n"
        "[AindaDentroBacktick](fenced/still_inside.md)\n"
        "```info\n"
        "[AindaDentroComInfo](fenced/still_info.md)\n"
        "```\n"
        "~~~text\n"
        "[DentroTil](fenced/two.md#sec)\n"
        "~~~\n"
        "Final [Dir](sub/pasta/).\n"
    )
    links = extract_relative_markdown_links(md)
    targets = [(item["line"], item["target"]) for item in links]
    assert targets == [
        (2, "docs/guide.md"),
        (2, "docs/guide.md#intro"),
        (5, "../README.md"),
        (16, "sub/pasta/"),
    ]
    assert extract_relative_markdown_links("") == []


def test_find_broken_markdown_links_resolves_relative_and_directories() -> None:
    doc_files = {
        "README.md": "Ok [A](docs/arch.md#top) e [Pasta](docs/)\nQuebrado [B](docs/missing.md)\n",
        "docs/arch.md": "Volta [Root](../README.md)\nQuebrado [Sub](nope/file.md#s1)\n",
    }
    existing = {"README.md", "docs", "docs/arch.md"}
    broken = find_broken_markdown_links(doc_files, existing)
    assert len(broken) == 2
    assert broken[0]["file"] == "README.md"
    assert broken[0]["line"] == 2
    assert broken[0]["target"] == "docs/missing.md"
    assert broken[1]["file"] == "docs/arch.md"
    assert broken[1]["line"] == 2
    assert broken[1]["target"] == "nope/file.md#s1"

    clean_docs = {"docs/arch.md": "[Root](../README.md) [Dir](../docs)\n"}
    assert find_broken_markdown_links(clean_docs, existing) == []


def test_audit_prompt_budget_enforces_exact_line_boundaries() -> None:
    max_lines = {"rules": 4, "agents": 3, "skills": 5}
    prompts_ok = {
        "rules/AGENTS.md": "1\n2\n3\n4\n",
        "agents/coder.md": "a\nb\nc\n",
        "skills/s1/SKILL.md": "1\n2\n3\n4\n5\n",
    }
    ok_res = audit_prompt_budget(prompts_ok, max_lines)
    assert ok_res["ok"] is True
    assert ok_res["violations"] == []
    assert ok_res["files"]["rules/AGENTS.md"]["lines"] == 4
    assert ok_res["files"]["rules/AGENTS.md"]["est_tokens"] == 2
    assert ok_res["files"]["agents/coder.md"]["est_tokens"] == 2
    assert ok_res["total_lines"] == 12
    assert ok_res["total_est_tokens"] == 7
    empty_res = audit_prompt_budget({"rules/AGENTS.md": ""}, max_lines)
    assert empty_res["files"]["rules/AGENTS.md"]["est_tokens"] == 0

    prompts_over = {
        "rules/AGENTS.md": "1\n2\n3\n4\n5\n",
        "agents/coder.md": "a\nb\nc\nd\n",
    }
    over_res = audit_prompt_budget(prompts_over, max_lines)
    assert over_res["ok"] is False
    assert len(over_res["violations"]) == 2
    assert any("rules/AGENTS.md" in v for v in over_res["violations"])
    assert any("agents/coder.md" in v for v in over_res["violations"])


def test_audit_prompt_budget_exact_path_override_precedence_and_boundaries() -> None:
    max_lines = {
        "agents": 3,
        "agents/orchestrator.md": 5,
        "rules": 2,
    }
    prompts_boundary_ok = {
        "agents/orchestrator.md": "1\n2\n3\n4\n5\n",
        "agents/coder.md": "a\nb\nc\n",
        "rules/AGENTS.md": "x\ny\n",
    }
    ok_res = audit_prompt_budget(prompts_boundary_ok, max_lines)
    assert ok_res["ok"] is True
    assert ok_res["violations"] == []
    assert ok_res["files"]["agents/orchestrator.md"]["max_lines"] == 5
    assert ok_res["files"]["agents/coder.md"]["max_lines"] == 3
    assert ok_res["files"]["rules/AGENTS.md"]["max_lines"] == 2

    prompts_override_exceeded = {
        "agents/orchestrator.md": "1\n2\n3\n4\n5\n6\n",
        "agents/coder.md": "a\nb\nc\n",
    }
    over_res = audit_prompt_budget(prompts_override_exceeded, max_lines)
    assert over_res["ok"] is False
    assert len(over_res["violations"]) == 1
    assert "agents/orchestrator.md" in over_res["violations"][0]
    assert "6" in over_res["violations"][0] and "5" in over_res["violations"][0]

    # Override mais restritivo que a categoria e normalização de caminho (./ e \)
    strict_map = {
        "agents": 10,
        ".\\agents\\coder.md": 2,
    }
    strict_res = audit_prompt_budget(
        {
            "agents/coder.md": "1\n2\n3\n",
            "agents/orchestrator.md": "1\n2\n3\n4\n",
        },
        strict_map,
    )
    assert strict_res["ok"] is False
    assert strict_res["files"]["agents/coder.md"]["max_lines"] == 2
    assert strict_res["files"]["agents/orchestrator.md"]["max_lines"] == 10
    assert len(strict_res["violations"]) == 1
    assert "agents/coder.md" in strict_res["violations"][0]


@settings(max_examples=20, deadline=None)
@given(
    cat_limit=st.integers(min_value=1, max_value=15),
    override_limit=st.integers(min_value=1, max_value=25),
    line_count=st.integers(min_value=0, max_value=30),
)
def test_property_audit_prompt_budget_exact_path_overrides_category(
    cat_limit: int,
    override_limit: int,
    line_count: int,
) -> None:
    content = "".join(f"linha {i}\n" for i in range(line_count))
    res = audit_prompt_budget(
        {"agents/orchestrator.md": content},
        {"agents": cat_limit, "agents/orchestrator.md": override_limit},
    )
    assert res["files"]["agents/orchestrator.md"]["max_lines"] == override_limit
    assert res["ok"] is (line_count <= override_limit)
    assert len(res["violations"]) == (0 if line_count <= override_limit else 1)


@settings(max_examples=20, deadline=None)
@given(
    fence=st.sampled_from(["```", "~~~"]),
    folder=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8),
    stem=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8),
    label=st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ", min_size=1, max_size=12),
)
def test_property_fenced_code_links_are_never_extracted(
    fence: str, folder: str, stem: str, label: str
) -> None:
    md = f"Texto normal\n{fence}markdown\n[{label}]({folder}/{stem}.md)\n{fence}\nFim\n"
    assert extract_relative_markdown_links(md) == []


def test_extract_relative_markdown_links_linear_anti_redos_resilience() -> None:
    # 400 pares balanceados + 1 crase solta desbalanceada: sem retrocesso exponencial
    unbalanced_backticks = ("`a" * 400) + "` [SemFechar](docs/ok.md)"
    even_backticks_with_link = ("`a" * 400) + " [Ok](docs/ok.md)"
    nested_brackets = ("[" * 400) + "(x.md)"
    multi_tick_inline = "Texto ``codigo `interno` [Nao](ignorar.md)`` e [Sim](docs/real.md)"
    unclosed_multi_tick = "Inicio ```sem fechar [Visivel](docs/vis.md)"

    res_unbalanced = extract_relative_markdown_links(unbalanced_backticks)
    assert [(item["line"], item["target"]) for item in res_unbalanced] == [(1, "docs/ok.md")]

    res_even = extract_relative_markdown_links(even_backticks_with_link)
    assert [(item["line"], item["target"]) for item in res_even] == [(1, "docs/ok.md")]

    res_nested = extract_relative_markdown_links(nested_brackets)
    assert res_nested == []

    res_multi = extract_relative_markdown_links(multi_tick_inline)
    assert [(item["line"], item["target"]) for item in res_multi] == [(1, "docs/real.md")]

    res_unclosed = extract_relative_markdown_links(unclosed_multi_tick)
    assert [(item["line"], item["target"]) for item in res_unclosed] == [(1, "docs/vis.md")]

    # Fronteira exata de fim de linha em crases (abertura e fechamento no último caractere)
    trailing_open_tick = "Veja [Ok](docs/ok.md) `"
    trailing_closed_tick = "Veja [Ok](docs/ok.md) `fim`"
    assert [(item["line"], item["target"]) for item in extract_relative_markdown_links(trailing_open_tick)] == [
        (1, "docs/ok.md")
    ]
    assert [(item["line"], item["target"]) for item in extract_relative_markdown_links(trailing_closed_tick)] == [
        (1, "docs/ok.md")
    ]


def test_service_audit_markdown_links_clean_and_broken(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir(parents=True)
    (tmp_path / "docs" / "real.md").write_text("# Real\nVolta [Home](../README.md)\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Home\nVeja [Real](docs/real.md#sec)\n", encoding="utf-8")

    ok_report = audit_markdown_links(str(tmp_path))
    assert ok_report["ok"] is True
    assert ok_report["broken_links"] == []

    (tmp_path / "README.md").write_text(
        "# Home\nVeja [Real](docs/real.md)\nQuebrado [Falta](docs/inexistente.md)\n",
        encoding="utf-8",
    )
    bad_report = audit_markdown_links(str(tmp_path))
    assert bad_report["ok"] is False
    assert len(bad_report["broken_links"]) == 1
    item = bad_report["broken_links"][0]
    assert item["file"] == "README.md"
    assert item["line"] == 3
    assert item["target"] == "docs/inexistente.md"
    assert "README.md" in bad_report["message"] and "3" in bad_report["message"] and "docs/inexistente.md" in bad_report["message"]

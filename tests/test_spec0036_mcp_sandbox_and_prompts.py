# Role: adapter
"""Testes da Spec 0036 (c0036-03 e c0036-04): descrições MCP, git ls-files RO e higiene de prompts."""

from __future__ import annotations

import re
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from suite.controllers.mcp_server import handle_jsonrpc_request
from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.project_mcp_tools_catalog import PROJECT_TOOLS_CATALOG
from suite.policies.project_schema_ddl import DUMP_TABLE_ORDER
from suite.policies.readonly_command_policy import (
    SAFE_GIT_READONLY_SUBCOMMANDS,
    SAFE_READONLY_PREFIXES,
    is_safe_readonly_command,
)
from suite.policies.review_verification_policy import MIN_TARGET_ID_LEN
from suite.services.task_workspace_service import audit_markdown_links

ROOT = Path(__file__).resolve().parent.parent

CANONICAL_15_TABLES = (
    "project_meta", "vision_items", "specs", "spec_vision_links", "spec_dependencies", "acceptance_criteria",
    "decisions", "modules", "tasks", "task_dependencies", "knowledge_notes",
    "reachability_gaps", "review_audits", "review_verifications", "gate_telemetry",
)

_SAFE_SEG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._", min_size=1, max_size=8).filter(
    lambda s: s not in {".", ".."} and not s.startswith("-") and ".." not in s
)
_SAFE_REL_PATH = st.lists(_SAFE_SEG, min_size=1, max_size=3).map("/".join)
_EXT_FILE_PATH = st.lists(_SAFE_SEG, min_size=1, max_size=2).map(lambda parts: "/" + "/".join(parts))


def test_c0036_03_project_query_schema_columns_and_cross_layer_ddl_parity() -> None:
    assert len(TOOLS_CATALOG) == 30
    assert len({str(t["name"]) for t in TOOLS_CATALOG}) == 30
    assert len(PROJECT_TOOLS_CATALOG) == 10

    resp = handle_jsonrpc_request({"jsonrpc": "2.0", "id": 36, "method": "tools/list", "params": {}})
    assert resp is not None
    listed = resp["result"]["tools"]
    assert len(listed) == 30
    by_name = {str(t["name"]): t for t in listed}

    pq_desc = str(by_name["project_query"]["description"])
    assert len(CANONICAL_15_TABLES) == 15
    for table_name in CANONICAL_15_TABLES:
        assert table_name in pq_desc, f"project_query description sem tabela canônica '{table_name}'"

    expected_table_snippets = (
        "specs(id,title,milestone,scope_kind,domain_scope,status,updated_at)",
        "spec_dependencies(spec_id,depends_on_spec_id)",
        "tasks(feature,subtask_id,title,role,target_files,context_files,reference_files,status,summary,updated_at)",
        "decisions(id,title,rationale,status,approved_by_human,updated_at)",
        "modules(path,role,summary,line_count)",
        "reachability_gaps(id,spec_id,criterion_id,title,blocking,status)",
        "review_audits(id,spec_id,reviewer_role,verdict,created_at)",
        "gate_telemetry(gate_stage,rule_code,outcome,hit_count)",
        "acceptance_criteria(id,spec_id,given_when_then,status,entry_point,e2e_evidence)",
        "knowledge_notes(id,kind,priority,topic,body,path_globs)",
    )
    for snippet in expected_table_snippets:
        assert snippet in pq_desc, f"project_query description sem trecho esperado '{snippet}'"

    # Paridade cross-layer: toda coluna anunciada em project_query existe no DDL canônico (incluindo Spec 0036 tasks).
    ddl_cols_by_table = {tbl: set(cols) for tbl, cols, _ in DUMP_TABLE_ORDER}
    ddl_cols_by_table["tasks"] = ddl_cols_by_table["tasks"] | {"context_files", "reference_files"}
    described_tables = re.findall(r"\b([a-z_]+)\(([^)]+)\)", pq_desc)
    assert len(described_tables) >= 9
    for tbl, cols_csv in described_tables:
        assert tbl in ddl_cols_by_table, f"Tabela não-canônica na description: {tbl}"
        cols = [c.strip() for c in cols_csv.split(",") if c.strip()]
        assert cols, f"Lista de colunas vazia para {tbl}"
        missing = [c for c in cols if c not in ddl_cols_by_table[tbl]]
        assert missing == [], f"Colunas inexistentes no DDL anunciadas para {tbl}: {missing}"


def test_c0036_03_record_review_verdict_types_and_schema_parity() -> None:
    by_name = {str(t["name"]): t for t in TOOLS_CATALOG}
    rev = by_name["record_review_verdict"]
    desc = str(rev["description"])
    desc_low = desc.lower()

    for required_tok in (
        "conv_id=<SEU_SUBAGENT_ID_NAO_RAIZ>",
        "reachability: list[str]",
        "vision_alignment: str",
        "verifications: list[dict]",
    ):
        assert required_tok in desc, f"record_review_verdict description sem token '{required_tok}'"

    assert "evidence" in desc_low and "objeto json" in desc_low and "não string" in desc_low
    assert "target_id" in desc_low and ">= 2" in desc_low

    props = rev["inputSchema"]["properties"]
    assert props["evidence"]["type"] == "object"
    assert "não string" in str(props["evidence"].get("description", "")).lower()
    target_id_schema = props["verifications"]["items"]["properties"]["target_id"]
    assert target_id_schema["type"] == "string"
    assert target_id_schema["minLength"] == MIN_TARGET_ID_LEN == 2


def test_c0036_04_git_ls_files_readonly_allowed_and_attack_vectors_blocked() -> None:
    assert "ls-files" in SAFE_GIT_READONLY_SUBCOMMANDS
    assert "git ls-files" in SAFE_READONLY_PREFIXES

    allowed_cmds = (
        "git ls-files",
        "git ls-files src/",
        "git ls-files --cached --others --exclude-standard",
        "git ls-files -o --exclude-standard",
        "git ls-files -- src/foo.py",
        "git ls-files src/FooX.py",
        "git ls-files --exclude=FooX",
        "git ls-files -- -Xliteral",
        'git ls-files -x "*.pyc"',
        "git ls-files src/foo..bar.py",
        "git -C repo ls-files --cached --others --exclude-standard",
        'git -C "C:\\repo\\app" ls-files src/',
        "git.exe -C repo ls-files --others --exclude-standard",
        "git ls-files | Select-Object -First 10",
        "git log HEAD..main",
    )
    for cmd in allowed_cmds:
        assert is_safe_readonly_command(cmd) is True, f"Comando RO seguro bloqueado: {cmd}"

    blocked_cmds = (
        "git ls-files --exclude-from=/etc/passwd",
        "git ls-files --exclude-from /etc/passwd",
        'git ls-files --exclude-from="/etc/passwd"',
        'git ls-files "--exclude-from=/etc/passwd"',
        "git ls-files --exclude-f=/etc/passwd",
        "git ls-files --exclude-fr /etc/passwd",
        "git -C repo ls-files --exclude-f=/etc/passwd",
        "git ls-files --exclude-per-directory=.gitignore",
        "git ls-files --exclude-per-directory /etc/passwd",
        "git ls-files --exclude-p=.gitignore",
        "git -C repo ls-files --exclude-from=/etc/passwd",
        "git -C repo ls-files --exclude-per-directory=.gitignore",
        "git -C repo ls-files --exclude-p=.gitignore",
        "git ls-files -X /etc/passwd",
        "git ls-files -X=/etc/passwd",
        "git ls-files -oX /etc/passwd",
        "git ls-files -oiX /etc/passwd",
        "git ls-files -mX/path",
        "git ls-files -oX/etc/passwd",
        "git ls-files -iX /etc/passwd",
        "git ls-files --cached -oX /etc/passwd",
        "git ls-files -o --exclude-f=/etc/passwd",
        "git -C repo ls-files -X /etc/passwd",
        "git -C repo ls-files -oX /etc/passwd",
        "git.exe -C repo ls-files -X /etc/passwd",
        "git ls-files ..",
        "git ls-files ../secret",
        "git ls-files -- ../secret",
        "git ls-files a\\..\\secret",
        "git -C repo ls-files ../secret",
        "git -C ../escape ls-files",
        "git -c core.sshCommand=x ls-files",
        "git -c core.fsmonitor=calc ls-files",
        "git ls-files -c",
        "git ls-files --exec=whoami",
        "git ls-files --output=dump.txt",
        "git ls-files | tee out.txt",
        "git ls-files > out.txt",
        "git ls-files; whoami",
    )
    for cmd in blocked_cmds:
        assert is_safe_readonly_command(cmd) is False, f"Vetor perigoso liberado: {cmd}"


@settings(max_examples=20, deadline=None, database=None)
@given(repo_dir=_SAFE_REL_PATH, target_path=_SAFE_REL_PATH, ext_file=_EXT_FILE_PATH)
def test_c0036_04_property_git_ls_files_safe_vs_exclude_file_reads(
    repo_dir: str,
    target_path: str,
    ext_file: str,
) -> None:
    assert is_safe_readonly_command(f"git ls-files {target_path}") is True
    assert is_safe_readonly_command(f"git ls-files -- {target_path}") is True
    assert is_safe_readonly_command(f"git -C {repo_dir} ls-files --cached {target_path}") is True
    assert is_safe_readonly_command(f"git ls-files --exclude-from={ext_file}") is False
    assert is_safe_readonly_command(f"git ls-files --exclude-f={ext_file}") is False
    assert is_safe_readonly_command(f"git ls-files --exclude-p={ext_file}") is False
    assert is_safe_readonly_command(f"git -C {repo_dir} ls-files --exclude-per-directory={ext_file}") is False
    assert is_safe_readonly_command(f"git ls-files -X {ext_file}") is False
    assert is_safe_readonly_command(f"git ls-files -oX {ext_file}") is False
    assert is_safe_readonly_command(f"git ls-files ../{target_path}") is False
    assert is_safe_readonly_command(f"git ls-files -- ../{target_path}") is False


def test_c0036_04_prompt_hygiene_global_budget_and_links() -> None:
    doc_writer = (ROOT / "agents" / "doc-writer.md").read_text(encoding="utf-8")
    spec_reviewer = (ROOT / "agents" / "spec-reviewer.md").read_text(encoding="utf-8")
    test_engineer = (ROOT / "agents" / "test-engineer.md").read_text(encoding="utf-8")

    # 1) doc-writer: prioriza audit_markdown_links e evita .pytest_cache na raiz
    assert "audit_markdown_links" in doc_writer
    assert "-p no:cacheprovider" in doc_writer
    assert ".pytest_cache" in doc_writer

    # 2) spec-reviewer: python nu em smoke-probe + evidence objeto JSON dict + target_id >= 2
    spec_low = spec_reviewer.lower()
    assert "smoke-probe" in spec_reviewer
    assert "`python` nu" in spec_low or "python nu" in spec_low
    assert ".venv" in spec_reviewer and "nunca caminho absoluto" in spec_low
    assert "objeto json" in spec_low and "não string" in spec_low
    assert "target_id" in spec_reviewer and ">= 2" in spec_reviewer

    # 3) test-engineer: -p no:cacheprovider + HYPOTHESIS_STORAGE_DIRECTORY fora da raiz
    assert "-p no:cacheprovider" in test_engineer
    assert "HYPOTHESIS_STORAGE_DIRECTORY" in test_engineer
    assert ".pytest_cache" in test_engineer and ".hypothesis" in test_engineer

    # 4) Orçamento global (10 agentes, 15 skills, 30 MCP tools, <= 80L/120L, agents <= 38000B) e links válidos
    agent_paths = sorted((ROOT / "agents").glob("*.md"))
    skill_paths = sorted((ROOT / "skills").glob("*/SKILL.md"))
    assert len(agent_paths) == 10
    assert len(skill_paths) == 15
    assert sum(len(p.read_bytes()) for p in agent_paths) <= 38000

    prompt_files: dict[str, str] = {"rules/AGENTS.md": (ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")}
    for path in (*agent_paths, *skill_paths):
        prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")

    budget = audit_prompt_budget(
        prompt_files,
        {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
        max_bytes_map={"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216},
        max_category_total_bytes_map={"agents": 38000},
    )
    assert budget["ok"] is True and budget["violations"] == []
    assert budget["category_bytes"]["agents"] <= 38000

    links = audit_markdown_links(str(ROOT))
    assert links["ok"] is True and links["broken_links"] == []


def test_c0036_04_orchestrator_parallel_dag_tdd_wave_policy_and_byte_budgets() -> None:
    orch_path = ROOT / "agents" / "orchestrator.md"
    raw_bytes = orch_path.read_bytes()
    orch_text = raw_bytes.decode("utf-8")

    # 1) Passo 4 do Fluxo Padrão explicita Red→Green paralelo por coder em ondas do DAG sem serializar test-engineer
    flow_match = re.search(
        r"(?im)^## 3\. Fluxo Padrão Sem Falso-Verde[^\r\n]*\r?\n(.*?)(?=\r?\n##\s|\Z)",
        orch_text,
        re.DOTALL,
    )
    assert flow_match is not None, "Seção '## 3. Fluxo Padrão Sem Falso-Verde' ausente em agents/orchestrator.md"
    step4_match = re.search(r"(?m)^4\.\s+(.+)$", flow_match.group(0))
    assert step4_match is not None, "Passo 4 ausente em '## 3. Fluxo Padrão Sem Falso-Verde'"

    step4 = step4_match.group(1)
    step4_low = step4.lower()
    assert "ondas paralelas" in step4_low and "dag" in step4_low
    assert "coder" in step4 and "red→green" in step4_low
    assert "sem serializar" in step4_low and "test-engineer" in step4 and "antes da onda" in step4_low
    assert "sequencial" in step4_low and "passagem única" in step4_low and "e2e" in step4_low
    assert "suite-cli verify" in step4 and "doc-writer" in step4 and 'Model="flash"' in step4 and "em paralelo" in step4_low

    # 2) Tetos individuais (<= 120L, <= 9216B raw e UTF-8) e teto global de agents (<= 38000B)
    assert len(orch_text.splitlines()) <= 120
    assert len(raw_bytes) <= 9216, f"agents/orchestrator.md excedeu 9216B raw: {len(raw_bytes)}B"
    orch_utf8_len = len(orch_text.encode("utf-8"))
    assert orch_utf8_len <= 9216, f"agents/orchestrator.md excedeu 9216B UTF-8: {orch_utf8_len}B"

    agent_paths = sorted((ROOT / "agents").glob("*.md"))
    assert len(agent_paths) == 10
    assert sum(len(p.read_bytes()) for p in agent_paths) <= 38000
    assert sum(len(p.read_text(encoding="utf-8").encode("utf-8")) for p in agent_paths) <= 38000

    prompt_files: dict[str, str] = {"rules/AGENTS.md": (ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")}
    for path in (*agent_paths, *sorted((ROOT / "skills").glob("*/SKILL.md"))):
        prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
    budget = audit_prompt_budget(
        prompt_files,
        {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85},
        max_bytes_map={"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216},
        max_category_total_bytes_map={"agents": 38000},
    )
    assert budget["ok"] is True and budget["violations"] == []
    assert budget["files"]["agents/orchestrator.md"]["bytes"] <= 9216
    assert budget["category_bytes"]["agents"] <= 38000

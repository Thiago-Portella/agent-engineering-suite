# Role: controller
"""Instrumento de voo único do repositório agent-engineering-suite (doctor e check)."""

import argparse, json, os, re, sqlite3, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite.adapters.plugin_data_paths import presence_db_path
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.code_hygiene_policy import MAX_NEW_FILE_LINES, MAX_TEST_FILE_LINES
from suite.policies.context_mvi_policy import audit_plugin_catalog_sync
from suite.policies.markdown_link_policy import audit_prompt_budget
from suite.policies.mcp_tools_catalog import TOOLS_CATALOG
from suite.policies.mutation_policy import audit_test_suite_rigor
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.test_speed_policy import audit_test_speed_antipatterns, evaluate_pytest_durations_output
from suite.policies.update_schedule_policy import compute_requirements_digest
from suite.services.project_db_service import project_query
from suite.services.smoke_probe_service import run_repo_static_gate
from suite.services.task_workspace_service import audit_markdown_links

VALID_ROLES = {"entity", "value", "policy", "port", "adapter", "service", "controller"}
FORBIDDEN_STEMS = {"utils", "util", "helpers", "helper", "common", "shared", "misc"}
SKIP_WALK_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".hypothesis", ".tmp"}
FORBIDDEN_TREE_DIRS = {".hypothesis", ".pytest_cache", ".ruff_cache", "state", "logs"}
ALLOWED_REPO_DBS = {".agents/project.db", ".agents/project.db-wal", ".agents/project.db-shm"}
ROLE_RE = re.compile(r"^\s*#\s*Role:\s*([a-zA-Z_]+)", re.IGNORECASE)
PURE_IO_RE = re.compile(r"^\s*(?:import|from)\s+(os|sys|subprocess|sqlite3|pathlib|shutil|tempfile|socket|urllib)\b")
SERVICE_IO_RE = re.compile(r"^\s*(?:import|from)\s+(sqlite3|subprocess|pathlib|shutil|tempfile)\b")
CONTROLLER_ADAPTER_RE = re.compile(r"^\s*(?:import|from)\s+suite\.adapters\b")
PROMPT_MAX_LINES = {"agents": 80, "agents/orchestrator.md": 120, "skills": 120, "rules": 85}
PROMPT_MAX_BYTES = {"rules/AGENTS.md": 8192, "agents/orchestrator.md": 9216}
PROMPT_MAX_CATEGORY_BYTES = {"agents": 38000}


def _collect_repo_snapshot() -> dict[str, Any]:
    """Percorre a árvore do repositório uma única vez e lê cada .py de src/, tools/ e tests/ em memória."""
    tracked: dict[str, tuple[Path, str]] = {}
    prod_map, test_map = {}, {}
    all_py, forbidden_dirs, forbidden_dbs = [], [], []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        base = Path(dirpath)
        rel_dir = "" if base == ROOT else base.relative_to(ROOT).as_posix()
        forbidden_dirs.extend(f"{rel_dir}/{d}" if rel_dir else d for d in dirnames if d in FORBIDDEN_TREE_DIRS)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_WALK_DIRS)
        for fname in sorted(filenames):
            rel, low = (f"{rel_dir}/{fname}" if rel_dir else fname), fname.lower()
            if low.endswith((".db", ".sqlite", ".db-wal", ".db-shm")) and rel not in ALLOWED_REPO_DBS:
                forbidden_dbs.append(rel)
            if not low.endswith(".py"):
                continue
            fpath = base / fname
            all_py.append((rel, fpath.stem.lower()))
            if rel.startswith(("src/", "tools/")):
                text = fpath.read_text(encoding="utf-8")
                tracked[rel] = (fpath, text)
                if rel.startswith("src/"):
                    prod_map[fpath.as_posix()] = text
            elif rel_dir == "tests" or rel_dir.startswith("tests/"):
                test_map[fpath.as_posix()] = fpath.read_text(encoding="utf-8")
    return {"tracked": tracked, "prod_map": prod_map, "test_map": test_map, "all_py": all_py, "forbidden_dirs": forbidden_dirs, "forbidden_dbs": forbidden_dbs}


def check_roles(snapshot: dict[str, Any] | None = None) -> list[str]:
    snap = snapshot or _collect_repo_snapshot()
    errors: list[str] = []
    for rel, (_, text) in sorted(snap["tracked"].items()):
        lines = text.splitlines()
        matches = [m.group(1).lower() for line in lines[:5] if (m := ROLE_RE.match(line))]
        role = matches[0] if matches else None
        if role not in VALID_ROLES:
            errors.append(f"{rel}: '# Role:' ausente nas primeiras 5 linhas ou inválido ({role}).")
            continue
        errors.extend(f"{rel}: {e}" for e in validate_python_ast_guard(rel, text))
        for idx, line in enumerate(lines, 1):
            if role in {"policy", "value"} and PURE_IO_RE.match(line):
                errors.append(f"{rel}:{idx}: '{role}' importa I/O proibido ('{line.strip()}').")
            elif role == "service" and SERVICE_IO_RE.match(line):
                errors.append(f"{rel}:{idx}: 'service' importa I/O direto ('{line.strip()}').")
            elif role == "controller" and rel.startswith("src/") and CONTROLLER_ADAPTER_RE.match(line):
                errors.append(f"{rel}:{idx}: 'controller' importa adapter pulando service.")
    return errors


def check_line_limits(snapshot: dict[str, Any] | None = None) -> list[str]:
    snap = snapshot or _collect_repo_snapshot()
    prod_errs = [
        f"{rel}: {n} linhas excede o teto de {MAX_NEW_FILE_LINES}."
        for rel, (_, txt) in sorted(snap["tracked"].items())
        if (n := len(txt.splitlines())) > MAX_NEW_FILE_LINES
    ]
    test_errs = [
        f"{Path(fp).relative_to(ROOT).as_posix()}: {n} linhas excede o teto de {MAX_TEST_FILE_LINES}."
        for fp, txt in sorted(snap["test_map"].items())
        if (n := len(txt.splitlines())) > MAX_TEST_FILE_LINES
    ]
    return prod_errs + test_errs


def check_forbidden_filenames(snapshot: dict[str, Any] | None = None) -> list[str]:
    snap = snapshot or _collect_repo_snapshot()
    return [f"{rel}: nome de gaveta semântica proibido." for rel, stem in snap["all_py"] if stem in FORBIDDEN_STEMS]


def check_architecture_map(snapshot: dict[str, Any] | None = None) -> list[str]:
    actual = set((snapshot or _collect_repo_snapshot())["tracked"].keys())
    core = ProjectDbCoreAdapter()
    if not core.has_project_store(ROOT):
        return ["Nenhum .agents/project.sql/.db encontrado; execute project_init ou project_migrate_legacy."]
    core.ensure_db(ROOT)
    mapped = {str(row["path"]) for row in project_query(str(ROOT), sql="SELECT path FROM modules WHERE status = 'active'", limit=1000)["rows"]}
    return [f"Ausente de .agents/project.sql (modules): {m}" for m in sorted(actual - mapped)] + [
        f"Órfão em .agents/project.sql (modules): {o}" for o in sorted(mapped - actual)
    ]


def check_manual_and_rigor(snapshot: dict[str, Any] | None = None) -> list[str]:
    snap = snapshot or _collect_repo_snapshot()
    prod_map, test_map, errors = snap["prod_map"], snap["test_map"], []
    rules = ROOT / "rules" / "AGENTS.md"
    if not rules.is_file():
        return ["rules/AGENTS.md ausente."]
    rtext = rules.read_text(encoding="utf-8")
    errors.extend(f"rules/AGENTS.md não documenta '{t}'." for t in ("**Decided**", "Role:", "primeiras 5 linhas", "350", "tools/dev.py check", "PRESENCE-MESH") if t not in rtext)
    if "Idioma Obrigatório do Raciocínio Interno" in rtext:
        errors.append("rules/AGENTS.md não deve impor idioma global de thinking.")
    for p_rel, p_src in prod_map.items():
        if "DETACHED_PROCESS" in p_src:
            errors.append(f"{p_rel}: uso proibido de DETACHED_PROCESS (abre janela no Windows).")
        if not p_rel.endswith("silent_subprocess_adapter.py") and re.search(r"^\s*(?:import|from)\s+subprocess\b", p_src, re.M):
            errors.append(f"{p_rel}: deve usar silent_subprocess_adapter em vez de subprocess direto.")
    for t_fp, t_src in sorted(snap["test_map"].items()):
        t_rel = Path(t_fp).relative_to(ROOT).as_posix()
        errors.extend(f"{t_rel}: {e}" for e in validate_python_ast_guard(t_rel, t_src))
    errors.extend(audit_test_suite_rigor(test_map, prod_map))
    errors.extend(audit_test_speed_antipatterns(test_map))
    req_sha_file = ROOT / "requirements.sha256"
    expected_sha = compute_requirements_digest((ROOT / "requirements.txt").read_text(encoding="utf-8"))
    if not req_sha_file.is_file() or req_sha_file.read_text(encoding="utf-8").strip() != expected_sha:
        errors.append("requirements.sha256 ausente ou dessincronizado com requirements.txt.")
    errors.extend(f"Link Markdown quebrado em {i['file']}:{i['line']} -> {i['target']}" for i in audit_markdown_links(str(ROOT))["broken_links"])
    agents = {p.stem for p in (ROOT / "agents").glob("*.md")} if (ROOT / "agents").is_dir() else set()
    skills = {p.name for p in (ROOT / "skills").iterdir() if p.is_dir()} if (ROOT / "skills").is_dir() else set()
    orch_txt = (ROOT / "agents" / "orchestrator.md").read_text(encoding="utf-8") if (ROOT / "agents" / "orchestrator.md").is_file() else ""
    manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8")) if (ROOT / "plugin.json").is_file() else {}
    readme_txt = (ROOT / "README.md").read_text(encoding="utf-8") if (ROOT / "README.md").is_file() else ""
    errors.extend(audit_plugin_catalog_sync(agents, skills, rtext, orch_txt, manifest, readme_txt, tool_count=len(TOOLS_CATALOG))["violations"])
    prompt_files = snap.get("prompt_files")
    if prompt_files is None:
        prompt_files = {"rules/AGENTS.md": rtext}
        for pattern in ("agents/*.md", "skills/*/SKILL.md"):
            for path in sorted(ROOT.glob(pattern)):
                prompt_files[path.relative_to(ROOT).as_posix()] = path.read_text(encoding="utf-8")
    errors.extend(
        audit_prompt_budget(
            prompt_files,
            PROMPT_MAX_LINES,
            max_bytes_map=PROMPT_MAX_BYTES,
            max_category_total_bytes_map=PROMPT_MAX_CATEGORY_BYTES,
        )["violations"]
    )
    return errors


def check_clean_tree_and_sqlite(snapshot: dict[str, Any] | None = None) -> list[str]:
    snap = snapshot or _collect_repo_snapshot()
    errors = [f"Diretório mutável/cache proibido no repo: {rel}" for rel in snap["forbidden_dirs"]] + [
        f"Banco SQLite proibido dentro da árvore Git: {rel}" for rel in snap["forbidden_dbs"]
    ]
    core = ProjectDbCoreAdapter()
    if core.project_db_path(ROOT).is_file():
        integ = core.check_integrity(ROOT)
        if integ["integrity_check"] != ["ok"]:
            errors.append(f"Falha integrity_check em .agents/project.db: {integ['integrity_check']}")
        if integ["foreign_key_check"]:
            errors.append(f"Violação foreign_key_check em .agents/project.db: {len(integ['foreign_key_check'])}")
    ext_db = presence_db_path()
    if ext_db.is_file():
        with closing(sqlite3.connect(str(ext_db), timeout=5.0)) as conn:
            conn.execute("PRAGMA foreign_keys=ON;")
            if conn.execute("PRAGMA integrity_check;").fetchall() != [("ok",)]:
                errors.append(f"Falha integrity_check em {ext_db}")
            if conn.execute("PRAGMA foreign_key_check;").fetchall() != []:
                errors.append(f"Violação foreign_key_check em {ext_db}")
    return errors


def _run_test_shard(idx: int, shard_files: list[str], run_tmp: Path) -> Any:
    wdir, data_dir = run_tmp / f"shard_{idx}", run_tmp / f"shard_{idx}" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ, "SUITE_DATA_DIR": str(data_dir), "PLUGIN_DATA": str(data_dir),
        "HYPOTHESIS_STORAGE_DIRECTORY": str(wdir / "hypothesis_storage"),
        "PYTHONPYCACHEPREFIX": str(wdir / "pycache"), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    cmd = [
        sys.executable, "-B", "-m", "pytest", "-p", "hypothesis.extra.pytestplugin",
        "-p", "no:cacheprovider", "--basetemp", str(wdir / "pytest_tmp"), "-q", "--durations=10",
        *(str(ROOT / rel) for rel in shard_files),
    ]
    return run_silent(cmd, cwd=wdir, env=env, timeout=300.0)


def _estimate_test_weight(rel: str) -> int:
    text = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
    heavy_hits = sum(text.count(tok) for tok in ("subprocess", "run_silent", "fast_git_repo", "EnvBuilder", "run_isolated_mutation_trial"))
    return len(text) + heavy_hits * 25000


def run_all_tests() -> int:
    test_files = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "tests").glob("test_*.py"))
    if not test_files:
        print("[CHECK FAIL] Nenhum arquivo tests/test_*.py encontrado.")
        return 1
    run_tmp = Path(os.environ.get("SUITE_DATA_DIR") or tempfile.gettempdir()) / "suite_test_runner"
    run_tmp.mkdir(parents=True, exist_ok=True)
    n_workers = min(2, max(1, os.cpu_count() or 2), len(test_files))
    weighted = sorted(((_estimate_test_weight(rel), rel) for rel in test_files), key=lambda item: (-item[0], item[1]))
    shards: list[list[str]] = [[] for _ in range(n_workers)]
    loads = [0] * n_workers
    for weight, rel in weighted:
        tgt = min(range(n_workers), key=loads.__getitem__)
        shards[tgt].append(rel)
        loads[tgt] += weight
    for shard in shards:
        shard.sort()
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        results = [fut.result() for fut in [pool.submit(_run_test_shard, idx, shard, run_tmp) for idx, shard in enumerate(shards)]]
    elapsed = time.time() - t0
    first_rc, total_passed = 0, 0
    for idx, proc in enumerate(results):
        print(f"--- shard {idx} ({len(shards[idx])} arquivos) ---")
        if proc.stdout:
            print(proc.stdout, end="")
            if matches := re.findall(r"(\d+)\s+passed\b", proc.stdout):
                total_passed += int(matches[-1])
        if proc.stderr and proc.returncode != 0:
            print(proc.stderr, file=sys.stderr, end="")
        if proc.returncode != 0 and first_rc == 0:
            first_rc = proc.returncode
    if first_rc != 0:
        return first_rc
    speed_errs: list[str] = []
    for proc in results:
        speed_errs.extend(evaluate_pytest_durations_output(proc.stdout, max_single_test_sec=4.0, max_total_suite_sec=40.0, elapsed_sec=elapsed))
    if elapsed > 40.0 and not any("Suíte completa levou" in e for e in speed_errs):
        speed_errs.extend(evaluate_pytest_durations_output("", max_single_test_sec=4.0, max_total_suite_sec=40.0, elapsed_sec=elapsed))
    print(f"[PARALLEL PYTEST] {total_passed} passed em {n_workers} shards concluídos em {elapsed:.2f}s")
    for serr in speed_errs:
        print(serr)
    return 1 if speed_errs else 0


def cmd_doctor(snapshot: dict[str, Any] | None = None) -> int:
    errors: list[str] = [f"Python >= 3.11 requerido; atual: {sys.version}"] if sys.version_info < (3, 11) else []
    with closing(sqlite3.connect(":memory:")) as mem:
        if mem.execute("PRAGMA integrity_check;").fetchall() != [("ok",)] or mem.execute("PRAGMA foreign_key_check;").fetchall() != []:
            errors.append("Falha de sanidade do motor SQLite local.")
    errors.extend(check_clean_tree_and_sqlite(snapshot))
    if errors:
        for e in errors:
            print(f"[DOCTOR FAIL] {e}")
        return 1
    print("[DOCTOR OK] Ambiente saudável e árvore Git imaculada.")
    return 0


def cmd_check() -> int:
    snap = _collect_repo_snapshot()
    if cmd_doctor(snap) != 0:
        return 1
    errors = check_roles(snap) + check_line_limits(snap) + check_forbidden_filenames(snap) + check_architecture_map(snap) + check_manual_and_rigor(snap)
    if errors:
        for err in errors:
            print(f"[CHECK FAIL] {err}")
        return 1
    static_res = run_repo_static_gate(str(ROOT), "python")
    if not static_res.get("ok"):
        detail = str(static_res.get("error") or static_res.get("failures") or "falha desconhecida")
        print(f"[CHECK FAIL] Análise estática falhou: {detail}")
        return 1
    rc = run_all_tests()
    if rc != 0:
        return rc
    if check_clean_tree_and_sqlite():
        print("[CHECK FAIL] Suíte de testes sujou a árvore do repositório.")
        return 1
    print("[CHECK OK] Todos os gates arquiteturais e testes passaram com sucesso.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Dev flight instrument for agent-engineering-suite")
    parser.add_argument("command", choices=["doctor", "check"])
    args = parser.parse_args()
    return cmd_doctor() if args.command == "doctor" else cmd_check()


if __name__ == "__main__":
    raise SystemExit(main())

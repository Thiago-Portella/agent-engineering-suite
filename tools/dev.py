# Role: controller
"""
Instrumento de voo único do repositório agent-engineering-suite.
Executa doctor e check (Role: nas 5 primeiras linhas, fronteiras arquiteturais,
<= 250 linhas, paridade Spec/Arquitetura, rigor de testes e pytest com cache fora do repo).
"""

import argparse
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite.adapters.plugin_data_paths import presence_db_path
from suite.adapters.silent_subprocess_adapter import run_silent
from suite.policies.mutation_policy import audit_test_suite_rigor
from suite.policies.python_ast_guard import validate_python_ast_guard
from suite.policies.test_speed_policy import audit_test_speed_antipatterns, evaluate_pytest_durations_output
from suite.policies.update_schedule_policy import compute_requirements_digest
from suite.services.task_workspace_service import audit_markdown_links

VALID_ROLES = {"entity", "value", "policy", "port", "adapter", "service", "controller"}
FORBIDDEN_STEMS = {"utils", "util", "helpers", "helper", "common", "shared", "misc"}
ROLE_RE = re.compile(r"^\s*#\s*Role:\s*([a-zA-Z_]+)", re.IGNORECASE)
PURE_IO_RE = re.compile(r"^\s*(?:import|from)\s+(os|sys|subprocess|sqlite3|pathlib|shutil|tempfile|socket|urllib)\b")
SERVICE_IO_RE = re.compile(r"^\s*(?:import|from)\s+(sqlite3|subprocess|pathlib|shutil|tempfile)\b")
CONTROLLER_ADAPTER_RE = re.compile(r"^\s*(?:import|from)\s+suite\.adapters\b")


def _tracked_py_files() -> list[Path]:
    files: list[Path] = []
    for folder in ("src", "tools"):
        base = ROOT / folder
        if base.exists():
            files.extend(sorted(base.rglob("*.py")))
    return files


def check_roles() -> list[str]:
    errors: list[str] = []
    for f in _tracked_py_files():
        text = f.read_text(encoding="utf-8")
        lines = text.splitlines()
        role = None
        for line in lines[:5]:
            m = ROLE_RE.match(line)
            if m:
                role = m.group(1).lower()
                break
        rel = f.relative_to(ROOT).as_posix()
        if role not in VALID_ROLES:
            errors.append(f"{rel}: '# Role:' ausente nas primeiras 5 linhas ou inválido ({role}).")
            continue
        for ast_err in validate_python_ast_guard(rel, text):
            errors.append(f"{rel}: {ast_err}")
        for idx, line in enumerate(lines, 1):
            if role in {"policy", "value"} and PURE_IO_RE.match(line):
                errors.append(f"{rel}:{idx}: '{role}' importa I/O proibido ('{line.strip()}').")
            elif role == "service" and SERVICE_IO_RE.match(line):
                errors.append(f"{rel}:{idx}: 'service' importa I/O direto ('{line.strip()}').")
            elif role == "controller" and rel.startswith("src/") and CONTROLLER_ADAPTER_RE.match(line):
                errors.append(f"{rel}:{idx}: 'controller' importa adapter pulando service.")
    return errors


def check_line_limits() -> list[str]:
    errors: list[str] = []
    test_files = sorted((ROOT / "tests").glob("*.py")) if (ROOT / "tests").is_dir() else []
    for f in [*_tracked_py_files(), *test_files]:
        count = len(f.read_text(encoding="utf-8").splitlines())
        if count > 250:
            errors.append(f"{f.relative_to(ROOT).as_posix()}: {count} linhas excede o teto de 250.")
    return errors


def check_forbidden_filenames() -> list[str]:
    errors: list[str] = []
    for f in ROOT.rglob("*.py"):
        if any(p in f.parts for p in (".venv", "venv", ".git", "__pycache__")):
            continue
        if f.stem.lower() in FORBIDDEN_STEMS:
            errors.append(f"{f.relative_to(ROOT).as_posix()}: nome de gaveta semântica proibido.")
    return errors


def check_architecture_map() -> list[str]:
    arch = ROOT / "docs" / "ARCHITECTURE.md"
    tech = ROOT / "specs" / "0001-tech.md"
    if not arch.is_file() or not tech.is_file():
        return ["docs/ARCHITECTURE.md ou specs/0001-tech.md ausente."]
    arch_text = arch.read_text(encoding="utf-8")
    tech_text = tech.read_text(encoding="utf-8")
    errors: list[str] = []
    if "Descrição Textual da Arquitetura" not in arch_text:
        errors.append("docs/ARCHITECTURE.md sem seção textual acessível.")
    mapped_arch = set(re.findall(r"`((?:src|tools)/[^`]+\.py)`", arch_text))
    mapped_tech = set(re.findall(r"\|\s*`((?:src|tools)/[^`]+\.py)`\s*\|", tech_text))
    actual = {f.relative_to(ROOT).as_posix() for f in _tracked_py_files()}
    for missing in sorted(actual - mapped_arch):
        errors.append(f"Ausente de docs/ARCHITECTURE.md: {missing}")
    for orphan in sorted(mapped_arch - actual):
        errors.append(f"Órfão em docs/ARCHITECTURE.md: {orphan}")
    if mapped_arch != mapped_tech:
        diff = mapped_arch ^ mapped_tech
        errors.append(f"Divergência entre specs/0001-tech.md e docs/ARCHITECTURE.md: {sorted(diff)}")
    return errors


def check_manual_and_rigor() -> list[str]:
    errors: list[str] = []
    rules = ROOT / "rules" / "AGENTS.md"
    if not rules.is_file():
        return ["rules/AGENTS.md ausente."]
    rtext = rules.read_text(encoding="utf-8")
    for token in ("**Decided**", "Role:", "primeiras 5 linhas", "250", "tools/dev.py check", "PRESENCE-MESH"):
        if token not in rtext:
            errors.append(f"rules/AGENTS.md não documenta '{token}'.")
    if "Idioma Obrigatório do Raciocínio Interno" in rtext:
        errors.append("rules/AGENTS.md não deve impor idioma global de thinking.")

    prod_map = {f.as_posix(): f.read_text(encoding="utf-8") for f in (ROOT / "src").rglob("*.py")}
    for p_rel, p_src in prod_map.items():
        if "DETACHED_PROCESS" in p_src:
            errors.append(f"{p_rel}: uso proibido de DETACHED_PROCESS (abre janela no Windows).")
        if not p_rel.endswith("silent_subprocess_adapter.py") and re.search(r"^\s*(?:import|from)\s+subprocess\b", p_src, re.M):
            errors.append(f"{p_rel}: deve usar silent_subprocess_adapter em vez de subprocess direto.")
    test_map = {f.as_posix(): f.read_text(encoding="utf-8") for f in (ROOT / "tests").glob("*.py")}
    errors.extend(audit_test_suite_rigor(test_map, prod_map))
    errors.extend(audit_test_speed_antipatterns(test_map))
    req_sha_file = ROOT / "requirements.sha256"
    expected_sha = compute_requirements_digest((ROOT / "requirements.txt").read_text(encoding="utf-8"))
    if not req_sha_file.is_file() or req_sha_file.read_text(encoding="utf-8").strip() != expected_sha:
        errors.append("requirements.sha256 ausente ou dessincronizado com requirements.txt.")
    link_report = audit_markdown_links(str(ROOT))
    for item in link_report["broken_links"]:
        errors.append(f"Link Markdown quebrado em {item['file']}:{item['line']} -> {item['target']}")
    return errors


def check_clean_tree_and_sqlite() -> list[str]:
    errors: list[str] = []
    forbidden_dirs = {".hypothesis", ".pytest_cache", ".ruff_cache", "state", "logs"}
    for sub in ROOT.rglob("*"):
        if ".git" in sub.parts:
            continue
        if sub.is_dir() and sub.name in forbidden_dirs:
            errors.append(f"Diretório mutável/cache proibido no repo: {sub.relative_to(ROOT).as_posix()}")
        if sub.is_file() and sub.suffix.lower() in {".db", ".sqlite"}:
            errors.append(f"Banco SQLite proibido dentro da árvore Git: {sub.relative_to(ROOT).as_posix()}")

    ext_db = presence_db_path()
    if ext_db.is_file():
        with closing(sqlite3.connect(str(ext_db), timeout=5.0)) as conn:
            conn.execute("PRAGMA foreign_keys=ON;")
            if conn.execute("PRAGMA integrity_check;").fetchall() != [("ok",)]:
                errors.append(f"Falha integrity_check em {ext_db}")
            if conn.execute("PRAGMA foreign_key_check;").fetchall() != []:
                errors.append(f"Violação foreign_key_check em {ext_db}")
    return errors


def run_all_tests() -> int:
    run_tmp = Path(os.environ.get("SUITE_DATA_DIR") or tempfile.gettempdir()) / "suite_test_runner"
    run_tmp.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({"HYPOTHESIS_STORAGE_DIRECTORY": str(run_tmp / "hypothesis_storage"), "PYTHONPYCACHEPREFIX": str(run_tmp / "pycache"), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    t0 = time.time()
    proc = run_silent(
        [sys.executable, "-m", "pytest", "-p", "hypothesis.extra.pytestplugin", "-p", "no:cacheprovider", str(ROOT / "tests"), "-q", "--durations=5"],
        cwd=run_tmp,
        env=env,
        timeout=300.0,
    )
    elapsed = time.time() - t0
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr and proc.returncode != 0:
        print(proc.stderr, file=sys.stderr, end="")
    if proc.returncode != 0:
        return proc.returncode
    speed_errs = evaluate_pytest_durations_output(
        proc.stdout, max_single_test_sec=4.0, max_total_suite_sec=25.0, elapsed_sec=elapsed
    )
    for serr in speed_errs:
        print(serr)
    return 1 if speed_errs else 0


def cmd_doctor() -> int:
    errors: list[str] = []
    if sys.version_info < (3, 11):
        errors.append(f"Python >= 3.11 requerido; atual: {sys.version}")
    with closing(sqlite3.connect(":memory:")) as mem:
        ok = mem.execute("PRAGMA integrity_check;").fetchall()
        fk = mem.execute("PRAGMA foreign_key_check;").fetchall()
    if ok != [("ok",)] or fk != []:
        errors.append("Falha de sanidade do motor SQLite local.")
    errors.extend(check_clean_tree_and_sqlite())
    if errors:
        for e in errors:
            print(f"[DOCTOR FAIL] {e}")
        return 1
    print("[DOCTOR OK] Ambiente saudável e árvore Git imaculada.")
    return 0


def cmd_check() -> int:
    if cmd_doctor() != 0:
        return 1
    errors = (
        check_roles()
        + check_line_limits()
        + check_forbidden_filenames()
        + check_architecture_map()
        + check_manual_and_rigor()
    )
    if errors:
        for err in errors:
            print(f"[CHECK FAIL] {err}")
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

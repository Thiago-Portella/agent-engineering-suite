# Role: policy
"""Políticas puras de normalização de caminhos, resumo de tarefas e caminhos de artefato."""


def normalize_posix_path(raw_path: str, case_fold: bool = False) -> str:
    """Normaliza separadores para barra POSIX sem realizar chamadas ao sistema operacional."""
    if not raw_path:
        return ""
    norm = raw_path.strip().replace("\\", "/")
    while "//" in norm:
        norm = norm.replace("//", "/")
    if len(norm) > 1 and not norm.endswith(":/"):
        norm = norm.rstrip("/")
    return norm.lower() if case_fold else norm


def extract_stem_and_suffix(file_path: str) -> tuple[str, str, list[str]]:
    """Extrai (stem, suffix_com_ponto, partes_do_caminho) apenas por manipulação de string."""
    norm = normalize_posix_path(file_path)
    if not norm:
        return "", "", []
    parts = [p for p in norm.split("/") if p and p != "."]
    name = parts[-1] if parts else ""
    idx = name.rfind(".")
    if 0 < idx < len(name) - 1 and name[:idx].strip("."):
        return name[:idx], name[idx:].lower(), parts
    return name, "", parts


def extract_task_summary(last_user_input: str, max_len: int = 180) -> str:
    """Compacta o texto da solicitação do usuário em resumo limpo de uma linha."""
    if not last_user_input:
        return ""
    collapsed = " ".join(str(last_user_input).split())
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3].rstrip() + "..."


def compute_relative_repo_path(target_canon: str, workspace_canon: str, repo_canon: str) -> str:
    """Converte um caminho já canônico em caminho relativo ao workspace ou repositório."""
    if not target_canon:
        return ""
    for base in (workspace_canon, repo_canon):
        if base and target_canon.startswith(base + "/"):
            return target_canon[len(base) + 1 :]
        if base and target_canon == base:
            return "."
    return target_canon


def is_canonical_subpath(target_canon: str, parent_canon: str) -> bool:
    """Retorna True se target_canon coincide ou reside dentro de parent_canon."""
    if not target_canon or not parent_canon:
        return False
    return target_canon == parent_canon or target_canon.startswith(parent_canon + "/")


_TEST_DIR_SEGMENTS = frozenset({"tests", "test", "__tests__", "testes"})
_ARCH_ROLE_SUFFIXES = ("_policy", "_adapter", "_service", "_controller", "_entity", "_value", "_port")
_TEST_STEM_SUFFIXES = ("_test", ".test", ".spec")


def is_test_module_path(file_path: str, *, include_conftest: bool = True) -> bool:
    """Classifica de forma única e pura se um caminho relativo representa arquivo de teste (sem falsos positivos em src/test_*_policy.py)."""
    stem, suffix, parts = extract_stem_and_suffix(file_path)
    if not parts:
        return False
    dir_parts = {p.lower() for p in parts[:-1]}
    if dir_parts & _TEST_DIR_SEGMENTS:
        return True
    stem_l = stem.lower()
    if stem_l == "conftest":
        return include_conftest and "src" not in dir_parts
    if stem_l.endswith(_TEST_STEM_SUFFIXES) or (stem_l.endswith("tests") and suffix == ".cs"):
        return True
    if stem_l.startswith("test_"):
        if "src" in dir_parts or (bool(dir_parts) and stem_l.endswith(_ARCH_ROLE_SUFFIXES)):
            return False
        return True
    return False

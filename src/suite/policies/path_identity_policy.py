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
    if "." in name and not name.startswith("."):
        idx = name.rfind(".")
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

# Role: adapter
"""Adaptador focado de verificação física em disco de referências de código e anti-fachada realpath."""

from __future__ import annotations

import logging
import os
import re
import stat
from pathlib import Path

from suite.policies.code_hygiene_policy import LATIN1_TEXT_EXTENSIONS
from suite.policies.review_verification_policy import is_test_path

_LOGGER = logging.getLogger(__name__)
MAX_CODE_REF_FILE_BYTES = 2 * 1024 * 1024
_WINDOWS_RESERVED_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(f"COM{i}" for i in range(0, 10)), *(f"LPT{i}" for i in range(0, 10))}
)
_DISALLOWED_LATIN1_CTRL_RE = re.compile(rb"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]")
_FileId = tuple[int, int] | str


def _norm_real(path_str: str) -> str:
    return os.path.normcase(os.path.realpath(path_str))


def _is_within_root(root_real: str, candidate_real: str) -> bool:
    norm_root = _norm_real(root_real)
    norm_candidate = _norm_real(candidate_real)
    try:
        return os.path.commonpath([norm_root, norm_candidate]) == norm_root
    except ValueError as exc:
        _LOGGER.debug("Caminho '%s' fora da unidade raiz '%s': %s", norm_candidate, norm_root, exc)
        return False


def _ranges_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    return start_a <= end_b and start_b <= end_a


def _physical_file_id(real_file: str, st: os.stat_result) -> _FileId:
    # Usa (st_dev, st_ino) para detectar hardlinks físicos; cai para caminho normalizado se st_ino == 0.
    return (st.st_dev, st.st_ino) if st.st_ino != 0 else _norm_real(real_file)


def _read_text_lines_safe(real_file: str) -> tuple[list[str] | None, _FileId | None, str | None]:
    try:
        with open(real_file, "rb") as raw_handle:
            st = os.fstat(raw_handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None, None, "arquivo inexistente ou não é arquivo regular."
            file_id = _physical_file_id(real_file, st)
            raw = raw_handle.read(MAX_CODE_REF_FILE_BYTES + 1)
    except FileNotFoundError:
        return None, None, "arquivo inexistente ou não é arquivo regular."
    except OSError as exc:
        return None, None, f"falha ao ler arquivo ({exc})."
    if len(raw) > MAX_CODE_REF_FILE_BYTES:
        return None, file_id, f"arquivo excede limite de {MAX_CODE_REF_FILE_BYTES} bytes."
    if b"\x00" in raw:
        return None, file_id, "arquivo binário (byte NUL detectado) não permitido em referência de código."
    try:
        text = raw.decode("utf-8")
        if text.startswith("\ufeff"):
            text = text[1:]
    except UnicodeDecodeError:
        if Path(real_file).suffix.lower() in LATIN1_TEXT_EXTENSIONS and not _DISALLOWED_LATIN1_CTRL_RE.search(raw):
            text = raw.decode("latin-1")
        else:
            return None, file_id, "arquivo binário ou com encoding UTF-8 inválido não permitido em referência de código."
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = norm[:-1].split("\n") if norm.endswith("\n") else (norm.split("\n") if norm else [])
    return lines, file_id, None


def _resolve_workspace_ref(root_real: str, rel_path: str) -> tuple[str | None, str | None, str | None]:
    raw_rel = str(rel_path)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_rel):
        return None, None, "caminho contém caractere de controle inválido."
    if ":" in raw_rel:
        return None, None, "caractere ':' interno (NTFS ADS/drive) não permitido em referência de código."
    norm_rel = raw_rel.replace("\\", "/").strip()
    if not norm_rel or os.path.isabs(norm_rel) or norm_rel.startswith(("/", "~")):
        return None, None, "caminho fora do formato relativo."
    parts = norm_rel.split("/")
    if any(seg in {"", ".", ".."} or seg.endswith((" ", ".")) for seg in parts):
        return None, None, "caminho relativo contém segmento vazio, traversal ou sufixo espaço/ponto inválido."
    if any(seg.rstrip(" .").split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_RESERVED_DEVICES for seg in parts):
        return None, None, "nome de dispositivo reservado não permitido em referência de código."
    candidate_real = os.path.realpath(os.path.join(root_real, *parts))
    if not _is_within_root(root_real, candidate_real):
        return None, None, "caminho escapa do workspace (traversal/symlink)."
    rel_real = os.path.relpath(candidate_real, root_real).replace("\\", "/")
    return _norm_real(candidate_real), rel_real, None


def _check_real_role_path(label: str, rel_real: str) -> str | None:
    if label.endswith(".test_ref") and not is_test_path(rel_real):
        return f"Ref inválida {label}: caminho real resolvido ({rel_real}) não é arquivo real de teste (anti-symlink)."
    if (label.endswith(".writer_ref") or label.endswith(".consumer_ref")) and is_test_path(rel_real):
        return f"Ref inválida {label}: caminho real resolvido ({rel_real}) aponta para arquivo de teste (anti-symlink)."
    return None


def verify_code_refs_on_disk(
    workspace: str | Path,
    parsed_refs: list[tuple[str, str, int, int]],
    row_triples: list[tuple[str, tuple[str, int, int], tuple[str, int, int], tuple[str, int, int]]] | None = None,
) -> list[str]:
    """Valida referências físicas em disco (tamanho, UTF-8 estrito ou latin-1 sem bytes de controle para .int, bordas não-vazias) e anti-fachada por inode."""
    root_real = os.path.realpath(os.path.abspath(os.path.expanduser(str(workspace))))
    errors: list[str] = []
    cache: dict[str, tuple[list[str] | None, _FileId | None, str | None]] = {}

    def _get_cached(real_key: str) -> tuple[list[str] | None, _FileId | None, str | None]:
        if real_key not in cache:
            cache[real_key] = _read_text_lines_safe(real_key)
        return cache[real_key]

    for label, rel_path, start_line, end_line in parsed_refs:
        norm_rel = str(rel_path).replace("\\", "/").strip()
        real_key, rel_real, path_err = _resolve_workspace_ref(root_real, rel_path)
        if path_err or real_key is None or rel_real is None:
            errors.append(f"Ref inválida {label} ({norm_rel or rel_path}): {path_err}")
            continue
        if role_err := _check_real_role_path(label, rel_real):
            errors.append(role_err)
            continue
        file_lines, _, read_err = _get_cached(real_key)
        if read_err is not None or file_lines is None:
            errors.append(f"Ref inválida {label} ({norm_rel}): {read_err or 'arquivo indisponível.'}")
            continue
        total_lines = len(file_lines)
        if total_lines == 0:
            errors.append(f"Ref inválida {label} ({norm_rel}:{start_line}): arquivo está vazio (0 linhas).")
        elif start_line < 1 or end_line < start_line:
            errors.append(f"Ref inválida {label} ({norm_rel}:{start_line}-{end_line}): intervalo de linhas inválido.")
        elif end_line > total_lines:
            errors.append(
                f"Ref inválida {label} ({norm_rel}:{start_line}-{end_line}): linha {end_line} excede total {total_lines}."
            )
        elif not file_lines[start_line - 1].strip():
            errors.append(f"Ref inválida {label} ({norm_rel}:{start_line}): linha inicial citada está vazia.")
        elif not file_lines[end_line - 1].strip():
            errors.append(f"Ref inválida {label} ({norm_rel}:{end_line}): linha final citada está vazia.")

    # Revalidação física anti-fachada por identidade física (st_dev, st_ino) e papel real pós-realpath.
    for row_label, writer_ref, consumer_ref, test_ref in row_triples or []:
        resolved_ids: dict[str, _FileId] = {}
        triple_ok = True
        for field_name, ref_tuple in (("writer_ref", writer_ref), ("consumer_ref", consumer_ref), ("test_ref", test_ref)):
            real_key, rel_real, err = _resolve_workspace_ref(root_real, ref_tuple[0])
            if err or real_key is None or rel_real is None:
                if real_key not in cache:
                    errors.append(f"{row_label}.{field_name}: {err or 'caminho inválido em tripla.'}")
                triple_ok = False
                continue
            if real_key not in cache:
                errors.append(f"{row_label}.{field_name}: referência da tripla ({ref_tuple[0]}) não foi previamente lida/validada.")
                triple_ok = False
                continue
            if role_err := _check_real_role_path(f"{row_label}.{field_name}", rel_real):
                if role_err not in errors:
                    errors.append(role_err)
                triple_ok = False
                continue
            _, fid, read_err = cache[real_key]
            if read_err is not None or fid is None:
                triple_ok = False
                continue
            resolved_ids[field_name] = fid
        if not triple_ok:
            continue
        w_id, c_id, t_id = resolved_ids["writer_ref"], resolved_ids["consumer_ref"], resolved_ids["test_ref"]
        if w_id == c_id and _ranges_overlap(writer_ref[1], writer_ref[2], consumer_ref[1], consumer_ref[2]):
            errors.append(
                f"{row_label}: trava física anti-fachada violada em disco — writer_ref e consumer_ref "
                "resolvem para o mesmo arquivo físico com intervalos sobrepostos."
            )
        if t_id == w_id:
            errors.append(
                f"{row_label}: trava física anti-teste-de-produção violada em disco — test_ref "
                "resolve para o mesmo arquivo físico (inode) que writer_ref."
            )
        if t_id == c_id:
            errors.append(
                f"{row_label}: trava física anti-teste-de-produção violada em disco — test_ref "
                "resolve para o mesmo arquivo físico (inode) que consumer_ref."
            )
    return errors

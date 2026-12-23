# Role: adapter
"""Adaptador transacional de migração v11, vínculos spec-visão, coesão e auditoria de revisões."""

from __future__ import annotations

import json, logging, re, sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from suite.adapters.code_ref_disk_adapter import verify_code_refs_on_disk
from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.review_tx_validation_adapter import (
    decision_authorizes_cut as _decision_authorizes_cut,
    gap_authorizes_target as _gap_authorizes_target,
    matches_cohesion_override as _matches_cohesion_override,
    recheck_spec_approval_tx,
)
from suite.policies.memory_notes_policy import normalize_path_globs
from suite.policies.project_schema_ddl import PROJECT_SCHEMA_COLUMN_MIGRATIONS
from suite.policies.project_sql_policy import (
    VALID_CRITERION_STATUSES,
    VALID_GAP_STATUSES,
    VALID_NOTE_KINDS,
    VALID_NOTE_PRIORITIES,
    VALID_SPEC_SCOPES,
    VALID_SPEC_STATUSES,
    validate_enum,
    validate_non_empty,
)
from suite.policies.review_verification_policy import validate_spec_cohesion_limit, validate_spec_domain_scope

__all__ = ["count_spec_criteria", "ensure_v11_schema_columns", "filter_existing_workspace_files", "read_spec_verification_context", "record_review_audit_and_verifications_atomic", "upsert_criterion_atomic", "upsert_spec_with_vision_links", "verify_code_refs_on_disk"]
_LOGGER = logging.getLogger(__name__)
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_V11_DDL_STATEMENTS: tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS spec_vision_links (spec_id TEXT NOT NULL REFERENCES specs(id) ON DELETE CASCADE, vision_item_id TEXT NOT NULL REFERENCES vision_items(id) ON DELETE CASCADE, created_at TEXT NOT NULL DEFAULT '', PRIMARY KEY (spec_id, vision_item_id));",
    "CREATE TABLE IF NOT EXISTS spec_dependencies (spec_id TEXT NOT NULL, depends_on_spec_id TEXT NOT NULL, PRIMARY KEY (spec_id, depends_on_spec_id), FOREIGN KEY (spec_id) REFERENCES specs(id) ON DELETE CASCADE, FOREIGN KEY (depends_on_spec_id) REFERENCES specs(id) ON DELETE CASCADE);",
    "CREATE TABLE IF NOT EXISTS review_verifications (id INTEGER PRIMARY KEY AUTOINCREMENT, spec_id TEXT NOT NULL REFERENCES specs(id) ON DELETE CASCADE, reviewer_conv_id TEXT NOT NULL, reviewer_role TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('criterion', 'vision', 'promise')), target_id TEXT NOT NULL, writer_ref TEXT NOT NULL, consumer_ref TEXT NOT NULL, test_ref TEXT NOT NULL, outcome TEXT NOT NULL CHECK (outcome IN ('fulfilled_full', 'simplified_with_cut', 'not_met')), notes TEXT NOT NULL DEFAULT '', files_digest TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT '');",
    "CREATE TABLE IF NOT EXISTS gate_telemetry (gate_stage TEXT NOT NULL, rule_code TEXT NOT NULL, outcome TEXT NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0), PRIMARY KEY (gate_stage, rule_code, outcome));",
    "CREATE INDEX IF NOT EXISTS idx_spec_dependencies_depends ON spec_dependencies(depends_on_spec_id);",
    "CREATE INDEX IF NOT EXISTS idx_review_verifications_spec ON review_verifications(spec_id, reviewer_role);",
)

def _utc_now() -> str: return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def _opt_id(value: str | None) -> str | None: return (str(value).strip() or None) if value is not None else None
def _sql_meta(workspace: str | Path) -> dict[str, Any]:
    return {"sql_path": "", "sql_deferred": True} if ProjectDbCoreAdapter.is_sql_export_deferred(workspace) else {"sql_path": str(ProjectDbCoreAdapter.project_sql_path(workspace))}
def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;", (table_name,)).fetchone() is not None

def _serialize_json_list(raw: list[str] | tuple[str, ...] | str, field_name: str) -> str:
    if isinstance(raw, (list, tuple)):
        items = list(raw)
    elif isinstance(raw, str):
        parsed = json.loads(raw.strip() or "[]")
        if not isinstance(parsed, list):
            raise ValueError(f"Campo '{field_name}' deve ser uma lista JSON.")
        items = parsed
    else:
        raise ValueError(f"Campo '{field_name}' deve ser list[str] ou string JSON.")
    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"Campo '{field_name}': itens de lista JSON devem ser strings.")
        text = item.strip()
        if text:
            cleaned.append(text)
    return json.dumps(cleaned, ensure_ascii=False)

def ensure_v11_schema_columns(conn: sqlite3.Connection) -> None:
    """Garante idempotentemente coluna specs.domain_scope e tabelas spec_vision_links e review_verifications."""
    try:
        for table_name, column_name, alter_sql in PROJECT_SCHEMA_COLUMN_MIGRATIONS:
            if not _SAFE_IDENT_RE.fullmatch(table_name):
                raise ValueError(f"Nome de tabela inválido em migração v11: {table_name!r}")
            if _table_exists(conn, table_name) and column_name not in {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table_name});").fetchall()}:
                conn.execute(alter_sql)
        for stmt in _V11_DDL_STATEMENTS:
            conn.execute(stmt)
    except sqlite3.Error as exc:
        raise ValueError(f"Erro SQLite ao migrar esquema v11: {exc}") from exc

@contextmanager
def _write_tx(workspace: str | Path) -> Iterator[sqlite3.Connection]:
    try:
        conn = ProjectDbCoreAdapter().connect_rw(workspace)
    except sqlite3.Error as exc:
        raise ValueError(f"Erro SQLite ao abrir banco de projeto: {exc}") from exc
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.execute("COMMIT;")
        ProjectDbCoreAdapter().export_deterministic_sql(workspace, conn=conn)
    except sqlite3.Error as exc:
        if conn.in_transaction: conn.execute("ROLLBACK;")
        raise ValueError(f"Erro SQLite na escrita transacional: {exc}") from exc
    except Exception:
        if conn.in_transaction: conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()
        ProjectDbCoreAdapter.mark_initialized(workspace)

def _dedup_vision_ids(vision_item_ids: list[str]) -> list[str]:
    return list(dict.fromkeys(validate_non_empty(str(raw_vid), "vision_item_id") for raw_vid in vision_item_ids))

def _replace_vision_links_tx(conn: sqlite3.Connection, sid: str, dedup_ids: list[str], now: str) -> None:
    if dedup_ids:
        placeholders = ", ".join("?" for _ in dedup_ids)
        found = {str(r["id"]) for r in conn.execute(f"SELECT id FROM vision_items WHERE id IN ({placeholders});", tuple(dedup_ids)).fetchall()}
        if missing := [vid for vid in dedup_ids if vid not in found]:
            raise ValueError(f"Itens de visão inexistentes em vision_items: {', '.join(missing)}.")
    conn.execute("DELETE FROM spec_vision_links WHERE spec_id = ?;", (sid,))
    for vid in dedup_ids:
        conn.execute("INSERT INTO spec_vision_links (spec_id, vision_item_id, created_at) VALUES (?, ?, ?);", (sid, vid, now))

def _spec_override_tx(conn: sqlite3.Connection, spec_id: str, explicit_decision_id: str = "", *, allow_implicit: bool = False) -> bool:
    clean_dec = str(explicit_decision_id or "").strip()
    if clean_dec:
        row = conn.execute("SELECT id, title, rationale FROM decisions WHERE id = ? AND status = 'decided' AND approved_by_human = 1;", (clean_dec,)).fetchone()
        if row is None or not _matches_cohesion_override(spec_id, row):
            raise ValueError(f"Decisão de override '{clean_dec}' inválida: exige status='decided', approved_by_human=1, menção a '{spec_id}' e marcador inequívoco de coesão.")
        return True
    if not allow_implicit:
        return False
    rows = conn.execute("SELECT id, title, rationale FROM decisions WHERE status = 'decided' AND approved_by_human = 1;").fetchall()
    return any(_matches_cohesion_override(spec_id, r) for r in rows)

def _dedup_spec_deps(depends_on_specs: list[str]) -> list[str]:
    if any(not isinstance(item, str) for item in depends_on_specs):
        raise ValueError("depends_on_specs deve conter apenas strings não-vazias.")
    return list(dict.fromkeys(validate_non_empty(item, "depends_on_specs") for item in depends_on_specs))

def _validate_spec_deps_tx(conn: sqlite3.Connection, sid: str, dedup_deps: list[str]) -> None:
    if sid in dedup_deps:
        raise ValueError(f"Spec '{sid}' não pode depender de si mesma (auto-dependência proibida).")
    if not dedup_deps:
        return
    marks = ", ".join("?" for _ in dedup_deps)
    found = {str(r["id"]) for r in conn.execute(f"SELECT id FROM specs WHERE id IN ({marks});", tuple(dedup_deps)).fetchall()}
    if missing := [dep for dep in dedup_deps if dep not in found]:
        raise ValueError(f"Specs de dependência inexistentes em specs: {', '.join(missing)}.")
    adj: dict[str, list[str]] = {}
    for row in conn.execute("SELECT spec_id, depends_on_spec_id FROM spec_dependencies WHERE spec_id != ? ORDER BY spec_id, depends_on_spec_id;", (sid,)).fetchall():
        adj.setdefault(str(row["spec_id"]), []).append(str(row["depends_on_spec_id"]))
    visited, stack = set(), list(reversed(dedup_deps))
    while stack:
        cur = stack.pop()
        if cur == sid: raise ValueError(f"Ciclo detectado em spec_dependencies envolvendo '{sid}'.")
        if cur not in visited:
            visited.add(cur); stack.extend(reversed(adj.get(cur, ())))

def upsert_spec_with_vision_links(workspace: str | Path, *, spec_id: str, title: str, milestone: str = "", scope_kind: str = "user_facing", domain_scope: str = "", vision_item_ids: list[str] | None = None, depends_on_specs: list[str] | None = None, proposal: str = "", tech_notes: str = "", rejected_alternatives: list[str] | str = "[]", status: str = "draft") -> dict[str, Any]:
    """Grava specs, domain_scope, spec_vision_links e spec_dependencies em uma única transação atômica."""
    sid, ttl = validate_non_empty(spec_id, "spec_id"), validate_non_empty(title, "title")
    scope, st = validate_enum(scope_kind, VALID_SPEC_SCOPES, "scope_kind"), validate_enum(status, VALID_SPEC_STATUSES, "status")
    if vision_item_ids is not None and not isinstance(vision_item_ids, list):
        raise ValueError("vision_item_ids deve ser lista de strings.")
    if depends_on_specs is not None and not isinstance(depends_on_specs, list):
        raise ValueError("depends_on_specs deve ser lista de strings.")
    rej_json, clean_scope, now = _serialize_json_list(rejected_alternatives, "rejected_alternatives"), str(domain_scope or "").strip(), _utc_now()
    dedup_links = _dedup_vision_ids(vision_item_ids) if vision_item_ids is not None else None
    dedup_deps = _dedup_spec_deps(depends_on_specs) if depends_on_specs is not None else None
    with _write_tx(workspace) as conn:
        if dedup_deps is not None: _validate_spec_deps_tx(conn, sid, dedup_deps)
        if clean_scope and (errs := validate_spec_domain_scope(clean_scope, has_human_override=_spec_override_tx(conn, sid, allow_implicit=True))):
            raise ValueError("; ".join(errs))
        prev = conn.execute("SELECT domain_scope FROM specs WHERE id = ?;", (sid,)).fetchone()
        eff_scope = clean_scope if clean_scope else (str(prev["domain_scope"] or "").strip() if prev else "")
        conn.execute(
            "INSERT INTO specs (id, title, milestone, scope_kind, domain_scope, proposal, tech_notes, rejected_alternatives, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title, milestone=excluded.milestone, scope_kind=excluded.scope_kind, domain_scope=excluded.domain_scope, proposal=excluded.proposal, tech_notes=excluded.tech_notes, rejected_alternatives=excluded.rejected_alternatives, status=excluded.status, updated_at=excluded.updated_at;",
            (sid, ttl, str(milestone).strip(), scope, eff_scope, str(proposal), str(tech_notes), rej_json, st, now),
        )
        if dedup_links is not None: _replace_vision_links_tx(conn, sid, dedup_links, now)
        if dedup_deps is not None:
            conn.execute("DELETE FROM spec_dependencies WHERE spec_id = ?;", (sid,))
            conn.executemany("INSERT INTO spec_dependencies (spec_id, depends_on_spec_id) VALUES (?, ?);", [(sid, dep) for dep in dedup_deps])
        linked_out = dedup_links if dedup_links is not None else [str(r["vision_item_id"]) for r in conn.execute("SELECT vision_item_id FROM spec_vision_links WHERE spec_id = ? ORDER BY vision_item_id;", (sid,)).fetchall()]
        deps_out = dedup_deps if dedup_deps is not None else ([str(r["depends_on_spec_id"]) for r in conn.execute("SELECT depends_on_spec_id FROM spec_dependencies WHERE spec_id = ? ORDER BY depends_on_spec_id;", (sid,)).fetchall()] if _table_exists(conn, "spec_dependencies") else [])
    res: dict[str, Any] = {"ok": True, "id": sid, "scope_kind": scope, "status": st, "depends_on_specs": deps_out, "updated_at": now, **_sql_meta(workspace)}
    if eff_scope or vision_item_ids is not None:
        res["domain_scope"], res["vision_item_ids"] = eff_scope, linked_out
    return res

def upsert_criterion_atomic(workspace: str | Path, *, criterion_id: str, spec_id: str, given_when_then: str = "", status: str = "pending", entry_point: str = "", e2e_evidence: str = "", vision_item_id: str | None = None, allow_oversized_decision_id: str = "") -> dict[str, Any]:
    """Valida teto de coesão, evidência E2E e grava acceptance_criteria na mesma transação BEGIN IMMEDIATE (zero TOCTOU)."""
    cid, sid = validate_non_empty(criterion_id, "criterion_id"), validate_non_empty(spec_id, "spec_id")
    if given_when_then is not None and not isinstance(given_when_then, str):
        raise ValueError("Campo 'given_when_then' deve ser string.")
    st, now = validate_enum(status, VALID_CRITERION_STATUSES, "status"), _utc_now()
    clean_ep, clean_ev, eff_vision_id = str(entry_point or "").strip(), str(e2e_evidence or "").strip(), _opt_id(vision_item_id)
    with _write_tx(workspace) as conn:
        existing_row = conn.execute("SELECT given_when_then, entry_point, e2e_evidence, vision_item_id FROM acceptance_criteria WHERE id = ? AND spec_id = ?;", (cid, sid)).fetchone()
        gwt = validate_non_empty(given_when_then, "given_when_then") if (given_when_then or "").strip() else (str(existing_row["given_when_then"]) if existing_row is not None else validate_non_empty(given_when_then or "", "given_when_then"))
        if existing_row is not None:
            if not clean_ep and existing_row["entry_point"]:
                clean_ep = str(existing_row["entry_point"])
            if not clean_ev and existing_row["e2e_evidence"] and st == "verified_e2e":
                clean_ev = str(existing_row["e2e_evidence"])
            if vision_item_id is None and existing_row["vision_item_id"]:
                eff_vision_id = str(existing_row["vision_item_id"])
        if st == "verified_e2e" and (not clean_ep or not clean_ev):
            missing = [f for f, v in (("entry_point", clean_ep), ("e2e_evidence", clean_ev)) if not v]
            raise ValueError(f"Critério '{cid}' com status='verified_e2e' exige {', '.join(missing)} não-vazio.")
        existing_ids = {str(r["id"]) for r in conn.execute("SELECT id FROM acceptance_criteria WHERE spec_id = ?;", (sid,)).fetchall()}
        has_override = _spec_override_tx(conn, sid, allow_oversized_decision_id, allow_implicit=False)
        if errs := validate_spec_cohesion_limit(len(existing_ids), cid not in existing_ids, has_override):
            raise ValueError("; ".join(errs))
        conn.execute(
            "INSERT INTO acceptance_criteria (id, spec_id, given_when_then, status, entry_point, e2e_evidence, vision_item_id, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET spec_id=excluded.spec_id, given_when_then=excluded.given_when_then, status=excluded.status, entry_point=excluded.entry_point, e2e_evidence=excluded.e2e_evidence, vision_item_id=excluded.vision_item_id, updated_at=excluded.updated_at;",
            (cid, sid, gwt, st, clean_ep, clean_ev, eff_vision_id, now),
        )
    return {"ok": True, "id": cid, "spec_id": sid, "status": st, "updated_at": now, **_sql_meta(workspace)}

def read_spec_verification_context(workspace: str | Path, spec_id: str, *, extra_targets: Iterable[str] = ()) -> dict[str, Any]:
    """Lê escopo, critérios, visão vinculada e autorizações de corte vinculadas ao target_id em modo RO."""
    sid = validate_non_empty(spec_id, "spec_id")
    try:
        with closing(ProjectDbCoreAdapter().connect_ro(workspace)) as conn:
            spec_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(specs);").fetchall()}
            spec_row = conn.execute("SELECT domain_scope FROM specs WHERE id = ?;" if "domain_scope" in spec_cols else "SELECT '' AS domain_scope FROM specs WHERE id = ?;", (sid,)).fetchone()
            domain_scope = str(spec_row["domain_scope"] or "").strip() if spec_row is not None else ""
            criteria_ids = [str(r["id"]) for r in conn.execute("SELECT id FROM acceptance_criteria WHERE spec_id = ? ORDER BY id;", (sid,)).fetchall()]
            linked_vision_ids = [str(r["vision_item_id"]) for r in conn.execute("SELECT vision_item_id FROM spec_vision_links WHERE spec_id = ? ORDER BY vision_item_id;", (sid,)).fetchall()] if _table_exists(conn, "spec_vision_links") else []
            persisted_verifications = [dict(r) for r in conn.execute("SELECT id, spec_id, reviewer_conv_id, reviewer_role, kind, target_id, writer_ref, consumer_ref, test_ref, outcome, notes, files_digest, created_at FROM review_verifications WHERE spec_id = ? ORDER BY id;", (sid,)).fetchall()] if _table_exists(conn, "review_verifications") else []
            extra_clean = {str(t).strip() for t in extra_targets if isinstance(t, str) and t.strip()}
            targets = sorted({*criteria_ids, *linked_vision_ids, *extra_clean, *(str(v["target_id"]) for v in persisted_verifications if v.get("target_id"))})
            gap_rows = [r for r in conn.execute("SELECT id, spec_id, criterion_id, vision_item_id, title, detail, target_milestone FROM reachability_gaps WHERE status = 'open';").fetchall() if str(r["id"] or "").strip() and str(r["spec_id"] or "").strip() in ("", sid)]
            dec_rows = [r for r in conn.execute("SELECT id, title, rationale FROM decisions WHERE status = 'decided' AND approved_by_human = 1;").fetchall() if str(r["id"] or "").strip()]
            open_gaps_by_target = {tid: {str(g["id"]).strip() for g in gap_rows if _gap_authorizes_target(g, tid, sid)} for tid in targets}
            cut_decisions_by_target = {tid: {str(d["id"]).strip() for d in dec_rows if _decision_authorizes_cut(sid, tid, d)} for tid in targets}
    except sqlite3.Error as exc:
        raise ValueError(f"Erro SQLite ao ler contexto de verificação da spec '{sid}': {exc}") from exc
    return {"domain_scope": domain_scope, "criteria_ids": criteria_ids, "linked_vision_ids": linked_vision_ids, "open_gaps_by_target": open_gaps_by_target, "cut_decisions_by_target": cut_decisions_by_target, "persisted_verifications": persisted_verifications}

def filter_existing_workspace_files(workspace: str | Path, candidate_paths: Iterable[str]) -> list[str]:
    """Filtra caminhos relativos que existem como arquivos regulares no workspace, sem symlinks nem escape."""
    try:
        root = Path(workspace).resolve()
        if not root.is_dir():
            return []
    except OSError as exc:
        _LOGGER.debug("Falha ao resolver raiz do workspace '%s': %s", workspace, exc)
        return []
    existing: list[str] = []
    seen: set[str] = set()
    for raw_rel in candidate_paths:
        if not isinstance(raw_rel, str) or ":" in raw_rel or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_rel):
            continue
        norm = raw_rel.strip().replace("\\", "/")
        if not norm or norm.startswith(("/", "~")):
            continue
        parts = norm.split("/")
        if any(seg in {"", ".", ".."} or seg.endswith((" ", ".")) for seg in parts):
            continue
        cur = root
        has_link = False
        try:
            for seg in parts:
                cur = cur / seg
                if cur.is_symlink() or (hasattr(cur, "is_junction") and cur.is_junction()):
                    has_link = True
                    break
            if has_link:
                continue
            resolved = cur.resolve(strict=True)
            if not resolved.is_file() or not resolved.is_relative_to(root):
                continue
            rel_posix = resolved.relative_to(root).as_posix()
        except (OSError, ValueError) as exc:
            _LOGGER.debug("Ignorando candidato '%s' fora ou ausente em '%s': %s", raw_rel, root, exc)
            continue
        if rel_posix and rel_posix != "." and rel_posix.lower() not in seen:
            seen.add(rel_posix.lower())
            existing.append(rel_posix)
    return sorted(existing)


def _upsert_auto_note_tx(conn: sqlite3.Connection, auto_note: dict[str, Any] | None, now: str) -> str | None:
    if not isinstance(auto_note, dict):
        return None
    raw_id, raw_topic, raw_body = auto_note.get("id"), auto_note.get("topic"), auto_note.get("body")
    if not (isinstance(raw_id, str) and raw_id.strip() and isinstance(raw_topic, str) and raw_topic.strip() and isinstance(raw_body, str) and raw_body.strip()):
        return None
    nid = validate_non_empty(raw_id, "auto_note.id")
    topic = validate_non_empty(raw_topic, "auto_note.topic")
    body = validate_non_empty(raw_body, "auto_note.body")
    kind = validate_enum(str(auto_note.get("kind", "pitfall")), VALID_NOTE_KINDS, "auto_note.kind")
    priority = validate_enum(str(auto_note.get("priority", "high")), VALID_NOTE_PRIORITIES, "auto_note.priority")
    globs_json = json.dumps(normalize_path_globs(auto_note.get("path_globs")), ensure_ascii=False)
    conn.execute(
        "INSERT INTO knowledge_notes (id, kind, priority, topic, body, path_globs, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, priority=excluded.priority, topic=excluded.topic, body=excluded.body, path_globs=excluded.path_globs, updated_at=excluded.updated_at;",
        (nid, kind, priority, topic, body, globs_json, now),
    )
    return nid


def _insert_verifs_tx(conn: sqlite3.Connection, sid: str, conv_id: str, role: str, digest: str, rows: list[dict[str, str]], now: str) -> int:
    conn.execute("DELETE FROM review_verifications WHERE spec_id = ? AND reviewer_role = ?;", (sid, role))
    for row in rows:
        conn.execute("INSERT INTO review_verifications (spec_id, reviewer_conv_id, reviewer_role, kind, target_id, writer_ref, consumer_ref, test_ref, outcome, notes, files_digest, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);", (sid, conv_id, role, str(row["kind"]), str(row["target_id"]), str(row["writer_ref"]), str(row["consumer_ref"]), str(row["test_ref"]), str(row["outcome"]), str(row.get("notes", "")), digest, now))
    return len(rows)

def record_review_audit_and_verifications_atomic(workspace: str | Path, *, spec_id: str | None, target_spec_id: str | None, files_digest: str, reviewer_role: str, reviewer_conv_id: str, verdict: str, evidence: dict[str, Any] | None, summary: str, gaps: list[dict[str, Any]] | None = None, verified_rows: list[dict[str, str]] | None = None, auto_note: dict[str, Any] | None = None) -> tuple[dict[str, Any], int]:
    """Grava review_audits, reachability_gaps, review_verifications e auto_note (em REJECTED) na mesma transação BEGIN IMMEDIATE."""
    if gaps is not None and (not isinstance(gaps, list) or any(not isinstance(g, dict) for g in gaps)):
        raise ValueError("gaps deve ser uma lista de objetos JSON.")
    digest, role = validate_non_empty(files_digest, "files_digest"), validate_non_empty(reviewer_role, "reviewer_role")
    vrd, ev = validate_enum(verdict.strip().upper(), frozenset({"APPROVED", "REJECTED"}), "verdict"), (evidence if isinstance(evidence, dict) else {})
    reach_json = json.dumps(ev.get("reachability") if isinstance(ev.get("reachability"), list) else [], ensure_ascii=False)
    orphans, now, conv_id, gaps_rec, verifs_rec, auto_note_id = (1 if ev.get("orphans_checked") is True else 0), _utc_now(), str(reviewer_conv_id).strip(), 0, 0, None
    with _write_tx(workspace) as conn:
        if role == "spec-reviewer" and vrd == "APPROVED":
            recheck_spec_approval_tx(conn, target_spec_id, verified_rows, gaps)
        cur = conn.execute("INSERT INTO review_audits (spec_id, files_digest, reviewer_role, reviewer_conv_id, verdict, reachability_json, orphans_checked, vision_alignment, e2e_evidence, summary, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);", (_opt_id(spec_id), digest, role, conv_id, vrd, reach_json, orphans, str(ev.get("vision_alignment", "") or "").strip(), str(ev.get("e2e_evidence", "") or "").strip(), str(summary).strip(), now))
        audit_id = int(cur.lastrowid or 0)
        for gap in gaps or []:
            gid, gttl = validate_non_empty(str(gap.get("gap_id") or gap.get("id") or ""), "gap_id"), validate_non_empty(str(gap.get("title", "")), "title")
            gst, gblk = validate_enum(str(gap.get("status", "open")), VALID_GAP_STATUSES, "status"), (1 if bool(gap.get("blocking", True)) else 0)
            conn.execute("INSERT INTO reachability_gaps (id, spec_id, criterion_id, vision_item_id, title, detail, blocking, target_milestone, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET spec_id=excluded.spec_id, criterion_id=excluded.criterion_id, vision_item_id=excluded.vision_item_id, title=excluded.title, detail=excluded.detail, blocking=excluded.blocking, target_milestone=excluded.target_milestone, status=excluded.status, updated_at=excluded.updated_at;", (gid, _opt_id(gap.get("spec_id", spec_id)), _opt_id(gap.get("criterion_id")), _opt_id(gap.get("vision_item_id")), gttl, str(gap.get("detail", "")), gblk, str(gap.get("target_milestone", "")).strip(), gst, now))
            gaps_rec += 1
        if verified_rows and target_spec_id:
            verifs_rec = _insert_verifs_tx(conn, validate_non_empty(target_spec_id, "target_spec_id"), conv_id, role, digest, verified_rows, now)
        if vrd == "REJECTED" and auto_note is not None:
            auto_note_id = _upsert_auto_note_tx(conn, auto_note, now)
    audit_res: dict[str, Any] = {"ok": True, "audit_id": audit_id, "verdict": vrd, "gaps_recorded": gaps_rec, "created_at": now, **_sql_meta(workspace)}
    if auto_note_id:
        audit_res["auto_learned_note_id"] = auto_note_id
    return audit_res, verifs_rec

def count_spec_criteria(workspace: str | Path, spec_id: str, criterion_id: str = "") -> tuple[int, bool, bool]:
    """Retorna (existing_count, is_new_criterion, has_human_override) exigindo spec_id E marcador de coesão."""
    sid, cid = validate_non_empty(spec_id, "spec_id"), str(criterion_id or "").strip()
    try:
        with closing(ProjectDbCoreAdapter().connect_ro(workspace)) as conn:
            existing_ids = {str(r["id"]) for r in conn.execute("SELECT id FROM acceptance_criteria WHERE spec_id = ?;", (sid,)).fetchall()}
            decisions = conn.execute("SELECT id, title, rationale FROM decisions WHERE status = 'decided' AND approved_by_human = 1;").fetchall()
    except sqlite3.Error as exc:
        raise ValueError(f"Erro SQLite ao contar critérios da spec '{sid}': {exc}") from exc
    return len(existing_ids), bool(cid and cid not in existing_ids), any(_matches_cohesion_override(sid, r) for r in decisions)

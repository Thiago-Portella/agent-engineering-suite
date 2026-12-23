# Role: adapter
"""Adaptador de escrita atômica, sincronia de módulos e snapshot de portões para .agents/project.db."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from suite.adapters.project_db_core_adapter import ProjectDbCoreAdapter
from suite.adapters.repo_root_adapter import is_secondary_git_worktree
from suite.policies.memory_notes_policy import normalize_path_globs
from suite.policies.project_sql_policy import (
    VALID_CRITERION_STATUSES,
    VALID_DECISION_STATUSES,
    VALID_GAP_STATUSES,
    VALID_MODULE_ROLES,
    VALID_NOTE_KINDS,
    VALID_NOTE_PRIORITIES,
    VALID_SPEC_SCOPES,
    VALID_SPEC_STATUSES,
    VALID_VISION_STATUSES,
    validate_decision_mutation,
    validate_enum,
    validate_non_empty,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _opt_id(value: str | None) -> str | None:
    return (str(value).strip() or None) if value is not None else None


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


class ProjectDbWriteAdapter:
    """Executa escritas transacionais parametrizadas e sincroniza .agents/project.sql."""

    def __init__(self, core: ProjectDbCoreAdapter | None = None) -> None:
        self.core = core or ProjectDbCoreAdapter()

    @contextmanager
    def _write_tx(self, workspace: str | Path, *, export: bool = True) -> Iterator[sqlite3.Connection]:
        try:
            conn = self.core.connect_rw(workspace)
        except sqlite3.Error as exc:
            raise ValueError(f"Erro SQLite ao abrir banco de projeto: {exc}") from exc
        conn.isolation_level = None
        try:
            conn.execute("BEGIN IMMEDIATE;")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT;")
            if export:
                self.core.export_deterministic_sql(workspace, conn=conn)
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise ValueError(f"Erro SQLite na escrita transacional: {exc}") from exc
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()
            self.core.mark_initialized(workspace)

    def _sql_meta(self, workspace: str | Path) -> dict[str, Any]:
        if self.core.is_sql_export_deferred(workspace):
            return {"sql_path": "", "sql_deferred": True}
        return {"sql_path": str(self.core.project_sql_path(workspace))}

    def _upsert_gap_in_tx(self, conn: sqlite3.Connection, *, gap_id: str, title: str, detail: str, spec_id: str | None, criterion_id: str | None, vision_item_id: str | None, blocking: bool, target_milestone: str, status: str, now: str) -> dict[str, Any]:
        gid, ttl = validate_non_empty(gap_id, "gap_id"), validate_non_empty(title, "title")
        st, blk = validate_enum(status, VALID_GAP_STATUSES, "status"), 1 if bool(blocking) else 0
        conn.execute(
            "INSERT INTO reachability_gaps (id, spec_id, criterion_id, vision_item_id, title, detail, blocking, target_milestone, status, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET spec_id=excluded.spec_id, criterion_id=excluded.criterion_id, "
            "vision_item_id=excluded.vision_item_id, title=excluded.title, detail=excluded.detail, blocking=excluded.blocking, "
            "target_milestone=excluded.target_milestone, status=excluded.status, updated_at=excluded.updated_at;",
            (gid, _opt_id(spec_id), _opt_id(criterion_id), _opt_id(vision_item_id), ttl, str(detail), blk, str(target_milestone).strip(), st, now),
        )
        return {"id": gid, "status": st, "blocking": bool(blk), "updated_at": now}

    def upsert_meta(self, workspace: str | Path, key: str, value: str, *, export: bool = True) -> dict[str, Any]:
        k, v, now = validate_non_empty(key, "key"), str(value), _utc_now()
        with self._write_tx(workspace, export=export) as conn:
            conn.execute(
                "INSERT INTO project_meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at;",
                (k, v, now),
            )
        return {"ok": True, "key": k, "value": v, "updated_at": now, **self._sql_meta(workspace)}

    def upsert_vision(self, workspace: str | Path, *, item_id: str, milestone: str, domain: str, title: str, description: str = "", status: str = "planned", export: bool = True) -> dict[str, Any]:
        vid, ms = validate_non_empty(item_id, "item_id"), validate_non_empty(milestone, "milestone")
        dom, ttl = validate_non_empty(domain, "domain"), validate_non_empty(title, "title")
        st, now = validate_enum(status, VALID_VISION_STATUSES, "status"), _utc_now()
        with self._write_tx(workspace, export=export) as conn:
            conn.execute(
                "INSERT INTO vision_items (id, milestone, domain, title, description, status, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET milestone=excluded.milestone, domain=excluded.domain, title=excluded.title, "
                "description=excluded.description, status=excluded.status, updated_at=excluded.updated_at;",
                (vid, ms, dom, ttl, str(description), st, now),
            )
        return {"ok": True, "id": vid, "status": st, "updated_at": now, **self._sql_meta(workspace)}

    def upsert_spec(self, workspace: str | Path, *, spec_id: str, title: str, milestone: str = "", scope_kind: str = "user_facing", proposal: str = "", tech_notes: str = "", rejected_alternatives: list[str] | str = "[]", status: str = "draft", export: bool = True) -> dict[str, Any]:
        sid, ttl = validate_non_empty(spec_id, "spec_id"), validate_non_empty(title, "title")
        scope, st = validate_enum(scope_kind, VALID_SPEC_SCOPES, "scope_kind"), validate_enum(status, VALID_SPEC_STATUSES, "status")
        rej_json, now = _serialize_json_list(rejected_alternatives, "rejected_alternatives"), _utc_now()
        with self._write_tx(workspace, export=export) as conn:
            conn.execute(
                "INSERT INTO specs (id, title, milestone, scope_kind, proposal, tech_notes, rejected_alternatives, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, milestone=excluded.milestone, "
                "scope_kind=excluded.scope_kind, proposal=excluded.proposal, tech_notes=excluded.tech_notes, "
                "rejected_alternatives=excluded.rejected_alternatives, status=excluded.status, updated_at=excluded.updated_at;",
                (sid, ttl, str(milestone).strip(), scope, str(proposal), str(tech_notes), rej_json, st, now),
            )
        return {"ok": True, "id": sid, "scope_kind": scope, "status": st, "updated_at": now, **self._sql_meta(workspace)}

    def upsert_criterion(self, workspace: str | Path, *, criterion_id: str, spec_id: str, given_when_then: str = "", status: str = "pending", entry_point: str = "", e2e_evidence: str = "", vision_item_id: str | None = None, export: bool = True) -> dict[str, Any]:
        cid, sid = validate_non_empty(criterion_id, "criterion_id"), validate_non_empty(spec_id, "spec_id")
        if given_when_then is not None and not isinstance(given_when_then, str):
            raise ValueError("Campo 'given_when_then' deve ser string.")
        st, now = validate_enum(status, VALID_CRITERION_STATUSES, "status"), _utc_now()
        clean_ep, clean_ev, eff_vision_id = str(entry_point or "").strip(), str(e2e_evidence or "").strip(), _opt_id(vision_item_id)
        with self._write_tx(workspace, export=export) as conn:
            existing_row = conn.execute(
                "SELECT given_when_then, entry_point, e2e_evidence, vision_item_id FROM acceptance_criteria WHERE id = ? AND spec_id = ?;",
                (cid, sid),
            ).fetchone()
            if (given_when_then or "").strip():
                gwt = validate_non_empty(given_when_then, "given_when_then")
            elif existing_row is not None:
                gwt = str(existing_row["given_when_then"])
            else:
                gwt = validate_non_empty(given_when_then or "", "given_when_then")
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
            conn.execute(
                "INSERT INTO acceptance_criteria (id, spec_id, given_when_then, status, entry_point, e2e_evidence, vision_item_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET spec_id=excluded.spec_id, given_when_then=excluded.given_when_then, "
                "status=excluded.status, entry_point=excluded.entry_point, e2e_evidence=excluded.e2e_evidence, "
                "vision_item_id=excluded.vision_item_id, updated_at=excluded.updated_at;",
                (cid, sid, gwt, st, clean_ep, clean_ev, eff_vision_id, now),
            )
        return {"ok": True, "id": cid, "spec_id": sid, "status": st, "updated_at": now, **self._sql_meta(workspace)}

    def record_decision(self, workspace: str | Path, *, decision_id: str, title: str, rationale: str, status: str = "decided", approved_by_human: bool = False, superseded_by: str | None = None, export: bool = True) -> dict[str, Any]:
        did, ttl, rat = validate_non_empty(decision_id, "decision_id"), validate_non_empty(title, "title"), validate_non_empty(rationale, "rationale")
        st, approved_int, now = validate_enum(status, VALID_DECISION_STATUSES, "status"), 1 if bool(approved_by_human) else 0, _utc_now()
        with self._write_tx(workspace, export=export) as conn:
            row = conn.execute("SELECT status FROM decisions WHERE id = ?;", (did,)).fetchone()
            # Trava física: impede sobrescrever decisão congelada ('decided') sem aprovação humana explícita.
            allowed, reason = validate_decision_mutation(str(row["status"]) if row is not None else None, bool(approved_by_human))
            if not allowed:
                raise PermissionError(reason)
            conn.execute(
                "INSERT INTO decisions (id, title, rationale, status, approved_by_human, superseded_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, rationale=excluded.rationale, status=excluded.status, "
                "approved_by_human=excluded.approved_by_human, superseded_by=excluded.superseded_by, updated_at=excluded.updated_at;",
                (did, ttl, rat, st, approved_int, _opt_id(superseded_by), now),
            )
        return {"ok": True, "id": did, "status": st, "approved_by_human": bool(approved_int), "updated_at": now, **self._sql_meta(workspace)}

    def upsert_gap(self, workspace: str | Path, *, gap_id: str, title: str, detail: str = "", spec_id: str | None = None, criterion_id: str | None = None, vision_item_id: str | None = None, blocking: bool = True, target_milestone: str = "", status: str = "open", export: bool = True) -> dict[str, Any]:
        with self._write_tx(workspace, export=export) as conn:
            res = self._upsert_gap_in_tx(conn, gap_id=gap_id, title=title, detail=detail, spec_id=spec_id, criterion_id=criterion_id, vision_item_id=vision_item_id, blocking=blocking, target_milestone=target_milestone, status=status, now=_utc_now())
        return {"ok": True, **res, **self._sql_meta(workspace)}

    def sync_modules(self, workspace: str | Path, scanned_modules: list[dict[str, Any]], summaries: dict[str, str] | None = None, *, export: bool = True, prune_missing: bool | None = None, scoped_paths: set[str] | frozenset[str] | None = None) -> dict[str, Any]:
        now = _utc_now()
        effective_prune = (not is_secondary_git_worktree(workspace)) if prune_missing is None else bool(prune_missing)
        norm_summaries = {k.replace("\\", "/").strip(): str(v).strip() for k, v in (summaries or {}).items()}
        norm_scoped = {str(p).replace("\\", "/").strip() for p in scoped_paths if str(p).strip()} if scoped_paths is not None else None
        disk_entries: list[tuple[str, str, int, str | None]] = []
        disk_paths: set[str] = set()
        for item in scanned_modules:
            path = validate_non_empty(str(item.get("path", "")).replace("\\", "/"), "path")
            role = validate_enum(str(item.get("role", "")), VALID_MODULE_ROLES, "role")
            line_count = max(0, int(item.get("line_count", 0)))
            explicit = norm_summaries.get(path)
            if explicit is None and item.get("summary") is not None:
                explicit = str(item["summary"]).strip()
            disk_entries.append((path, role, line_count, explicit))
            disk_paths.add(path)
        changed = False
        synced_count = 0
        with self._write_tx(workspace, export=False) as conn:
            existing = {str(r["path"]): (str(r["role"]), str(r["summary"]), int(r["line_count"]), str(r["status"])) for r in conn.execute("SELECT path, role, summary, line_count, status FROM modules;").fetchall()}
            for path, role, line_count, explicit in disk_entries:
                prev = existing.get(path)
                if norm_scoped is not None and prev is not None and path not in norm_scoped:
                    continue
                synced_count += 1
                summary = explicit if (explicit is not None and explicit != "") else (prev[1] if prev else "")
                if prev == (role, summary, line_count, "active"):
                    continue
                changed = True
                conn.execute("INSERT INTO modules (path, role, summary, line_count, status, updated_at) VALUES (?, ?, ?, ?, 'active', ?) ON CONFLICT(path) DO UPDATE SET role=excluded.role, summary=excluded.summary, line_count=excluded.line_count, status='active', updated_at=excluded.updated_at;", (path, role, summary, line_count, now))
            removed = sorted(set(existing.keys()) - disk_paths) if effective_prune else []
            for stale_path in removed:
                changed = True
                conn.execute("DELETE FROM modules WHERE path = ?;", (stale_path,))
            if export and (changed or not self.core.is_sql_export_deferred(workspace)):
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                self.core.export_deterministic_sql(workspace, conn=conn)
        return {"ok": True, "synced": synced_count, "removed": removed, "incremental": not effective_prune, **self._sql_meta(workspace)}

    def upsert_note(self, workspace: str | Path, *, note_id: str, kind: str, topic: str, body: str, priority: str = "medium", path_globs: list[str] | tuple[str, ...] | str | None = None, export: bool = True) -> dict[str, Any]:
        nid, knd = validate_non_empty(note_id, "note_id"), validate_enum(kind, VALID_NOTE_KINDS, "kind")
        top, txt = validate_non_empty(topic, "topic"), validate_non_empty(body, "body")
        prio, now, globs = validate_enum(priority, VALID_NOTE_PRIORITIES, "priority"), _utc_now(), normalize_path_globs(path_globs)
        globs_set = "path_globs=excluded.path_globs, " if path_globs is not None else ""
        with self._write_tx(workspace, export=export) as conn:
            conn.execute(
                f"INSERT INTO knowledge_notes (id, kind, priority, topic, body, path_globs, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                f"ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, priority=excluded.priority, topic=excluded.topic, "
                f"body=excluded.body, {globs_set}updated_at=excluded.updated_at;",
                (nid, knd, prio, top, txt, json.dumps(globs, ensure_ascii=False), now),
            )
            if path_globs is None:
                row = conn.execute("SELECT path_globs FROM knowledge_notes WHERE id = ?;", (nid,)).fetchone()
                globs = normalize_path_globs(row["path_globs"]) if row is not None else []
        return {"ok": True, "id": nid, "kind": knd, "priority": prio, "path_globs": globs, "updated_at": now, **self._sql_meta(workspace)}

    def read_gate_snapshot(self, workspace: str | Path) -> dict[str, Any]:
        try:
            with closing(self.core.connect_ro(workspace)) as conn:
                active_specs = [dict(r) for r in conn.execute("SELECT id, title, milestone, scope_kind, rejected_alternatives, status FROM specs WHERE status = 'active' ORDER BY id;").fetchall()]
                criteria = [dict(r) for r in conn.execute("SELECT id, spec_id, given_when_then, status, entry_point, e2e_evidence, vision_item_id FROM acceptance_criteria ORDER BY spec_id, id;").fetchall()]
                open_gaps = [dict(r) for r in conn.execute("SELECT id, spec_id, criterion_id, vision_item_id, title, detail, blocking, target_milestone, status FROM reachability_gaps WHERE status = 'open' ORDER BY id;").fetchall()]
                db_modules = {str(r["path"]) for r in conn.execute("SELECT path FROM modules WHERE status = 'active' ORDER BY path;").fetchall()}
                spec_vision_links: dict[str, list[str]] = {}
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'spec_vision_links';").fetchone() is not None:
                    for row in conn.execute("SELECT spec_id, vision_item_id FROM spec_vision_links ORDER BY spec_id, vision_item_id;").fetchall():
                        sid, vid = str(row["spec_id"] or "").strip(), str(row["vision_item_id"] or "").strip()
                        if sid and vid:
                            spec_vision_links.setdefault(sid, []).append(vid)
        except sqlite3.Error as exc:
            raise ValueError(f"Erro SQLite ao ler snapshot de portões: {exc}") from exc
        return {"active_specs": active_specs, "criteria": criteria, "open_gaps": open_gaps, "db_modules": db_modules, "spec_vision_links": spec_vision_links}

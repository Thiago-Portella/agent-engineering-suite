# Role: adapter
"""Adaptador SQLite WAL transacional (BEGIN IMMEDIATE) sem conexão aninhada e com unicidade de conversa revisora."""

import hashlib, json, os, sqlite3, time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from suite.adapters.presence_store_adapter import ACTIVE_HEARTBEAT_TTL_SECONDS, PresenceStoreAdapter
from suite.policies.agent_gate_policy import compute_files_snapshot_digest, normalize_agent_role, validate_review_verdict_submission
from suite.policies.change_impact_policy import is_dirty_tracked_file, relativize_to_workspace
from suite.policies.code_hygiene_policy import is_production_code_file


_MAX_TOUCHED_FILES = 2000
_MAX_NEW_PROD_FILES = 1000
_REVIEW_VERDICT_DIGESTS_DDL = (
    "CREATE TABLE IF NOT EXISTS review_verdict_digests ("
    "root_session_id TEXT NOT NULL, reviewer_role TEXT NOT NULL, "
    "prod_files_digest TEXT NOT NULL, PRIMARY KEY (root_session_id, reviewer_role))"
)


def _sha256_file(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "missing"


class VerificationStoreAdapter:
    """Persiste atomicamente estado de dirty_code, arquivos tocados e vereditos de revisão no SQLite WAL."""

    def __init__(self, store: PresenceStoreAdapter | None = None) -> None:
        self.store = store or PresenceStoreAdapter()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with closing(self.store.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.store.mark_initialized()

    def resolve_tree_identity(self, conv_id: str) -> tuple[str, str]:
        """Retorna (root_session_id, agent_role) da conversa."""
        return self.store.get_session_identity(conv_id or "default")

    def resolve_workspace_root_session(self, repo_root: str, *, now_ts: float | None = None) -> tuple[str, str]:
        """Resolve de forma somente-leitura uma sessão raiz única ativa ou árvore para repo_root."""
        if not (clean_repo := str(repo_root or "").strip()):
            return "", "default_fallback"
        ts = time.time() if now_ts is None else float(now_ts)
        with closing(self.store.connect()) as conn:
            active_rows = conn.execute(
                "SELECT DISTINCT root_session_id FROM agent_sessions "
                "WHERE repo_root = ? AND status = 'ACTIVE' AND last_heartbeat_at >= ? "
                "AND root_session_id != '' AND root_session_id != 'default'",
                (clean_repo, ts - ACTIVE_HEARTBEAT_TTL_SECONDS),
            ).fetchall()
            active_roots = [str(r["root_session_id"]) for r in active_rows]
            if len(active_roots) == 1:
                return active_roots[0], "workspace_active_session"
            if len(active_roots) > 1:
                return "", "ambiguous_active_sessions"
            tree_rows = conn.execute(
                "SELECT root_session_id FROM verification_trees "
                "WHERE repo_root = ? AND root_session_id != '' AND root_session_id != 'default' "
                "AND (dirty_code = 1 OR last_verified_ts > 0 OR touched_files_json != '[]')",
                (clean_repo,),
            ).fetchall()
            tree_roots = [str(r["root_session_id"]) for r in tree_rows]
            if len(tree_roots) == 1:
                return tree_roots[0], "workspace_single_tree"
            if len(tree_roots) > 1:
                return "", "ambiguous_active_sessions"
        return "", "default_fallback"

    @staticmethod
    def _ensure_verdict_digests_table(conn: sqlite3.Connection) -> None:
        conn.execute(_REVIEW_VERDICT_DIGESTS_DDL)

    def get_tree_state(self, root_session_id: str) -> dict[str, Any]:
        """Lê o estado consolidado de verificação da árvore da sessão."""
        root_id = root_session_id or "default"
        with closing(self.store.connect()) as conn:
            self._ensure_verdict_digests_table(conn)
            row = conn.execute("SELECT * FROM verification_trees WHERE root_session_id = ?", (root_id,)).fetchone()
            verdicts = conn.execute(
                "SELECT v.reviewer_role, v.reviewer_conv_id, v.verdict, v.files_digest, v.summary, v.recorded_at, "
                "COALESCE(d.prod_files_digest, '') AS prod_files_digest "
                "FROM review_verdicts v "
                "LEFT JOIN review_verdict_digests d "
                "ON d.root_session_id = v.root_session_id AND d.reviewer_role = v.reviewer_role "
                "WHERE v.root_session_id = ?",
                (root_id,),
            ).fetchall()
        vmap = {
            r["reviewer_role"]: {
                "reviewer_conv_id": r["reviewer_conv_id"], "verdict": r["verdict"],
                "files_digest": r["files_digest"], "prod_files_digest": r["prod_files_digest"],
                "summary": r["summary"], "recorded_at": r["recorded_at"],
            }
            for r in verdicts
        }
        if row is None:
            return {
                "root_session_id": root_id, "repo_root": "", "dirty_code": False,
                "new_prod_files": [], "touched_files": [], "pre_cmd_snapshot": [],
                "last_edit_ts": 0.0, "last_verified_ts": 0.0, "last_verified_cmd": "",
                "last_verified_digest": "", "last_verified_mutants_survived": 0,
                "last_verified_static_passed": False, "last_verified_smoke_passed": False, "last_verified_smoke_cmd": "",
                "async_wait_ts": 0.0, "active_spec_id": "", "verdicts": vmap,
            }
        cols = set(row.keys())
        static_raw = row["last_verified_static_passed"] if "last_verified_static_passed" in cols else None
        smoke_raw = row["last_verified_smoke_passed"] if "last_verified_smoke_passed" in cols else None
        return {
            "root_session_id": root_id, "repo_root": row["repo_root"], "dirty_code": bool(row["dirty_code"]),
            "new_prod_files": json.loads(row["new_prod_files_json"] or "[]"),
            "touched_files": json.loads(row["touched_files_json"] or "[]"),
            "pre_cmd_snapshot": json.loads(row["pre_cmd_snapshot_json"] or "[]"),
            "last_edit_ts": float(row["last_edit_ts"] or 0.0), "last_verified_ts": float(row["last_verified_ts"] or 0.0),
            "last_verified_cmd": row["last_verified_cmd"], "last_verified_digest": row["last_verified_digest"],
            "last_verified_mutants_survived": int(row["last_verified_mutants_survived"] or 0) if "last_verified_mutants_survived" in cols else 0,
            "last_verified_static_passed": False if static_raw is None else bool(static_raw),
            "last_verified_smoke_passed": False if smoke_raw is None else bool(smoke_raw),
            "last_verified_smoke_cmd": str(row["last_verified_smoke_cmd"] or "") if "last_verified_smoke_cmd" in cols else "",
            "async_wait_ts": float(row["async_wait_ts"] or 0.0),
            "active_spec_id": str(row["active_spec_id"] or "") if "active_spec_id" in cols else "",
            "verdicts": vmap,
        }

    def set_active_spec(self, conv_id: str, spec_id: str) -> None:
        """Vincula a árvore de sessão à spec ativa em trabalho."""
        root_id, _ = self.resolve_tree_identity(conv_id)
        with self._immediate_tx() as conn:
            conn.execute("INSERT INTO verification_trees (root_session_id, active_spec_id) VALUES (?, ?) ON CONFLICT(root_session_id) DO UPDATE SET active_spec_id = excluded.active_spec_id", (root_id, (spec_id or "").strip()))

    def set_async_wait(self, conv_id: str, armed: bool = True) -> None:
        """Arma ou desarma a janela de espera assíncrona reativa da árvore."""
        root_id, _ = self.resolve_tree_identity(conv_id)
        if not armed:
            with closing(self.store.connect()) as conn:
                row = conn.execute("SELECT async_wait_ts FROM verification_trees WHERE root_session_id = ?", (root_id,)).fetchone()
            if row is None or float(row["async_wait_ts"] or 0.0) <= 0.0:
                return
        with self._immediate_tx() as conn:
            if armed:
                conn.execute("INSERT INTO verification_trees (root_session_id, async_wait_ts) VALUES (?, ?) ON CONFLICT(root_session_id) DO UPDATE SET async_wait_ts = excluded.async_wait_ts", (root_id, time.time()))
            else:
                conn.execute("UPDATE verification_trees SET async_wait_ts = 0.0 WHERE root_session_id = ? AND async_wait_ts > 0.0", (root_id,))

    def consume_async_wait(self, conv_id: str, ttl_sec: float = 120.0) -> bool:
        """Retorna True e consome a pausa reativa caso tenha sido armada neste turno dentro do TTL."""
        root_id, _ = self.resolve_tree_identity(conv_id)
        now = time.time()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT async_wait_ts FROM verification_trees WHERE root_session_id = ?", (root_id,)).fetchone()
            armed_ts = float(row["async_wait_ts"] or 0.0) if row else 0.0
            if armed_ts <= 0.0 or (now - armed_ts) > ttl_sec:
                return False
            conn.execute("UPDATE verification_trees SET async_wait_ts = 0.0 WHERE root_session_id = ?", (root_id,))
            return True

    def is_child_tree_member_active(self, conv_id: str) -> bool:
        """Verifica se conv_id pertence ao mesmo grupo e é filho de root_session_id."""
        root_id, _ = self.resolve_tree_identity(conv_id)
        return bool(root_id) and conv_id != root_id

    def is_recipient_in_same_tree(self, sender_conv_id: str, recipient_conv_id: str) -> bool:
        """Retorna True quando recipient pertence à mesma árvore (ex.: coordenador enviando para subagente)."""
        if not recipient_conv_id:
            return False
        s_root, _ = self.resolve_tree_identity(sender_conv_id)
        r_root, _ = self.resolve_tree_identity(recipient_conv_id)
        return s_root == r_root and recipient_conv_id != s_root

    def is_recent_peer_write(self, root_id: str, repo_root: str, file_path: str, ttl_sec: float = 120.0) -> bool:
        """Retorna True se outro chat de topo ativo registrou escrita neste arquivo nos últimos ttl_sec."""
        if not file_path:
            return False
        target_nc, cutoff = os.path.normcase(str(Path(file_path).resolve(strict=False))), time.time() - ttl_sec
        with closing(self.store.connect()) as conn:
            rows = conn.execute(
                "SELECT f.repo_root, f.rel_path, s.workspace_path FROM agent_touched_files f JOIN agent_sessions s ON s.conversation_id = f.conversation_id "
                "WHERE f.touched_at >= ? AND COALESCE(NULLIF(s.root_session_id, ''), s.conversation_id) != ?",
                (cutoff, root_id or "default"),
            ).fetchall()
        base_fallback = Path(repo_root) if repo_root else None
        for r in rows:
            ws_val, repo_val = str(r["workspace_path"] or "").strip(), str(r["repo_root"] or "").strip()
            base = Path(ws_val) if ws_val else (Path(repo_val) if repo_val else base_fallback)
            if base is not None and os.path.normcase(str((base / r["rel_path"]).resolve(strict=False))) == target_nc:
                return True
        return False

    def mark_tree_dirty(
        self, conv_id: str, file_path: str, is_new_file: bool = False, repo_root: str = "", git_dirty_paths: set[str] | None = None
    ) -> str:
        """Marca a árvore como suja em transação BEGIN IMMEDIATE única (reiniciando lote pós-commit quando limpo)."""
        root_id, _ = self.resolve_tree_identity(conv_id)
        norm_path, now = str(Path(file_path).resolve(strict=False)), time.time()
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT dirty_code, new_prod_files_json, touched_files_json, pre_cmd_snapshot_json, last_verified_ts, last_verified_cmd, last_verified_digest "
                "FROM verification_trees WHERE root_session_id = ?",
                (root_id,),
            ).fetchone()
            touched = json.loads(row["touched_files_json"] or "[]") if row else []
            new_prod = json.loads(row["new_prod_files_json"] or "[]") if row else []
            pre_snap, ver_ts = (row["pre_cmd_snapshot_json"], float(row["last_verified_ts"] or 0.0)) if row else ("[]", 0.0)
            ver_cmd, ver_dig = (row["last_verified_cmd"], row["last_verified_digest"]) if row else ("", "")
            if row is not None and not bool(row["dirty_code"]) and touched and git_dirty_paths is not None:
                touched_nc = {os.path.normcase(str(Path(p).resolve(strict=False))) for p in touched}
                dirty_nc = {os.path.normcase(str(Path(p).resolve(strict=False))) for p in git_dirty_paths}
                if not (touched_nc & dirty_nc):
                    touched, new_prod = [], []
                    self._ensure_verdict_digests_table(conn)
                    conn.execute("DELETE FROM review_verdicts WHERE root_session_id = ?", (root_id,))
                    conn.execute("DELETE FROM review_verdict_digests WHERE root_session_id = ?", (root_id,))
            if norm_path not in touched:
                touched.append(norm_path)
            if is_new_file and is_production_code_file(relativize_to_workspace(norm_path, repo_root or None)) and norm_path not in new_prod:
                new_prod.append(norm_path)
            conn.execute(
                "INSERT INTO verification_trees (root_session_id, repo_root, dirty_code, new_prod_files_json, touched_files_json, pre_cmd_snapshot_json, last_edit_ts, last_verified_ts, last_verified_cmd, last_verified_digest, async_wait_ts) "
                "VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, ?, 0.0) ON CONFLICT(root_session_id) DO UPDATE SET "
                "repo_root = CASE WHEN excluded.repo_root != '' THEN excluded.repo_root ELSE verification_trees.repo_root END, "
                "dirty_code = 1, async_wait_ts = 0.0, new_prod_files_json = excluded.new_prod_files_json, touched_files_json = excluded.touched_files_json, last_edit_ts = excluded.last_edit_ts",
                (root_id, repo_root, json.dumps(new_prod[-_MAX_NEW_PROD_FILES:], ensure_ascii=False), json.dumps(touched[-_MAX_TOUCHED_FILES:], ensure_ascii=False), pre_snap, now, ver_ts, ver_cmd, ver_dig),
            )
        return root_id

    def save_pre_command_snapshot(self, conv_id: str, entries: list[tuple[str, str]]) -> None:
        """Salva o snapshot SHA-256 dos arquivos de código antes de run_command."""
        root_id, _ = self.resolve_tree_identity(conv_id)
        with self._immediate_tx() as conn:
            conn.execute("INSERT INTO verification_trees (root_session_id, pre_cmd_snapshot_json) VALUES (?, ?) ON CONFLICT(root_session_id) DO UPDATE SET pre_cmd_snapshot_json = excluded.pre_cmd_snapshot_json", (root_id, json.dumps(entries, ensure_ascii=False)))

    def mark_tree_verified(
        self, conv_id: str, command: str, files_digest: str, mutants_survived: int = 0,
        *, static_passed: bool = True, smoke_passed: bool = True, smoke_cmd: str = "",
    ) -> None:
        """Limpa dirty_code apenas após execução confirmada com exit 0 e assina o digest verificado."""
        root_id, _ = self.resolve_tree_identity(conv_id)
        with self._immediate_tx() as conn:
            conn.execute(
                "INSERT INTO verification_trees (root_session_id, dirty_code, last_verified_ts, last_verified_cmd, last_verified_digest, "
                "last_verified_mutants_survived, last_verified_static_passed, last_verified_smoke_passed, last_verified_smoke_cmd, async_wait_ts) "
                "VALUES (?, 0, ?, ?, ?, ?, ?, ?, ?, 0.0) ON CONFLICT(root_session_id) DO UPDATE SET dirty_code = 0, async_wait_ts = 0.0, "
                "last_verified_ts = excluded.last_verified_ts, last_verified_cmd = excluded.last_verified_cmd, last_verified_digest = excluded.last_verified_digest, "
                "last_verified_mutants_survived = excluded.last_verified_mutants_survived, last_verified_static_passed = excluded.last_verified_static_passed, "
                "last_verified_smoke_passed = excluded.last_verified_smoke_passed, last_verified_smoke_cmd = excluded.last_verified_smoke_cmd",
                (root_id, time.time(), command[:300], files_digest, int(mutants_survived), int(bool(static_passed)), int(bool(smoke_passed)), str(smoke_cmd or "")[:300]),
            )

    def compute_candidate_entries_and_digest(self, candidate_paths: list[str], workspace: str | Path | None = None) -> tuple[list[tuple[str, str]], str]:
        """Calcula [(caminho_abs_norm, sha256)] e o digest consolidado SHA-256."""
        ws_str = str(Path(workspace).resolve(strict=False)) if (workspace is not None and str(workspace).strip()) else None
        entries: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw in candidate_paths:
            p = Path(raw).resolve(strict=False)
            key = str(p)
            if key not in seen and is_dirty_tracked_file(relativize_to_workspace(key, ws_str)) and p.is_file():
                seen.add(key); entries.append((key, _sha256_file(p)))
        return entries, compute_files_snapshot_digest(entries)

    def record_signed_verdict(
        self, conv_id: str, claimed_role: str, verdict: str, files_digest: str, summary: str, prod_files_digest: str = ""
    ) -> dict[str, Any]:
        """Valida anti-spoofing, exige conversas revisoras distintas por papel e persiste selo criptográfico."""
        root_id, actual_role = self.resolve_tree_identity(conv_id)
        spoof_err = validate_review_verdict_submission(
            conv_id=conv_id, root_session_id=root_id, actual_session_role=actual_role,
            claimed_reviewer_role=claimed_role, verdict=verdict,
        )
        if spoof_err:
            return {"ok": False, "error": spoof_err}
        norm_role = normalize_agent_role(claimed_role)
        norm_verdict = verdict.strip().upper()
        norm_prod_digest = str(prod_files_digest or "")
        now = time.time()
        with self._immediate_tx() as conn:
            self._ensure_verdict_digests_table(conn)
            other = conn.execute(
                "SELECT reviewer_role FROM review_verdicts WHERE root_session_id = ? AND reviewer_conv_id = ? AND reviewer_role != ?",
                (root_id, conv_id, norm_role),
            ).fetchone()
            if other is not None:
                return {"ok": False, "error": f"Anti-Spoofing: conversa '{conv_id}' já assinou como '{other['reviewer_role']}'."}
            conn.execute(
                "INSERT OR REPLACE INTO review_verdicts (root_session_id, reviewer_role, reviewer_conv_id, verdict, files_digest, summary, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (root_id, norm_role, conv_id, norm_verdict, files_digest, summary[:500], now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO review_verdict_digests (root_session_id, reviewer_role, prod_files_digest) VALUES (?, ?, ?)",
                (root_id, norm_role, norm_prod_digest),
            )
            conn.execute("UPDATE verification_trees SET async_wait_ts = 0.0 WHERE root_session_id = ?", (root_id,))
        return {
            "ok": True,
            "root_session_id": root_id,
            "reviewer_role": norm_role,
            "verdict": norm_verdict,
            "files_digest": files_digest,
            "prod_files_digest": norm_prod_digest,
        }

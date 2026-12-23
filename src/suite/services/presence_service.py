# Role: service
"""Serviço de coordenação multi-agente, árvores de topo e prevenção de colisão."""

import hashlib, json, time
from typing import Any

from suite.adapters.antigravity_runtime_log_adapter import (
    resolve_child_role_from_parent_logs, resolve_post_tool_invoke_bindings_from_transcript,
)
from suite.adapters.plugin_data_paths import append_diagnostic_log
from suite.adapters.presence_graph_adapter import PresenceGraphAdapter, resolve_secondary_worktree_root
from suite.adapters.presence_store_adapter import PresenceStoreAdapter
from suite.adapters.repo_root_adapter import canonicalize_fs_path, is_artifact_path, normalize_rel_path, resolve_repo_root
from suite.adapters.subagent_binding_adapter import SubagentBindingAdapter, extract_subagent_binding_from_post_tool
from suite.policies.agent_gate_policy import (
    GENERIC_SPAWN_ROLES, compute_spawn_pool_params, is_background_workflow_launch,
    is_readonly_agent_role, is_top_level_agent_role, is_workflow_child_payload, normalize_agent_role,
)
from suite.policies.orchestrator_guard_policy import evaluate_sub_orchestrator_recursion_guard, is_spec_wave_workflow_call
from suite.policies.path_identity_policy import extract_task_summary
from suite.policies.spec_wave_policy import compute_spec_wave_slot_count
from suite.services.checkpoint_service import auto_provision_worktree_on_collision, is_target_in_own_worktree

WRITE_TOOLS = frozenset({"write_file", "edit_file", "write_to_file", "create_file", "replace_file_content", "multi_replace_file_content"})
SPAWN_TOOLS = frozenset({"invoke_subagent", "run_workflow", "swarm"})
_EXPLICIT_ROLE_KEYS = ("subagentType", "subagent_type", "typeName", "type_name", "agent_role", "agentRole", "agentName", "agent")


def _extract_explicit_role(payload: dict[str, Any]) -> str:
    """Extrai papel explícito priorizando chaves canônicas de tipo sobre rótulos de UI."""
    fallback = ""
    for key in _EXPLICIT_ROLE_KEYS:
        raw = payload.get(key)
        if not isinstance(raw, str) or not (val := raw.strip()):
            continue
        if not fallback:
            fallback = val
        if val.lower() not in GENERIC_SPAWN_ROLES:
            return val
    return fallback


class PresenceCoordService:
    """Orquestra presença, descoberta de chats de topo e prevenção de colisão."""

    def __init__(self, store: PresenceStoreAdapter | None = None) -> None:
        self.store = store or PresenceStoreAdapter()
        self.graph = PresenceGraphAdapter(self.store)

    def _ctx(self, payload: dict[str, Any]) -> tuple[str, str, str, str, str]:
        conv_id = str(payload.get("conversationId") or "").strip()
        repo_root, ws_path = resolve_repo_root(payload.get("workspacePaths") or [])
        model_name = str(payload.get("modelName") or "").strip()
        task = extract_task_summary(str(payload.get("lastUserInput") or ""))
        return conv_id, repo_root, ws_path, model_name, task

    def _is_blocking_peer(self, peer: dict[str, Any], my_ws: str) -> bool:
        p_ws = canonicalize_fs_path(str(peer["workspace_path"] or ""))
        m_ws = canonicalize_fs_path(str(my_ws or ""))
        return bool(peer["is_live_active"] and p_ws and p_ws == m_ws)

    def _format_peer_alert(self, my_id: str, repo_root: str, my_ws: str, peers: list[dict[str, Any]]) -> str:
        lines = [
            "[PRESENCE-MESH] MÚLTIPLOS CHATS DE TOPO NO MESMO REPOSITÓRIO",
            f"Seu ID nesta conversa: {my_id}",
            f"Repositório canônico: {repo_root}",
            "Chats pares encontrados:",
        ]
        pending_ids: list[str] = []
        my_ws_c = canonicalize_fs_path(str(my_ws or ""))
        for p in peers:
            same_ws = canonicalize_fs_path(str(p["workspace_path"] or "")) == my_ws_c
            aligned = p["handshake_sent_at"] is not None
            if self._is_blocking_peer(p, my_ws):
                badge = "ALINHADO" if aligned else "PENDENTE — OBRIGATÓRIO CONTATAR"
                if not aligned:
                    pending_ids.append(p["conversation_id"])
            elif not same_ws:
                badge = "AVISO — OUTRO WORKTREE"
            else:
                badge = "IDLE — ARQUIVOS RECENTES"
            files = ", ".join(p["touched_files"][:8]) or "(nenhum ainda)"
            task_txt = p["current_task"] or "(não informada)"
            lines.append(
                f"- ID: {p['conversation_id']} | Status: {p['status']} ({badge})\n"
                f"  Workspace: {p['workspace_path']}\n  Tarefa: {task_txt}\n  Arquivos tocados: {files}"
            )
        if pending_ids:
            first_id = pending_ids[0]
            lines.append(
                "AÇÃO OBRIGATÓRIA ANTES DE EDITAR CÓDIGO NO MESMO WORKSPACE: use "
                f'send_message(Recipient="{first_id}", Message="Olá! Meu ID é {my_id}; '
                'informe sua tarefa e arquivos que pretende editar") para alinhar o escopo.'
            )
        return "\n".join(lines)

    def _peers_digest(self, peers: list[dict[str, Any]]) -> str:
        compact = [
            (p["conversation_id"], p["status"], p["workspace_path"], p["current_task"], p["touched_files"], p["handshake_sent_at"] is not None)
            for p in peers
        ]
        return hashlib.sha256(json.dumps(compact, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]

    def _safe_bind_child(
        self, binder: SubagentBindingAdapter, child_id: str, root_id: str, role: str, now_ts: float, ctx: str
    ) -> dict[str, Any]:
        try:
            return binder.bind_child_session(child_id, root_id, role, now_ts)
        except ValueError as exc:
            append_diagnostic_log("subagent_binding", f"Vínculo recusado em {ctx} ({child_id} -> {root_id}, {role}): {exc}")
            return {}

    def _reconcile_runtime_child_binding(
        self, payload: dict[str, Any], conv_id: str, repo_root: str, explicit_role: str, now_ts: float
    ) -> None:
        transcript_path = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
        if not conv_id or not transcript_path:
            return
        norm_explicit = normalize_agent_role(explicit_role) if (explicit_role or "").strip() else ""
        is_explicit_orch = norm_explicit == "orchestrator"
        if is_explicit_orch:
            if self.store.get_parent_root_id(conv_id):
                return
        elif is_top_level_agent_role(explicit_role) or normalize_agent_role(explicit_role) not in GENERIC_SPAWN_ROLES:
            return
        has_direct, existing_role, _existing_root, candidate_parents = self.store.get_reconciliation_context(conv_id, repo_root, now_ts)
        if has_direct:
            return
        if not candidate_parents and (is_explicit_orch or existing_role == "orchestrator"):
            candidate_parents = self.graph.list_orchestrator_reconciliation_parents(
                conv_id, repo_root, now_ts, include_active_top=is_workflow_child_payload(payload)
            )
        if not candidate_parents:
            return
        matched = resolve_child_role_from_parent_logs(transcript_path, conv_id, candidate_parents)
        if matched is None:
            return
        parent_id, exact_role = matched
        if is_explicit_orch and exact_role != "orchestrator":
            return
        root_id = self.store.get_root_session_id(parent_id)
        if exact_role == "orchestrator" and self.store.get_parent_root_id(root_id):
            return
        self._safe_bind_child(SubagentBindingAdapter(self.store), conv_id, root_id, exact_role, now_ts, "reconcile")

    def on_session_or_invocation(self, payload: dict[str, Any], event_type: str) -> dict[str, Any]:
        conv_id, repo_root, ws_path, model_name, task = self._ctx(payload)
        if not conv_id or not (payload.get("workspacePaths") or []):
            return {}
        now_ts = time.time()
        explicit_role = _extract_explicit_role(payload)
        self._reconcile_runtime_child_binding(payload, conv_id, repo_root, explicit_role, now_ts)
        root_id = self.store.upsert_session(
            conv_id, repo_root, ws_path, model_name, task, "ACTIVE", now_ts,
            explicit_role=explicit_role, is_workflow_child=is_workflow_child_payload(payload),
        )
        if root_id != conv_id:
            return {}
        eff_ws = self.graph.get_effective_workspace_path(conv_id, repo_root) or ws_path
        peers = self.graph.list_active_peers(conv_id, repo_root, now_ts, effective_ws=eff_ws)
        if my_parent := self.store.get_parent_root_id(conv_id):
            peers = [p for p in peers if not (p.get("parent_root_id") == my_parent and not p.get("touched_files"))]
        if not peers:
            return {}
        digest = self._peers_digest(peers)
        prev_hash = self.store.get_notified_hash(conv_id)
        has_blocking_pending = any(self._is_blocking_peer(p, eff_ws) and p["handshake_sent_at"] is None for p in peers)
        if event_type == "session-start" or digest != prev_hash or has_blocking_pending:
            self.store.update_notified_hash(conv_id, digest)
            alert = self._format_peer_alert(conv_id, repo_root, eff_ws, peers)
            return {"injectSteps": [{"systemMessage": {"systemMessage": alert}}]}
        return {}

    def _deny_with_worktree(
        self, ws_path: str, conv_id: str, reason: str, *, agent_role: str = "", allow_auto_worktree: bool = True
    ) -> dict[str, Any]:
        role = agent_role or self.store.get_session_identity(conv_id)[1]
        if allow_auto_worktree and not is_readonly_agent_role(role):
            wt = auto_provision_worktree_on_collision(ws_path, conv_id)
            if wt.get("ok") and wt.get("worktree_path"):
                wt_path, branch = str(wt["worktree_path"]), str(wt.get("branch") or "")
                msg = f"{reason}\n[PRESENCE-WORKTREE] Worktree isolado provisionado automaticamente em '{wt_path}' (branch '{branch}'). Aplique suas edições nesse caminho."
                return {"decision": "deny", "reason": msg}
        return {"decision": "deny", "reason": reason}

    def on_pre_tool_use(self, payload: dict[str, Any]) -> dict[str, Any]:
        conv_id, repo_root, ws_path, model_name, task = self._ctx(payload)
        if not conv_id:
            return {"decision": "allow"}
        now_ts = time.time()
        explicit_role = _extract_explicit_role(payload)
        self._reconcile_runtime_child_binding(payload, conv_id, repo_root, explicit_role, now_ts)
        self.store.upsert_session(
            conv_id, repo_root, ws_path, model_name, task, "ACTIVE", now_ts,
            explicit_role=explicit_role, is_workflow_child=is_workflow_child_payload(payload),
        )
        tool_call = payload.get("toolCall") or {}
        tool_name = str(tool_call.get("name") or "").lower()
        args = tool_call.get("args") or {}

        if tool_name == "send_message":
            recipient = str(args.get("Recipient") or args.get("recipient") or "").strip()
            msg_text = str(args.get("Message") or args.get("message") or "").strip()
            if recipient:
                self.graph.record_handshake(conv_id, recipient, repo_root, msg_text, now_ts)
            return {"decision": "allow"}

        if tool_name in SPAWN_TOOLS:
            parent_root = self.store.get_parent_root_id(conv_id)
            if not parent_root and (my_root := self.store.get_root_session_id(conv_id)) != conv_id:
                parent_root = self.store.get_parent_root_id(my_root)
            allowed_depth, depth_reason = evaluate_sub_orchestrator_recursion_guard(parent_root, tool_name, args)
            if not allowed_depth:
                return {"decision": "deny", "reason": depth_reason}
            spawn_role, slots = ("sub_orchestrator_wf", compute_spec_wave_slot_count(args)) if is_spec_wave_workflow_call(tool_name, args) else compute_spawn_pool_params(tool_name, args)
            self.graph.record_subagent_spawn(conv_id, repo_root, now_ts, agent_role=spawn_role, slots=slots)
            return {"decision": "allow"}

        if tool_name not in WRITE_TOOLS:
            return {"decision": "allow"}

        target_path = str(args.get("Path") or args.get("TargetFile") or args.get("file_path") or args.get("path") or "")
        if not target_path or is_artifact_path(target_path, str(payload.get("artifactDirectoryPath") or "")):
            return {"decision": "allow"}
        my_root = self.store.get_root_session_id(conv_id)
        if is_target_in_own_worktree(target_path, ws_path, conv_id) or (
            my_root != conv_id and is_target_in_own_worktree(target_path, ws_path, my_root)
        ):
            return {"decision": "allow"}

        my_parent_root = self.store.get_parent_root_id(my_root)
        target_wt_root = resolve_secondary_worktree_root(target_path, ws_path) if my_parent_root else ""
        if target_wt_root and resolve_repo_root([target_wt_root])[0] != repo_root:
            target_wt_root = ""
        effective_ws = target_wt_root or ws_path

        peers = self.graph.list_active_peers(conv_id, repo_root, now_ts, effective_ws=effective_ws)
        pending = [p for p in peers if self._is_blocking_peer(p, effective_ws) and p["handshake_sent_at"] is None]
        if pending:
            ids_str, first = ", ".join(p["conversation_id"] for p in pending), pending[0]
            return self._deny_with_worktree(ws_path, conv_id, (
                f"[PRESENCE-MESH] BLOQUEIO DE COORDENAÇÃO: Há chat(s) de topo ativo(s) no mesmo diretório ({ids_str}) sem alinhamento prévio.\n"
                f"Tarefa do par {first['conversation_id']}: {first['current_task'] or '(não informada)'}.\n"
                f'Chame send_message(Recipient="{first["conversation_id"]}", Message="Olá! Meu ID é {conv_id}. '
                f'Estou trabalhando em: {task or target_path}. Quero editar {target_path}.") antes de modificar arquivos.'
            ), allow_auto_worktree=not bool(target_wt_root))

        rel_path = normalize_rel_path(target_path, effective_ws, repo_root)
        owners = self.graph.get_file_owners(repo_root, effective_ws, rel_path, conv_id, now_ts)
        uncoordinated = [o for o in owners if not o["aligned_for_file"]]
        if uncoordinated:
            owner = uncoordinated[0]
            return self._deny_with_worktree(ws_path, conv_id, (
                f"[PRESENCE-MESH] COLISÃO DE ARQUIVO DETECTADA em '{rel_path}'!\n"
                f"O chat {owner['conversation_id']} já modificou este arquivo neste diretório.\n"
                f'Envie send_message(Recipient="{owner["conversation_id"]}", Message="Meu ID é {conv_id}; preciso editar também {rel_path}, podemos combinar?") antes de continuar.'
            ), allow_auto_worktree=not bool(target_wt_root))

        if target_wt_root:
            self.graph.update_subtree_workspace_path(my_root, target_wt_root)
        self.graph.record_touched_file(conv_id, repo_root, rel_path, now_ts)
        return {"decision": "allow"}

    def on_post_tool_use(self, payload: dict[str, Any]) -> dict[str, Any]:
        tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        if not tool_call and isinstance(payload.get("tool_call"), dict):
            tool_call = payload["tool_call"]
        tool_name = str(tool_call.get("name") or payload.get("toolName") or payload.get("tool_name") or "").strip().lower()
        parent_id = str(payload.get("conversationId") or payload.get("conversation_id") or "").strip()
        if tool_name in {"run_workflow", "swarm"}:
            if not parent_id:
                return {}
            if is_background_workflow_launch(payload):
                return {"cleared_workflow_spawns": 0, "background_workflow": True}
            ws_paths = payload.get("workspacePaths") or payload.get("workspace_paths") or []
            repo_root, _ = resolve_repo_root(ws_paths) if ws_paths else ("", "")
            return {"cleared_workflow_spawns": self.graph.clear_generic_workflow_spawns(parent_id, repo_root)}
        if tool_name != "invoke_subagent":
            return {}
        binding = extract_subagent_binding_from_post_tool(payload)
        if binding is None:
            transcript_path = str(payload.get("transcriptPath") or payload.get("transcript_path") or "").strip()
            raw_step = payload.get("stepIdx")
            step_idx = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
            if transcript_path and parent_id:
                transcript_bindings = resolve_post_tool_invoke_bindings_from_transcript(transcript_path, parent_id, step_idx=step_idx)
                if transcript_bindings:
                    root_id = self.store.get_root_session_id(parent_id)
                    parent_is_depth1 = bool(self.store.get_parent_root_id(root_id))
                    binder, last_res, now_ts = SubagentBindingAdapter(self.store), {}, time.time()
                    for cid, role in transcript_bindings:
                        if role == "orchestrator" and parent_is_depth1:
                            continue
                        if res := self._safe_bind_child(binder, cid, root_id, role, now_ts, "post_tool_transcript"):
                            last_res = res
                    return last_res
                return {}
            if not transcript_path:
                keys = sorted(str(k) for k in payload.keys()) if isinstance(payload, dict) else []
                append_diagnostic_log("subagent_binding", f"PostToolUse invoke_subagent sem binding extraído; chaves={keys}")
            return {}
        child_conv_id, exact_role = binding
        if exact_role == "orchestrator" and parent_id:
            if self.store.get_parent_root_id(self.store.get_root_session_id(parent_id)):
                return {}
            ws_paths = payload.get("workspacePaths") or payload.get("workspace_paths") or []
            repo_root, _ = resolve_repo_root(ws_paths) if ws_paths else ("", "")
            tc_args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
            raw_child_ws = str(tc_args.get("Workspace") or tc_args.get("workspace") or tc_args.get("workspacePath") or "").strip()
            child_ws = "" if raw_child_ws.lower() == "inherit" else (canonicalize_fs_path(raw_child_ws) if raw_child_ws else "")
            try:
                return self.store.register_sub_orchestrator_spawn(parent_id, child_conv_id, workspace_path=child_ws, repo_root=repo_root, now_ts=time.time())
            except ValueError as exc:
                append_diagnostic_log("subagent_binding", f"Sub-Orchestrator recusado em post_tool ({child_conv_id} -> {parent_id}): {exc}")
                return {}
        root_id = self.store.get_root_session_id(parent_id) if parent_id else child_conv_id
        return self._safe_bind_child(SubagentBindingAdapter(self.store), child_conv_id, root_id, exact_role, time.time(), "post_tool")

    def on_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        conv_id, repo_root, ws_path, model_name, task = self._ctx(payload)
        if not conv_id:
            return {"decision": "allow"}
        now_ts = time.time()
        root_id = self.store.upsert_session(
            conv_id, repo_root, ws_path, model_name, task, "ACTIVE", now_ts,
            explicit_role=_extract_explicit_role(payload), is_workflow_child=is_workflow_child_payload(payload),
        )
        reason = str(payload.get("terminationReason") or "").upper()
        if reason == "NO_TOOL_CALL" and root_id == conv_id and self.graph.has_tree_touched_files(conv_id, repo_root):
            eff_ws = self.graph.get_effective_workspace_path(conv_id, repo_root) or ws_path
            peers = self.graph.list_active_peers(conv_id, repo_root, now_ts, effective_ws=eff_ws)
            pending = [p for p in peers if self._is_blocking_peer(p, eff_ws) and p["handshake_sent_at"] is None]
            if pending:
                first = pending[0]
                return {"decision": "continue", "reason": (
                    f"[PRESENCE-MESH] O chat {first['conversation_id']} entrou no mesmo diretório durante o seu turno. "
                    "Envie send_message informando seu ID e os arquivos concluídos antes de encerrar."
                )}
        self.store.mark_session_status(conv_id, "IDLE", now_ts)
        return {"decision": "allow"}

    def get_workspace_status(self, workspace: str = ".", conv_id: str = "") -> dict[str, Any]:
        repo_root, ws_canon = resolve_repo_root([workspace])
        return {"repo_root": repo_root, "workspace": ws_canon, "active_agents": self.graph.list_active_peers(conv_id, repo_root, time.time())}

    def clear_stale_sessions(self, ttl_sec: float = 1200.0) -> dict[str, int]:
        return {"removed": self.store.clear_stale(time.time(), ttl_sec=ttl_sec)}

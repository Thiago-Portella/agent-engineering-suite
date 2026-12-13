# Role: controller
"""Controlador CLI espelho para as 10 ferramentas estruturadas project_*."""

from __future__ import annotations

import argparse
import json
import os
import stat
from pathlib import Path
from typing import Any

from suite.services.project_db_service import dispatch_project_tool
from suite.services.task_workspace_service import save_feature_tasks, tasks_complete, tasks_ready, tasks_status

_MAX_JSON_ARG_BYTES = 2 * 1024 * 1024


def _read_json_arg_file(file_path: Path, flag: str) -> str:
    try:
        with file_path.open("rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise FileNotFoundError(f"Arquivo JSON em {flag} não é arquivo regular: {file_path}")
            if st.st_size > _MAX_JSON_ARG_BYTES:
                raise ValueError(f"Arquivo JSON em {flag} excede limite de {_MAX_JSON_ARG_BYTES} bytes.")
            raw = handle.read(_MAX_JSON_ARG_BYTES + 1)
    except OSError as exc:
        raise FileNotFoundError(f"Arquivo JSON não encontrado em {flag}: {file_path}") from exc
    if len(raw) > _MAX_JSON_ARG_BYTES:
        raise ValueError(f"Arquivo JSON em {flag} excede limite de {_MAX_JSON_ARG_BYTES} bytes.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Arquivo JSON deve estar em UTF-8 válido.") from exc


def parse_json_arg(raw: str | None, *, flag: str, expected_type: type) -> Any:
    """Faz parse estrito de flag JSON opcional (aceita @arquivo.json) validando o tipo raiz esperado."""
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    if text.startswith("@"):
        text = _read_json_arg_file(Path(text[1:].strip()), flag)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON inválido em {flag}: {exc.msg}") from exc
    if not isinstance(parsed, expected_type):
        raise ValueError(f"{flag} deve ser um JSON do tipo {expected_type.__name__}.")
    return parsed


def _parse_str_list_arg(raw: str | None, *, flag: str) -> list[str] | None:
    """Aceita lista JSON (ou @arquivo.json) ou itens separados por vírgula."""
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    if text.startswith("[") or text.startswith("@"):
        parsed = parse_json_arg(text, flag=flag, expected_type=list)
        return [str(item).strip() for item in (parsed or []) if str(item).strip()]
    return [part.strip() for part in text.split(",") if part.strip()]


def _parse_roots_arg(raw: str | None, *, flag: str) -> list[Any] | None:
    text = "" if raw is None else str(raw).strip()
    if not text:
        return None
    return parse_json_arg(text, flag=flag, expected_type=list) if text.startswith(("[", "@")) else [p.strip() for p in text.split(",") if p.strip()]


def _parse_bool_flag(raw: str) -> bool:
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "sim", "on"):
        return True
    if norm in ("0", "false", "no", "nao", "não", "off"):
        return False
    raise argparse.ArgumentTypeError(f"Valor booleano inválido: '{raw}'. Use true ou false.")


def _add_ws(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", default=".", help="Diretório raiz do projeto")


def register_project_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Registra o subcomando 'project' e seus 10 subcomandos espelho."""
    p_proj = subparsers.add_parser("project", help="Banco estruturado de projeto (.agents/project.db e project.sql)")
    psub = p_proj.add_subparsers(dest="project_cmd", required=True)

    p_init = psub.add_parser("init", help="Inicializa ou reconstrói .agents/project.db")
    _add_ws(p_init)
    for flag in ("--name", "--stack", "--verify-cmd", "--summary"):
        p_init.add_argument(flag, default="")
    for flag in ("--source-roots", "--test-roots", "--sensitive-paths"):
        p_init.add_argument(flag, default=None)
    p_init.add_argument("--rebuild-from-sql", action="store_true")

    p_qry = psub.add_parser("query", help="Executa consulta SQL somente-leitura")
    _add_ws(p_qry)
    p_qry.add_argument("--sql", required=True)
    p_qry.add_argument("--params-json", default=None)
    p_qry.add_argument("--limit", type=int, default=200)

    p_vis = psub.add_parser("upsert-vision", help="Cria ou atualiza item de visão/roadmap")
    _add_ws(p_vis)
    p_vis.add_argument("--id", required=True)
    p_vis.add_argument("--milestone", default="")
    p_vis.add_argument("--domain", default="")
    p_vis.add_argument("--title", default="")
    p_vis.add_argument("--description", default="")
    p_vis.add_argument("--status", default="planned")

    p_spc = psub.add_parser("upsert-spec", help="Cria ou atualiza especificação formal")
    _add_ws(p_spc)
    p_spc.add_argument("--id", required=True)
    p_spc.add_argument("--title", default="")
    p_spc.add_argument("--milestone", default="")
    p_spc.add_argument("--scope-kind", default="user_facing")
    p_spc.add_argument("--domain-scope", default="")
    p_spc.add_argument("--vision-item-ids", default=None)
    p_spc.add_argument("--proposal", default="")
    p_spc.add_argument("--tech-notes", default="")
    p_spc.add_argument("--rejected-alternatives-json", default="[]")
    p_spc.add_argument("--status", default="draft")

    p_crt = psub.add_parser("upsert-criterion", help="Cria ou atualiza critério de aceitação")
    _add_ws(p_crt)
    p_crt.add_argument("--id", required=True)
    p_crt.add_argument("--spec-id", required=True)
    p_crt.add_argument("--given-when-then", default="")
    p_crt.add_argument("--status", default="pending")
    p_crt.add_argument("--entry-point", default="")
    p_crt.add_argument("--e2e-evidence", default="")
    p_crt.add_argument("--vision-item-id", default=None)
    p_crt.add_argument("--allow-oversized-decision-id", default="")

    p_dec = psub.add_parser("record-decision", help="Registra decisão arquitetural")
    _add_ws(p_dec)
    p_dec.add_argument("--id", required=True)
    p_dec.add_argument("--title", default="")
    p_dec.add_argument("--rationale", default="")
    p_dec.add_argument("--status", default="decided")
    p_dec.add_argument("--approved-by-human", action="store_true")
    p_dec.add_argument("--superseded-by", default=None)

    p_gap = psub.add_parser("upsert-gap", help="Cria ou atualiza lacuna de alcançabilidade")
    _add_ws(p_gap)
    p_gap.add_argument("--id", required=True)
    p_gap.add_argument("--title", default="")
    p_gap.add_argument("--detail", default="")
    p_gap.add_argument("--spec-id", default=None)
    p_gap.add_argument("--criterion-id", default=None)
    p_gap.add_argument("--vision-item-id", default=None)
    p_gap.add_argument("--blocking", type=_parse_bool_flag, default=True)
    p_gap.add_argument("--target-milestone", default="")
    p_gap.add_argument("--status", default="open")

    p_mod = psub.add_parser("sync-modules", help="Sincroniza módulos reais do disco com o banco")
    _add_ws(p_mod)
    p_mod.add_argument("--summaries-json", default=None)

    p_not = psub.add_parser("upsert-note", help="Cria ou atualiza nota de conhecimento")
    _add_ws(p_not)
    p_not.add_argument("--id", required=True)
    p_not.add_argument("--kind", default="")
    p_not.add_argument("--topic", default="")
    p_not.add_argument("--body", default="")
    p_not.add_argument("--priority", default="medium")

    p_mig = psub.add_parser("migrate-legacy", help="Migra artefatos legados para .agents/project.db")
    _add_ws(p_mig)
    p_mig.add_argument("--retire-legacy", action="store_true")


def register_tasks_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Registra o subcomando 'tasks' (status, ready, complete, save)."""
    p_tasks = subparsers.add_parser("tasks", help="Gerenciamento de tarefas estruturadas (.agents/project.db ou .tmp/tasks/)")
    tasks_sub = p_tasks.add_subparsers(dest="tasks_cmd", required=True)
    p_tstat = tasks_sub.add_parser("status")
    _add_ws(p_tstat)
    p_tstat.add_argument("--feature", required=True)
    p_trdy = tasks_sub.add_parser("ready")
    _add_ws(p_trdy)
    p_trdy.add_argument("--feature", required=True)
    p_trdy.add_argument("--max-parallel", type=int, default=4)
    p_tcmp = tasks_sub.add_parser("complete")
    _add_ws(p_tcmp)
    p_tcmp.add_argument("--feature", required=True)
    p_tcmp.add_argument("--subtask", required=True)
    p_tcmp.add_argument("--summary", default="")
    p_tcmp.add_argument("--agent-id", default=None)
    p_tsave = tasks_sub.add_parser("save", help="Persiste subtarefas DAG em .agents/project.db")
    _add_ws(p_tsave)
    p_tsave.add_argument("--feature", required=True)
    p_tsave.add_argument("--tasks-json", required=True, help="Array JSON de subtarefas ou @caminho/arquivo.json")


def dispatch_tasks_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Despacha subcomandos de 'tasks' (status, ready, complete, save) para task_workspace_service."""
    if args.tasks_cmd == "status":
        return tasks_status(args.workspace, args.feature)
    if args.tasks_cmd == "ready":
        return tasks_ready(args.workspace, args.feature, max_parallel=args.max_parallel)
    if args.tasks_cmd == "save":
        subtasks = parse_json_arg(args.tasks_json, flag="--tasks-json", expected_type=list)
        if subtasks is None:
            raise ValueError("--tasks-json não pode ser vazio.")
        return save_feature_tasks(args.workspace, args.feature, subtasks)
    return tasks_complete(args.workspace, args.feature, args.subtask, args.summary, agent_id=args.agent_id)


def dispatch_project_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Converte argumentos CLI de 'project <subcmd>' e despacha para project_db_service."""
    action = str(getattr(args, "project_cmd", "") or "").strip()
    if not action:
        raise ValueError("Subcomando de 'project' ausente.")
    tool_name = f"project_{action.replace('-', '_')}"
    payload: dict[str, Any] = {"workspace": getattr(args, "workspace", ".")}

    if action == "init":
        src_roots = _parse_roots_arg(getattr(args, "source_roots", None), flag="--source-roots")
        tst_roots = _parse_roots_arg(getattr(args, "test_roots", None), flag="--test-roots")
        sens_paths = _parse_roots_arg(getattr(args, "sensitive_paths", None), flag="--sensitive-paths")
        payload.update(name=args.name, stack=args.stack, verify_cmd=args.verify_cmd, summary=args.summary, source_roots=src_roots, test_roots=tst_roots, sensitive_paths=sens_paths, rebuild_from_sql=bool(args.rebuild_from_sql))
    elif action == "query":
        payload.update(sql=args.sql, params=parse_json_arg(args.params_json, flag="--params-json", expected_type=list), limit=args.limit)
    elif action == "upsert-vision":
        payload.update(id=args.id, milestone=args.milestone, domain=args.domain, title=args.title, description=args.description, status=args.status)
    elif action == "upsert-spec":
        rejected = parse_json_arg(args.rejected_alternatives_json, flag="--rejected-alternatives-json", expected_type=list)
        vision_ids = _parse_str_list_arg(args.vision_item_ids, flag="--vision-item-ids")
        payload.update(id=args.id, title=args.title, milestone=args.milestone, scope_kind=args.scope_kind, domain_scope=args.domain_scope, vision_item_ids=vision_ids, proposal=args.proposal, tech_notes=args.tech_notes, rejected_alternatives=rejected if rejected is not None else [], status=args.status)
    elif action == "upsert-criterion":
        payload.update(id=args.id, spec_id=args.spec_id, given_when_then=args.given_when_then, status=args.status, entry_point=args.entry_point, e2e_evidence=args.e2e_evidence, vision_item_id=args.vision_item_id, allow_oversized_decision_id=args.allow_oversized_decision_id)
    elif action == "record-decision":
        payload.update(id=args.id, title=args.title, rationale=args.rationale, status=args.status, approved_by_human=bool(args.approved_by_human), superseded_by=args.superseded_by)
    elif action == "upsert-gap":
        payload.update(id=args.id, title=args.title, detail=args.detail, spec_id=args.spec_id, criterion_id=args.criterion_id, vision_item_id=args.vision_item_id, blocking=bool(args.blocking), target_milestone=args.target_milestone, status=args.status)
    elif action == "sync-modules":
        payload.update(summaries=parse_json_arg(args.summaries_json, flag="--summaries-json", expected_type=dict))
    elif action == "upsert-note":
        payload.update(id=args.id, kind=args.kind, topic=args.topic, body=args.body, priority=args.priority)
    elif action == "migrate-legacy":
        payload.update(retire_legacy_files=bool(args.retire_legacy))
    else:
        raise ValueError(f"Subcomando de 'project' desconhecido: '{action}'.")

    return dispatch_project_tool(tool_name, payload)

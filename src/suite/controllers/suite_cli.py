#!/usr/bin/env python3
# Role: controller
"""CLI espelho multiplataforma falando exclusivamente com a camada service."""

import argparse
import functools
import json
import sys
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[2]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite.controllers.checkpoint_cli_controller import dispatch_checkpoint_cli, register_checkpoint_subparser
from suite.controllers.eval_cli_controller import dispatch_eval_cli, register_eval_subparser
from suite.controllers.smoke_cli_controller import dispatch_smoke_cli, register_smoke_subparser
from suite.controllers.project_cli_controller import (
    decode_cli_text_arg, dispatch_project_cli, dispatch_tasks_cli, parse_json_arg, parse_str_list_arg, register_project_subparser, register_tasks_subparser,
)
from suite.services.presence_service import PresenceCoordService
from suite.services.review_certification_service import (
    get_tree_gate_status, run_incremental_mutation_check, submit_review_verdict, verify_workspace_suite,
)
from suite.services.runtime_env_service import bootstrap_managed_venv, get_suite_status, run_manual_or_scheduled_update
from suite.services.task_workspace_service import tmp_clean
from suite.services.telemetry_service import telemetry_migrate, telemetry_register_plugin, telemetry_scan, telemetry_verify
from suite.services.verification_service import check_file_gates
from suite.services.workspace_doctor_service import session_bundle, workspace_doctor


def _emit(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _emit_status(res: dict[str, Any], ok_key: str = "ok") -> int:
    _emit(res)
    return 0 if res.get(ok_key) else 1


class _NoAbbrevParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


_NO_ABBREV_PARSER = functools.partial(_NoAbbrevParser, allow_abbrev=False)


def _build_parser() -> argparse.ArgumentParser:
    parser = _NoAbbrevParser(prog="suite-cli", description="Agent Engineering Suite CLI", allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=_NO_ABBREV_PARSER)

    sub.add_parser("status", help="Exibe diagnóstico completo da suíte, .venv e auto-updater")
    sub.add_parser("bootstrap-venv", help="Provisiona, auto-repara ou sincroniza $PLUGIN_DATA/.venv")

    p_upd = sub.add_parser("update", help="Executa verificação/aplicação de atualização via Git")
    p_upd.add_argument("--now", action="store_true", help="Ignora janela de 24h e força checagem imediata")

    p_pres = sub.add_parser("presence", help="Comandos da malha de coordenação multi-agente")
    pres_sub = p_pres.add_subparsers(dest="presence_cmd", required=True, parser_class=_NO_ABBREV_PARSER)
    p_pstat = pres_sub.add_parser("status")
    p_pstat.add_argument("--workspace", default=".")
    p_pstat.add_argument("--conv-id", default="")
    p_pclr = pres_sub.add_parser("clear-stale")
    p_pclr.add_argument("--ttl", type=float, default=1200.0)

    p_gates = sub.add_parser("check-gates", help="Valida Gate U7 e AST multi-linguagem em um arquivo")
    p_gates.add_argument("--file-path", required=True)
    p_gates.add_argument("--workspace", default="")
    p_gates.add_argument("--new-file", action="store_true")

    p_ver_suite = sub.add_parser("verify", help="Certifica suíte completa na raiz, cobertura de novos módulos e mutação AST")
    p_ver_suite.add_argument("--workspace", default=".")
    p_ver_suite.add_argument("--conv-id", default="default")

    p_verd = sub.add_parser("review-verdict", help="Registra veredito criptográfico de subagente revisor independente")
    p_verd.add_argument("--workspace", default=".")
    p_verd.add_argument("--conv-id", required=True)
    p_verd.add_argument("--reviewer-role", required=True, choices=["spec-reviewer", "security-reviewer"])
    p_verd.add_argument("--verdict", required=True, choices=["APPROVED", "REJECTED"])
    p_verd.add_argument("--summary", default="")
    p_verd.add_argument("--spec-id", default=None)
    p_verd.add_argument("--evidence-json", default=None)
    p_verd.add_argument("--gaps-json", default=None)
    p_verd.add_argument("--verifications-json", default=None)

    p_gstat = sub.add_parser("gate-status", help="Inspeciona prontidão da árvore de sessão para encerramento")
    p_gstat.add_argument("--workspace", default=".")
    p_gstat.add_argument("--conv-id", default="default")

    p_mut = sub.add_parser("mutation-check", help="Executa mutação AST incremental em módulo Python")
    p_mut.add_argument("--target-file", required=True)
    p_mut.add_argument("--test-command", required=True)
    p_mut.add_argument("--max-mutants", type=int, default=12)
    p_mut.add_argument("--fast", action="store_true", help="Interrompe no primeiro mutante sobrevivente com corte rápido")
    p_mut.add_argument("--workspace", default="", help="Diretório raiz opcional do projeto alvo (contenção anti-traversal)")

    p_tel = sub.add_parser("telemetry", help="Utilitários do arquiteto de telemetria MCP")
    tel_sub = p_tel.add_subparsers(dest="tel_cmd", required=True, parser_class=_NO_ABBREV_PARSER)
    p_scan = tel_sub.add_parser("scan")
    p_scan.add_argument("project_dir", default=".", nargs="?")
    p_mig = tel_sub.add_parser("migrate-jsonl")
    p_mig.add_argument("project_dir", default=".", nargs="?")
    p_mig.add_argument("--purge-legacy", action="store_true")
    p_ver = tel_sub.add_parser("verify")
    p_ver.add_argument("project_dir", default=".", nargs="?")
    p_ver.add_argument("--server", default="mcp/telemetry_server/server.py")
    p_reg = tel_sub.add_parser("register-plugin")
    p_reg.add_argument("--name", required=True)
    p_reg.add_argument("--display-name", required=True)
    p_reg.add_argument("--server", required=True)
    p_reg.add_argument("--description", default="")

    register_tasks_subparser(sub)

    p_tmp = sub.add_parser("tmp", help="Limpeza segura de artefatos temporários em .tmp/")
    tmp_sub = p_tmp.add_subparsers(dest="tmp_cmd", required=True, parser_class=_NO_ABBREV_PARSER)
    p_tclean = tmp_sub.add_parser("clean")
    p_tclean.add_argument("--workspace", default=".")
    p_tclean.add_argument("--external-days", type=int, default=7)
    p_tclean.add_argument("--task-days", type=int, default=30)
    p_tclean.add_argument("--session-days", type=int, default=7)
    p_tclean.add_argument("--dry-run", action="store_true")

    p_doc = sub.add_parser("doctor", help="Diagnóstico unificado do workspace (MVI, runtime, SQLite e .tmp/)")
    p_doc.add_argument("--workspace", default=".")

    p_sess = sub.add_parser("session", help="Gerenciamento de session bundles em .tmp/sessions/")
    sess_sub = p_sess.add_subparsers(dest="sess_cmd", required=True, parser_class=_NO_ABBREV_PARSER)
    for scmd in ("init", "update", "close"):
        sp = sess_sub.add_parser(scmd)
        sp.add_argument("--workspace", default=".")
        sp.add_argument("--session-id", required=True)
        if scmd == "init":
            sp.add_argument("--goal", default="")
            sp.add_argument("--mode", choices=["light", "full"], default="light")
        elif scmd == "update":
            sp.add_argument("--phase", default=None)
            sp.add_argument("--files", nargs="*", default=None)
            sp.add_argument("--note", default=None)
        else:
            sp.add_argument("--status", choices=["completed", "aborted"], default="completed")
            sp.add_argument("--summary", default="")

    p_ci = sub.add_parser("code-intel", help="Gera repo_map multi-stack ou blast_radius somente-leitura")
    p_ci.add_argument("--workspace", default=".")
    p_ci.add_argument("--mode", choices=["repo_map", "blast_radius", "repo-map", "blast-radius"], default="repo_map")
    for flag in ("--symbol", "--file-path"):
        p_ci.add_argument(flag, default="")
    p_ci.add_argument("--focus-paths", nargs="*", default=None)
    p_ci.add_argument("--max-lines", type=int, default=120)
    p_ci.add_argument("--max-refs", type=int, default=50)

    register_checkpoint_subparser(sub)
    register_eval_subparser(sub)
    register_smoke_subparser(sub)
    register_project_subparser(sub)
    return parser


def _run_guarded(fn: Any) -> int:
    try:
        return _emit_status(fn())
    except (ValueError, FileNotFoundError, KeyError, OSError) as exc:
        _emit({"ok": False, "error": str(exc)})
        return 1


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = _build_parser().parse_args(argv)

    if args.cmd == "status":
        _emit(get_suite_status())
        return 0
    if args.cmd == "bootstrap-venv":
        return _emit_status(bootstrap_managed_venv())
    if args.cmd == "update":
        _emit(run_manual_or_scheduled_update(force=bool(args.now)))
        return 0
    if args.cmd == "presence":
        svc = PresenceCoordService()
        _emit(svc.get_workspace_status(args.workspace, args.conv_id) if args.presence_cmd == "status" else svc.clear_stale_sessions(ttl_sec=args.ttl))
        return 0
    if args.cmd == "check-gates":
        def _run_gates() -> dict[str, Any]:
            target_path = args.file_path
            ws_arg = (args.workspace or "").strip()
            if ws_arg and not Path(target_path).is_absolute():
                ws_root = Path(ws_arg).resolve()
                candidate = (ws_root / target_path).resolve()
                if not candidate.is_relative_to(ws_root):
                    return {"ok": False, "error": "Caminho fora do workspace informado."}
                target_path = str(candidate)
            return check_file_gates(target_path, is_new_file=True if args.new_file else None, workspace=(ws_arg or None))
        return _run_guarded(_run_gates)
    if args.cmd == "verify":
        return _run_guarded(lambda: verify_workspace_suite(workspace=args.workspace, conv_id=args.conv_id))
    if args.cmd == "review-verdict":
        return _run_guarded(
            lambda: submit_review_verdict(
                args.workspace, args.conv_id, args.reviewer_role, args.verdict,
                decode_cli_text_arg(args.summary, "--summary"),
                spec_id=args.spec_id,
                evidence=parse_json_arg(args.evidence_json, flag="--evidence-json", expected_type=dict),
                gaps=parse_json_arg(args.gaps_json, flag="--gaps-json", expected_type=list),
                verifications=parse_json_arg(args.verifications_json, flag="--verifications-json", expected_type=list),
            )
        )
    if args.cmd == "gate-status":
        _emit(get_tree_gate_status(workspace=args.workspace, conv_id=args.conv_id))
        return 0
    if args.cmd == "mutation-check":
        return _emit_status(
            run_incremental_mutation_check(
                args.target_file,
                args.test_command,
                max_mutants=args.max_mutants,
                fast=args.fast,
                workspace=args.workspace,
            ),
            ok_key="success",
        )
    if args.cmd == "code-intel":
        def _run_ci() -> dict[str, Any]:
            from suite.controllers.mcp_server import dispatch_code_intel
            raw_focus = args.focus_paths
            focus_paths = None if raw_focus is None else (parse_str_list_arg(raw_focus[0], flag="--focus-paths") if len(raw_focus) == 1 else [p.strip() for p in raw_focus if p.strip()])
            return dispatch_code_intel({"workspace": args.workspace, "mode": args.mode, "symbol": args.symbol, "file_path": args.file_path, "focus_paths": focus_paths, "max_lines": args.max_lines, "max_refs": args.max_refs})
        return _run_guarded(_run_ci)
    if args.cmd == "checkpoint":
        return _run_guarded(lambda: dispatch_checkpoint_cli(args))
    eval_rc = dispatch_eval_cli(args)
    if eval_rc is not None:
        return eval_rc
    smoke_rc = dispatch_smoke_cli(args)
    if smoke_rc is not None:
        return smoke_rc
    if args.cmd == "project":
        return _run_guarded(lambda: dispatch_project_cli(args))
    if args.cmd == "tasks":
        return _run_guarded(lambda: dispatch_tasks_cli(args))
    if args.cmd == "tmp":
        return _run_guarded(lambda: tmp_clean(args.workspace, external_days=args.external_days, task_days=args.task_days, dry_run=args.dry_run, session_days=args.session_days))
    if args.cmd == "doctor":
        return _run_guarded(lambda: workspace_doctor(args.workspace))
    if args.cmd == "session":
        return _run_guarded(
            lambda: session_bundle(
                args.workspace, args.sess_cmd, args.session_id, goal=getattr(args, "goal", ""),
                mode=getattr(args, "mode", "light"), phase=getattr(args, "phase", None),
                files=getattr(args, "files", None), note=getattr(args, "note", None),
                status=getattr(args, "status", None), summary=getattr(args, "summary", None),
            )
        )
    if args.tel_cmd == "scan":
        return _emit_status(telemetry_scan(args.project_dir))
    if args.tel_cmd == "migrate-jsonl":
        _emit(telemetry_migrate(args.project_dir, purge_legacy=args.purge_legacy))
        return 0
    if args.tel_cmd == "verify":
        return _emit_status(telemetry_verify(args.project_dir, server_rel=args.server))
    _emit(telemetry_register_plugin(args.name, args.display_name, args.server, args.description))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

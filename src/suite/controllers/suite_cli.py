#!/usr/bin/env python3
# Role: controller
"""CLI espelho multiplataforma falando exclusivamente com a camada service."""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[2]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from suite.services.presence_service import PresenceCoordService
from suite.services.review_certification_service import (
    get_tree_gate_status,
    run_incremental_mutation_check,
    submit_review_verdict,
    verify_workspace_suite,
)
from suite.services.runtime_env_service import (
    bootstrap_managed_venv,
    get_suite_status,
    run_manual_or_scheduled_update,
)
from suite.services.telemetry_service import (
    telemetry_migrate,
    telemetry_register_plugin,
    telemetry_scan,
    telemetry_verify,
)
from suite.services.verification_service import check_file_gates


def _emit(data: dict[str, Any]) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="suite-cli", description="Agent Engineering Suite CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Exibe diagnóstico completo da suíte, .venv e auto-updater")
    sub.add_parser("bootstrap-venv", help="Provisiona, auto-repara ou sincroniza $PLUGIN_DATA/.venv")

    p_upd = sub.add_parser("update", help="Executa verificação/aplicação de atualização via Git")
    p_upd.add_argument("--now", action="store_true", help="Ignora janela de 24h e força checagem imediata")

    p_pres = sub.add_parser("presence", help="Comandos da malha de coordenação multi-agente")
    pres_sub = p_pres.add_subparsers(dest="presence_cmd", required=True)
    p_pstat = pres_sub.add_parser("status")
    p_pstat.add_argument("--workspace", default=".")
    p_pstat.add_argument("--conv-id", default="")
    p_pclr = pres_sub.add_parser("clear-stale")
    p_pclr.add_argument("--ttl", type=float, default=1200.0)

    p_gates = sub.add_parser("check-gates", help="Valida Gate U7 e AST multi-linguagem em um arquivo")
    p_gates.add_argument("--file-path", required=True)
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

    p_gstat = sub.add_parser("gate-status", help="Inspeciona prontidão da árvore de sessão para encerramento")
    p_gstat.add_argument("--workspace", default=".")
    p_gstat.add_argument("--conv-id", default="default")

    p_mut = sub.add_parser("mutation-check", help="Executa mutação AST incremental em módulo Python")
    p_mut.add_argument("--target-file", required=True)
    p_mut.add_argument("--test-command", required=True)
    p_mut.add_argument("--max-mutants", type=int, default=12)

    p_tel = sub.add_parser("telemetry", help="Utilitários do arquiteto de telemetria MCP")
    tel_sub = p_tel.add_subparsers(dest="tel_cmd", required=True)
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
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = _build_parser().parse_args(argv)

    if args.cmd == "status":
        _emit(get_suite_status())
        return 0
    if args.cmd == "bootstrap-venv":
        res = bootstrap_managed_venv()
        _emit(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "update":
        _emit(run_manual_or_scheduled_update(force=bool(args.now)))
        return 0
    if args.cmd == "presence":
        svc = PresenceCoordService()
        if args.presence_cmd == "status":
            _emit(svc.get_workspace_status(args.workspace, args.conv_id))
            return 0
        _emit(svc.clear_stale_sessions(ttl_sec=args.ttl))
        return 0
    if args.cmd == "check-gates":
        res = check_file_gates(args.file_path, is_new_file=True if args.new_file else None)
        _emit(res)
        return 0 if res["ok"] else 1
    if args.cmd == "verify":
        res = verify_workspace_suite(workspace=args.workspace, conv_id=args.conv_id)
        _emit(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "review-verdict":
        res = submit_review_verdict(args.workspace, args.conv_id, args.reviewer_role, args.verdict, args.summary)
        _emit(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "gate-status":
        _emit(get_tree_gate_status(workspace=args.workspace, conv_id=args.conv_id))
        return 0
    if args.cmd == "mutation-check":
        res = run_incremental_mutation_check(args.target_file, args.test_command, max_mutants=args.max_mutants)
        _emit(res)
        return 0 if res.get("success") else 1
    if args.tel_cmd == "scan":
        res = telemetry_scan(args.project_dir)
        _emit(res)
        return 0 if res.get("ok") else 1
    if args.tel_cmd == "migrate-jsonl":
        _emit(telemetry_migrate(args.project_dir, purge_legacy=args.purge_legacy))
        return 0
    if args.tel_cmd == "verify":
        res = telemetry_verify(args.project_dir, server_rel=args.server)
        _emit(res)
        return 0 if res.get("ok") else 1
    _emit(telemetry_register_plugin(args.name, args.display_name, args.server, args.description))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

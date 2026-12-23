# Role: controller
"""Controlador CLI espelho para a 30ª ferramenta workspace_checkpoint (checkpoint & worktree)."""

from __future__ import annotations

import argparse
from typing import Any

_CLI_TO_ACTION: dict[str, str] = {
    "save": "save",
    "list": "list",
    "rewind": "rewind",
    "worktree-ensure": "worktree_ensure",
    "worktree-list": "worktree_list",
    "worktree-remove": "worktree_remove",
}


def _add_ws(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", default=".", help="Diretório raiz do repositório Git")


def register_checkpoint_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Registra o subcomando 'checkpoint' e seus 6 subcomandos espelho de workspace_checkpoint."""
    p_cp = subparsers.add_parser(
        "checkpoint",
        help="Checkpoints transacionais em refs/suite-checkpoints/* e worktrees isolados",
    )
    csub = p_cp.add_subparsers(dest="checkpoint_cmd", required=True)

    p_save = csub.add_parser("save", help="Grava snapshot isolado sem alterar HEAD ou git stash")
    _add_ws(p_save)
    p_save.add_argument("--session-id", default="default")
    p_save.add_argument("--label", default="")

    p_list = csub.add_parser("list", help="Lista checkpoints gravados em refs/suite-checkpoints/*")
    _add_ws(p_list)
    p_list.add_argument("--session-id", default="")

    p_rew = csub.add_parser("rewind", help="Restaura snapshot criando safety-checkpoint automático")
    _add_ws(p_rew)
    p_rew.add_argument("--session-id", default="")
    p_rew.add_argument("--label", default="")
    p_rew.add_argument("--ref", default="")
    p_rew.add_argument("--dry-run", action="store_true")

    p_we = csub.add_parser("worktree-ensure", help="Provisiona worktree isolado em $PLUGIN_DATA/worktrees/")
    _add_ws(p_we)
    p_we.add_argument("--session-id", default="default")
    p_we.add_argument("--spec-id", default="", help="Spec alvo para criar branch feat/<spec_id> no worktree")
    p_we.add_argument("--branch", default="", help="Branch Git explícita para o worktree (sobrescreve --spec-id)")

    p_wl = csub.add_parser("worktree-list", help="Lista worktrees gerenciados em $PLUGIN_DATA/worktrees/")
    _add_ws(p_wl)
    p_wl.add_argument("--session-id", default="")

    p_wr = csub.add_parser("worktree-remove", help="Remove worktree gerenciado em $PLUGIN_DATA/worktrees/")
    _add_ws(p_wr)
    p_wr.add_argument("--session-id", default="")
    p_wr.add_argument("--worktree-path", default="")


def dispatch_checkpoint_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Converte argumentos CLI de 'checkpoint <subcmd>' e despacha para checkpoint_service."""
    subcmd = str(getattr(args, "checkpoint_cmd", "") or "").strip()
    action = _CLI_TO_ACTION.get(subcmd)
    if not action:
        raise ValueError(f"Subcomando de 'checkpoint' desconhecido: '{subcmd}'.")

    payload: dict[str, Any] = {
        "action": action,
        "workspace": getattr(args, "workspace", "."),
        "session_id": getattr(args, "session_id", ""),
        "label": getattr(args, "label", ""),
        "dry_run": bool(getattr(args, "dry_run", False)),
    }
    ref = str(getattr(args, "ref", "") or "").strip()
    if ref:
        payload["ref"] = ref
    worktree_path = str(getattr(args, "worktree_path", "") or "").strip()
    if worktree_path:
        payload["worktree_path"] = worktree_path
    raw_spec_id = getattr(args, "spec_id", None)
    if isinstance(raw_spec_id, str) and raw_spec_id != "":
        payload["spec_id"] = raw_spec_id
    raw_branch = getattr(args, "branch", None)
    if isinstance(raw_branch, str) and raw_branch != "":
        payload["branch"] = raw_branch

    from suite.services.checkpoint_service import dispatch_checkpoint_tool

    return dispatch_checkpoint_tool(payload)

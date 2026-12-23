# Role: value
"""Catálogo declarativo imutável da 30ª ferramenta MCP de checkpointing/rewind e auto-worktree."""

from typing import Any

WORKSPACE_TOOLS_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "name": "workspace_checkpoint",
        "description": (
            "Gerencia snapshots Git isolados em refs/suite-checkpoints/<sessao>/<label> "
            "(save, list, rewind com safety-checkpoint automático e dry_run) e worktrees "
            "isolados em $PLUGIN_DATA/worktrees/ (worktree_ensure, worktree_list, worktree_remove) "
            "(params: action, workspace, session_id, label, ref, dry_run, worktree_path, spec_id, branch)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "save",
                        "list",
                        "rewind",
                        "worktree_ensure",
                        "worktree_list",
                        "worktree_remove",
                    ],
                },
                "workspace": {"type": "string", "default": "."},
                "session_id": {"type": "string", "default": ""},
                "label": {"type": "string", "default": ""},
                "ref": {"type": "string", "default": ""},
                "dry_run": {"type": "boolean", "default": False},
                "worktree_path": {"type": "string", "default": ""},
                "spec_id": {"type": "string", "default": ""},
                "branch": {"type": "string", "default": ""},
            },
            "required": ["action"],
        },
    },
)

---
name: update-plugin
description: >-
  Atualiza imediatamente o plugin agent-engineering-suite via Git (git fetch +
  git pull --ff-only) e sincroniza/repara o ambiente virtual isolado ($PLUGIN_DATA/.venv).
  Ative quando o usuário invocar /update-plugin ou pedir para atualizar o plugin ou a suíte.
---

# Update Plugin (`/update-plugin`)

Executa sob demanda a atualização imediata e segura do `agent-engineering-suite`, ignorando a janela automática de 24 horas e garantindo que `$PLUGIN_DATA/.venv` esteja íntegra e sincronizada com `requirements.txt`.

## Fluxo Operacional Obrigatório

1. **Acionar Atualização Forçada (`force=true`):**
   - **Sob o `orchestrator` (sem `run_command`/MCP direto):** Delegue a execução de `suite-cli update --now` (e a verificação opcional de `suite-cli status`) ao subagente `coder` ou `test-engineer` via `invoke_subagent`, repassando o comando multiplataforma abaixo.
   - **Via MCP (preferencial quando `call_mcp_tool` estiver disponível):**
     Invoque `call_mcp_tool` no servidor MCP da suíte (`agent-engineering-suite` ou `agent-engineering-suite_agent-engineering-suite`, conforme listado nas ferramentas MCP da sessão) chamando `suite_update` com `{"force": true}`.
   - **Via CLI Espelho (fallback universal ou quando sem MCP direto):**
     Execute o lançador multiplataforma a partir do diretório instalado do plugin (`~/.gemini/config/plugins/agent-engineering-suite` no Linux/macOS ou `%USERPROFILE%\.gemini\config\plugins\agent-engineering-suite` no Windows):
     - Linux / macOS: `"$HOME/.gemini/config/plugins/agent-engineering-suite/bin/suite-cli" update --now`
     - Windows (PowerShell): `& "$HOME\.gemini\config\plugins\agent-engineering-suite\bin\suite-cli.cmd" update --now`

2. **Confirmar Saúde Pós-Atualização:**
   - Consulte `suite_status` (via MCP) ou `suite-cli status` (via CLI) quando precisar inspecionar `version`, `active_python` e capacidades instaladas (`mcp_sdk`, `tree_sitter`, `ruff`, `hypothesis`, `icontract`).

3. **Interpretar e Relatar o Resultado ao Usuário:**
   - **`status == "updated"`:** Informe que o plugin foi atualizado com sucesso (`old_head` -> `new_head`), se `$PLUGIN_DATA/.venv` foi sincronizada e lembre que novas skills/regras carregam automaticamente no próximo turno (ou em nova conversa caso o servidor MCP tenha mudado).
   - **`status == "up_to_date"`:** Informe que o plugin já está na revisão mais recente (`new_head`) e que a saúde de `$PLUGIN_DATA/.venv` foi verificada.
   - **`status == "dirty_worktree"`:** Informe que a árvore Git local do plugin possui alterações não comitadas e, por segurança, o fast-forward foi bloqueado. **Jamais** execute `git reset --hard`, `git checkout -- .` ou `git clean` sem ordem explícita do usuário.
   - **`status in {"fetch_failed", "pull_ff_failed", "no_remote", "not_git_repo"}`:** Relate o diagnóstico retornado e o log em `$PLUGIN_DATA/logs/updater.log` sem improvisar comandos destrutivos.

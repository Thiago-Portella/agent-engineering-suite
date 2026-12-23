---
name: smart-commit-worktrees
description: Fluxo autônomo pós-certificação para usuários leigos: Conventional Commit automático via coder após suite-cli verify e revisões APPROVED, confirmação obrigatória apenas antes de git push, checkpoints transacionais (workspace_checkpoint) e isolamento invisível com auto-worktree sob colisão [PRESENCE-MESH].
---

# Smart Commit, Checkpoints & Worktrees (`smart-commit-worktrees`)

Fluxo de fechamento e isolamento seguro pensado para usuários leigos: a suíte grava checkpoints transacionais sem sujar `HEAD` nem `git stash`, versiona entregas certificadas automaticamente sem expor comandos Git, pede confirmação humana simples somente antes de publicar remotamente (`git push`) e isola entregas paralelas conflitantes de forma invisível com `git worktree`.

## 1. Commit Automático Pós-Certificação (Sem Perguntar ao Usuário)
1. **Pré-condições Obrigatórias (Bloqueantes):**
   - `suite-cli verify` (`verify_full_suite`) finalizado com `exit 0` na última alteração;
   - Revisões independentes (`spec-reviewer` + `security-reviewer`) registradas como `APPROVED` quando exigidas pelo impacto da entrega.
2. **Delegação ao `coder`:** O `orchestrator` delega ao `coder` a inspeção da árvore Git (`git status`, `git diff --staged`) para garantir zero segredos (`.env`, chaves, credenciais), zero artefatos temporários (`.tmp/`) e apenas arquivos da entrega no *stage*.
3. **Criação Automática do Conventional Commit:** Estando tudo limpo e certificado, o `coder` executa automaticamente o commit seguindo o padrão **Conventional Commit** (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:` com resumo objetivo do *porquê*), sem interromper o usuário com perguntas técnicas.

## 2. Confirmação Obrigatória Apenas Antes de `git push`
- **Nunca execute `git push` automaticamente.**
- Após concluir o commit local, o `orchestrator` informa o resultado em linguagem humana simples e pergunta se o usuário deseja enviar/publicar a atualização para o repositório remoto.
- Somente após confirmação explícita do usuário o `orchestrator` delega o `git push` ao `coder`.

## 3. Checkpointing & Rewind Transacional (`workspace_checkpoint`)
- **Refs Isoladas (`refs/suite-checkpoints/<sessao>/<label>`):** Use a tool MCP `workspace_checkpoint` (ou CLI `bin/suite-cli checkpoint save|list|rewind`) para capturar e listar snapshots via índice temporário, sem alterar `HEAD`, `git log` ou `git stash list`.
- **Rewind Seguro com Safety-Checkpoint Automático:**
  1. Antes de restaurar, `workspace_checkpoint(action="rewind", dry_run=true)` simula o rewind sem escrever no disco;
  2. Em `dry_run=false`, a suíte grava automaticamente um `safety-pre-rewind-*` antes de restaurar os arquivos do snapshot-alvo, permitindo desfazer o próprio rewind sem perda de trabalho.

## 4. Auto-Worktree Sob Colisão `[PRESENCE-MESH]` e Isolamento Paralelo
- Quando ondas paralelas em `parallel-execution` tiverem arquivos disjuntos, continue no workspace principal (sem sobrecarga de worktree).
- **Auto-Worktree Automático no `PreToolUse`:** Quando outro chat de topo ativo toca o mesmo arquivo no mesmo repositório Git, o hook `PreToolUse` detecta a colisão `[PRESENCE-MESH]`, provisiona automaticamente um `git worktree` isolado fora do repositório em `$PLUGIN_DATA/worktrees/<repo_hash>/<sessao>` (degradando graciosamente fora de repositórios Git) e devolve o caminho pronto no motivo do bloqueio.
- **Gestão e Expurgo Seguro:** Worktrees isolados também podem ser criados, listados e removidos via `workspace_checkpoint` (`worktree_ensure`, `worktree_list`, `worktree_remove`) ou `bin/suite-cli checkpoint worktree-ensure|worktree-list|worktree-remove`. Após integrar com merge limpo e validar com `test-engineer` (`suite-cli verify`), `tmp_clean` expurga automaticamente checkpoints e worktrees expirados de sessões inativas protegendo 100% das sessões ativas.

## 5. Specs Paralelas (`feat/<spec_id>`) & Integração no Topo
- **Branch por Spec em Worktree Secundário:** Em ondas multi-spec (`spec_wave.py`), provisione worktree dedicado na branch `feat/<spec_id>` com `workspace_checkpoint(action="worktree_ensure", spec_id="<spec_id>")` (derivando `feat/<spec_id>` automaticamente, ou passando `branch="feat/<spec_id>"`).
- **`.agents/project.db` Central Sem Reescrever `.agents/project.sql`:** No worktree secundário, todas as operações `project_*` usam o `.agents/project.db` (WAL) central da raiz canônica sem reescrever `<worktree>/.agents/project.sql` (evitando conflitos de merge), e `project_sync_modules` sincroniza incrementalmente sem remover módulos de branches irmãs.
- **Integração/Merge no Topo Antes de `git push`:** Cada Sub-Orchestrator cria apenas o commit local certificado na sua branch `feat/<spec_id>` (nunca faz `git push`). O Chat de Topo executa o merge das branches aprovadas na raiz, roda `project_sync_modules` (regenerando `.agents/project.sql`) + `verify` integrado (exigindo revisão cega extra apenas sob wiring/conflito novo) e só pede confirmação humana para `git push` após a integração verde.

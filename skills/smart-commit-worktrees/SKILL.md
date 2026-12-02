---
name: smart-commit-worktrees
description: Fluxo autônomo pós-certificação para usuários leigos: Conventional Commit automático via coder após suite-cli verify e revisões APPROVED, confirmação obrigatória apenas antes de git push e isolamento invisível com git worktree sob conflito paralelo.
---

# Smart Commit & Worktrees (`smart-commit-worktrees`)

Fluxo de fechamento seguro pensado para usuários leigos: a suíte versiona entregas certificadas automaticamente sem expor comandos Git, pede confirmação humana simples somente antes de publicar remotamente (`git push`) e isola entregas paralelas conflitantes de forma invisível com `git worktree`.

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

## 3. Isolamento Invisível com `git worktree` (Apenas Sob Conflito Paralelo)
- Quando ondas paralelas em `parallel-execution` tiverem arquivos disjuntos, continue no workspace principal (sem sobrecarga de worktree).
- Quando duas entregas paralelas precisarem tocar arquivos conflitantes no mesmo repositório:
  1. Delegue ao `coder` criar uma worktree temporária isolada (`git worktree add <dir-isolado> -b <branch-temp>`) fora da árvore versionada;
  2. Execute implementação e validação (`suite-cli verify`) na worktree isolada;
  3. Integre as alterações com merge limpo na branch principal, valide novamente com `test-engineer` (`suite-cli verify`) e remova a worktree e a branch temporária (`git worktree remove` + `git branch -d`) sem deixar rastros.

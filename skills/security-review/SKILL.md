---
name: security-review
description: Delega ao subagente somente-leitura security-reviewer a auditoria de segurança, corretude lógica e desempenho das alterações antes da entrega final.
---

# Security Review

Executa auditoria independente somente-leitura focada em segurança, corretude lógica e desempenho, complementar ao `spec-reviewer`.

## Fluxo Operacional
1. **Listar Escopo:** Reúna os arquivos criados/alterados (`git status` / `git diff`) e consulte specs, decisões `**Decided**` e `knowledge_notes` em `.agents/project.db` via `project_query` (somente-leitura).
2. **Invocar `security-reviewer`:** Chame `invoke_subagent(TypeName="security-reviewer", Role="Security Reviewer", Prompt=...)` passando workspace e `spec_id`/escopo de forma cega (sem resumo otimista), instruindo-o a gravar `record_review_verdict` (`suite-cli review-verdict`) com seu próprio `conversationId`.
3. **Resolver Bloqueios:** Corrija 100% dos itens classificados como `BLOQUEIO DE SEGURANÇA` ou severidade Crítica/Alta e reexecute `verify` + revisores após qualquer nova edição.

## Pontos Defensivos Obrigatórios na Auditoria
- **Escopo de Lock vs. Modelo de Threads:** Audite todo `lock`/mutex contra UI, RX e Main Thread — bloqueie lock longo de I/O compartilhado com threads críticas, corridas cross-runtime e TOCTOU.
- **Fallbacks Silenciosos/Destrutivos (Incl. Polyglot):** Reprove `except → valor mágico`, `if raw:` ignorado retornando falso sucesso, `0 or default` e `catch {}` silencioso em qualquer linguagem (**polyglot**).
- **Observabilidade em Fronteiras de I/O Externo:** Exija erros explícitos ou logs diagnósticos com causa e contexto em falhas de rede, disco, IPC, subprocessos e APIs externas.

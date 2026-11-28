---
name: security-review
description: Delega ao subagente somente-leitura security-reviewer a auditoria de segurança, corretude lógica e desempenho das alterações antes da entrega final.
---

# Security Review

Executa auditoria independente somente-leitura focada em segurança, corretude lógica e desempenho, complementar ao `spec-reviewer`.

## Fluxo Operacional
1. **Listar Escopo:** Reúna os arquivos criados/alterados (`git status` / `git diff`) e eventuais políticas locais de `.agents/context/`.
2. **Invocar `security-reviewer`:** Chame `invoke_subagent(TypeName="security-reviewer", Role="Security Reviewer", Prompt=...)` passando os caminhos exatos e instruindo-o a gravar `record_review_verdict` (`suite-cli review-verdict`) com seu próprio `conversationId`.
3. **Resolver Bloqueios:** Corrija 100% dos itens classificados como `BLOQUEIO DE SEGURANÇA` ou severidade Crítica/Alta e reexecute `verify` + revisores após qualquer nova edição.

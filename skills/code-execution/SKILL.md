---
name: code-execution
description: Executa a implementação de uma subtarefa focada delegando ao subagente coder com contexto MVI pré-carregado, conformidade ao closed-loop-engineering e auto-revisão obrigatória.
---

# Code Execution

Orquestra a implementação atômica de código delegando ao subagente `coder`.

## Fluxo Operacional
1. **Empacotar Entrada:** Reúna o contrato da subtarefa, `context_files` já descobertos, `reference_files`, decisões `**Decided**` e critérios binários de aceitação.
2. **Invocar `coder`:** Chame `invoke_subagent(TypeName="coder", Role="Coder", Prompt=...)` passando todos os caminhos explicitamente. O `coder` valida com `suite-cli check-gates`, roda apenas testes rápidos focados da subtarefa e sinaliza no handoff quaisquer módulos criados, movidos ou removidos (sem editar `docs/ARCHITECTURE.md` diretamente).
3. **Atualizar Docs, Certificar e Auditar Entrega:** Se o `coder` sinalizou mudanças em módulos de produção, acione `doc-writer` para atualizar `docs/ARCHITECTURE.md` e documentação viva. Em seguida, avance para `test-engineer` executar a certificação completa (`suite-cli verify --workspace . --conv-id <sub_id>`, garantindo `exit 0` e mutantes mortos) e, em alterações não-triviais (`>= 2` arquivos de produção ou módulo novo), invoque `security-reviewer` e `spec-reviewer` exigindo registro formal de `record_review_verdict` (`APPROVED`) sobre o SHA-256 atual.

---
name: code-execution
description: Executa a implementação de uma subtarefa focada delegando ao subagente coder com contexto MVI pré-carregado, conformidade ao closed-loop-engineering e auto-revisão obrigatória.
---

# Code Execution

Orquestra a implementação atômica de código delegando ao subagente `coder`.

## Fluxo Operacional
1. **Empacotar Entrada:** Reúna o contrato da subtarefa, `context_files` já descobertos, `reference_files`, decisões `**Decided**` e critérios binários de aceitação.
2. **Invocar `coder`:** Chame `invoke_subagent(TypeName="coder", Role="Coder", Prompt=...)` passando todos os caminhos explicitamente.
3. **Validar Entrega:** Confira os arquivos entregues e avance para `test-engineer` (suíte completa), `security-reviewer` e `spec-reviewer`.

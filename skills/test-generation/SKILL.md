---
name: test-generation
description: Delega ao subagente test-engineer a autoria de testes determinísticos em TDD (casos positivos, negativos, borda e propriedades) sem reward hacking.
---

# Test Generation

Coordena a criação e execução completa de testes automatizados delegando ao subagente `test-engineer`.

## Fluxo Operacional
1. **Preparar Contrato:** Reúna os cenários da Spec, `context_files`, arquivos-alvo e o comando de suíte completa da stack (`tools/dev.py check`, `pytest`, `npm test`, `cargo test`, `go test ./...`, `dotnet test`).
2. **Invocar `test-engineer`:** Chame `invoke_subagent(TypeName="test-engineer", Role="Test Engineer", Prompt=...)` indicando se a fase é **TDD Red** (antes do `coder`) ou **Verificação Green** (após o `coder`).
3. **Auditar Rigor:** Confirme presença de casos positivos e negativos, zero `skip`/`assert True` e execução integral da suíte.

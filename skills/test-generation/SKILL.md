---
name: test-generation
description: Delega ao subagente test-engineer a autoria de testes determinísticos em TDD (casos positivos, negativos, borda e propriedades) sem reward hacking.
---

# Test Generation

Coordena a criação e execução completa de testes automatizados delegando ao subagente `test-engineer`.

## Fluxo Operacional
1. **Preparar Contrato:** Reúna os cenários da Spec, `context_files`, arquivos-alvo e o comando de certificação (`suite-cli verify --workspace . --conv-id <sub_id>`, `tools/dev.py check`, `pytest`, `npm test`, `cargo test`, `go test ./...`, `dotnet test`).
2. **Invocar `test-engineer`:** Chame `invoke_subagent(TypeName="test-engineer", Role="Test Engineer", Prompt=...)` indicando se a fase é **TDD Red** (antes do `coder`) ou **Certificação Green** (após o `coder`).
3. **Auditar Rigor e Velocidade:** Confirme presença de casos positivos, negativos e de fronteira, cobertura explícita de novos módulos, zero `skip`/`assert True`, respeito à **Pirâmide de Velocidade** (90% in-process `< 20ms`, fixtures `scope="session"` para Git/arquivos pesados, zero `-m venv`/`pip install`/`sleep >= 0.5s` em `def test_*`, `Hypothesis` local com `max_examples=20`), e `mutants_survived == 0` em `suite-cli verify`.

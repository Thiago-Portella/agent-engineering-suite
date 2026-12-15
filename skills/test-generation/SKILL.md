---
name: test-generation
description: Delega ao subagente test-engineer a autoria de testes determinísticos em TDD (cross-layer, non-clobber, falhas in-process, propriedades e Anti-Viés de Teste Verde) sem reward hacking.
---

# Test Generation

Coordena a criação e execução completa de testes automatizados delegando ao subagente `test-engineer` sob o contrato SQLite-first (`.agents/project.db`).

## Fluxo Operacional
1. **Preparar Contrato:** Reúna os cenários da Spec em `.agents/project.db`, `knowledge_notes` relevantes, `context_files`, arquivos-alvo e o comando de certificação (`suite-cli verify --workspace . --conv-id <sub_id>`, `tools/dev.py check`, `pytest`, `npm test`, `cargo test`, `go test ./...`, `dotnet test`).
2. **Invocar `test-engineer`:** Chame `invoke_subagent(TypeName="test-engineer", Role="Test Engineer", Prompt=...)` indicando se a fase é **TDD Red** (antes do `coder`) ou **Certificação Green** (após o `coder`).
3. **Exigir os 3 Pilares Rápidos de Engenharia Defensiva (`< 20ms` in-process):**
   - **Contratos `cross-layer` & `non-clobber`:** Testar os dois lados da fronteira (produtor↔consumidor, catálogo↔parser, limites de pacote↔chunker, camadas secundárias) e provar que campos/zonas irmãos permanecem intocados (`non-clobber`).
   - **Simulação Realista de Falhas In-Process:** Injetar clock/timeout falso, payload parcial ou vazio, ruído de protocolo, concorrência e valores de borda `0`/`False`/`None`/`NaN`/`±Inf` sem I/O lento nem `sleep`.
   - **Protocolo Anti-Viés de Teste Verde:** Proibido preservar bug comprovado para não quebrar teste antigo/legado; ao provar contradição contra o ground truth, registrar evidência/decisão e atualizar o teste com asserções mais fortes.
4. **Auditar Rigor e Velocidade:** Confirme casos positivos, negativos e de fronteira, **cobertura AST real de imports** para novos módulos, **AST Anti-Mock / Anti-Shallow-Assert** (zero `skip`/`assert True`, tautologias, funções 100% rasas, over-mocking `>= 4` mocks ou self-canceling SUT mocking), respeito à **Pirâmide de Velocidade** (90% in-process `< 20ms`, fixtures `scope="session"` para Git/arquivos pesados, zero `-m venv`/`pip install`/`sleep >= 0.5s` em `def test_*`, `Hypothesis` local com `max_examples=20`), **mutação diff-scoped nos 6 papéis concretos** (`mutants_survived == 0`) e **`diff-coverage >= 80%`** em `suite-cli verify`.

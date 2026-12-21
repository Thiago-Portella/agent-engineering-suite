---
name: test-generation
description: Delega ao subagente test-engineer a autoria de testes determinísticos em TDD (cross-layer, non-clobber, falhas in-process, propriedades e Anti-Viés de Teste Verde) sem reward hacking.
---

# Test Generation

Coordena a autoria e certificação completa de testes automatizados delegando ao subagente `test-engineer` sob o contrato SQLite-first (`.agents/project.db`).

## Fluxo Operacional
1. **Preparar Contrato:** Reúna os cenários da Spec em `.agents/project.db`, `knowledge_notes` relevantes, `context_files`, arquivos-alvo e o comando de certificação (`suite-cli verify --workspace . --conv-id <sub_id>`, `tools/dev.py check`, `pytest`, `npm test`, `cargo test`, `go test ./...`, `dotnet test`).
2. **Invocar `test-engineer`:** Chame `invoke_subagent(TypeName="test-engineer", Role="Test Engineer", Prompt=...)` indicando fase **TDD Red** (antes do `coder`) ou **Certificação Green** (após o `coder`).
3. **Exigir os 3 Pilares Rápidos de Engenharia Defensiva (`< 20ms` in-process):**
   - **Contratos `cross-layer` & `non-clobber`:** Testar os dois lados da fronteira (produtor↔consumidor, catálogo↔parser, chunker) e provar que campos/zonas irmãos permanecem intocados (`non-clobber`).
   - **Simulação Realista de Falhas In-Process:** Injetar clock/timeout falso, payload parcial ou vazio, ruído de protocolo, concorrência e valores de borda `0`/`False`/`None`/`NaN`/`±Inf` sem I/O lento nem `sleep`.
   - **Protocolo Anti-Viés de Teste Verde:** Proibido preservar bug comprovado para não quebrar teste antigo/legado; ao provar contradição contra o ground truth, registrar evidência/decisão e atualizar o teste com asserções mais fortes.
4. **Exigir Protocolo de QA Real / Dogfooding (além dos testes unitários):** Para toda entrega com superfície executável real, inclua validação observável real conforme o tipo de software:
   - **CLI / Entrypoints:** execução isolada via `bin/suite-cli smoke-probe --workspace . --json` (ou `--cmd "..."`) em diretório temporário isolado, validando exit code e saída observável sem mutar o workspace.
   - **APIs / Servidores HTTP:** subida real em loopback (`127.0.0.1`, porta efêmera) com requisições HTTP reais de contrato (status, payload, erros) e encerramento limpo.
   - **UI Web:** navegação e auditoria real no navegador via MCP `chrome-devtools` (fluxo de usuário, console sem erros, acessibilidade/a11y).
   - **Apps Desktop / Audiogames Acessíveis:** validação real de teclado, fala e foco via MCP `screen-readers-mcp` / NVDA em sandbox isolado (`nvda-sandbox`).
5. **Auditar Rigor & Velocidade:** Confirme casos positivos/negativos/fronteira, cobertura AST real de imports, Pirâmide de Velocidade (90% in-process `< 20ms`, fixtures `scope="session"`, zero `-m venv`/`pip install`/`sleep >= 0.5s`, `Hypothesis` com `max_examples=20`), `mutants_survived == 0` nos 6 papéis concretos e `diff-coverage >= 80%` em `suite-cli verify`.

## Blindagem Anti-Fixture-Boazinha, Service-Replay & UI Real
- **Service-Replay Sem Mocks de Fronteira:** Todo contraexemplo da `policy` deve ser re-executado através do `service` real (sem `lambda`/stub que mascare overrides, normalizações ou validações de fronteira).
- **Invariantes Semânticos Obrigatórios (quando aplicáveis):** Exercite `NaN`/`±Inf` (inclusive antes de clamps `max(0.0, x)`), Unicode `NFD` vs `NFC`, fronteiras válidas extremas (`±90°`/`±180°`, `359.7°`), plural `0/1/2`, **2 chamadas sequenciais** (`2x`) sobre caches em disco com parâmetro relaxado, ordem de join/streaming e competidores espaciais próximos.
- **UI & Acessibilidade Real:** Nunca valide diálogos ou janelas apenas por handler privado `._on_*` sem `Show()` + `FindFocus()` + transições `1->0`; quando disponível no ambiente, recomende e use MCP `screen-readers-mcp` para validar foco, teclado e fala reais.

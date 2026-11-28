# Behaviour Spec 0003: Orçamento de Velocidade e Execução Sub-15s

## Exemplos Concretos de Uso

```bash
# O instrumento único de voo mede durações reais e aplica o orçamento de velocidade automaticamente:
python tools/dev.py check
# Falha determinística com [SPEED BUDGET FAIL] se algum teste > 4.0s ou total > 15.0s,
# ou em check_manual_and_rigor se houver '-m venv' / 'pip install' / 'time.sleep(>=0.5)' em def test_*.
```

## Cenários Observáveis

### Cenário 12: Detecção Estática de Anti-Padrões Lentos em Testes (`audit_test_speed_antipatterns`)
- **Dado (Given):** Um arquivo de teste contém `subprocess.run([sys.executable, "-m", "venv", ...])`, `"pip", "install"` ou `time.sleep(1.0)` dentro de `def test_...`.
- **Quando (When):** `audit_test_speed_antipatterns` (ou `tools/dev.py check`) inspeciona a árvore AST dos testes.
- **Então (Then):** A auditoria retorna violações objetivas identificando o arquivo, função e anti-padrão, enquanto código equivalente fora de `def test_*` (ex.: fixture `scope="session"`) ou com injeção de runner é aceito.

### Cenário 13: Gate Físico de Orçamento de Latência (`evaluate_pytest_durations_output`)
- **Dado (Given):** A saída do `pytest --durations=5` reporta um teste individual acima do limite (ex.: `6.88s call test_slow`) ou duração total acima do teto (`18.2s > 15.0s`).
- **Quando (When):** `evaluate_pytest_durations_output` avalia a saída e o tempo decorrido.
- **Então (Then):** O gate retorna erro `[SPEED BUDGET FAIL]` listando o teste ofensivo ou o estouro do orçamento total; quando todos os testes estão abaixo dos tetos, retorna lista vazia (`[]`).

### Cenário 14: Suíte Completa Dentro de `<= 15.0s` e Roundtrip Stdio MCP Sem Corrida
- **Dado (Given):** A suíte completa do `agent-engineering-suite` após otimização de fixtures `scope="session"` (`fast_git_repo`), injeção de runner no auto-reparo de `.venv`, cópia binária leve para teste de launcher `.venv` e handshake passo a passo no pipe stdio do MCP SDK v2.
- **Quando (When):** `tools/dev.py check` é executado.
- **Então (Then):** Todos os testes passam com `exit 0` (incluindo `test_real_mcp_launcher_stdio_roundtrip`) mantendo contagem de asserções `>=` anterior e duração total da suíte `<= 15.0s`.

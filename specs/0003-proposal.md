# Proposal 0003: Pirâmide de Velocidade de Testes e Orçamento de Latência (`Test Speed Budget`)

- **Status:** Accepted
- **Data:** 2026-11-28

## 1. Contexto e Problema (Por quê)
Embora a suíte da versão `1.1.0` garanta rigor alto contra falsos-verdes, o ciclo de verificação completo (`tools/dev.py check`) levava ~35 segundos por conta de três gargalos típicos de testes gerados por agentes:
1. Recriação repetida de `.venv` (`python -m venv` + `ensurepip`) dentro de testes individuais (~13,8s);
2. Inicialização repetida de repositórios Git via subprocessos por caso de teste em vez de fixture de sessão clonada;
3. Uso do perfil padrão de `Hypothesis` (`100` exemplos) em testes com disco/AST e corrida de `EOF` no teste de protocolo stdio do servidor MCP.

## 2. Condições de Sucesso (`**Decided**`)
- **Decided:** Impor a **Pirâmide de Velocidade** em `rules/AGENTS.md`, nos manifestos de `test-engineer`, `coder`, `spec-reviewer` e nas skills `test-generation` / `closed-loop-engineering`: 90% dos testes (`policy`, `value`, `entity`, `service`) rodam **in-process** (`< 20ms`), infraestrutura pesada usa fixture `scope="session"` clonada via `shutil.copytree` ou injeção de runner em adaptadores, e `Hypothesis` usa perfil local rápido (`max_examples=20`).
- **Decided:** Implementar a política pura `src/suite/policies/test_speed_policy.py` (`# Role: policy`, zero I/O) auditada automaticamente por `tools/dev.py check`:
  1. `audit_test_speed_antipatterns`: bloqueia chamadas diretas a `"-m", "venv"`, `"pip", "install"` ou `time.sleep(>= 0.5)` dentro de funções `def test_...`;
  2. `evaluate_pytest_durations_output`: valida `--durations=5` exigindo que nenhum teste individual exceda `4.0s` e a suíte completa não exceda `25.0s` no runner `tools/dev.py check` (teto atualizado de `15.0s` para `25.0s` com aprovação humana explícita na Spec 0005 para absorver contenção de I/O multi-agente no Windows, mantendo default puro `15.0s` na função de política).
- **Decided:** Otimizar a suíte atual preservando 100% das asserções (`Red-Green Lock`) e corrigir a corrida `EOF` em `test_real_mcp_launcher_stdio_roundtrip`, mantendo os testes individuais `<= 4.0s` e a suíte em `tools/dev.py check` dentro do orçamento `<= 25.0s` sob concorrência no Windows.

## 3. Alternativas Rejeitadas (`Rejected`)
- **Rejected:** Reduzir ou pular testes de integração para ganhar velocidade — violaria o rigor anti-reward-hacking; a economia vem exclusivamente de isolamento `in-process`, injeção de runner e templates `scope="session"`.
- **Rejected:** Desativar testes de propriedades `@given` localmente — manter `@given` com `max_examples=20` preserva a cobertura probabilística em milissegundos.

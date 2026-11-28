---
name: mcp-telemetry-architect
description: >-
  Metodologia completa para portar sistemas simples de telemetria (.jsonl, logs soltos, monolitos)
  para Servidores MCP integrados (SQLite WAL 5 tabelas + IPC bidirecional + 12 Tools/5 Resources/4 Prompts)
  ou criar Servidores MCP do zero via /grill-me em 6 eixos e Revisão Crítica de Duplo Gatilho.
---

# MCP Telemetry Architect & Dual-Trigger Reviewer

Ative esta skill para transformar logs `.jsonl`/monolitos em um Servidor MCP completo de observabilidade e controle em tempo real, ou projetar um Servidor MCP do zero.

---

## 1. Fase 0 — Radiografia Automática Antes da 1ª Pergunta do `/grill-me`
Execute a ferramenta MCP `telemetry_scan(project_dir="<caminho>")` (ou `suite-cli telemetry scan "<caminho>"`) antes de chamar `ask_question`. Utilize os dados reais do relatório (perfil detectado, contagem de `.jsonl` legados e módulos acima de 250 linhas) para fundamentar a opção `(Recommended)` de cada pergunta.

---

## 2. Árvore `/grill-me` em 6 Eixos (1 Pergunta por Vez via `ask_question`)
1. **Escopo e Migração de Legado:** Importação de `.jsonl` históricos com `telemetry_migrate_jsonl` + fatiamento de monolitos em módulos `<= 250` linhas preservando fachada fina de compatibilidade.
2. **Canal de Controle Bidirecional (IPC Thread-Safe):** Escolha do transporte local (`127.0.0.1` Socket, WebSocket, UDP sincronizado no tick ou Stdio) retornando o delta correlacionado por `trace_id`.
3. **Esquema Relacional SQLite WAL (5 Tabelas + 4 Índices):** `telemetry_sessions`, `telemetry_events`, `telemetry_perf_samples`, `telemetry_bug_snapshots` e `telemetry_mcp_commands` com `PRAGMA foreign_keys=ON` e proteção de sessões com marcadores de bug.
4. **Perfil de Diagnóstico (`diagnostics_policy.py`):** Seleção das regras puras conforme os 5 perfis universais abaixo.
5. **Catálogo MCP e Segurança:** Envelope padronizado `{ok, session_id, trace_id, summary, data, diagnostics, suggested_actions}`, sanitização de segredos/tokens e leitura `mode=ro` estrita nos bancos da aplicação.
6. **Especificação Formal (`specs/NNNN-*`) e Execução por Duplo Gatilho:** Criação da Tríade de Spec e despacho supervisionado.

---

## 3. Os 5 Perfis Universais de Software

| Perfil | Sinais Típicos | Diagnósticos Recomendados | Estratégia IPC |
| :--- | :--- | :--- | :--- |
| **1. `REALTIME_ENGINE`** | Jogos, motores 2D/3D, simulações de frame fixo | `FRAME_SPIKE`, `INPUT_DROP`, `STATE_DRIFT`, `RESOURCE_STALL` | Fila determinística no início do tick via Socket/UDP Loopback |
| **2. `DESKTOP_GUI`** | `wxPython`, `Qt/PySide`, `Tkinter`, `Electron`, `Tauri` | `UI_THREAD_BLOCK`, `DEAD_KEY`, `FOCUS_DESYNC`, `STATE_MUTATION_LEAK` | Socket Loopback despachando ações na UI thread |
| **3. `WEB_APP`** | `React`, `Vue`, `Svelte`, `Next`, `Vite` | `HYDRATION_ERROR`, `API_LATENCY_SPIKE`, `STATE_DESYNC`, `A11Y_TREE_MISMATCH` | WebSocket / HTTP Loopback com propagação de `trace_id` |
| **4. `BACKEND_API`** | `FastAPI`, `Django`, `Express`, `NestJS`, `Axum`, Go/Rust APIs | `SLOW_QUERY`, `UNHANDLED_ERROR`, `QUEUE_BACKPRESSURE`, `SECRET_LEAK_GUARD` | Endpoint administrativo local autenticado ou Streamable HTTP |
| **5. `CLI_SERVICE`** | Utilitários CLI, bibliotecas, pipelines e workers batch | `NON_ZERO_EXIT`, `SUBPROCESS_TIMEOUT`, `IO_BOTTLENECK`, `SCHEMA_DRIFT` | Stdio / Socket Local com captura estruturada |

---

## 4. Execução Supervisionada por Duplo Gatilho (10 Minutos + Tarefa)
1. Divida a implementação em 5 tarefas curtas (`<= 250` linhas por arquivo e cabeçalho `Role:`): (1) emissor fatiado, (2) repositório SQLite WAL, (3) `diagnostics_policy` + ponte IPC, (4) `mcp/telemetry_server/server.py` injetando `_ROOT_DIR` em `sys.path`, (5) integração em `docs/ARCHITECTURE.md` e `tools/dev.py check`.
2. A cada tarefa delegada ao subagente implementador, exija `send_message` ao concluir e agende `schedule(DurationSeconds=600, TimerCondition="<id_do_subagente>")`.
3. Finalize com revisão `spec-reviewer`, validação `telemetry_verify` e registro opcional via `telemetry_register_plugin`.

---
name: mcp-telemetry-architect
description: >-
  Metodologia completa para portar sistemas simples de telemetria (.jsonl, logs soltos, monolitos)
  para Servidores MCP integrados (SQLite WAL 5 tabelas + IPC bidirecional + 12 Tools/5 Resources/4 Prompts)
  ou criar Servidores MCP do zero via /grill-me em 6 eixos e Revisão Crítica de Duplo Gatilho.
---

# MCP Telemetry Architect & Dual-Trigger Reviewer

Transforma logs `.jsonl`/monolitos em um Servidor MCP completo de observabilidade e controle em tempo real, ou projeta um Servidor MCP do zero.

## 1. Fase 0 — Radiografia Automática (`telemetry_scan`)
Execute `telemetry_scan(project_dir="<caminho>")` (ou `suite-cli telemetry scan "<caminho>"`) antes da 1ª pergunta de `ask_question`, usando o perfil detectado, `.jsonl` legados e módulos `> 350` linhas para fundamentar cada opção `(Recommended)`.

## 2. Árvore `/grill-me` em 6 Eixos (1 Pergunta por Vez via `ask_question`)
1. **Escopo e Migração:** Importação de `.jsonl` com `telemetry_migrate_jsonl` + fatiamento de monolitos em módulos `<= 350` linhas com fachada fina.
2. **IPC Bidirecional Thread-Safe:** Transporte local (`127.0.0.1` Socket, WebSocket, UDP no tick ou Stdio) retornando delta correlacionado por `trace_id`.
3. **SQLite WAL (5 Tabelas + 4 Índices):** `telemetry_sessions`, `telemetry_events`, `telemetry_perf_samples`, `telemetry_bug_snapshots`, `telemetry_mcp_commands` com `PRAGMA foreign_keys=ON` e proteção de sessões com marcadores de bug.
4. **Diagnósticos (`diagnostics_policy.py`):** Seleção das regras puras conforme os 5 perfis abaixo.
5. **Catálogo MCP e Segurança:** Envelope `{ok, session_id, trace_id, summary, data, diagnostics, suggested_actions}`, sanitização de segredos e leitura `mode=ro` estrita.
6. **Spec e Duplo Gatilho:** Tríade `specs/NNNN-*` e despacho supervisionado.

## 3. Os 5 Perfis Universais de Software

| Perfil | Sinais Típicos | Diagnósticos Recomendados | Estratégia IPC |
| :--- | :--- | :--- | :--- |
| **1. `REALTIME_ENGINE`** | Jogos, motores 2D/3D, frame fixo | `FRAME_SPIKE`, `INPUT_DROP`, `STATE_DRIFT`, `RESOURCE_STALL` | Fila no início do tick via Socket/UDP Loopback |
| **2. `DESKTOP_GUI`** | `wxPython`, `Qt/PySide`, `Tkinter`, `Electron`, `Tauri` | `UI_THREAD_BLOCK`, `DEAD_KEY`, `FOCUS_DESYNC`, `STATE_MUTATION_LEAK` | Socket Loopback despachando na UI thread |
| **3. `WEB_APP`** | `React`, `Vue`, `Svelte`, `Next`, `Vite` | `HYDRATION_ERROR`, `API_LATENCY_SPIKE`, `STATE_DESYNC`, `A11Y_TREE_MISMATCH` | WebSocket / HTTP Loopback com `trace_id` |
| **4. `BACKEND_API`** | `FastAPI`, `Django`, `Express`, `NestJS`, `Axum`, Go/Rust | `SLOW_QUERY`, `UNHANDLED_ERROR`, `QUEUE_BACKPRESSURE`, `SECRET_LEAK_GUARD` | Endpoint admin local autenticado ou Streamable HTTP |
| **5. `CLI_SERVICE`** | CLIs, bibliotecas, pipelines e workers batch | `NON_ZERO_EXIT`, `SUBPROCESS_TIMEOUT`, `IO_BOTTLENECK`, `SCHEMA_DRIFT` | Stdio / Socket Local com captura estruturada |

## 4. Execução Supervisionada por Duplo Gatilho (10 Minutos + Tarefa)
1. Divida em 5 tarefas (`<= 350` linhas e `Role:`): (1) emissor fatiado, (2) repositório SQLite WAL, (3) `diagnostics_policy` + ponte IPC, (4) `mcp/telemetry_server/server.py` injetando `_ROOT_DIR` em `sys.path`, (5) `.agents/project.db` + `README.md` + `tools/dev.py check`.
2. Exija `send_message` ao concluir cada tarefa e agende `schedule(DurationSeconds=600, TimerCondition="<id_do_subagente>")`.
3. Finalize com `spec-reviewer`, `telemetry_verify` e registro opcional via `telemetry_register_plugin`.

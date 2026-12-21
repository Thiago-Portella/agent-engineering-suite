---
name: context-discovery
description: Descobre contexto estruturado em .agents/project.db via project_query, gera Pattern Matrix de módulos canônicos ou conduz exploração read-only focada sem banco/MVI via context-scout antes de planejar ou implementar.
---

# Context Discovery (SQLite-First)

Descobre convenções, decisões `**Decided**`, specs ativas, lacunas e padrões arquiteturais locais consultando `.agents/project.db` via `project_query`, mapeia implementações canônicas (**Pattern Matrix**) antes da criação de módulos novos e realiza exploração somente-leitura focada quando o repositório ainda não possui banco — delegando ao subagente read-only `context-scout`.

## Fluxo Operacional
1. **Invocar `context-scout`:** Chame `invoke_subagent(TypeName="context-scout", Role="Context Scout", Prompt=...)` pedindo para seguir [context-discovery-protocol.md](./context-discovery-protocol.md): priorizar consultas SQL somente-leitura (`project_query` / `bin/suite-cli project query`) sobre `.agents/project.db` (`project_meta`, `vision_items`, `specs`, `acceptance_criteria`, `decisions`, `modules`, `knowledge_notes`, `reachability_gaps`); quando não houver banco ou o escopo exigir causa raiz em código, conduzir exploração read-only focada; e, sempre que a entrega criar módulo novo, produzir a **Pattern Matrix** (`2–3` implementações canônicas com `caminho`, `papel` e `padrão a seguir`).
2. **Tratar Ausência de `.agents/project.db`:** Se retornar `source: none`, utilize o mapa de arquivos e a *Pattern Matrix* retornados e inicialize `.agents/project.db` + `.agents/project.sql` silenciosamente no `orchestrator` via MCP `project_init` (`context-setup`) ou migre legado com `project_migrate_legacy`.
3. **Carregar e Propagar:** Repasse os registros `Critical`/`High` (decisões `decided`, critérios ativos, módulos canônicos) e a *Pattern Matrix* explicitamente aos subagentes `task-manager`, `test-engineer` e `coder`. Se houver `ExternalScout Recommendation`, acione `external-scout`. Em conflito com um `**Decided**` ou regra do `closed-loop-engineering`, prevalece o `closed-loop-engineering`.

## Auditoria Forense Periódica em Leque (`audit_fanout.py`)
- **Workflow Multi-Domínio:** Para auditorias forenses periódicas somente-leitura entre fases/marcos (cross-phase, paridade entre irmãos, caches, streaming e foco UI), acione [audit_fanout.py](./scripts/audit_fanout.py) (`skills/context-discovery/scripts/audit_fanout.py`) via `run_workflow` particionando o repositório em paralelo.
- **Checklist Global & Modelo:** Informe `args["checklist"]` (string ou lista de invariantes globais injetada em toda partição) e use `model="inherit"` em auditorias forenses profundas multi-domínio (deixando `model="flash"` para inventários mecânicos), consolidando `findings`, `clean_partitions`, `failed_partitions` e `errors`.

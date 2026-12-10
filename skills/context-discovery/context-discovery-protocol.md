# Protocolo de Descoberta de Contexto (SQLite-First)

1. **Caminho Primário (`.agents/project.db`):** Se `.agents/project.db` existir na raiz do workspace, consulte as tabelas `project_meta`, `vision_items`, `specs`, `acceptance_criteria`, `decisions`, `modules`, `knowledge_notes` e `reachability_gaps` via `project_query` (`bin/suite-cli project query --sql "..."`) e retorne `source = "project_db"`.
2. **Reconstrução ou Dump Versionado (`.agents/project.sql`):** Se apenas `.agents/project.sql` existir, leia o dump somente-leitura, retorne `source = "project_sql"` e sinalize `project_init(rebuild_from_sql=true)` ao coordenador.
3. **Sem Banco Estruturado:** Retorne `source = "none"`, execute exploração read-only focada do código-fonte e produza a *Pattern Matrix*, sinalizando `project_init` / `context-setup` (ou `project_migrate_legacy` caso existam artefatos legados em `.agents/context/`).

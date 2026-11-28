# Protocolo de Descoberta de Contexto MVI

1. **Caminho Rápido (`.oac.json`):** Se `.oac.json` existir na raiz do workspace e `context.root` contiver `navigation.md`, retorne `source = "oac.json"` e `write_oac_json = false`.
2. **Cadeia de Descoberta (primeira pasta com `navigation.md` vence):**
   - `.agents/context/navigation.md` → `discovery:agents`
   - `context/navigation.md` → `discovery:context`
   - `.claude/context/navigation.md` → `discovery:claude`
   - `.opencode/context/navigation.md` → `discovery:opencode`
3. **Sem Contexto:** Retorne `source = "none"` e `write_oac_json = false`, sugerindo opcionalmente a skill `context-setup`.

---
name: external-research
description: Pesquisa e faz cache local (7 dias em .tmp/external-context/) da documentação oficial atualizada de bibliotecas e frameworks externos antes de codar contra suas APIs.
---

# External Research

Evita uso de APIs obsoletas delegando a pesquisa oficial e o cache local ao subagente `external-scout`.

## Fluxo Operacional
1. **Invocar `external-scout`:** Chame `invoke_subagent(TypeName="external-scout", Role="External Scout", Prompt=...)` informando pacote, tópico, versão alvo e caminho do workspace.
2. **Ler Cache Confirmado:** Leia os arquivos retornados em `.tmp/external-context/<pacote>/<topico>.md` via `read_file` e utilize exclusivamente as assinaturas verificadas.
3. **Higiene Git:** Garanta que `.tmp/` esteja listado no `.gitignore` do projeto.

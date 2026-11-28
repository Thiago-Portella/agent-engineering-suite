---
name: github-init
description: >-
  Prepara rapidamente projetos ainda não versionados para publicação segura no GitHub:
  auditoria de segredos, caminhos relativos para CI, .gitignore, LICENSE UTF-8, README.md,
  commit inicial e publicação via gh CLI.
---

# GitHub Init (`/github-init`)

Fluxo seguro e determinístico para transformar um projeto local em um repositório pronto para publicação no GitHub.

## Etapas de Execução
1. **Diagnóstico do Projeto e Stack:** Identifique linguagem, gerenciador de pacotes e se já existe `.git`.
2. **Auditoria de Segurança e Portabilidade:**
   - Varra `.env*`, `*.pem`, `*.key`, `credentials.json`, bancos locais (`*.db`, `*.sqlite`) e chaves hardcoded no código (criando `.env.example` limpo quando aplicável);
   - Substitua caminhos absolutos de máquina local em scripts de build/CI por caminhos relativos portáveis.
3. **`.gitignore` e `LICENSE` em UTF-8 Limpo:** Gere `.gitignore` completo para a stack e `LICENSE` (MIT por padrão, salvo escolha diversa), verificando ausência de caracteres corrompidos (*mojibake*).
4. **`README.md` Fiel ao Código Atual:** Documente descrição, tecnologias, pré-requisitos, instalação, execução e licença exclusivamente da edição presente no repositório.
5. **Commit Inicial e Publicação (`gh`):**
   - Inicialize `git init -b main`, confira `git status` para garantir zero segredos/artefatos pesados e crie o commit inicial;
   - Verifique `gh auth status` (incluindo escopo `workflow` caso existam arquivos em `.github/workflows/`) e publique com `gh repo create <nome> --private|--public --source=. --remote=origin --push`.

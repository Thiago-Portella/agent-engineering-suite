---
name: debugger
description: Depuração sistemática em 4 fases orientada a evidências para qualquer bug, falha de teste ou comportamento inesperado — proíbe chutes e exige causa raiz comprovada antes do patch.
---

# Systematic Debugger

> **Lei de Ferro:** Nenhuma correção de código pode ser escrita antes de comprovar a causa raiz na Fase 1.

## As 4 Fases Obrigatórias
1. **Investigação de Causa Raiz:** Leia mensagens/tracebacks completos, reproduza de forma determinística, inspecione `git diff` recente e rastreie o dado inválido até sua origem.
2. **Análise de Padrão:** Compare a implementação defeituosa linha a linha com um caso funcional equivalente do repositório.
3. **Hipótese Única e Experimento Mínimo:** Formule *"A causa raiz é X porque Y"* e valide com o menor teste possível; se falhar, descarte sem empilhar remendos.
4. **TDD + Dupla Reforma:** Escreva primeiro o teste que falha reproduzindo a causa raiz, aplique a correção cirúrgica, execute a suíte completa da stack e fortaleça o gate/teste de propriedade que impedirá toda a classe do defeito. Se 3 tentativas consecutivas falharem, pare e alinhe com o usuário.

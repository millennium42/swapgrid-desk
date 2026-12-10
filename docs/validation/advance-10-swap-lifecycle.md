# Avanço 10 — ciclo sintético de swap

**Data:** 2026-12-09  
**Escopo:** troca sintética local, ledger de serviço separado do ledger de energia, persistência SQLite e Control Room.

## Evidência automatizada

- `rtk python -m unittest discover -v` — 30 testes passaram. Os casos novos verificam atendimento exatamente no prazo, consumo do pack entregue, retorno distinto com energia explícita em quarentena, margem de energia inalterada, retry após reinício, invalidação de plano MPC, rejeições sem mutação parcial e compatibilidade com runs SQLite antigas.
- `rtk npm run lint` — passou.
- `rtk npm run build` — TypeScript e Vite passaram.
- `rtk git diff --check` — passou.
- O teste de integração usou `TestClient` com SQLite em `TemporaryDirectory`. No cursor 2 (`2026-01-01T17:30:00Z`), a reserva `swap-a` foi cumprida exatamente no prazo: versão 2 → 3, Pack A saiu, `return-swap-a` entrou com 1,50 kWh, e a reserva ativa foi removida. Importação, exportação, ledger de energia e margem permaneceram iguais antes/depois do evento.
- O receipt idempotente e o ledger de swap sobreviveram à recriação do app. O plano MPC anterior foi rejeitado como stale; o plano seguinte não recebeu reservas cumpridas nem o pack em quarentena. A tentativa de liberar o retorno pelo evento de disponibilidade foi rejeitada.
- Testes de família incompatível, energia entregue insuficiente, energia de retorno fora do limite, reserva ausente e prazo vencido retornaram erro sem alterar o snapshot. A troca continua válida com 24 packs porque substitui um pelo outro.

## Smoke de navegador, viewports e teclado

Executado no chat raiz em **2026-12-09**, com Vite em `127.0.0.1:5173`, FastAPI em `127.0.0.1:8000` e SQLite temporário. Os dois serviços foram encerrados e o banco temporário foi removido após o smoke. A tentativa de CUA deste chat filho não encontrou navegador; isso não bloqueou nem invalida o smoke concluído no chat raiz.

| Viewport | `scrollWidth` | `clientWidth` | Resultado |
| --- | ---: | ---: | --- |
| Desktop 1280×720 | 1265 px | 1265 px | Sem overflow horizontal ou elemento fora da largura |
| Mobile 360×800 | 345 px | 345 px | Sem overflow horizontal ou elemento fora da largura |

- No mobile, replay, gráfico, controles, estoque, reservas e ledger de swaps reorganizaram-se em coluna.
- Com o baseline no cursor 2 (`17:30Z`), Enter disparou `swap.fulfilled`: versão 2 → 3, Pack A foi removido, a reserva saiu da lista ativa e `return-swap-a` entrou com 1,50 kWh em quarentena/indisponível. Permaneceram 3 packs ativos e a margem ficou em R$ 0,13.
- O trace mostrou entrega e devolução. Após a ação, o foco foi para o painel `Swap ledger`, com outline visível de 3 px. A ação de teclado para marcar um pack como indisponível/disponível também manteve outline de foco visível de 3 px.
- Console do navegador sem errors ou warnings.
- A verificação visual e de foco foi feita manualmente no chat raiz; não há screenshot anexado ao repositório.

## Limite operacional

Retornos permanecem indisponíveis e fora do baseline e do MPC até um fluxo explícito de inspeção. Esta etapa não implementa inspeção/liberação, não usa hardware ou telemetria física e não calibra energia, capacidade ou margem.

Os serviços locais temporários desta tentativa foram encerrados e o diretório SQLite temporário foi removido.

# Avanço 37 — S07: indisponibilidade do modelo

**Base:** Stage36 a5d9153efb58bfc6b70f27c253e0f06d2d33a065.  
**Branch:** codex/advance-37-s07-model-failure.  
**Escopo:** queda de provedor/modelo com fallback determinístico. S07 permanece **PARCIAL**; outras variantes de dado não confiável ainda não estão cobertas.

## Lacuna e contrato

O avanço 28 já provava que a indisponibilidade retornava avaliações determinísticas identificadas, mas a rodada coordenada ainda podia chegar ao Decisor e produzir uma cotação, e as rotas de planejamento/passo não consultavam um HOLD persistente. Isso deixava o requisito §9/S07 sem autoridade server-side para a variante de queda do modelo.

Se Market, Serviço ou Saúde e Capacidade terminar com availability DETERMINISTIC e fallback_reason provider_unavailable, o contrato evaluation-round.v1 inclui safety_fallback validado com modo HOLD, effective_export_kw 0.0, reason_code MODEL_UNAVAILABLE e mensagem legível. A avaliação do Decisor termina em ABSTAIN / MODEL_UNAVAILABLE, sem candidato selecionado. Quotes emitidas antes da falha são invalidadas.

As rotas /plan, /decision e /step rejeitam novas ações enquanto o HOLD estiver ativo; uma mudança de snapshot não remove a trava. Somente uma rodada posterior completa com resultados LIVE ou PROVIDER_FALLBACK nos três papéis especialistas libera o estado. Um novo fallback determinístico, inclusive provider_disabled, mantém o HOLD. Razões diferentes de provider_unavailable não são reclassificadas como esta variante S07; respostas incompletas ou estruturalmente inválidas continuam no caminho retry/stale de S10.

## E2E e evidências

O runner [advance37-s07-model-failure.mjs](../../apps/web/e2e/advance37-s07-model-failure.mjs) iniciou UI e API reais em loopback, Edge 158.0.4370.61 e SQLite temporário. Os provedores foram desligados; uma substituição determinística local simulou provider_unavailable sem transporte HTTP ou chamada a modelo. Uma quote sintética emitida antes da falha foi invalidada.

- A UI mostrou HOLD em 0 kW e desabilitou avanço/replanejamento.
- Não ocorreram POSTs de plano, decisão ou passo depois do fallback.
- O contrato API bloqueou passo, quote e plano. Nenhuma linha de comando de passo ou ledger foi criada.
- O E2E conferiu versão/cursor inalterados, teclado com outline visível e ausência de overflow nos dois viewports.
- API, UI, banco temporário e listeners foram encerrados/removidos.

| Evidência | Viewport | SHA-256 |
|---|---:|---|
| [Screenshot desktop](advance-37-s07-model-failure-evidence/model-failure-desktop-1280x720.png) | 1280×720 | 94e1011a1a9547660619a84b54264f1e3af959a5fcebf3b670dd1178f536dc94 |
| [Screenshot mobile](advance-37-s07-model-failure-evidence/model-failure-mobile-360x800.png) | 360×800 | 63815d855b16b97c9ceec9806a8d49565c9735b94b19589a7bdecf9e42585cbe |
| [Recibo JSON](advance-37-s07-model-failure-evidence/evidence.json) | — | a82dc2f1cdcadaef2b7d0212104e90bde0ae09a2074692102ce0e5b00635586d |

O recibo contém estado anterior/posterior, motivo, exportação zero, estado da quote, contagem de passos, viewports, teclado, origens de rede e confirmação de remoção do banco. Os dados são sintéticos.

## Verificações

- rtk python -m unittest discover -v: 167 testes aprovados; 13 testes PostgreSQL ignorados.
- rtk npm --prefix apps/web test: 39 testes aprovados.
- rtk npm --prefix apps/web run lint: aprovado.
- rtk npm --prefix apps/web run build: aprovado.
- rtk npm --prefix apps/web run test:e2e:advance37: aprovado em Edge.
- rtk git diff --check: aprovado.

Os testes PostgreSQL foram ignorados porque SWAPGRID_TEST_DATABASE_URL não aponta para um banco descartável; nenhum banco PostgreSQL foi provisionado ou alterado. O E2E usou somente SQLite temporário, cuja remoção foi confirmada. Provedores/modelos reais, IA local, equipamentos, transações de despacho e deploy não foram usados.

## Limites

Este avanço fecha uma fatia local/sintética da variante de indisponibilidade do modelo. Não altera lógica financeira, despacho, otimização ou política dos provedores. O HOLD permanece até que uma avaliação atual conclua com respostas Live ou fallback de outro provedor, e é liberado de forma auditável. Telemetria vencida, fila inviável e resposta inválida de papel preservam seus contratos próprios.

# Avanço 33 — S07: telemetria sintética explicitamente vencida

**Base pública:** Stage32 `93e3e7a16e6f5dbe336bcb2ba930490208d1babc`.
**Branch:** `codex/advance-33-s07-stale-telemetry`.
**Classificação:** fatia local e sintética; S07 continua **PARCIAL** no inventário.

## Requisito → contrato → código

- **Requisito — §9/S07:** dado vencido, fila inviável ou queda do modelo exige exportação zero quando reserva/telemetria não for confiável e fallback explícito com motivo.
- **Contrato:** `telemetry.expired` é um evento sintético explícito de cenário/operador, sem idade, relógio de medição ou limiar inferido. O evento persistido usa a chave de idempotência da API, avança uma versão uma vez, registra trace e invalida candidatos, conjuntos e decisões emitidos no snapshot anterior.
- **Planejamento e commit:** telemetria marcada como vencida fornece limite efetivo de exportação de 0 kW ao preview da simulação e ao input MPC. O commit revalida a ação contra o mesmo limite efetivo. O limite configurado continua exposto separadamente. Reservas, validação de serviço e possibilidade de importação continuam ativas; a função objetivo do solver não foi alterada.
- **Código:** `simulation.py` aplica o bloqueio efetivo e invalida previews; `api.py` valida, persiste e despacha o evento, invalida registros antigos, expõe `telemetry_expired`, `effective_site_export_kw` e `fallback_reason`, e inclui modo/motivo no trace. `apps/web/src/api.ts` e `App.tsx` oferecem o controle por teclado, mostram o fallback e resumem o evento no trace.

## Teste → evidência

- `test_simulation.py`: preview anterior fica obsoleto; preview posterior exporta 0 kW e comita mantendo `service_feasible`; um preview forjado com exportação positiva é recusado pelo guard do commit.
- `test_api.py`: evento idempotente, persistido após reabrir a aplicação SQLite, avanço de versão, invalidação dos três tipos de registro antigo, rejeição da decisão anterior com ledger vazio, novo plano sem exportação e commit com a reserva atendida.
- Suíte Python completa, `rtk python -m unittest discover -q`: **157 passaram; 13 testes PostgreSQL foram ignorados** porque não havia `SWAPGRID_TEST_DATABASE_URL` apontando para banco descartável.
- Web: `rtk npm --prefix apps/web run test` — **39 passaram**; `run lint` — passou; `run build` — passou.
- E2E: `rtk npm --prefix apps/web run test:e2e:advance33` — passou no Microsoft Edge **158.0.4370.61**, usando UI real, API e SQLite temporários em loopback. Os opt-ins de providers ficaram desligados e o browser bloqueou origens fora de loopback; o recibo registra **0 chamadas a provider**.
- No E2E, o plano sintético anterior exportava 1 kW. O evento de expiração avançou o snapshot para v2 e invalidou aquele plano; o retry reutilizou o mesmo `command_id` e o trace contém uma ocorrência. A decisão antiga foi recusada como `stale_decision` sem ledger. O novo conjunto exportou 0 kW; a reserva existente permaneceu viável; o commit gravou 0 kW e `service_feasible: true` em v3.
- Tab/Enter acionou o evento e o commit. Ambos os controles tiveram foco visível com outline sólido de 3 px. Não houve overflow horizontal em 1280×720 nem 360×800, erros de página/console ou requisições do browser fora de loopback.
- `rtk git diff --check` passou. O JSON e os três screenshots foram gerados pelo E2E; os hashes SHA-256 conferem com os arquivos.

### Evidência do navegador

- [Recibo JSON com estados, viewports, foco e hashes](advance-33-s07-stale-telemetry-evidence/evidence.json)
- [Fallback desktop — 1280×720](advance-33-s07-stale-telemetry-evidence/telemetry-fallback-desktop-1280x720.png) — SHA-256 `da1d31c1788b973cfcf8338d00c7515e33b4896f1a19cc56e4c5c8fc9747ac37`
- [Fallback mobile — 360×800](advance-33-s07-stale-telemetry-evidence/telemetry-fallback-mobile-360x800.png) — SHA-256 `ed72fca246876726736b30b8cf7d2d72dff274740dc1494bfb46a59f555f8346`
- [Commit com exportação zero — 360×800](advance-33-s07-stale-telemetry-evidence/zero-export-commit-mobile-360x800.png) — SHA-256 `1d5d30ec9e79c31cddd090cc9d29ca9ae9ceaa8156d954b28efa9f7e1e5827d5`

## Limites

Esta fatia só representa a expiração como evento sintético explícito do operador. Não define idade aceitável, modela medição física ou acrescenta modelo de telemetria/baias. Fila inviável, queda/saída incompleta do modelo e as demais variantes de dado não confiável não foram reunidas em um fluxo completo; por isso S07 permanece PARCIAL. A tarifa de estresse usada para tornar observável o plano antigo também é sintética e não representa mercado real.

Não houve chamada real a provider, ação em equipamento, transação ou deploy. Não se declara CI: o repositório não contém workflow CI versionado. A integração PostgreSQL permanece sem execução neste ambiente por falta de banco descartável configurado.

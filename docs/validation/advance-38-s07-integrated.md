# Avanço 38 — S07: reprodução integrada das três contingências

**Base pública:** `99580242c51ac3319f423669ed5bf655f5d46af1` (avanço 37 publicado).
**Branch:** `codex/advance-38-s07-integration`.
**Classificação:** cobertura integrada local/sintética concluída; S07 permanece **PARCIAL**.

## Requisito e lacuna

A tabela §9 da especificação de produto enumera três cenários S07: dado vencido, fila inviável e queda do modelo. Ela define critérios de aceitação para o simulador; não é instrução para operar equipamento, executar transação ou publicar o serviço. Os avanços 33, 36 e 37 já cobriam cada caminho em E2Es separados, mas faltava um comando reproduzível que os executasse em série e verificasse em conjunto recibos, efeitos, capturas e limpeza.

O avanço 38 fecha essa lacuna de integração reutilizando os três runners em três fixtures independentes. Não combina condições incompatíveis no mesmo run e não altera regra financeira, física, HOLD ou roteamento.

## Contratos conferidos

| Caminho | Verificação da execução integrada |
|---|---|
| Telemetria marcada vencida | Evento sintético `telemetry.expired` aplicado na versão 2, com fallback `EXPORT_ZERO / telemetry_expired`; retry reaproveitou o mesmo comando; escolha antiga foi rejeitada como `stale_decision` sem ledger. A ação subsequente gravou HOLD com exportação efetiva e comprometida em 0 kW, versão 3, cursor 0 e uma linha de ledger com `service_feasible: true`. O dado continua sendo um evento explícito do operador; não foi criado limiar de idade nem alegada medição física. |
| Fila firme inviável | Plano com exportação 0 kW e Decisor em `ABSTAIN / ALL_CANDIDATES_INFEASIBLE`. Versão 1 e cursor 0 permaneceram iguais antes/depois; zero decision quotes, `POST /step`, comandos de passo e linhas de ledger. |
| Queda do modelo/provedor | Stub determinístico de `provider_unavailable` acionou `HOLD / MODEL_UNAVAILABLE`, exportação efetiva 0 kW e invalidação de uma quote anterior. Versão e cursor permaneceram em 0; nenhuma chamada de plano/decisão/passo depois do HOLD, nenhum comando de passo e ledger vazio. |

Saída inválida/incompleta de especialista continua no tratamento próprio de S10. O teste API `test_s07_non_unavailability_fallback_reason_does_not_latch_hold`, incluído na suíte Python aprovada, mantém `invalid_response` separado de `provider_unavailable`; este avanço não reclassifica falhas de schema como HOLD S07.

## Runner e evidência

O comando `rtk npm --prefix apps/web run test:e2e:advance38` executa os E2Es existentes serialmente no Microsoft Edge **158.0.4370.61**. Cada runner sobe UI e API temporárias em loopback e SQLite temporário, usa dados sintéticos e deixa provedores reais desligados. A indisponibilidade do modelo é injetada por stub determinístico local; não há modelo/IA local, equipamento, transação física ou deploy.

O recibo integrado valida os contratos acima, a origem loopback das requisições do navegador, ausência de erros de página/console, hashes SHA-256 dos três recibos individuais e sete screenshots, foco visível de 3 px com teclado e ausência de overflow horizontal em **1280×720** e **360×800**. Os três processos runners encerraram com código 0; todas as portas temporárias foram verificadas fechadas e os diretórios temporários de SQLite removidos.

### Evidências

| Cenário | Recibo individual | Capturas Edge |
|---|---|---|
| Telemetria | [JSON](advance-38-s07-integrated-evidence/stale-telemetry/evidence.json) — SHA-256 `314ab697e07a66a25d1b65f1e3e02c09327d88d8e50df54a857a16d7800ed5e9` | [1280×720 fallback](advance-38-s07-integrated-evidence/stale-telemetry/telemetry-fallback-desktop-1280x720.png); [360×800 fallback](advance-38-s07-integrated-evidence/stale-telemetry/telemetry-fallback-mobile-360x800.png); [360×800 commit zero](advance-38-s07-integrated-evidence/stale-telemetry/zero-export-commit-mobile-360x800.png) |
| Fila inviável | [JSON](advance-38-s07-integrated-evidence/infeasible-queue/evidence.json) — SHA-256 `ed404f28a4d83dcd77b6edfc65b58af0474b217e1c4f22c8ace356dab36b30c0` | [1280×720 ABSTAIN](advance-38-s07-integrated-evidence/infeasible-queue/infeasible-queue-desktop-1280x720.png); [360×800 ABSTAIN](advance-38-s07-integrated-evidence/infeasible-queue/infeasible-queue-mobile-360x800.png) |
| Queda do modelo | [JSON](advance-38-s07-integrated-evidence/model-failure/evidence.json) — SHA-256 `2b879aba1b3d6b332d045235dbd89830db82cc73986bba5737d5a7e81b094592` | [1280×720 HOLD](advance-38-s07-integrated-evidence/model-failure/model-failure-desktop-1280x720.png); [360×800 HOLD](advance-38-s07-integrated-evidence/model-failure/model-failure-mobile-360x800.png) |

[Recibo agregado com checks e hashes](advance-38-s07-integrated-evidence/evidence.json) — SHA-256 `00534e83c99a4a5419408f5d8c923663c4d82a5c4d64f857bf3ad4db2f02b0a3`.

## Validação

- `rtk npm --prefix apps/web run test:e2e:advance38`: aprovado; três E2Es no Edge e recibo agregado gerado.
- `rtk npm --prefix apps/web run test`: **39 aprovados**.
- `rtk npm --prefix apps/web run lint`: aprovado.
- `rtk npm --prefix apps/web run build`: TypeScript e Vite aprovados.
- `rtk python -m unittest discover -q`: **167 aprovados; 13 testes PostgreSQL ignorados** porque não havia `SWAPGRID_TEST_DATABASE_URL` apontando para banco descartável. A primeira execução completa teve uma falha não reproduzida no teste concorrente `test_concurrent_step_retry_is_idempotent_and_next_interval_can_commit`; a execução isolada passou e a suíte completa repetida passou sem alteração da lógica de API.
- `rtk git diff --check`: aprovado após atualizar e revisar o inventário.

## Limites

S07 continua **PARCIAL**. A telemetria vencida é marcada explicitamente em fixture sintética, não por idade ou sensor; a fila cobre uma reserva firme inviável específica; a queda usa somente o motivo `provider_unavailable` injetado. Não há evidência para outras variantes de dado não confiável, operação física ou resposta de provedor real. PostgreSQL não foi executado sem banco descartável. A cobertura deste avanço demonstra os três caminhos e sua composição reproduzível no ambiente local, não readiness de produção nem validação física.

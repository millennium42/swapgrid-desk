# Avanço 35 — S10: fail-safe integrado dos papéis

**Base:** `9e0ad19adab60b7c8bcc996b3f2977602d7ef564` (Stage34, `origin/main` no início do avanço)
**Branch:** `codex/advance-35-s10-role-fail-safe`
**Classificação:** cenário S10 completo no perfil sintético/local; sem chamada real de provedor, deploy ou operação física.

## Requisito → contrato → código → teste

| Requisito | Contrato aplicado | Código e teste |
|---|---|---|
| §9/S10: uma resposta especialista ausente ou incompleta deve seguir um caminho seguro e visível, sem avaliação ou evidência inventada. | O resultado do papel só vira brief persistido depois de validar o modelo estrito, a versão do snapshot, o hash da entrada e a allowlist de evidências. Resposta inválida fica sem brief e com `retry`/`invalid_response`; a ocorrência é registrada em `evaluation.role.retry`. | `api.py` valida cada resultado antes de salvar o checkpoint. `test_evaluation_round_rejects_missing_and_incomplete_outputs_for_all_roles` injeta ausência e campo obrigatório faltante nos quatro papéis e confirma o retry, o evento, a retomada e o checkpoint válido posterior. |
| Divergência de hash/snapshot e evidência fora da allowlist devem ser rejeitadas. | Hash ou snapshot divergente em especialista resulta em `retry`; divergência explícita no papel Decisor resulta em `stale`/`snapshot_changed`. Evidência fora da allowlist resulta em `retry`. Nenhum desses resultados recebe brief. | `test_evaluation_round_rejects_hash_snapshot_and_evidence_mismatches_for_all_roles` exercita as três falhas nos quatro papéis. A verificação de divergência do Decisor só classifica como obsoleto quando há versão inteira ou hash SHA-256 completo; resposta incompleta continua `retry`. |
| Decisão/quote não podem decorrer de uma resposta inválida. | O Decisor só é executado quando Market, Serviço e Saúde têm checkpoints `completed`. Se um deles falhar, Decisor fica `pending` e é omitido de `pending_roles` até estar liberado. O estado do run, ledger, candidatos e cotações não muda nessa tentativa. | O gate está no loop de `post_evaluation_round` em `api.py`. Os testes conferem ausência de `plan.set_created`, candidatos e `decision_quotes`; após o retry corrigido, o Decisor pode concluir e registrar o plano/cotação válidos. Nenhum fluxo faz commit do run. |
| Preservar ABSTAIN/UNAVAILABLE/RETRY e exibir estado compreensível. | Um `ABSTAIN` válido continua sendo uma avaliação explicitamente abstida; indisponibilidade do provedor continua associada à razão de indisponibilidade e ao retry da rodada; resultados estruturalmente inválidos não são apresentados como `LIVE` ou `OK`. Decisor bloqueado permanece `pending`. | Os contratos e testes existentes de roteamento/abstenção permanecem em vigor. `EvaluationRoundPanel.tsx` mostra o status e motivo do retry, enquanto o Decisor bloqueado informa que aguarda checkpoint. O E2E cobre estado visível na interface. |
| S10: manter o caminho de falha do solver. | Stage34 limita cada solve a 2 s e rejeita timeout, não ótimo e vetor incompleto, registrando status e duração; o estado de falha não salva candidato/quote. | A fatia do solver e sua evidência foram preservadas em [advance 34](advance-34-s10-solver-budget.md). Este avanço não alterou `mpc.py`, o modelo físico ou regras financeiras. |

## E2E de browser e evidência

O harness [advance35-s10-role-fail-safe.mjs](../../apps/web/e2e/advance35-s10-role-fail-safe.mjs) executou Edge `158.0.4370.61` contra UI e API temporárias em loopback, com SQLite temporário e todos os providers desligados. As respostas foram stubs determinísticos no processo da API; o browser não fez requisições fora de `127.0.0.1`.

O fluxo visível começou com os quatro papéis sem resposta: Market, Serviço e Saúde ficaram em `retry/invalid_response`; Decisor permaneceu `pending`. A UI permitiu retomar por teclado. Após retirar a injeção, a rodada completou e somente então registrou `plan.set_created` e a cotação de preview válida. O ledger permaneceu vazio.

Além do fluxo visível, o harness executou **20 combinações**: quatro papéis × resposta ausente, incompleta, hash divergente, snapshot divergente e evidência inválida. Em cada tentativa, leu novamente o checkpoint persistido, comparou o run antes/depois e consultou o SQLite. Nas tentativas inválidas: nenhum brief do papel inválido foi salvo; não houve `candidate_set`, candidato, `decision_quote` ou linha de ledger; as respostas registraram retry/stale conforme o contrato. Houve **0 chamadas a provedores**. Os dois serviços temporários encerraram e as portas fecharam.

| Viewport | Resultado observado | Captura |
|---|---|---|
| 1280×720 | Sem overflow horizontal; foco de teclado visível, outline sólido de 3 px no controle “Resume pending roles”. | [incomplete-roles-desktop-1280x720.png](advance-35-s10-role-fail-safe-evidence/incomplete-roles-desktop-1280x720.png) — SHA-256 `28ed5c88c57a7256aa0aa366aac6d6242eac05aef6b5741bd45206ab8c732c2a` |
| 360×800 | Sem overflow horizontal; foco de teclado visível, outline sólido de 3 px no mesmo controle. | [incomplete-roles-mobile-360x800.png](advance-35-s10-role-fail-safe-evidence/incomplete-roles-mobile-360x800.png) — SHA-256 `bd50cc2c9d684bb8b83fd48baedf592d18820f0d8938ced872e7095d5e9bb054` |

O JSON com os 20 casos, estados persistidos, eventos, contagens SQLite, origem das requisições, foco, viewports, hashes das capturas e portas/processos está em [evidence.json](advance-35-s10-role-fail-safe-evidence/evidence.json).

## Validações

- Python: **164 testes; 13 ignorados** por dependerem de `SWAPGRID_TEST_DATABASE_URL` PostgreSQL descartável; os demais passaram.
- Web: **39 testes passaram**.
- `npm run lint`: passou.
- `npm run build`: passou.
- `npm run test:e2e:advance35`: passou no Edge; 20 combinações de falha, retomada após correção e inspeção nos dois viewports.
- Regressões da retomada de papéis e do retry do Decisor: passaram com o novo estado `pending` e evento auditável `evaluation.role.retry`.

## Limites e decisão do inventário

O E2E usa handlers sintéticos e testa o contrato/persistência da API, não respostas de serviços de IA reais. Não houve medição de p50/p95, chamada com credenciais, deploy, transação de negócio, comando em equipamento ou commit do ledger. Os limites de desempenho permanecem na linha separada de benchmark de §9; S10 está completo quanto ao cenário funcional local e seus caminhos seguros, sem alegação de prontidão live/física. O inventário foi atualizado para **9 completos, 34 parciais e 2 faltantes**.

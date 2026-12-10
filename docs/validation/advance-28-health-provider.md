# Advance 28 — Health & Capacity provider role

**Date:** 2026-12-10  
**Branch:** `codex/advance-28-health-provider`  
**Base commit SHA:** `02c8a2ca7073a04698f72933a8eff332d23ace41`

## Requisito → código → teste → evidência

| Requisito | Código | Teste e evidência executados |
|---|---|---|
| §6 — Mercado, Serviço e Saúde e Capacidade leem fatos do mesmo snapshot imutável; saídas versionadas, fechadas e ligadas a evidências. | `api.py`: `evaluate_health_capacity_role`, `HEALTH_CAPACITY_SPECIALIST_VERSION`, `_validated_health_capacity_specialist` e o schema dinâmico de allowlists. O novo `health-capacity-specialist.v1` recebe apenas fatos sintéticos calculados pelo servidor, versão/hash do snapshot e riscos/evidências permitidos. IDs e enums desconhecidos, hashes/versões divergentes e citações de risco sem evidência compatível são rejeitados. | Os testes abaixo exercitam sucesso, hash, versão e evidência desconhecida. [Chamadas do transporte fake](advance-28-e2e/provider-calls.jsonl) registram o mesmo hash e versão nas tentativas Groq/Cloudflare de Saúde. |
| §6 — Saúde e Capacidade é um terceiro especialista via `ProviderRouter`, read-only e opt-in explícito desligado por padrão; conservar o endpoint e contrato H&C do avanço 14. | `api.py`: a rodada coordenada registra Saúde como papel via `ProviderRouter`, mas exige `GROQ_ADVISOR_ENABLED=true` antes de qualquer roteamento. Sem a configuração, aplica o adaptador das regras determinísticas já existentes em `_build_health_capacity_assessment`; o endpoint `health-capacity-assessment.v1` e o builder original permanecem. O prompt e o contrato não permitem criar IDs, mudar limites/quarentena/ledger, diagnosticar equipamento, despachar, usar ferramentas ou acionar o Decisor. | `test_health_capacity_specialist_requires_opt_in_and_stays_read_only` omite a flag e prova zero chamadas; `test_health_capacity_specialist_uses_stubbed_provider_without_mutating_run` valida resposta LIVE e estado do run inalterado; `test_health_capacity_specialist_accepts_allowlisted_abstention` valida `ABSTAIN` com listas vazias. |
| Falha, timeout ou resposta inválida devem produzir fallback honesto. | `api.py`: erros do roteador e validação que falha usam a avaliação determinística existente; a resposta identifica `DETERMINISTIC` e o motivo. Se outro provedor válido responde após falha, identifica `PROVIDER_FALLBACK` e o provedor/modelo efetivamente usados. | `test_health_capacity_specialist_failures_hash_and_unknown_evidence_fall_back_read_only` cobre timeout, 429, hash incorreto, versão incorreta e ID de evidência desconhecido; [recibo E2E](advance-28-e2e/browser-evidence.json) registra rótulos e estados. |
| §11.4 R01 — Groq 429 após Mercado e Serviço, preservar trabalho concluído, retentar somente o papel pendente com mesmos inputs/versão e um único commit de simulação. | Harness de transporte fake reaproveitado: [servidor local](../../scripts/provider_continuity_e2e_server.py), [E2E](../../apps/web/e2e/advance27-provider-continuity.mjs). | E2E em Edge 158.0.4370.61: Mercado e Serviço concluem no Groq; Groq recebe 429 em Saúde pendente; Cloudflare conclui somente Saúde. Hash e versão permanecem iguais entre tentativas. A rodada não muda ledger/trace; o fluxo posterior faz um POST de passo, gera um evento `step.committed` e avança cursor/versão uma vez. Nenhuma chamada externa do browser. |
| §11.4 R02/R03 — descartar resposta tardia, honrar limites/cotas, manter estado e replay. | Lógica de timeout, fencing e quota do roteador e rodada existentes; este avanço inclui o novo papel nos mesmos caminhos. | E2E verifica resposta tardia rejeitada, serviço por Cloudflare e decisão/trace preservados; quota da sessão produz `live_quota_exhausted`; execução posterior termina em `DETERMINISTIC/provider_unavailable` após circuit/falhas dos provedores; snapshot/trace ficam iguais e `/replay/` toca o replay. O reporte identifica quais provedores foram chamados e quais foram ignorados por circuito aberto. |
| §11.4 R10 — schema ou evidência inválida não vira parecer live. | Validator específico do especialista, enums fechados, allowlist de evidência e validação dos recibos de disponibilidade. | Os testes negativos acima e asserções do E2E. Não se atribui provedor/modelo ao resultado determinístico. |
| Estados visíveis e uso por teclado em desktop/mobile. | `apps/web/src/EvaluationRoundPanel.tsx`, tipos em `apps/web/src/types.ts`; painel H&C avulso continua marcado local determinístico. | E2E verifica rótulos `LIVE`, `PROVIDER FALLBACK`, `DETERMINISTIC`, foco por teclado com outline visível e ativação por Tab/Enter. Sem overflow horizontal em 1280×720 e 360×800. Capturas: [desktop](advance-28-e2e/desktop-1280x720.png), [resultado mobile](advance-28-e2e/mobile-360x800.png), [foco mobile](advance-28-e2e/mobile-keyboard-focus-360x800.png). |

## Testes executados

| Comando | Resultado |
|---|---|
| `rtk proxy python -m unittest discover -v` | 148 passaram; 13 testes de integração PostgreSQL ignorados porque `SWAPGRID_TEST_DATABASE_URL` não aponta para um banco descartável. |
| `rtk npm --prefix apps/web run test` | 39 passaram. |
| `rtk npm --prefix apps/web run build` | OK. |
| `rtk npm --prefix apps/web run lint` | OK. |
| `rtk proxy python -m py_compile api.py test_api.py scripts/provider_continuity_e2e_server.py` | OK. |
| `rtk proxy node --check apps/web/e2e/advance27-provider-continuity.mjs` | OK. |
| `rtk proxy python scripts/provider_continuity_e2e_server.py` + `rtk npm --prefix apps/web run test:e2e:advance28` | OK; Edge 158.0.4370.61, SQLite local, transporte fake em processo; sem chamadas a provedores ou destinos externos. |
| `rtk git diff --check` | OK. |

O servidor temporário escutou apenas em `127.0.0.1:4191`; foi encerrado depois do E2E e `netstat` confirmou `listeners=0`. As chaves do harness são placeholders sem validade. Nenhuma chave real foi usada.

## Evidências

- [Resumo estruturado dos casos, foco, erros e viewports](advance-28-e2e/browser-evidence.json)
- [Eventos do transporte de provedor fake](advance-28-e2e/provider-calls.jsonl)
- [Captura desktop 1280×720](advance-28-e2e/desktop-1280x720.png)
- [Captura mobile do resultado 360×800](advance-28-e2e/mobile-360x800.png)
- [Captura mobile de foco por teclado 360×800](advance-28-e2e/mobile-keyboard-focus-360x800.png)
- [Fallback determinístico desktop](advance-28-e2e/deterministic-fallback-1280x720.png)
- [Fallback determinístico mobile](advance-28-e2e/deterministic-fallback-360x800.png)
- [Replay mobile](advance-28-e2e/replay-360x800.png)

## Limites e estado pendente

O transporte de provedor foi simulado in-process. Isso não comprova autenticação, latência, custos, elegibilidade, conteúdo ou disponibilidade de um provedor live; a validação live continua pendente. Os fatos analisados são sintéticos e calculados pelo servidor. Não há telemetria física, diagnóstico de bateria/equipamento, decisão operacional ou controle de dispositivos. Não houve inferência local, dispositivo, deploy, publicação, alteração de licença ou uso de chave real. Deploy público, validação live e decisão de licença continuam pendentes.

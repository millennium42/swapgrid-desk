# Avanço 26 — replay gravado a partir de execução

Data da verificação: 2026-12-10. Base: `origin/main` em `26eb4ae08311332e84839f6f2929756de4a14af9`. Branch: `codex/advance-26-recorded-replay`.

## Resultado e classificação

Foi registrada uma execução completa de 96 passos usando o simulador FastAPI local, a rota real de criação de run e os POSTs idempotentes de passo. O processo usou SQLite temporário isolado, executou a política determinística e foi encerrado depois da captura. O run persistido foi `07561946-0291-4c0a-93ae-d74f460bb014`, criado em `2026-12-10T21:55:28.410610+00:00`, com cenário `appendix-a` versão `2.0` e commit de origem `26eb4ae08311332e84839f6f2929756de4a14af9`.

O resultado observado pelo relatório final do próprio API contém 96 entradas de ledger, 97 snapshots (inicial + 96 commits) e 97 eventos de trace. Os totais da execução sintética foram 0,99 kWh exportados, 0 kWh importados e R$ 0,132 de margem. São valores de uma simulação com tarifas e estados sintéticos; não são medidas, tarifa real, validação física ou resultado operacional.

O artefato público é `apps/web/public/replay/recorded.v1.json`; sua fonte, capturada das respostas HTTP reais, é `apps/web/public/replay/recorded-source.v1.json`. A página está em `apps/web/public/replay/index.html`. A página reserva o rótulo **RECORDED REPLAY** para essa execução. A fixture antiga continua em `fixture.html` e `fixture.v1.json`, rotulada **ILLUSTRATIVE FIXTURE · NOT A RECORDED RUN**.

Nenhum provedor ou modelo foi chamado. Nenhuma chave foi lida ou enviada. Os insumos, tarifas, valores, trace e ledger são sintéticos. Nenhuma rede, bateria ou dispositivo foi controlado. O playback consulta apenas o JSON estático e não precisa de FastAPI ou banco.

| Requisito | Artefato | Comando/evidência | Resultado |
|---|---|---|---|
| §11.1 — perfil REPLAY: execução real previamente registrada, baixável e versionada | `recorded.v1.json`, `recorded-source.v1.json` | `rtk python scripts/recorded_replay.py capture` | **Passou localmente:** 96 passos do API, política determinística, SQLite temporário e source capture gravado. O artefato versionado foi gerado da captura; não houve deploy/Pages. |
| §11.1 — replay permanente sem backend e separado do uso live | `/replay/`, `replay.js`, `fixture.html` | `rtk python scripts/tasks.py replay --port 4288`; Edge E2E com API ausente | **Passou localmente:** player, downloads, hashes e playback usaram somente arquivos estáticos; pedidos `/v1`, `/healthz` e `/readyz`: zero. Publicação em URL pública continua pendente. |
| §11.3 — sequência persistida de snapshots, recibos, trace e ledger | Source capture e payload do artefato | `rtk python scripts/recorded_replay.py verify`; `rtk python -m unittest -v test_recorded_replay` | **Passou:** versões/cursor 0–96, recibos aplicados 1–96, trace 1–97, ledger 96; cada ledger entry confere com recibo, snapshots e relatório final. |
| §11.3 — rótulos RECORDED REPLAY, DETERMINISTIC e LIVE sem ambiguidade | `index.html`, payload `labels` e `provenance` | Testes Node, inspeção Edge e verificador Python | **Passou para este artefato:** RECORDED REPLAY + simulação com entradas sintéticas; flags de provedor/modelo, tarifa real, dispositivo e backend são `false`. Não há chamada live nesta gravação. |
| Integridade — adulteração, ordenação, estados vazios e falhas de carregamento | `scripts/recorded_replay.py`, `replay.js`, testes API/UI | `rtk python -m unittest -v test_recorded_replay`; `rtk npm run test`; Edge E2E | **Passou:** hash de envelope e hashes de componentes conferidos; payload alterado, snapshots fora de ordem, conteúdo vazio e resposta 404 não exibem linhas. Regeneração a partir da source capture reproduz o envelope byte a byte. |
| §11.4 R03 — replay acessível durante indisponibilidade de provedores | Página/artefato estático | Edge E2E isolado do API | **Parcial:** foi provado que o replay abre sem backend; o ensaio de três provedores indisponíveis, limites do serviço e fallback determinístico de R03 não foi repetido neste avanço. |
| §11.4 R08/R12 — host público frio e acesso independente | Página local, downloads e evidência do browser | Edge E2E em loopback, sem login nem chave no cliente | **Parcial:** playback estático local passou; URL pública, host frio, outra rede e visitante externo continuam sem verificação. |
| Continuidade — documentar geração, reprodução e teste | `README.md`, `scripts/recorded_replay.py`, `scripts/tasks.py` | `rtk python scripts/recorded_replay.py capture`, `generate`, `verify`; `rtk python scripts/tasks.py replay` | **Passou localmente.** O projeto continua sem Makefile; a entrada Windows documentada usa `scripts/tasks.ps1` e a lógica compartilhada em `scripts/tasks.py`. |

## Integridade e proveniência

- SHA-256 do payload de `recorded.v1.json`: `b9032dbf14ef5f437a7c285431a353231e6da6588ce998d651a3d89f5d20783f`.
- SHA-256 do source capture: `2db4b6a4c1068632bd3afc018ecbe2e4ce1631f8fc48688f0f46f145a77c0279`.
- SHA-256 dos snapshots: `0195541de006fc03bf6f53aad28d37e1b67d12feef804d0d39a293bd975153cf`.
- SHA-256 do trace: `7c87e41d06c534db757f3de952cbf3f2234c58ce3a06fbd2903ee65b18fd2da0`.
- SHA-256 do ledger: `4db240e9ec54a4ed08020c5ea858b337eb538f4039d0f7f427bcc8198ffc2483`.
- SHA-256 dos recibos: `4dd2a554a56a283f92b2e49a23de6d393c0c659b3e75666bf03714e36c14c51f`.
- Busca de nomes de campos de credenciais e padrões de e-mail nos dois JSONs públicos: sem correspondências. A source capture contém somente o run anônimo e dados sintéticos; não contém cookie, identificador de sessão, segredo ou chave.

Para regenerar exatamente o artefato versionado a partir da fonte capturada:

```powershell
rtk python scripts/recorded_replay.py generate --source apps/web/public/replay/recorded-source.v1.json --output apps/web/public/replay/recorded.v1.json
rtk python scripts/recorded_replay.py verify
```

Para gravar um novo run local e substituí-lo por outra gravação sintética:

```powershell
rtk python scripts/recorded_replay.py capture
rtk python scripts/recorded_replay.py verify
```

`capture` levanta uma API de loopback com variáveis de provedor removidas do ambiente do subprocesso, `MODEL_ROUTE=deterministic`, chamadas de provedores desabilitadas e SQLite sob diretório temporário. O processo aplica 96 passos e encerra o próprio servidor; nenhuma inferência ou chamada externa é feita. Um novo capture gera run ID, horário, source hash e artifact hash próprios.

## Checks executados

- `rtk python scripts/recorded_replay.py capture` — passou; run completo, 96 recibos persistidos e snapshots/trace/report lidos do API.
- `rtk python scripts/recorded_replay.py verify` — passou: hash e sequência da source capture, hashes de componentes, hash do payload e igualdade com a geração determinística.
- `rtk python -m unittest discover -v` — 144 testes descobertos; 131 passaram e 13 testes PostgreSQL foram ignorados por falta de DSN nessa execução.
- `rtk python -m unittest -v test_postgres_integration` contra PostgreSQL 17 local temporário, usando a imagem digestada declarada em `compose.yaml` — 13/13 passaram. O container não tinha volume e foi removido após o teste.
- `rtk npm run test` — 39/39 passaram.
- `rtk npm run lint` — passou.
- `rtk npm run build` — passou com Vite 8.4.2.
- `rtk npm run test:e2e:advance26` — passou no Microsoft Edge 158.0.4370.61; página estática servida em loopback sem FastAPI. Viewports 1280×720 e 360×800, Tab/Enter, foco visível no link de salto e botão próximo, seek, Play/Pause/Reset, fixture separada, tamper/empty/404 e ausência de overflow foram conferidos.

Capturas finais: [desktop 1280×720](advance-26-e2e/desktop-1280x720.png), [mobile 360×800](advance-26-e2e/mobile-360x800.png); observações do browser: [browser-evidence.json](advance-26-e2e/browser-evidence.json). Navegação normal não teve erros de console/página, falhas de requisição ou pedidos de backend. O 404 do caso de teste de arquivo ausente foi injetado intencionalmente e aparece separado como resposta/erro esperado; o caminho normal registra `browser_console_errors: []`.

Nota de harness: a primeira tentativa de E2E usou a porta 4190, bloqueada pela lista de portas reservadas do Undici/Fetch; o `fetch` falhou com `bad port` antes de alcançar o servidor estático. Essa falha foi do harness, não da aplicação. O servidor da tentativa foi parado, 4288 foi confirmada livre e a repetição final passou nos dois viewports. O servidor estático e o container PostgreSQL temporário foram encerrados ao final.

## Gates ainda abertos

- **Hospedagem pública do replay:** publicar em GitHub Pages ou outro host estático e conferir URL como visitante continua pendente de decisão do proprietário. Este avanço só alterou e testou os arquivos no checkout local; nenhum deploy ou workflow de Pages foi criado.
- **Validação de chamada live a provedor/modelo:** continua pendente de decisão explícita do proprietário. Nenhuma chave foi usada e nenhum provedor foi chamado neste avanço.
- **Licença do repositório e de terceiros:** escolha continua pendente de decisão do proprietário; nenhuma licença foi adicionada.
- **R08/R12 públicos:** cold start do host, URL da banca, acesso de outra rede e verificação de links externos permanecem pendentes até existir endpoint publicado autorizado.
- **Continuidade live completa:** R01/R02 e o cenário integral de R03 não foram repetidos aqui. O playback local e estático complementa os testes live; não os substitui.

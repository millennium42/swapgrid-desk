# Advance 12 — Mercado advisor

## Protocol and limits

The read-only `POST /v1/runs/{run_id}/market-assessment` endpoint sends one server-built snapshot to the optional Groq adapter. Its `market-assessment.v1` Pydantic contract includes `snapshot_version`, a SHA-256 `input_hash`, `OK` / `DEGRADED` / `ABSTAIN`, a short qualitative summary, enumerated risk codes, and evidence references. The payload contains only the current synthetic tariff facts, replay cursor, profile version, and backend-created evidence IDs with an allowlist. It omits pack identifiers, run identifiers, the ledger, future prices, arbitrary user text, and dispatch actions.

The server validates strict JSON/Pydantic shape, contract version, snapshot version, input hash, summary, risk codes, and evidence allowlist. It rereads the snapshot after the provider response; drift is rejected. A summary containing digits, spelled-out numbers, currency tokens, power units, or evidence-ID syntax is rejected. The endpoint does not write to the run, ledger, or trace. It has no tools, fallback model, retry, persistence, price generation, kW selection, or dispatch authority.

The adapter is disabled by default. It reaches `urlopen` only when both `GROQ_ADVISOR_ENABLED=true` and `GROQ_API_KEY` are present; without opt-in, it returns `UNAVAILABLE` / `ABSTAIN` with `provider_disabled` and makes no provider request. After opt-in and an explicit UI click, only current synthetic tariff facts plus snapshot/hash and allowlisted-evidence metadata are sent. The request can consume quota or incur charges depending on the account tier; the project account tier was not checked, so the call must be treated as potentially billable. Groq's current [model page](https://console.groq.com/docs/model/openai/gpt-oss-20b) lists token pricing, and the [Billing FAQ](https://console.groq.com/docs/billing-faqs) describes pay-as-you-go billing for the Developer tier. The adapter uses Groq Chat Completions with strict JSON Schema and `openai/gpt-oss-20b`, an 8-second socket timeout, and a 384-token completion limit. The provider key is read only by the API process; the UI does not receive it. A live provider call was not made.

## Verification

- `python -m unittest discover -v`: 40 tests passed, including the provider-disabled regression test with a dummy key and a patched client that must not be called.
- `npm test`: 4 component tests passed, including the cost/opt-in notice. `npm run lint` and `npm run build` passed.
- Provider tests inject a stub. Cases cover valid allowlisted evidence, malformed JSON, invented evidence, contract/snapshot version mismatch, hash mismatch, generated numeric/power summaries, missing secret, and unavailable response without run/ledger/trace mutation. The opt-in regression test uses only `dummy-test-key`, leaves `GROQ_ADVISOR_ENABLED` absent, checks `provider_disabled`, and asserts the patched `urlopen` client is not called.
- No new runtime dependency or test framework was added.

## Local browser observation

- Local UI/API used loopback and a temporary SQLite database; provider access was not enabled, and no live provider call was made. The UI now states that calls are disabled by default and can use quota or incur charges after API opt-in.
- Desktop inspection used an Edge screenshot of 1036×682 with the advisor card and unavailable status visible. The action was keyboard reachable, showed the existing gold focus outline, and Enter requested the assessment.
- Mobile inspection used Edge device emulation set to 360×800. The advisor, status, and action fit within the visible content width; no horizontal clipping was apparent. Tab navigation reached the action with a visible gold focus outline; Enter repeated the request and left the result `UNAVAILABLE` / `ABSTAIN`.
- After adding the cost notice, the mobile Edge console measured `innerWidth=360`, `documentElement.clientWidth=360`, `scrollWidth=360`, notice `clientWidth/scrollWidth=302/302`, panel right edge 347, and button right edge 331 (CSS px). The complete warning was present in the accessibility tree. The device preview was scaled inside the desktop DevTools window; these measurements are from the emulated CSS viewport.
- The desktop screenshot records the Edge window at 1036×682; desktop DOM width was not measured. No screen-reader user test is claimed.

The UI checks cover the local synthetic interface only. They do not establish provider behavior, assistive-technology user testing, market profitability, hardware behavior, or deployment readiness.

## Reproduction

From the repository root:

```powershell
python -m unittest discover -v
```

From `apps/web`:

```powershell
npm test
npm run lint
npm run build
```

To inspect the UI locally, start the API and Vite using the existing README instructions. Leave `GROQ_ADVISOR_ENABLED` unset or false to reproduce the disabled state; adding the opt-in and clicking the action can consume quota or be billable depending on the provider account tier. Do not infer provider connectivity or account pricing from this local run.

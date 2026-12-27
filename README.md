# Memecoin Dual-Model Paper Research Desk

**Simulation only.** $100 virtual funds per model. No wallet connection, no signing,
no real orders, no buy/sell alerts, no profit claims. The "$100 → $1,101" story in
the source doc is an unverified anecdote, not a typical or guaranteed outcome.
Memecoins can lose most or all of their value. Educational, not financial advice.

## One-command launch
```bash
cd ~/workspace/memecoin-research-desk && python3 dashboard.py
# open http://127.0.0.1:8765
```
Headless replay + report:
```bash
python3 desk.py        # writes output/report.json and output/log.jsonl
python3 -m unittest discover -s tests -v
```

## How it works
- **Astra analyst** and **Grok reviewer** assess the same timestamped snapshot
  independently. Without API keys both run as clearly-labeled **MOCK** adapters
  (Grok mock uses a more skeptical lens, so disagreements show in the log).
  Optional real APIs: set `XAI_API_KEY` (Grok) and/or `ASTRA_API_KEY`+`ASTRA_API_URL`
  in your environment — keys are read from env only, never stored or logged.
- **Score** is a descriptive 0–100 evidence rubric (liquidity, volume/liquidity,
  holders, concentration, mint/freeze authority). It is **not** a calibrated
  probability of profit.
- **Paper simulator** is separate from model decisions, with a **separate $100
  ledger per model** (profits are never double-counted), hypothetical 0.25% fees
  and liquidity-based slippage, stale/invalid snapshot rejection, and end-of-replay
  hypothetical liquidation.
- **Data**: `data/fixtures.json` — fictional SIM tokens invented for offline testing,
  not real market data. Replace with your own recorded snapshots (same schema) to
  replay real observations; keep source + timestamp on every row.

## Files
- `desk.py` — adapters, rubric, paper ledgers, replay engine, CLI
- `dashboard.py` — local stdlib dashboard (127.0.0.1:8765, `/report.json` for JSON)
- `data/fixtures.json` — offline replay fixtures
- `tests/test_desk.py` — automated tests
- `output/` — generated report + research log (simulation-labeled)

## Limitations
Mock scores are a fixed rubric, not intelligence. Fixture results prove the plumbing,
not any strategy. Nothing here predicts returns; verify any real data source's
freshness and completeness before trusting a replay.

## Live Read-Only side (added Dec 26, 2026)
Dashboard now has two tabs: **Paper** and **Live Read-Only**.
- `live.py` reads PUBLIC data only: Solana public RPC (`getBalance`,
  `getTokenAccountsByOwner` — hard allowlist, write methods blocked in code)
  and DexScreener public market data (source+timestamp stamped; unknown
  holders/authority flagged with conservative defaults, never invented-good).
- "Connected wallet" = paste a **PUBLIC address only** into `config.json`
  (`public_address`, see `config.example.json`) or `SOLANA_PUBLIC_ADDRESS`.
  Watch mints go in `watch_tokens`. Validation REJECTS seed phrases and
  private-key-length strings. **Never enter a seed/private key anywhere.**
- No signing, transactions, orders, or swaps exist in this codebase
  (audited by tests). Same Astra/Grok scoring on live snapshots; research only.
- Tests: `python3 -m unittest discover -s tests -v` (22 tests: paper + live
  mock RPC/API, failure modes, allowlist, no-signing audit).

## Live paper trading (added Dec 26, 2026)
`python3 paper_live.py` runs one cycle: polls watch tokens + DexScreener
boosted/trending Solana tokens (adds liquid >$50k newcomers, max 12 watch),
enriches with read-only on-chain mint/freeze authority + top-10 concentration,
scores Astra/Grok, paper-enters at score >=50 (20% of cash, 0.25% fee +
slippage), paper-exits below 40, take-profit paper-sells at +50% vs entry
and stop-loss at -30% (configurable: `take_profit_pct`/`stop_loss_pct` in
`config.json`). Realized P&L is recorded on every close and summed per ledger. Persistent separate $100 virtual ledger per
model in `output/paper_live_state.json`; append-only `output/paper_live_log.jsonl`.
Real prices, virtual money only — no wallet/keys/signing/orders.
Proposed schedule: every 15 minutes via cron running `python3 paper_live.py`
(file lock prevents overlap; DexScreener/RPC public rate limits respected).

## OpenRouter free AI review + 4 models (added Dec 26, 2026)
Four models, separate $100 virtual ledger each: **Astra analyst** and
**Grok reviewer** (original mocks, ledgers preserved) plus **GLM 5.3 analyst**
(`z-ai/glm-5.3:free`) and **Nemotron reviewer**
(`nvidia/nemotron-3.5-super-vl:free`) via OpenRouter free models.
Rubric scores every cycle for all four; the AI pair is called ONLY on entry
candidates (rubric >=50 and not already held), and the AI score then decides
(veto <50 = no paper entry). Shared daily budget guard: 40 requests/day
(`ai_daily_budget`, persisted in state, counts attempts, resets UTC) — under
the ~50/day free cap. Verdicts cached 6h per token+model (`ai_cooldown_hours`)
so a veto is not re-bought next cycle. No key / budget exhausted / API failure
-> clearly-labeled MOCK fallback on the rubric score.
Key: set `OPENROUTER_API_KEY` in the environment only (local cron env and/or
Render env var, `sync: false` in render.yaml). Never put it in config.json,
state, or logs — the code never stores or prints it. Until the key is set, the
AI ledgers run on labeled mock fallback. Model IDs configurable:
`ai_analyst_model` / `ai_reviewer_model` in config.json.

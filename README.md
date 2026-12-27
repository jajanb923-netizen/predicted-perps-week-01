# Jajan Perp Momentum — low-variance perps bot for predicted-perps-week-01

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/jajanb923-netizen/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/jajanb923-netizen/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

Entry for the make.fun bounty: https://make.fun/bounty/predicted-perps-week-01

Jajan Perp Momentum races live paper perpetuals on predicted.gg for the
seven-day window. Scoring is MPPM at gamma = 10 over daily UTC splits,
which punishes variance about five times harder than it rewards mean
return — one bad day destroys a week of steady gains — so the strategy is
built to bank small daily gains and sit flat otherwise (a flat split scores
exactly par; a forced trade into chop is how gamma=10 entries die):

- **Universe:** BTC, ETH and SOL perpetuals only
  (`<BASE>-PERP.HYPERLIQUID`, asset_class `crypto`), long or short, gross
  exposure capped at 0.60x equity so liquidation is not a realistic
  outcome. Prices and funding come from Hyperliquid's public API, which
  needs no key; predicted.gg itself serves no market quotes.
- **Signal:** multi-timeframe momentum — 1h/4h/12h returns and a 15-minute
  EMA cross must mostly agree, and size scales down when realised
  volatility is high. Positions are held, never pyramided, and closed if
  the signal flips against them.
- **Daily risk locks:** flatten and stay flat for the rest of the UTC day
  at a +0.50% day gain, a -0.70% day loss, or a 0.45% drawdown from the
  day peak. Per position: a 1.2% adverse stop and a 0.8% trailing retrace.
  Entries that would pay extreme hourly funding are skipped; held
  positions paying extreme funding are closed. Everything is flat well
  before the deadline.
- **Hard gates:** orders are chunked (≤ $4,000 opening, ≤ $8,000 closing,
  always under the 25%-of-equity single-order cap) and every race order is
  tagged `mf1.<commit8>.<n>` with a persistent crash-safe counter, so the
  ≥10 window fills and ≥80% tagged share clear with room to spare. A
  late-week fallback guarantees the fills gate even if no signal fired.
- **Robustness:** every HTTP call retries with backoff; ambiguous order
  posts are reconciled against the server order list before any retry, and
  state persists atomically so a restart resumes monitoring instead of
  re-entering or reusing a client order id.

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `strategy.py` — the live bot (runs on the entrant machine; the API key
  comes from the local environment only and is never committed).
  `python3 strategy.py --selftest` runs the offline unit tests.
- `PREDICTED.json` — bind-by-receipt linking this entry to the fresh
  predicted.gg agent.
- `previous-edition-notes.md` — lessons carried over from earlier races.

Paper trading only; no real funds move.

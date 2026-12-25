# Architecture Blueprint: NSE Dhan Daily Credit Spread System

## 1. Goal & Operational Loop
Cloud-automated, human-in-the-loop multi-leg options workflow for Top-60 liquid NSE F&O stocks:
- **EOD (`3:50 PM IST`):** Automated scan of settled Daily `25/45 EMA` reversals (`Tier C` Macro Extreme / `Tier B` Post-Pivot) -> writes `data/daily_review_queue.csv` -> sends `ntfy` mobile push.
- **Evening Review (`4:00 PM – 9:00 AM IST`):** Manual chart check on GitHub -> set `Action = TRADE` or `AVOID`.
- **Morning Execution (`9:25 AM IST`):** Fresh 24-hr DhanHQ token (`PIN + TOTP`) -> live option chain liquidity & `>= 8.0%` yield gate -> idempotent hedge-first `1-lot` (`<= ₹55,000` risk) limit orders -> fill verification & journal logging.
- **Intraday Watch (`12:30 PM & 3:05 PM IST`):** Monitors `75%` profit capture, `T-4` expiry delivery risk, and reconciles closed positions into `data/trading_journal_credit_spreads.csv`.

## 2. Hexagonal Module Contracts
- `config.py`: Central thresholds, universe map, and safety switches (`DRY_RUN = True` default).
- `core/`: Pure deterministic Python (zero network/disk I/O):
  - `models.py`: Typed dataclasses (`CandidateSetup`, `TradePlan`, `FillRecord`).
  - `strategy_scanner.py`: 25/45 EMA ribbon math, 5-gate filter, Black-Scholes Tier B/C pricing.
  - `risk_sizer.py`: Portfolio/sector limits, strike snapping, live yield/liquidity gates, 1-lot sizing.
  - `lifecycle_rules.py`: `75%` profit capture math, `T-4` expiry alert check, exit P&L reconciliation.
- `adapters/`: Isolated external I/O boundaries:
  - `market_data_yf.py`: Daily candle & VIX fetcher with `>= 80%` universe health dead-man check.
  - `broker_dhan.py`: DhanHQ v2 TOTP login, scrip master cache, option chain, hedge-first orders.
  - `storage_csv.py`: Sanitizing CSV reader/writer + `data/order_ledger.csv` idempotency guard.
  - `notifier_ntfy.py`: Ad-free `ntfy.sh` HTTP push client.
- `runners/`: Thin orchestration scripts (`run_eod_scan.py`, `run_morning_execute.py`, `run_intraday_monitor.py`).

## 3. Pre-Mortem Failure Mitigations
1. **Duplicate Orders:** `data/order_ledger.csv` checks `YYYY-MM-DD|SYMBOL|STRATEGY|SHORT|HEDGE` before any order fires.
2. **Partial / Orphan Fills:** Both leg statuses are audited 15s post-order; any mismatch triggers a Priority-5 `ntfy` alert.
3. **Silent Data Failure:** EOD scanner aborts and sends a Priority-5 `ntfy` alert if `< 80%` of the 60-stock universe returns valid candles.
4. **Mobile CSV Edit Errors:** `storage_csv.py` trims whitespace, skips blank lines, and isolates malformed rows without crashing valid trades.
5. **Cron Drift:** Morning executor refuses to place new entries if triggered after `10:45 AM IST`.

## 4. Milestones
- **Milestone 0:** Project skeleton, `ARCHITECTURE.md`, `.gitignore`, initial Git lock.
- **Milestone 1:** `config.py` + `core/*` modules + `pytest` unit/edge-case tests.
- **Milestone 2:** `adapters/*` + `data/*.csv` + `pytest` idempotency/corruption/mock-broker tests.
- **Milestone 3:** `runners/*` + `pytest` end-to-end replay smoke test.
- **Milestone 4:** `.github/workflows/*.yml` + GitHub Secrets & live `DRY_RUN` smoke test.

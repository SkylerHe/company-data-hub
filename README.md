# company-data-hub

A personal **financial-data platform**: it collects market and fundamental data
on ~180 instruments from several sources, cleans and reconciles it into one
SQLite database, and turns it into analysis people can use — fundamental health
reads, valuation models, peer comparisons, an economic dashboard and editable
Excel / Google Sheets reports.

```
COLLECT (6 sources)          CLEAN + STORE                  ANALYZE / PRESENT
IBKR API      prices    ┐                                   analyze.py    fundamental health
Yahoo         snapshot  │    store.py  (schema, idempotent  valuation.py  DCF / CAPM / comps
Finviz        fixes ────┼──►  upserts, derived tables)  ──► industry.py   peer comparison
SEC EDGAR     10-K data │         finance.db (SQLite)       report.py     editable Excel model
SEC filings   full text │                                   dashboard.py  local web dashboard
Finnhub       news      ┘                                   sheets_export Google Sheets
        orchestrated by update.py (per-source refresh cadence), monitored by health_check.py
```

## What it shows

**Collecting data from messy sources**
- Six collectors (`scrape_*.py`): IBKR API prices and option chains, Yahoo
  fundamentals, Finviz, SEC EDGAR XBRL statements (multi-year), SEC filing text,
  and news.
- `update.py` refreshes each source on its own cadence (prices daily,
  fundamentals 14 days, filings 7 days, news 2 days) so nothing is re-pulled
  needlessly.
- Every collector upserts idempotently (keyed by instrument + metric + period,
  or by URL), so re-runs never create duplicates.

**Cleaning and reconciling it**
- **Correction layer:** Yahoo serves corrupt book value, P/B and EV/EBITDA for
  some names; `scrape_finviz.py` stores those fields from Finviz and the
  analysis layer prefers them automatically.
- **Two-currency filers:** for foreign companies (TSMC, ASML, SAP…) Yahoo mixes
  USD prices with statements in the home currency. These are detected, converted
  at a spot rate, and the cross-currency ratios that can't be repaired are
  dropped (and purged if stored earlier).
- **Trend vs snapshot kept separate:** multi-year EDGAR statement series and
  today's market snapshot live side by side, never mixed.
- **Derived tables:** moving averages (20/50/200-day) and common-size
  statements (% of revenue / % of assets) are rebuilt after each pull.
- **Broker quirks:** IBKR symbology differences (e.g. `BRK-B` → `BRK B`) are
  mapped at lookup time only.

**Presenting it**
- `analyze.py`: profitability, balance-sheet and earnings-quality read with
  plain-English notes; `--common-size` statements.
- `valuation.py`: 2-stage DCF, CAPM/WACC, reverse DCF, peer comps and
  bear/base/bull scenarios, ending in a margin-of-safety verdict.
  `report.py` exports it as an **editable Excel model**.
- `industry.py`: a company against its peers on size, growth, margins and
  multiples.
- `dashboard.py`: local web UI with industry news and filings, plus an
  **Economy & Market** page with about 22 leading / coincident / lagging
  indicators (live from FRED).
- Options: `volatility.py` (realized vol, Black-Scholes Greeks, implied-vol
  solver, IV rank), `option_strategy.py` (P&L / break-evens),
  `option_report.py` (Excel with payoff chart), `sheets_export.py`
  (Google Sheets).
- `trade/backtests/`: strategy backtests (trend following, volatility
  targeting, dip buying) with rolling-window and assumption-sensitivity checks.

**Running it reliably**
- `run_daily.sh` puts every step under a wall-clock watchdog, so one hung data
  source can't block later runs.
- `health_check.py` checks every source two ways (reachable now? data fresh?)
  and emails when something breaks.

## Quick start
```bash
python -m venv venv && source venv/bin/activate && pip install -r requirements.txt
# create .env with SEC_IDENTITY (SEC User-Agent), FINNHUB_API_KEY, SMTP_* — never committed

python store.py --init && python store.py --load industries.json
python update.py                                # pull data for the tracked universe

python analyze.py   --company MSFT              # fundamental health
python valuation.py --company MSFT              # intrinsic value + verdict
python report.py    --company MSFT              # editable Excel model
python industry.py  --industry Semiconductors   # peer comparison
python dashboard.py                             # http://localhost:8000
```

Run scripts from the repo root (`finance.db` is resolved relative to the working
directory). The database itself and all secrets stay local and are not in this
repository.

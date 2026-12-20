# NSE Momentum Breakout Scanner

Daily scan of an NSE universe for bullish momentum breakouts, run by GitHub
Actions after the close and emailed to you.

A symbol is reported only when **all four** conditions hold on the latest
*completed* daily candle:

| # | Condition | Notes |
|---|-----------|-------|
| 1 | Close > Supertrend(7, 3) | Wilder ATR, ratcheted final bands |
| 2 | Close > pivot R1 | `R1 = 2 × P − Low`, from the **prior** session's H/L/C |
| 3 | RSI(14) > 70 | Wilder smoothing |
| 4 | Close crossed above upper Bollinger(20, 2) | A genuine cross: prior close ≤ prior band **and** current close > current band |

These four are strongly correlated, and condition 4 fires on the crossing day
only. **Long runs of zero matches are normal and expected** — which is exactly
why the scanner distinguishes "nothing matched" from "the scan did not work".

## Setup

### 1. Repository secrets

`Settings → Secrets and variables → Actions → New repository secret`

| Secret | Value |
|--------|-------|
| `MAIL_USERNAME` | The Gmail address the mail is sent *from* |
| `MAIL_APP_PASSWORD` | A Google **app password** (16 characters, not your account password) |
| `MAIL_TO` | Where to deliver. Comma-separate for several recipients |

To create the app password: the Google account needs 2-Step Verification on,
then visit <https://myaccount.google.com/apppasswords>, create one for "Mail",
and paste the 16-character value. It is not recoverable afterwards — generate a
new one if lost, and revoke it from the same page if it leaks.

### 2. Check the schedule

The cron is `7 11 * * 1-5` — 11:07 UTC, i.e. **16:37 IST**, roughly an hour
after the 15:30 IST close. GitHub does not guarantee punctuality for scheduled
workflows and can delay or drop runs queued on the hour, so the minute is
deliberately off the hour. Edit
[`.github/workflows/daily-scan.yml`](.github/workflows/daily-scan.yml) to shift
it; the cron field is UTC, not IST.

NSE holidays are **not** in the cron. They are handled by the scanner instead:
on a holiday the newest candle is unchanged from the previous session, the
idempotency guard sees that candle was already processed, and the job exits 4
without sending anything.

### 3. First run

Trigger it by hand from `Actions → Daily NSE momentum scan → Run workflow`
before trusting the schedule.

## Universe

`symbols.csv` holds the symbols (NSE tickers, no `.NS` suffix — the scanner
appends it for Yahoo).

`fetch_symbols.py` refreshes it from NSE's published constituent list and runs
before each scan. It is **non-fatal by design**: if NSE blocks the runner,
changes its CSV shape, or returns an implausibly short list, it logs a warning,
leaves `symbols.csv` untouched and exits 0 — the scan then runs on the last
known-good universe rather than failing.

Change the index via the `NIFTY_INDEX` env var in the workflow
(`nifty50` / `nifty100` / `nifty200` / `nifty500`).

The committed `symbols.csv` starts as a 50-name large-cap bootstrap list so the
repo works on day one even if the first NSE fetch is blocked. It is replaced
wholesale by the first successful refresh. The email always states how many
symbols were actually tested, so a silent fall back to the small list is visible.

## Output

| Path | Contents |
|------|----------|
| `results/latest_scan.csv` | Most recent published scan |
| `results/scan_<date>.csv` | One file per signal candle — this is the history, and what the idempotency guard reads |
| `results/email_subject.txt`, `email_body.html` | Rendered email, gitignored |

Results are committed back to the repo on a clean run, and every run also
uploads `results/` as a workflow artifact (30-day retention).

## Exit codes

| Code | Meaning | Email | Results written |
|------|---------|-------|-----------------|
| 0 | Clean run | Yes | Yes |
| 1 | Setup error — bad `symbols.csv`, or yfinance signature change | Yes (failure) | No |
| 2 | Insufficient coverage — too few symbols returned usable data | Yes (degraded) | **No, deliberately** |
| 3 | Data is stale | Yes (stale) | No |
| 4 | This candle was already processed | No | No |

The job is marked **failed** on anything other than 0 or 4.

### Why code 2 matters

`yfinance` does not raise on a failed download — it returns an empty DataFrame:

```
>>> yf.download(tickers=['RELIANCE.NS'], period='1mo')   # network blocked
RESULT: returned, type= DataFrame | empty= True | shape= (0, 12)
```

Without a coverage gate, a Yahoo outage or rate-limit writes a header-only CSV
and emails "no stocks met all four conditions" — indistinguishable from a real
zero-match day, while silently destroying the previous results. The gate
refuses to publish below `MIN_COVERAGE` (default 0.80) and sends a distinctly
worded email instead.

## Running locally

```bash
pip install -r requirements.txt
python fetch_symbols.py          # optional
python scan.py                   # prints matches; writes results/
```

Useful env vars: `MIN_COVERAGE`, `FORCE_RERUN=1` (re-process a candle already
done), `EMAIL_ON_NO_SIGNALS=false` (only mail when there are matches or a
problem), `NIFTY_INDEX`.

## Data-integrity behaviour

Beyond the coverage gate, the scanner:

- **Trims the forming candle.** Run before 15:45 IST, today's bar is incomplete
  and its close is a live price; it is dropped so signals are reproducible.
- **Derives the trading calendar from the universe** (dates present in ≥60% of
  symbols) rather than assuming business days, so NSE holidays are not mistaken
  for missing data.
- **Skips symbols with holes.** `dropna` silently removes missing sessions,
  which would let a "previous session" comparison span a gap. A symbol missing
  more than one of the last 21 sessions is skipped and counted.
- **Uses raw prices** (`auto_adjust=False`). Back-adjustment rescales
  pre-dividend bars only, which biases a pivot computed entirely from the prior
  session. Yahoo's OHLC is already split-adjusted; as a backstop, any >35%
  overnight move skips the symbol as a suspected corporate action.
- **Requires 120 bars.** EWM-seeded Wilder RSI converges on the classic
  SMA-seeded form only after ~100 bars; below that it can differ from a charting
  platform by several points, and RSI > 70 is a gating threshold.
- **Measures volume against the prior 20 days**, excluding the day being
  measured — otherwise a genuine spike inflates the average it is compared with.

## Caveats

- **Yahoo Finance is the data source.** It is free and occasionally wrong:
  missing sessions, bad prints, delayed updates. The integrity checks catch the
  coarse failures, not subtle bad ticks. For anything you act on, confirm
  against your broker's data.
- `dawidd6/action-send-mail` is pinned to a major tag. For a repo holding an
  app password, consider pinning to a commit SHA instead.

---

**Not investment advice.** This is a screening tool. A signal is a shortlist
entry for your own analysis, not a recommendation to trade. No position sizing,
stop placement, or risk management is implied or included.

#!/usr/bin/env python3
"""Daily NSE bullish momentum breakout scanner.

Conditions (evaluated on the latest COMPLETED daily candle):
  1. Close > Supertrend(7, 3)
  2. Close > R1 calculated from the previous trading session's H/L/C
  3. RSI(14) > 70 (Wilder smoothing)
  4. Close crossed above the upper Bollinger Band(20, 2)
     i.e. prior close <= prior upper band AND current close > current upper band.

Input: symbols.csv with a column named Symbol (NSE symbols, without .NS).
Output: results/latest_scan.csv, a CSV dated by the SIGNAL candle, and an
email payload (results/email_subject.txt + results/email_body.html) for CI
to deliver.

Exit codes:
  0  clean run, results published
  1  setup error (bad symbols.csv, yfinance signature change)
  2  insufficient data coverage - results deliberately NOT overwritten
  3  data is stale
  4  this signal candle was already processed - nothing to do, no email

Every exit path writes an email payload, so a degraded run is reported rather
than being silently indistinguishable from a zero-signal day.
"""

from __future__ import annotations

import os
import sys
import time
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import yfinance as yf

BASE_DIR = Path(__file__).resolve().parent
SYMBOLS_FILE = BASE_DIR / "symbols.csv"
RESULTS_DIR = BASE_DIR / "results"

# ----------------------------- Configuration -----------------------------
PERIOD = "1y"              # Enough history for indicator warm-up
INTERVAL = "1d"            # Daily candles
CHUNK_SIZE = 35            # Smaller chunks reduce the chance of throttling
SUPERTREND_ATR_LENGTH = 7
SUPERTREND_MULTIPLIER = 3.0
RSI_LENGTH = 14
RSI_THRESHOLD = 70.0
BB_LENGTH = 20
BB_STD = 2.0

# Wilder RSI seeded by EWM converges on the classic SMA-seeded form only after
# ~100 bars; below that the scanner's RSI can differ materially from a charting
# platform, and RSI > 70 is a gating condition. 120 keeps the two in agreement.
MIN_ROWS = 120

# Data-integrity gates
MIN_COVERAGE = 0.80        # Refuse to publish if fewer than 80% of symbols loaded
MAX_CANDLE_AGE_DAYS = 5    # Allows for a long holiday weekend
RECENT_SESSION_WINDOW = 21 # Sessions a symbol must cover without gaps
MAX_SESSION_GAPS = 1       # Tolerated missing sessions inside that window
SPLIT_GAP_THRESHOLD = 0.35 # Overnight close-to-close move implying a corporate action
CALENDAR_QUORUM = 0.60     # Fraction of symbols a date needs to count as a session

# Environment overrides so CI can tune without editing code.
MIN_COVERAGE = float(os.getenv("MIN_COVERAGE", MIN_COVERAGE))
FORCE_RERUN = os.getenv("FORCE_RERUN", "").strip().lower() in {"1", "true", "yes"}
EMAIL_ON_NO_SIGNALS = os.getenv("EMAIL_ON_NO_SIGNALS", "true").strip().lower() in {
    "1", "true", "yes",
}

IST = ZoneInfo("Asia/Kolkata")
MARKET_CLOSE_HOUR = 15
MARKET_CLOSE_MINUTE = 30
PARTIAL_CANDLE_BUFFER_MIN = 15  # Grace period after close for data to settle

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("momentum-breakout-scanner")


def load_symbols(path: Path = SYMBOLS_FILE) -> list[str]:
    """Read NSE symbols from a CSV column named Symbol; append Yahoo's .NS suffix."""
    if not path.exists():
        raise FileNotFoundError(
            f"Could not find {path}. Create symbols.csv with a column named Symbol."
        )

    symbols_df = pd.read_csv(path)
    if symbols_df.empty or "Symbol" not in symbols_df.columns:
        raise ValueError("symbols.csv must contain a non-empty column named 'Symbol'.")

    symbols: list[str] = []
    for value in symbols_df["Symbol"].dropna().astype(str):
        symbol = value.strip().upper()
        if not symbol or symbol in {"SYMBOL", "NAN"}:
            continue
        if not symbol.endswith(".NS"):
            symbol += ".NS"
        symbols.append(symbol)

    symbols = list(dict.fromkeys(symbols))  # De-duplicate, preserve order
    if not symbols:
        raise ValueError("No usable symbols found in symbols.csv.")
    return symbols


def extract_ticker_frame(downloaded: pd.DataFrame, ticker: str) -> Optional[pd.DataFrame]:
    """Extract one ticker from yfinance's single- or multi-index output."""
    if downloaded is None or downloaded.empty:
        return None

    frame: Optional[pd.DataFrame] = None
    if isinstance(downloaded.columns, pd.MultiIndex):
        level0 = downloaded.columns.get_level_values(0)
        level1 = downloaded.columns.get_level_values(1)
        if ticker in level0:
            frame = downloaded.xs(ticker, axis=1, level=0, drop_level=True).copy()
        elif ticker in level1:
            frame = downloaded.xs(ticker, axis=1, level=1, drop_level=True).copy()
    else:
        # This occurs when a chunk contains only one ticker.
        frame = downloaded.copy()

    if frame is None or frame.empty:
        return None

    frame.columns = [str(column).strip().title() for column in frame.columns]
    required = ["Open", "High", "Low", "Close", "Volume"]
    if not all(column in frame.columns for column in required):
        return None

    frame = frame[required].copy()
    for column in required:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")

    rows_before = len(frame)
    frame = frame.dropna(subset=["High", "Low", "Close"]).sort_index()
    frame.attrs["dropped_rows"] = rows_before - len(frame)

    if frame.empty:
        return None
    frame.index = pd.DatetimeIndex(frame.index).tz_localize(None).normalize()
    return frame


def last_completed_session(now: Optional[datetime] = None) -> pd.Timestamp:
    """The most recent date whose daily candle should be final, in IST."""
    now = now or datetime.now(IST)
    close_time = now.replace(
        hour=MARKET_CLOSE_HOUR, minute=MARKET_CLOSE_MINUTE, second=0, microsecond=0
    ) + timedelta(minutes=PARTIAL_CANDLE_BUFFER_MIN)
    session = pd.Timestamp(now.date())
    if now < close_time:
        session -= pd.Timedelta(days=1)
    # Roll back over the weekend so a Sunday run is not reported as a day behind.
    while session.weekday() >= 5:  # 5 = Saturday, 6 = Sunday
        session -= pd.Timedelta(days=1)
    return session


def trim_partial_candle(frame: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    """Drop any candle after the last completed session (i.e. today's forming bar)."""
    return frame.loc[frame.index <= cutoff]


def build_session_calendar(frames: dict[str, pd.DataFrame]) -> pd.DatetimeIndex:
    """Derive the traded-session calendar from dates shared by most symbols.

    Avoids assuming a business-day calendar, which would flag every NSE holiday
    as a missing session.
    """
    if not frames:
        return pd.DatetimeIndex([])
    counts: dict[pd.Timestamp, int] = {}
    for frame in frames.values():
        for date in frame.index:
            counts[date] = counts.get(date, 0) + 1
    quorum = max(1, int(len(frames) * CALENDAR_QUORUM))
    sessions = sorted(date for date, count in counts.items() if count >= quorum)
    return pd.DatetimeIndex(sessions)


def calculate_rsi(close: pd.Series, length: int = RSI_LENGTH) -> pd.Series:
    """RSI using Wilder's exponential smoothing."""
    delta = close.diff()
    gains = delta.clip(lower=0)
    losses = -delta.clip(upper=0)
    avg_gain = gains.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    avg_loss = losses.ewm(alpha=1 / length, adjust=False, min_periods=length).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    # A run of gains with no losses should have RSI 100.
    rsi = rsi.mask((avg_loss == 0) & (avg_gain > 0), 100.0)
    # A completely flat period is conventionally treated as RSI 50.
    rsi = rsi.mask((avg_loss == 0) & (avg_gain == 0), 50.0)
    return rsi


def calculate_supertrend(
    frame: pd.DataFrame,
    atr_length: int = SUPERTREND_ATR_LENGTH,
    multiplier: float = SUPERTREND_MULTIPLIER,
) -> pd.Series:
    """Supertrend from Wilder ATR and ratcheted final bands.

    The trend state is tracked as an explicit boolean rather than inferred by
    float comparison against the previous band, and is seeded from where price
    sits relative to the midpoint instead of assuming a downtrend.
    """
    high = frame["High"].to_numpy(dtype=float)
    low = frame["Low"].to_numpy(dtype=float)
    close = frame["Close"].to_numpy(dtype=float)
    n = len(frame)

    previous_close = np.empty(n, dtype=float)
    previous_close[0] = np.nan
    previous_close[1:] = close[:-1]

    with np.errstate(invalid="ignore"):
        true_range = np.nanmax(
            np.vstack(
                [high - low, np.abs(high - previous_close), np.abs(low - previous_close)]
            ),
            axis=0,
        )

    atr = (
        pd.Series(true_range, index=frame.index)
        .ewm(alpha=1 / atr_length, adjust=False, min_periods=atr_length)
        .mean()
        .to_numpy()
    )

    midpoint = (high + low) / 2.0
    basic_upper = midpoint + multiplier * atr
    basic_lower = midpoint - multiplier * atr

    final_upper = np.full(n, np.nan)
    final_lower = np.full(n, np.nan)
    supertrend = np.full(n, np.nan)
    uptrend = np.zeros(n, dtype=bool)

    valid = np.flatnonzero(~np.isnan(atr))
    if valid.size == 0:
        return pd.Series(supertrend, index=frame.index)

    first = int(valid[0])
    final_upper[first] = basic_upper[first]
    final_lower[first] = basic_lower[first]
    uptrend[first] = close[first] >= midpoint[first]
    supertrend[first] = final_lower[first] if uptrend[first] else final_upper[first]

    for i in range(first + 1, n):
        final_upper[i] = (
            basic_upper[i]
            if (basic_upper[i] < final_upper[i - 1] or close[i - 1] > final_upper[i - 1])
            else final_upper[i - 1]
        )
        final_lower[i] = (
            basic_lower[i]
            if (basic_lower[i] > final_lower[i - 1] or close[i - 1] < final_lower[i - 1])
            else final_lower[i - 1]
        )
        if uptrend[i - 1]:
            uptrend[i] = close[i] >= final_lower[i]
        else:
            uptrend[i] = close[i] > final_upper[i]
        supertrend[i] = final_lower[i] if uptrend[i] else final_upper[i]

    return pd.Series(supertrend, index=frame.index)


def evaluate_ticker(
    ticker: str,
    frame: pd.DataFrame,
    sessions: pd.DatetimeIndex,
) -> tuple[Optional[dict], Optional[str]]:
    """Return (match, skip_reason). Exactly one of the two is populated."""
    if frame is None or len(frame) < MIN_ROWS:
        return None, "insufficient_history"

    # The symbol must be current with the rest of the universe.
    if len(sessions) and frame.index[-1] != sessions[-1]:
        return None, "symbol_stale"

    # Missing sessions are silently removed by dropna, which would let a
    # "previous session" comparison span a hole. Check against the real calendar.
    if len(sessions) >= RECENT_SESSION_WINDOW:
        window = sessions[-RECENT_SESSION_WINDOW:]
        gaps = len(window.difference(frame.index))
        if gaps > MAX_SESSION_GAPS:
            return None, "session_gaps"

    df = frame.copy()
    close = df["Close"]

    # An unadjusted split would wreck every level below; detect and bail out.
    recent_moves = close.pct_change().abs().tail(RECENT_SESSION_WINDOW)
    if (recent_moves > SPLIT_GAP_THRESHOLD).any():
        return None, "suspected_corporate_action"

    df["Supertrend"] = calculate_supertrend(df)
    df["RSI"] = calculate_rsi(close)

    # Traditional floor-pivot R1 for date t uses the prior session's H/L/C.
    session_pivot = (df["High"] + df["Low"] + df["Close"]) / 3.0
    df["R1"] = (2.0 * session_pivot - df["Low"]).shift(1)

    # Bollinger Bands: 20-period SMA +/- 2 population standard deviations.
    df["BB_Middle"] = close.rolling(BB_LENGTH, min_periods=BB_LENGTH).mean()
    bb_std = close.rolling(BB_LENGTH, min_periods=BB_LENGTH).std(ddof=0)
    df["BB_Upper"] = df["BB_Middle"] + BB_STD * bb_std

    # Require an actual close-to-close cross, not merely a close above the band.
    df["BB_Cross_Up"] = (close > df["BB_Upper"]) & (
        close.shift(1) <= df["BB_Upper"].shift(1)
    )

    # Baseline volume must exclude the day being measured, or a genuine spike
    # inflates the average it is compared against.
    prior_volume_avg = df["Volume"].rolling(20, min_periods=20).mean().shift(1)

    latest = df.iloc[-1]
    required_values = [
        latest["Supertrend"],
        latest["RSI"],
        latest["R1"],
        latest["BB_Upper"],
    ]
    if any(pd.isna(value) for value in required_values):
        return None, "indicator_warmup"

    conditions = {
        "Above_Supertrend": bool(latest["Close"] > latest["Supertrend"]),
        "Above_R1": bool(latest["Close"] > latest["R1"]),
        "RSI_Above_70": bool(latest["RSI"] > RSI_THRESHOLD),
        "BB_Cross_Up": bool(latest["BB_Cross_Up"]),
    }
    if not all(conditions.values()):
        return None, None  # Evaluated cleanly, simply did not match

    baseline = prior_volume_avg.iloc[-1]
    volume_ratio = None
    if pd.notna(latest["Volume"]) and pd.notna(baseline) and baseline > 0:
        volume_ratio = round(float(latest["Volume"] / baseline), 2)

    return {
        "Symbol": ticker.replace(".NS", ""),
        "Date": pd.Timestamp(df.index[-1]).strftime("%Y-%m-%d"),
        "Close": round(float(latest["Close"]), 2),
        "Supertrend_7_3": round(float(latest["Supertrend"]), 2),
        "Pivot_R1": round(float(latest["R1"]), 2),
        "RSI_14": round(float(latest["RSI"]), 2),
        "BB_Upper_20_2": round(float(latest["BB_Upper"]), 2),
        "Volume": int(latest["Volume"]) if pd.notna(latest["Volume"]) else None,
        "Volume_vs_Prior_20D_Avg": volume_ratio,
    }, None


# ----------------------------- Email payload -----------------------------
EMAIL_DIR_FILES = ("email_subject.txt", "email_body.html", "email_send.flag")


def write_email_payload(subject: str, html: str, send: bool = True) -> None:
    """Write what CI should mail. email_send.flag gates whether it goes out."""
    (RESULTS_DIR / "email_subject.txt").write_text(subject, encoding="utf-8")
    (RESULTS_DIR / "email_body.html").write_text(html, encoding="utf-8")
    (RESULTS_DIR / "email_send.flag").write_text("1" if send else "0", encoding="utf-8")
    log.info("Email payload written (send=%s): %s", send, subject)


def build_subject(match_count: int, signal_date: str, coverage: float) -> str:
    if match_count == 0:
        return f"[NSE Scan] No signals - {signal_date} ({coverage:.0%} coverage)"
    noun = "signal" if match_count == 1 else "signals"
    return f"[NSE Scan] {match_count} {noun} - {signal_date}"


def _shell(title: str, accent: str, lead: str, body: str) -> str:
    return f"""<!doctype html><html><body style="margin:0;padding:24px;
background:#f5f6f8;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;
color:#1a1a1a;">
<div style="max-width:760px;margin:0 auto;background:#fff;border-radius:10px;
border:1px solid #e3e5e9;overflow:hidden;">
<div style="padding:18px 24px;border-top:4px solid {accent};">
<h1 style="margin:0;font-size:18px;font-weight:600;">{title}</h1>
<p style="margin:6px 0 0;font-size:14px;color:#555;">{lead}</p></div>
<div style="padding:0 24px 24px;">{body}</div>
<div style="padding:14px 24px;background:#fafbfc;border-top:1px solid #eef0f3;
font-size:12px;color:#777;">Informational only - not investment advice.
Signals are computed on the last completed daily candle and are not a
recommendation to trade.</div></div></body></html>"""


def render_email_body(
    results: pd.DataFrame,
    signal_date: str,
    coverage: float,
    evaluated: int,
    universe: int,
    skipped: dict[str, int],
) -> str:
    lead = (
        f"Signal candle {signal_date} &middot; {evaluated} of {universe} symbols tested "
        f"({coverage:.0%} coverage)"
    )
    if results.empty:
        body = (
            '<p style="font-size:14px;color:#444;">No stocks met all four conditions '
            "(above Supertrend 7/3, above pivot R1, RSI(14) &gt; 70, and a fresh close "
            "above the upper Bollinger Band).</p>"
        )
    else:
        head = "".join(
            f'<th style="text-align:{"left" if c=="Symbol" else "right"};padding:8px 10px;'
            f'border-bottom:2px solid #e3e5e9;font-size:12px;text-transform:uppercase;'
            f'letter-spacing:.04em;color:#666;white-space:nowrap;">{c.replace("_"," ")}</th>'
            for c in results.columns if c != "Date"
        )
        rows = []
        for _, r in results.iterrows():
            cells = "".join(
                f'<td style="text-align:{"left" if c=="Symbol" else "right"};'
                f'padding:8px 10px;border-bottom:1px solid #f0f1f4;font-size:13px;'
                f'{"font-weight:600;" if c=="Symbol" else ""}'
                f'font-variant-numeric:tabular-nums;">'
                f'{"-" if pd.isna(r[c]) else r[c]}</td>'
                for c in results.columns if c != "Date"
            )
            rows.append(f"<tr>{cells}</tr>")
        body = (
            '<table style="width:100%;border-collapse:collapse;margin-top:8px;">'
            f"<thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        )
    if skipped:
        detail = ", ".join(f"{k.replace('_',' ')}: {v}" for k, v in sorted(skipped.items()))
        body += (
            f'<p style="margin-top:16px;font-size:12px;color:#777;">'
            f"Skipped by integrity checks - {detail}.</p>"
        )
    count = 0 if results.empty else len(results)
    title = "No signals today" if not count else (
        f"{count} momentum breakout{'' if count == 1 else 's'}"
    )
    return _shell(title, "#2563eb" if count else "#94a3b8", lead, body)


def render_failure_body(headline: str, detail: str) -> str:
    return _shell(
        "Scan did not complete",
        "#dc2626",
        headline,
        f'<p style="font-size:14px;color:#444;">{detail}</p>'
        '<p style="font-size:13px;color:#666;">Previous results were left in place '
        "rather than overwritten, so <code>latest_scan.csv</code> still holds the last "
        "good run. Check the workflow log for detail.</p>",
    )


def download_chunk(chunk: list[str]) -> pd.DataFrame:
    """Download one batch. Programming errors are not swallowed as data errors."""
    return yf.download(
        tickers=chunk,
        period=PERIOD,
        interval=INTERVAL,
        # Raw (split-adjusted, dividend-unadjusted) prices. Back-adjustment
        # rescales pre-dividend bars only, which biases a pivot level computed
        # entirely from the prior session.
        auto_adjust=False,
        group_by="ticker",
        threads=True,
        progress=False,
        timeout=25,
        multi_level_index=True,
    )


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        symbols = load_symbols()
    except Exception as exc:
        log.error("Unable to load symbols: %s", exc)
        write_email_payload(
            "[NSE Scan] FAILED - could not load symbols",
            render_failure_body("The symbol list could not be read.", str(exc)),
        )
        return 1

    cutoff = last_completed_session()
    log.info(
        "Starting scan for %d NSE symbols (last completed session: %s)",
        len(symbols),
        cutoff.date(),
    )

    # Pass 1: download everything, so the traded-session calendar can be derived
    # from the universe rather than assumed.
    frames: dict[str, pd.DataFrame] = {}
    no_data: set[str] = set()
    total_chunks = (len(symbols) + CHUNK_SIZE - 1) // CHUNK_SIZE

    for start in range(0, len(symbols), CHUNK_SIZE):
        chunk = symbols[start : start + CHUNK_SIZE]
        log.info(
            "Downloading batch %d/%d (%d symbols)",
            start // CHUNK_SIZE + 1, total_chunks, len(chunk),
        )
        try:
            downloaded = download_chunk(chunk)
        except (TypeError, ValueError):
            # A bad kwarg or signature change is a bug, not a data outage.
            log.exception("yfinance rejected the request — aborting")
            write_email_payload(
                "[NSE Scan] FAILED - yfinance rejected the request",
                render_failure_body(
                    "yfinance rejected the download call.",
                    "This is a code or dependency problem, not a data outage - "
                    "most likely a changed yf.download signature after an upgrade.",
                ),
            )
            return 1
        except Exception as exc:
            log.warning("Batch download failed: %s", exc)
            no_data.update(chunk)
            time.sleep(2)
            continue

        for ticker in chunk:
            frame = extract_ticker_frame(downloaded, ticker)
            if frame is None:
                no_data.add(ticker)
                continue
            frame = trim_partial_candle(frame, cutoff)
            if frame.empty:
                no_data.add(ticker)
                continue
            frames[ticker] = frame
        time.sleep(0.5)

    # Gate 1: a silent data outage must not look like a zero-match day.
    coverage = len(frames) / len(symbols)
    if coverage < MIN_COVERAGE:
        log.error(
            "Only %.0f%% of symbols returned usable data (%d/%d). Refusing to "
            "overwrite %s — a failed download is not a zero-signal day.",
            coverage * 100, len(frames), len(symbols), RESULTS_DIR / "latest_scan.csv",
        )
        write_email_payload(
            f"[NSE Scan] DEGRADED - only {coverage:.0%} of symbols returned data",
            render_failure_body(
                f"Only {len(frames)} of {len(symbols)} symbols returned usable data "
                f"({coverage:.0%}), below the {MIN_COVERAGE:.0%} threshold.",
                "A failed or throttled download is not a zero-signal day, so no "
                "results were published and no signal email was sent.",
            ),
        )
        return 2

    sessions = build_session_calendar(frames)
    if len(sessions) == 0:
        log.error("Could not derive a session calendar from the downloaded data.")
        write_email_payload(
            "[NSE Scan] DEGRADED - no session calendar",
            render_failure_body(
                "No traded-session calendar could be derived from the data.",
                "Symbols returned rows but shared no common dates.",
            ),
        )
        return 2

    # Gate 2: refuse to signal on a stale candle.
    latest_session = sessions[-1]
    age_days = (cutoff - latest_session).days
    if age_days > MAX_CANDLE_AGE_DAYS:
        log.error(
            "Latest session in the data is %s, %d days behind the last completed "
            "session (%s). Data is stale; not publishing.",
            latest_session.date(), age_days, cutoff.date(),
        )
        write_email_payload(
            f"[NSE Scan] STALE - data {age_days} days behind",
            render_failure_body(
                f"The newest session in the data is {latest_session.date()}, "
                f"{age_days} days behind the last completed session "
                f"({cutoff.date()}).",
                "Signalling on a stale candle would be misleading, so nothing was "
                "published.",
            ),
        )
        return 3
    if age_days > 0:
        log.warning(
            "Latest session is %s, %d day(s) behind %s (holiday, or data lag).",
            latest_session.date(), age_days, cutoff.date(),
        )

    # Pass 2: evaluate.
    matches: list[dict] = []
    skipped: dict[str, int] = {}
    errors: set[str] = set()
    evaluated = 0

    for ticker, frame in frames.items():
        try:
            result, reason = evaluate_ticker(ticker, frame, sessions)
        except Exception as exc:
            log.warning("Could not evaluate %s: %s", ticker, exc)
            errors.add(ticker)
            continue
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        evaluated += 1
        if result:
            matches.append(result)

    # Gate 3: plenty of data downloaded, but almost nothing testable.
    testable = evaluated / len(symbols)
    if testable < MIN_COVERAGE:
        log.error(
            "Only %.0f%% of symbols were testable (%d/%d) after integrity checks: %s. "
            "Refusing to overwrite results.",
            testable * 100, evaluated, len(symbols), skipped or "none",
        )
        write_email_payload(
            f"[NSE Scan] DEGRADED - only {testable:.0%} of symbols testable",
            render_failure_body(
                f"{evaluated} of {len(symbols)} symbols passed the integrity checks "
                f"({testable:.0%}), below the {MIN_COVERAGE:.0%} threshold.",
                f"Skip reasons: {skipped or 'none'}.",
            ),
        )
        return 2

    columns = [
        "Symbol", "Date", "Close", "Supertrend_7_3", "Pivot_R1", "RSI_14",
        "BB_Upper_20_2", "Volume", "Volume_vs_Prior_20D_Avg",
    ]
    results = pd.DataFrame(matches, columns=columns)
    if not results.empty:
        results = results.sort_values(
            ["RSI_14", "Volume_vs_Prior_20D_Avg"], ascending=False
        )

    # Name the file after the candle that produced the signals, not the wall
    # clock — a UTC CI runner would otherwise misdate an early-IST run.
    signal_date = latest_session.strftime("%Y-%m-%d")
    latest_file = RESULTS_DIR / "latest_scan.csv"
    dated_file = RESULTS_DIR / f"scan_{signal_date}.csv"

    # A weekend or holiday run re-reads the same last candle. Without this the
    # job would re-send an identical email every non-trading day.
    if dated_file.exists() and not FORCE_RERUN:
        log.info(
            "Signal candle %s was already processed (%s exists). Nothing to do; "
            "set FORCE_RERUN=1 to override.",
            signal_date, dated_file.name,
        )
        write_email_payload(
            build_subject(len(results), signal_date, testable),
            render_email_body(
                results, signal_date, testable, evaluated, len(symbols), skipped
            ),
            send=False,
        )
        return 4

    results.to_csv(latest_file, index=False)
    results.to_csv(dated_file, index=False)

    log.info(
        "Scan complete: %d matches from %d testable symbols (%.0f%% coverage), "
        "signal date %s",
        len(results), evaluated, testable * 100, signal_date,
    )
    log.info("Results saved to %s", latest_file)
    if skipped:
        log.info("Skipped by integrity checks: %s", skipped)
    if no_data or errors:
        problem = sorted(no_data | errors)
        log.warning(
            "No usable data / evaluation errors for %d symbols: %s%s",
            len(problem), ", ".join(problem[:30]),
            " ..." if len(problem) > 30 else "",
        )

    if results.empty:
        print(
            f"\nNo stocks met all four conditions on {signal_date} "
            f"({evaluated} symbols tested)."
        )
    else:
        print(f"\nStocks meeting all four conditions on {signal_date}:\n")
        print(results.to_string(index=False))

    write_email_payload(
        subject=build_subject(len(results), signal_date, testable),
        html=render_email_body(results, signal_date, testable, evaluated, len(symbols), skipped),
        send=bool(len(results)) or EMAIL_ON_NO_SIGNALS,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

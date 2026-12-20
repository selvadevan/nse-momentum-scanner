#!/usr/bin/env python3
"""Refresh symbols.csv from NSE's published index constituent list.

Non-fatal by design: on any failure the existing symbols.csv is left untouched
and the script exits 0, so a blocked or reshaped NSE endpoint degrades the run
to "scan yesterday's universe" rather than breaking the scan entirely.

Usage:  python fetch_symbols.py [index-slug]
        index-slug defaults to NIFTY_INDEX env var, else nifty500.
"""

from __future__ import annotations

import io
import os
import sys
import logging
from pathlib import Path

import pandas as pd
import requests

BASE_DIR = Path(__file__).resolve().parent
SYMBOLS_FILE = BASE_DIR / "symbols.csv"

INDEX_FILES = {
    "nifty50": "ind_nifty50list.csv",
    "nifty100": "ind_nifty100list.csv",
    "nifty200": "ind_nifty200list.csv",
    "nifty500": "ind_nifty500list.csv",
}
ARCHIVE_BASE = "https://nsearchives.nseindia.com/content/indices"
HOME = "https://www.nseindia.com"

# NSE rejects requests that do not look like a browser session.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/csv,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": f"{HOME}/market-data/live-market-indices",
}

MIN_EXPECTED = {"nifty50": 40, "nifty100": 80, "nifty200": 160, "nifty500": 400}

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("fetch-symbols")


def fetch(index: str) -> pd.DataFrame:
    filename = INDEX_FILES[index]
    session = requests.Session()
    session.headers.update(HEADERS)
    # Prime cookies; NSE serves the archive only to a session it has seen.
    try:
        session.get(HOME, timeout=20)
    except requests.RequestException as exc:
        log.warning("Cookie priming failed (continuing anyway): %s", exc)
    response = session.get(f"{ARCHIVE_BASE}/{filename}", timeout=30)
    response.raise_for_status()
    return pd.read_csv(io.StringIO(response.text))


def main() -> int:
    index = (sys.argv[1] if len(sys.argv) > 1 else os.getenv("NIFTY_INDEX", "nifty500"))
    index = index.strip().lower().replace(" ", "").replace("-", "")
    if index not in INDEX_FILES:
        log.error("Unknown index %r. Choose one of: %s", index, ", ".join(INDEX_FILES))
        return 0  # Still non-fatal: keep the committed list.

    try:
        frame = fetch(index)
    except Exception as exc:
        log.warning("Could not fetch %s from NSE (%s). Keeping existing symbols.csv.",
                    index, exc)
        return 0

    if "Symbol" not in frame.columns:
        log.warning("NSE response had no Symbol column (got %s). Keeping existing list.",
                    list(frame.columns)[:6])
        return 0

    symbols = (
        frame["Symbol"].dropna().astype(str).str.strip().str.upper()
    )
    symbols = symbols[symbols.ne("") & symbols.ne("SYMBOL")].drop_duplicates()

    floor = MIN_EXPECTED.get(index, 1)
    if len(symbols) < floor:
        log.warning(
            "Only %d symbols parsed for %s, expected at least %d. Treating as a bad "
            "response and keeping existing symbols.csv.", len(symbols), index, floor,
        )
        return 0

    previous = 0
    if SYMBOLS_FILE.exists():
        try:
            previous = len(pd.read_csv(SYMBOLS_FILE))
        except Exception:
            previous = 0

    pd.DataFrame({"Symbol": symbols.to_list()}).to_csv(SYMBOLS_FILE, index=False)
    log.info("symbols.csv updated for %s: %d symbols (was %d)",
             index, len(symbols), previous)
    return 0


if __name__ == "__main__":
    sys.exit(main())

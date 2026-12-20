#!/usr/bin/env python3
"""Exercise the scanner's failure paths offline, with yfinance stubbed out.

No network and no real data. Confirms that a data outage, stale data, a
forming candle and per-symbol session gaps each produce the intended exit
code and email payload - behaviour that is hard to verify once it is live.

    python tests/offline_pipeline_test.py normal|outage|stale|partial|gaps

Expected: normal -> 0 with matches, outage -> 2, stale -> 3,
partial -> 0 on the prior completed candle, gaps -> 0 with a symbol skipped.
Running it twice in a row should give 4 the second time (idempotency guard).

WARNING: writes to ./results and overwrites ./symbols.csv with a 30-name
dummy universe. Use a scratch checkout, not the live repo.
"""
import sys, types, importlib.util
from pathlib import Path
import numpy as np, pandas as pd

HERE = Path(__file__).resolve().parent.parent
MODE = sys.argv[1]

def series(n, drift, vol, tail_boost=0.0, boost_bars=0):
    rng = np.random.default_rng(1234)
    r = rng.normal(drift, vol, n)
    if boost_bars:
        r[-boost_bars:] += tail_boost
    return 100 * np.cumprod(1 + r)

def frame_for(n, kind):
    if kind == "breakout":
        c = series(n, 0.0005, 0.010, tail_boost=0.016, boost_bars=18)
        c[-1] = c[-2] * 1.06          # decisive final-bar breakout
    else:
        c = series(n, -0.0003, 0.012)
    rng = np.random.default_rng(1)
    idx = pd.bdate_range(end="2026-12-18", periods=n)
    return pd.DataFrame({
        "Open": c, "High": c * 1.004, "Low": c * 0.996, "Close": c,
        "Adj Close": c, "Volume": rng.integers(2e5, 9e5, n).astype(float),
    }, index=idx)

TICKERS_BREAKOUT = {"AAA.NS", "BBB.NS"}

def fake_download(tickers=None, **kw):
    assert kw.get("auto_adjust") is False, "expected raw prices"
    if MODE == "outage":
        return pd.DataFrame()
    parts = {}
    for t in tickers:
        kind = "breakout" if t in TICKERS_BREAKOUT else "dull"
        n = 200
        f = frame_for(n, kind)
        if MODE == "stale":
            f.index = f.index - pd.Timedelta(days=30)
        if MODE == "partial":
            # append a forming candle dated today
            extra = f.iloc[[-1]].copy()
            extra.index = pd.DatetimeIndex([pd.Timestamp("2026-12-20")])
            extra.iloc[0, extra.columns.get_loc("Close")] = f["Close"].iloc[-1] * 0.80
            f = pd.concat([f, extra])
        if MODE == "gaps" and t == "AAA.NS":
            f = f.drop(f.index[-6:-1])   # punch 5 sessions out of the recent window
        for col in f.columns:
            parts[(t, col)] = f[col]
    out = pd.DataFrame(parts)
    out.columns = pd.MultiIndex.from_tuples(out.columns)
    return out

stub = types.ModuleType("yfinance"); stub.download = fake_download
sys.modules["yfinance"] = stub

pd.DataFrame({"Symbol": ["AAA", "BBB"] + [f"D{i}" for i in range(28)]}).to_csv(
    HERE / "symbols.csv", index=False)

spec = importlib.util.spec_from_file_location("scan", HERE / "scan.py")
scan = importlib.util.module_from_spec(spec); spec.loader.exec_module(scan)
code = scan.main()
print(f"\n=== MODE={MODE} EXIT={code} ===")

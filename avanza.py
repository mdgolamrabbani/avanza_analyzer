#!/usr/bin/env python3
"""
Avanza local signal dashboard.

Run:
    .venv\\Scripts\\python.exe avanza.py
Then open http://127.0.0.1:8080

What it does
------------
* Searches Avanza's public stock API for a share name / ticker.
* Fetches daily OHLC (1 year) and intraday OHLC (today 5-min, or the latest
  session 10-min outside market hours) from Avanza's price-chart API.
* Computes the indicators from avanza.md (Tier 1 + key Tier 2):
  SMA20/50/200, EMA20, MACD, RSI, ADX/DMI, ATR, Bollinger Bands, Stochastic,
  OBV, Volume ratio, 52-week high/low, SuperTrend, MFI, VWAP, intraday
  EMA9/20, Stochastic, RSI, MACD and ROC.
* Produces a daily/swing score and an intraday/day-trade score, a combined
  signal (STRONG BUY / BUY / HOLD / SELL / STRONG SELL), a trade plan (entry,
  stop-loss, take-profit for day trade and 3-4 day swing) and plain-English
  reasons.
* Runs a background thread that refreshes every 10 minutes (configurable)
  and records alerts when the overall signal changes.
* Serves a local single-page website (avanza_ui.html) with auto-updating
  cards.

This is technical-analysis education, not personal investment advice.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime, time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "avanza_state.json")
UI_FILE = os.path.join(BASE_DIR, "avanza_ui.html")

SEARCH_URL = "https://www.avanza.se/_api/search/filtered-search"
CHART_URL = "https://www.avanza.se/_api/price-chart/stock/{orderbook_id}"

STOCKHOLM = ZoneInfo("Europe/Stockholm")
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "sv-SE,sv;q=0.9,en;q=0.8",
    "Origin": "https://www.avanza.se",
    "Referer": "https://www.avanza.se/",
}


def now_local() -> datetime:
    return datetime.now(STOCKHOLM)


def now_iso() -> str:
    return now_local().isoformat(timespec="seconds")


def market_open_approx() -> bool:
    """Approximate Stockholm trading hours (ignores holidays)."""
    n = now_local()
    return n.weekday() < 5 and dtime(9, 0) <= n.time() <= dtime(17, 30)


def to_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    s = s.replace("\u2212", "-").replace("\u2013", "-").replace("%", "")
    s = s.replace(" ", "").replace("\u00a0", "")
    # Swedish thousand separators / decimal commas: "1 234,56" -> "1234.56"
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    else:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def fmt(v, digits=2) -> str:
    if v is None:
        return "n/a"
    try:
        return f"{float(v):.{digits}f}"
    except (TypeError, ValueError):
        return "n/a"


def clamp(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def lastv(series, default=None):
    for v in reversed(series):
        if v is not None:
            return v
    return default


def prevv(series, default=None):
    found = 0
    for v in reversed(series):
        if v is not None:
            found += 1
            if found == 2:
                return v
    return default


# ---------------------------------------------------------------------------
# Avanza API client
# ---------------------------------------------------------------------------


class AvanzaClient:
    def search(self, query: str, size: int = 10) -> list[dict]:
        query = (query or "").strip()
        if not query:
            return []
        payload = {
            "query": query,
            "searchFilter": {"types": ["STOCK"]},
            "pagination": {"from": 0, "size": max(1, min(size, 20))},
        }
        r = requests.post(SEARCH_URL, json=payload, headers=HTTP_HEADERS, timeout=25)
        r.raise_for_status()
        data = r.json()
        hits = []
        for h in data.get("hits", []) or []:
            if h.get("type") not in (None, "STOCK"):
                continue
            hits.append(normalize_hit(h))
        return [h for h in hits if h["orderBookId"]]

    def chart(self, orderbook_id: str, time_period: str, resolution: str) -> list[dict]:
        r = requests.get(
            CHART_URL.format(orderbook_id=orderbook_id),
            params={"timePeriod": time_period, "resolution": resolution},
            headers=HTTP_HEADERS,
            timeout=25,
        )
        r.raise_for_status()
        data = r.json()
        bars = []
        for b in data.get("ohlc", []) or []:
            if not isinstance(b, dict):
                continue
            ts = b.get("timestamp")
            o, h, l, c = (to_float(b.get(k)) for k in ("open", "high", "low", "close"))
            if ts is None or None in (o, h, l, c):
                continue
            bars.append(
                {
                    "timestamp": int(ts),
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": to_float(b.get("totalVolumeTraded")) or 0.0,
                }
            )
        bars.sort(key=lambda x: x["timestamp"])
        return bars


def split_title(title: str) -> tuple[str, str]:
    """'Ericsson B (ERIC B)' -> ('Ericsson B', 'ERIC B')."""
    title = (title or "").strip()
    if title.endswith(")") and "(" in title:
        i = title.rfind("(")
        return title[:i].strip(), title[i + 1 : -1].strip()
    return title, ""


def normalize_hit(h: dict) -> dict:
    title = (h.get("title") or "").strip()
    name, ticker = split_title(title)
    price = h.get("price") or {}
    return {
        "orderBookId": str(h.get("orderBookId") or h.get("id") or ""),
        "title": title,
        "name": name or title,
        "ticker": ticker,
        "currency": price.get("currency") or "",
        "last": to_float(price.get("last")),
        "changePercent": to_float(price.get("todayChangePercent")),
        "changeValue": to_float(price.get("todayChangeValue")),
        "spread": to_float(price.get("spread")),
        "market": h.get("marketPlaceName") or "",
        "flag": h.get("flagCode") or "",
        "tradeable": bool(h.get("tradeable", True)),
        "urlSlugName": h.get("urlSlugName") or "",
        "description": h.get("description") or "",
    }


# ---------------------------------------------------------------------------
# Indicator math (pure Python)
# ---------------------------------------------------------------------------


def sma(values, period):
    out = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= period:
            s -= values[i - period]
        if i >= period - 1:
            out[i] = s / period
    return out


def ema(values, period):
    out = [None] * len(values)
    if len(values) < period or period <= 0:
        return out
    k = 2.0 / (period + 1)
    e = sum(values[:period]) / period
    out[period - 1] = e
    for i in range(period, len(values)):
        e = values[i] * k + e * (1 - k)
        out[i] = e
    return out


def ema_optional(values, period):
    """EMA over a series that may start with None values."""
    out = [None] * len(values)
    idx = [i for i, v in enumerate(values) if v is not None]
    if len(idx) < period:
        return out
    vals = [values[i] for i in idx]
    k = 2.0 / (period + 1)
    e = sum(vals[:period]) / period
    out[idx[period - 1]] = e
    for j in range(period, len(vals)):
        e = vals[j] * k + e * (1 - k)
        out[idx[j]] = e
    return out


def sma_optional(values, period):
    out = [None] * len(values)
    for i in range(period - 1, len(values)):
        win = values[i - period + 1 : i + 1]
        if all(v is not None for v in win):
            out[i] = sum(win) / period
    return out


def rsi(closes, period=14):
    out = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    out[period] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        out[i + 1] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def true_range(highs, lows, closes):
    trs = [0.0] * len(closes)
    for i in range(len(closes)):
        if i == 0:
            trs[i] = highs[i] - lows[i]
        else:
            trs[i] = max(
                highs[i] - lows[i],
                abs(highs[i] - closes[i - 1]),
                abs(lows[i] - closes[i - 1]),
            )
    return trs


def atr(highs, lows, closes, period=14):
    trs = true_range(highs, lows, closes)
    out = [None] * len(closes)
    if len(trs) < period:
        return out
    a = sum(trs[:period]) / period
    out[period - 1] = a
    for i in range(period, len(trs)):
        a = (a * (period - 1) + trs[i]) / period
        out[i] = a
    return out


def adx(highs, lows, closes, period=14):
    n = len(closes)
    if n <= period:
        return None
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    trs = [0.0] * n
    for i in range(1, n):
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0
        trs[i] = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
    sm_tr = sum(trs[1 : period + 1])
    sm_p = sum(plus_dm[1 : period + 1])
    sm_m = sum(minus_dm[1 : period + 1])
    pdis, mdis, dxs = [], [], []

    def push():
        pdi = 100.0 * sm_p / sm_tr if sm_tr else 0.0
        mdi = 100.0 * sm_m / sm_tr if sm_tr else 0.0
        dx = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0.0
        pdis.append(pdi)
        mdis.append(mdi)
        dxs.append(dx)

    push()
    for i in range(period + 1, n):
        sm_tr = sm_tr - sm_tr / period + trs[i]
        sm_p = sm_p - sm_p / period + plus_dm[i]
        sm_m = sm_m - sm_m / period + minus_dm[i]
        push()
    if len(dxs) < period:
        return None
    adx_val = sum(dxs[:period]) / period
    adx_list = [adx_val]
    for dx in dxs[period:]:
        adx_val = (adx_val * (period - 1) + dx) / period
        adx_list.append(adx_val)
    return {
        "adx": adx_list[-1],
        "adx_prev": adx_list[-2] if len(adx_list) > 1 else adx_list[-1],
        "plus_di": pdis[-1],
        "minus_di": mdis[-1],
    }


def macd(closes, fast=12, slow=26, signal=9):
    ef = ema(closes, fast)
    es = ema(closes, slow)
    line = [None] * len(closes)
    for i in range(len(closes)):
        if ef[i] is not None and es[i] is not None:
            line[i] = ef[i] - es[i]
    sig = ema_optional(line, signal)
    hist = [None] * len(closes)
    for i in range(len(closes)):
        if line[i] is not None and sig[i] is not None:
            hist[i] = line[i] - sig[i]
    return line, sig, hist


def bollinger(closes, period=20, mult=2.0):
    mid = sma(closes, period)
    upper = [None] * len(closes)
    lower = [None] * len(closes)
    pctb = [None] * len(closes)
    width = [None] * len(closes)
    for i in range(period - 1, len(closes)):
        win = closes[i - period + 1 : i + 1]
        m = mid[i]
        var = sum((x - m) ** 2 for x in win) / period
        sd = var ** 0.5
        u, l = m + mult * sd, m - mult * sd
        upper[i], lower[i] = u, l
        width[i] = (u - l) / m * 100.0 if m else 0.0
        pctb[i] = (closes[i] - l) / (u - l) if u != l else 0.5
    return mid, upper, lower, pctb, width


def stochastic(highs, lows, closes, k_period=14, d_period=3):
    n = len(closes)
    k = [None] * n
    for i in range(k_period - 1, n):
        hh = max(highs[i - k_period + 1 : i + 1])
        ll = min(lows[i - k_period + 1 : i + 1])
        k[i] = 100.0 * (closes[i] - ll) / (hh - ll) if hh != ll else 50.0
    d = sma_optional(k, d_period)
    return k, d


def obv_series(closes, volumes):
    obv = [0.0] * len(closes)
    for i in range(1, len(closes)):
        if closes[i] > closes[i - 1]:
            obv[i] = obv[i - 1] + volumes[i]
        elif closes[i] < closes[i - 1]:
            obv[i] = obv[i - 1] - volumes[i]
        else:
            obv[i] = obv[i - 1]
    return obv


def mfi(highs, lows, closes, volumes, period=14):
    n = len(closes)
    if n < period + 1:
        return None
    tp = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(n)]
    pos = [0.0] * n
    neg = [0.0] * n
    for i in range(1, n):
        mf = tp[i] * volumes[i]
        if tp[i] > tp[i - 1]:
            pos[i] = mf
        elif tp[i] < tp[i - 1]:
            neg[i] = mf
    sp = sum(pos[n - period :])
    sn = sum(neg[n - period :])
    if sn == 0:
        return 100.0 if sp > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + sp / sn)


def supertrend(highs, lows, closes, period=10, mult=3.0):
    n = len(closes)
    atr_vals = atr(highs, lows, closes, period)
    if n < period + 1:
        return None, None
    hl2 = [(highs[i] + lows[i]) / 2.0 for i in range(n)]
    prev_fu = prev_fl = None
    prev_dir = 1
    last_st = None
    for i in range(n):
        if atr_vals[i] is None:
            continue
        bu = hl2[i] + mult * atr_vals[i]
        bl = hl2[i] - mult * atr_vals[i]
        if prev_fu is None:
            fu, fl = bu, bl
            direction = 1 if closes[i] >= hl2[i] else -1
        else:
            fu = bu if (bu < prev_fu or closes[i - 1] > prev_fu) else prev_fu
            fl = bl if (bl > prev_fl or closes[i - 1] < prev_fl) else prev_fl
            if prev_dir == 1:
                direction = -1 if closes[i] < fl else 1
            else:
                direction = 1 if closes[i] > fu else -1
        last_st = fl if direction == 1 else fu
        prev_fu, prev_fl, prev_dir = fu, fl, direction
    return last_st, prev_dir


def cci(highs, lows, closes, period=20):
    n = len(closes)
    if n < period:
        return None
    tp = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(n)]
    win = tp[-period:]
    m = sum(win) / period
    md = sum(abs(x - m) for x in win) / period
    if md == 0:
        return 0.0
    return (tp[-1] - m) / (0.015 * md)


def williams_r(highs, lows, closes, period=14):
    if len(closes) < period:
        return None
    hh = max(highs[-period:])
    ll = min(lows[-period:])
    if hh == ll:
        return -50.0
    return -100.0 * (hh - closes[-1]) / (hh - ll)


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def signal_from_score(score: float) -> str:
    if score >= 45:
        return "STRONG BUY"
    if score >= 20:
        return "BUY"
    if score <= -45:
        return "STRONG SELL"
    if score <= -20:
        return "SELL"
    return "HOLD"


def comp(name, value, score, weight, reading):
    return {
        "name": name,
        "value": value,
        "score": round(clamp(score), 3),
        "weight": weight,
        "reading": reading,
    }


def weighted_score(comps) -> float:
    tw = sum(c["weight"] for c in comps)
    if tw <= 0:
        return 0.0
    return round(sum(c["score"] * c["weight"] for c in comps) / tw * 100.0, 1)


def top_reasons(comps, positive=True, limit=4):
    arr = sorted(comps, key=lambda c: c["score"] * c["weight"], reverse=positive)
    out = []
    for c in arr:
        if positive and c["score"] <= 0.1:
            continue
        if not positive and c["score"] >= -0.1:
            continue
        out.append(f"{c['name']}: {c['reading']}")
        if len(out) >= limit:
            break
    return out


def build_swing_components(closes, highs, lows, volumes, price):
    n = len(closes)
    comps = []

    sma20 = sma(closes, 20)
    sma50 = sma(closes, 50)
    sma200 = sma(closes, 200)
    s20, s50, s200 = lastv(sma20), lastv(sma50), lastv(sma200)

    # 1) Trend (weight 20)
    votes = []
    if s200 is not None:
        votes.append(1 if price > s200 else -1)
    if s50 is not None:
        votes.append(1 if price > s50 else -1)
    if s20 is not None and s50 is not None:
        votes.append(1 if s20 > s50 else -1)
    if s50 is not None and s200 is not None:
        votes.append(1 if s50 > s200 else -1)
    t_score = sum(votes) / len(votes) if votes else 0.0
    if t_score >= 0.5:
        t_read = "Uptrend — price above key moving averages"
        if s50 is not None and s200 is not None and s50 > s200:
            t_read += " (SMA50 > SMA200, golden-cross structure)"
    elif t_score <= -0.5:
        t_read = "Downtrend — price below key moving averages"
        if s50 is not None and s200 is not None and s50 < s200:
            t_read += " (SMA50 < SMA200, death-cross structure)"
    else:
        t_read = "Mixed trend — moving averages not aligned"
    t_val = " | ".join(
        [
            f"SMA20 {fmt(s20)}",
            f"SMA50 {fmt(s50)}",
            f"SMA200 {fmt(s200)}",
        ]
    )
    comps.append(comp("Trend (SMA20/50/200)", t_val, t_score, 20, t_read))

    # 2) Price vs EMA20 (weight 10)
    e20s = ema(closes, 20)
    e20 = lastv(e20s)
    e20_prev = e20s[-6] if len(e20s) >= 6 else None
    if e20 is None:
        comps.append(comp("Price vs EMA20", "n/a", 0, 10, "Not enough history"))
    else:
        ascending = e20_prev is not None and e20 > e20_prev
        es = 0.7 * (1 if price > e20 else -1) + 0.3 * (1 if ascending else -1)
        if price > e20 and ascending:
            rd = "Price above rising EMA20 — short-term bullish"
        elif price > e20:
            rd = "Price above EMA20 but EMA20 is falling — weak bounce"
        elif not ascending:
            rd = "Price below falling EMA20 — short-term bearish"
        else:
            rd = "Price below EMA20 but EMA20 is rising — pullback in uptrend"
        comps.append(
            comp(
                "Price vs EMA20",
                f"EMA20 {fmt(e20)} ({'rising' if ascending else 'falling'})",
                es,
                10,
                rd,
            )
        )

    # 3) MACD (weight 15)
    line, sig, hist = macd(closes)
    m_line, m_sig, m_hist = lastv(line), lastv(sig), lastv(hist)
    m_hist_prev = prevv(hist)
    if m_hist is None or m_hist_prev is None or m_line is None or m_sig is None:
        comps.append(comp("MACD (12,26,9)", "n/a", 0, 15, "Not enough history"))
    else:
        ms = 0.0
        ms += 0.5 if m_hist > 0 else -0.5
        ms += 0.25 if m_hist > m_hist_prev else -0.25
        ms += 0.25 if m_line > 0 else -0.25
        if m_hist > 0 and m_hist > m_hist_prev:
            rd = "Bullish — MACD above signal and histogram rising"
        elif m_hist > 0:
            rd = "Bullish but momentum fading (histogram shrinking)"
        elif m_hist < 0 and m_hist < m_hist_prev:
            rd = "Bearish — MACD below signal and histogram falling"
        else:
            rd = "Bearish but momentum improving (histogram rising toward zero)"
        comps.append(
            comp(
                "MACD (12,26,9)",
                f"MACD {m_line:.3f} | signal {m_sig:.3f} | hist {m_hist:+.3f}",
                ms,
                15,
                rd,
            )
        )

    # 4) RSI (weight 15)
    rsi_s = rsi(closes, 14)
    r = lastv(rsi_s)
    r_prev = prevv(rsi_s)
    if r is None:
        comps.append(comp("RSI (14)", "n/a", 0, 15, "Not enough history"))
    else:
        if r >= 80:
            rs, rd = -0.8, "Very overbought (stretched) — high reversal risk"
        elif r >= 70:
            rs, rd = -0.35, "Overbought zone — chasing risk, prefer pullbacks"
        elif r >= 55:
            rs, rd = 0.8, "Bullish momentum zone (55-70)"
        elif r >= 45:
            rs, rd = 0.3, "Neutral-bullish"
        elif r >= 35:
            rs, rd = -0.3, "Neutral-bearish"
        elif r >= 30:
            rs, rd = -0.7, "Weak momentum"
        else:
            rs, rd = 0.35, "Oversold — possible technical rebound, wait for reversal confirmation"
        if r_prev is not None:
            if r > r_prev + 0.5 and 30 <= r <= 70:
                rd += "; rising"
            elif r < r_prev - 0.5 and 30 <= r <= 70:
                rd += "; falling"
        comps.append(comp("RSI (14)", f"{r:.1f}", rs, 15, rd))

    # 5) ADX / DMI (weight 10)
    a = adx(highs, lows, closes, 14)
    if not a:
        comps.append(comp("ADX / DMI (14)", "n/a", 0, 10, "Not enough history"))
    else:
        direction = 1 if a["plus_di"] > a["minus_di"] else -1
        ax = a["adx"]
        if ax >= 25:
            strength = 1.0
        elif ax >= 20:
            strength = 0.6
        else:
            strength = 0.2
        adx_score = direction * strength
        state = "Strong trend" if ax >= 25 else ("Moderate trend" if ax >= 20 else "Weak/ranging market")
        adx_read = (
            f"{state} (ADX {ax:.1f}); +DI {'above' if direction > 0 else 'below'} -DI "
            f"({a['plus_di']:.1f} vs {a['minus_di']:.1f})"
        )
        if ax < 20:
            adx_read += " — trend signals less reliable"
        comps.append(
            comp(
                "ADX / DMI (14)",
                f"ADX {ax:.1f} | +DI {a['plus_di']:.1f} | -DI {a['minus_di']:.1f}",
                adx_score,
                10,
                adx_read,
            )
        )

    # 6) OBV (weight 10)
    if n > 12:
        obv = obv_series(closes, volumes)
        look = min(10, n - 1)
        diff = obv[-1] - obv[-1 - look]
        avg_vol = sum(volumes[-20:]) / min(20, n)
        if abs(diff) < avg_vol * 0.25:
            os_, od = 0.0, "Flat — no clear accumulation/distribution"
        elif diff > 0:
            os_ = clamp(diff / max(1.0, avg_vol * look * 0.12), 0.15, 1.0)
            od = "Rising — accumulation (buyers in control)"
        else:
            os_ = -clamp(-diff / max(1.0, avg_vol * look * 0.12), 0.15, 1.0)
            od = "Falling — distribution (sellers in control)"
        comps.append(
            comp(
                f"OBV ({look}-day slope)",
                f"OBV change {diff / 1e6:+.2f}M",
                os_,
                10,
                od,
            )
        )
    else:
        comps.append(comp("OBV", "n/a", 0, 10, "Not enough history"))

    # 7) Volume confirmation (weight 5)
    if n > 22:
        avg20 = sum(volumes[-21:-1]) / 20.0
        ratio = volumes[-1] / avg20 if avg20 > 0 else 0.0
        price_up = closes[-1] >= closes[-2]
        if ratio >= 1.5:
            vs = 0.8 if price_up else -0.8
            vd = f"High volume ({ratio:.1f}x avg) — {'confirms buying' if price_up else 'confirms selling'}"
        elif ratio <= 0.6:
            vs, vd = 0.0, f"Low volume ({ratio:.1f}x avg) — weak conviction"
        else:
            vs = 0.2 if price_up else -0.2
            vd = f"Normal volume ({ratio:.1f}x avg)"
        comps.append(comp("Volume confirmation", f"{ratio:.2f}x 20-day avg", vs, 5, vd))
    else:
        comps.append(comp("Volume confirmation", "n/a", 0, 5, "Not enough history"))

    # 8) 52-week high/low (weight 5)
    hi52 = max(highs[-252:]) if highs else price
    lo52 = min(lows[-252:]) if lows else price
    if hi52 > 0 and lo52 > 0:
        if hi52 > lo52:
            pos = (price - lo52) / (hi52 - lo52)
        else:
            pos = 0.5
        if price >= hi52 * 0.97:
            h52s, h52d = 0.8, "Near 52-week high — breakout zone (bullish if it clears on volume)"
        elif price <= lo52 * 1.03:
            h52s, h52d = -0.8, "Near 52-week low — breakdown risk (bearish)"
        else:
            h52s = clamp((pos - 0.5) * 1.2, -0.5, 0.5)
            h52d = f"In mid-range ({pos * 100:.0f}% of 52-week range)"
        comps.append(
            comp(
                "52-week High/Low",
                f"{fmt(lo52)} – {fmt(hi52)}",
                h52s,
                5,
                h52d,
            )
        )
    else:
        comps.append(comp("52-week High/Low", "n/a", 0, 5, "Not enough history"))

    # 9) SuperTrend (weight 5)
    st_val, st_dir = supertrend(highs, lows, closes, 10, 3.0)
    if st_dir is None or st_val is None:
        comps.append(comp("SuperTrend (10,3)", "n/a", 0, 5, "Not enough history"))
    else:
        sts = 1.0 if st_dir == 1 else -1.0
        std = ("Uptrend — price above SuperTrend line" if st_dir == 1 else "Downtrend — price below SuperTrend line")
        comps.append(comp("SuperTrend (10,3)", f"{fmt(st_val)}", sts, 5, std))

    # 10) MFI (weight 5)
    mf = mfi(highs, lows, closes, volumes, 14)
    if mf is None:
        comps.append(comp("Money Flow Index (14)", "n/a", 0, 5, "Not enough history"))
    else:
        if mf >= 80:
            mfs, mfd = -0.6, "Overbought money flow — stretched"
        elif mf <= 20:
            mfs, mfd = 0.4, "Oversold money flow — possible rebound"
        else:
            mfs = clamp((mf - 50.0) / 50.0 * 0.7, -0.7, 0.7)
            mfd = "Money flowing in (bullish)" if mfs > 0.1 else ("Money flowing out (bearish)" if mfs < -0.1 else "Balanced money flow")
        comps.append(comp("Money Flow Index (14)", f"{mf:.1f}", mfs, 5, mfd))

    return comps, {
        "sma20": s20,
        "sma50": s50,
        "sma200": s200,
        "ema20": e20,
        "macd": m_line,
        "macd_signal": m_sig,
        "macd_hist": m_hist,
        "rsi": r,
        "adx": a["adx"] if a else None,
        "plus_di": a["plus_di"] if a else None,
        "minus_di": a["minus_di"] if a else None,
        "atr": lastv(atr(highs, lows, closes, 14)),
        "mfi": mf,
        "supertrend": st_val,
        "supertrend_dir": st_dir,
    }


def build_intraday_components(bars, swing_score, swing_signal, price):
    comps = []
    n = len(bars)
    if n == 0:
        return comps, {"vwap": None, "atr": None, "bars": 0}

    closes = [b["close"] for b in bars]
    highs = [b["high"] for b in bars]
    lows = [b["low"] for b in bars]
    opens = [b["open"] for b in bars]
    volumes = [b["volume"] for b in bars]

    # 1) VWAP (weight 20)
    tps = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(n)]
    cum_v = sum(volumes)
    if cum_v > 0:
        vwap = sum(tp * v for tp, v in zip(tps, volumes)) / cum_v
    else:
        vwap = sum(closes) / n
    if vwap > 0:
        pct = (price - vwap) / vwap * 100.0
        vscore = 1.0 if price > vwap else -1.0
        if price > vwap:
            vread = f"Above VWAP — buyers in control ({pct:+.2f}%)"
        else:
            vread = f"Below VWAP — sellers in control ({pct:+.2f}%)"
        comps.append(comp("VWAP (session)", f"VWAP {fmt(vwap)} | price {fmt(price)}", vscore, 20, vread))
    else:
        comps.append(comp("VWAP (session)", "n/a", 0, 20, "No VWAP available"))

    # 2) EMA9 / EMA20 (weight 15)
    e9s = ema(closes, 9)
    e20s = ema(closes, 20)
    e9, e20 = lastv(e9s), lastv(e20s)
    if e9 is None or e20 is None:
        comps.append(comp("EMA9 / EMA20 (intraday)", "n/a", 0, 15, "Not enough intraday bars"))
    else:
        e9_prev = e9s[-4] if len(e9s) >= 4 else None
        rising = e9_prev is not None and e9 > e9_prev
        es = 0.8 * (1 if e9 > e20 else -1) + 0.2 * (1 if rising else -1)
        if e9 > e20 and rising:
            erd = "EMA9 above rising EMA20 — short-term uptrend"
        elif e9 > e20:
            erd = "EMA9 above EMA20 but flattening"
        elif not rising:
            erd = "EMA9 below falling EMA20 — short-term downtrend"
        else:
            erd = "EMA9 below EMA20 but turning up — possible bounce"
        comps.append(
            comp(
                "EMA9 / EMA20 (intraday)",
                f"EMA9 {fmt(e9)} | EMA20 {fmt(e20)}",
                es,
                15,
                erd,
            )
        )

    # 3) Intraday MACD (weight 12)
    line, sig, hist = macd(closes)
    m_line, m_sig, m_hist = lastv(line), lastv(sig), lastv(hist)
    m_hist_prev = prevv(hist)
    if m_hist is None or m_hist_prev is None or m_line is None or m_sig is None:
        comps.append(comp("MACD (intraday)", "n/a", 0, 12, "Not enough intraday bars for MACD"))
    else:
        ms = (0.5 if m_hist > 0 else -0.5) + (0.25 if m_hist > m_hist_prev else -0.25) + (0.25 if m_line > 0 else -0.25)
        if m_hist > 0 and m_hist > m_hist_prev:
            mrd = "Bullish — histogram positive and rising"
        elif m_hist > 0:
            mrd = "Positive but fading (histogram shrinking)"
        elif m_hist < 0 and m_hist < m_hist_prev:
            mrd = "Bearish — histogram negative and falling"
        else:
            mrd = "Negative but improving (histogram rising)"
        comps.append(
            comp(
                "MACD (intraday)",
                f"MACD {m_line:.3f} | signal {m_sig:.3f} | hist {m_hist:+.3f}",
                ms,
                12,
                mrd,
            )
        )

    # 4) Intraday RSI (weight 10)
    rs = rsi(closes, 14)
    r = lastv(rs)
    if r is None:
        comps.append(comp("RSI (intraday)", "n/a", 0, 10, "Not enough intraday bars"))
    else:
        if r >= 80:
            rsc, rrd = -0.8, "Very overbought — reversal/chase risk"
        elif r >= 70:
            rsc, rrd = -0.35, "Overbought — momentum strong but stretched"
        elif r >= 55:
            rsc, rrd = 0.8, "Bullish momentum"
        elif r >= 45:
            rsc, rrd = 0.1, "Neutral"
        elif r >= 30:
            rsc, rrd = -0.4, "Weak momentum"
        else:
            rsc, rrd = 0.3, "Oversold — bounce possible, wait for confirmation"
        comps.append(comp("RSI (intraday)", f"{r:.1f}", rsc, 10, rrd))

    # 5) Momentum / ROC (weight 8)
    if n >= 7:
        roc = (closes[-1] / closes[-7] - 1.0) * 100.0 if closes[-7] else 0.0
        rcs = clamp(roc / 0.6, -1.0, 1.0)
        rcd = f"{'Positive' if roc >= 0 else 'Negative'} 30-min momentum ({roc:+.2f}%)"
        comps.append(comp("Momentum (last 6 bars)", f"{roc:+.2f}%", rcs, 8, rcd))
    else:
        comps.append(comp("Momentum (last 6 bars)", "n/a", 0, 8, "Not enough intraday bars"))

    # 6) Volume surge (weight 10)
    if n >= 5:
        last_bar_time = datetime.fromtimestamp(bars[-1]["timestamp"] / 1000.0, STOCKHOLM).time()
        if last_bar_time >= dtime(17, 15):
            # The 17:20-17:30 bar contains the closing auction and is always a volume spike,
            # which says nothing about intraday buying/selling pressure.
            comps.append(
                comp(
                    "Volume surge (last bar)",
                    f"closing auction bar ({last_bar_time.strftime('%H:%M')})",
                    0.0,
                    10,
                    "Closing auction volume is not treated as a directional signal",
                )
            )
        else:
            prev_slice = volumes[max(0, n - 21) : n - 1]
            avg_bar_vol = sum(prev_slice) / len(prev_slice) if prev_slice else 0.0
            ratio = volumes[-1] / avg_bar_vol if avg_bar_vol > 0 else 0.0
            bullish_bar = closes[-1] >= opens[-1]
            if ratio >= 1.5:
                vs2 = 0.8 if bullish_bar else -0.8
                vrd = f"High volume surge ({ratio:.1f}x avg) — {'buyers stepping in' if bullish_bar else 'sellers stepping in'}"
            elif ratio <= 0.6:
                vs2, vrd = 0.0, f"Low volume ({ratio:.1f}x avg) — weak conviction"
            else:
                vs2 = 0.2 if bullish_bar else -0.2
                vrd = f"Normal volume ({ratio:.1f}x avg)"
            comps.append(comp("Volume surge (last bar)", f"{ratio:.2f}x 20-bar avg", vs2, 10, vrd))
    else:
        comps.append(comp("Volume surge (last bar)", "n/a", 0, 10, "Not enough intraday bars"))

    # 7) Stochastic intraday (weight 8)
    ks, ds = stochastic(highs, lows, closes, 14, 3)
    k, d = lastv(ks), lastv(ds)
    if k is None or d is None:
        comps.append(comp("Stochastic (intraday)", "n/a", 0, 8, "Not enough intraday bars"))
    else:
        if k >= 80 and k < d:
            ss, sd = -0.8, "Overbought and turning down"
        elif k >= 80:
            ss, sd = -0.4, "Overbought zone"
        elif k <= 20 and k > d:
            ss, sd = 0.8, "Oversold and turning up"
        elif k <= 20:
            ss, sd = 0.4, "Oversold zone"
        elif k > d:
            ss, sd = 0.7, "Bullish crossover (%K above %D)"
        else:
            ss, sd = -0.7, "Bearish crossover (%K below %D)"
        comps.append(comp("Stochastic (intraday)", f"%K {k:.1f} | %D {d:.1f}", ss, 8, sd))

    # 8) Daily trend overlay (weight 12)
    overlay = clamp(swing_score / 100.0, -1.0, 1.0)
    od = f"Daily swing score {swing_score:+.1f} ({swing_signal})"
    if overlay > 0.2:
        od += " — daily tailwind"
    elif overlay < -0.2:
        od += " — daily headwind"
    comps.append(comp("Daily trend filter", swing_signal, overlay, 12, od))

    intr_atr = lastv(atr(highs, lows, closes, 14))
    return comps, {"vwap": vwap, "atr": intr_atr, "bars": n}


def build_recommendation(price, swing_score, swing_sig, intra_score, intra_sig, combined, plan, market_open):
    not_open_note = "" if market_open else " Market is currently closed (approx. hours) — treat this as a plan for the next session."
    if intra_score >= 25 and swing_score > -40:
        strategy = "DAY_TRADE"
        action = "STRONG BUY" if intra_score >= 45 else "BUY"
        text = (
            f"Day-trade setup: intraday score {intra_score:+.1f} ({intra_sig}) with daily backdrop {swing_sig}. "
            f"Buy near {fmt(price)}, take profit around {fmt(plan['day_target'])}, stop-loss around {fmt(plan['day_stop'])}. "
            f"Sell later in the session if the target is reached; exit if the stop breaks."
        )
    elif swing_score >= 20 and intra_score >= 0:
        strategy = "SWING_HOLD"
        action = "STRONG BUY" if swing_score >= 45 else "BUY"
        text = (
            f"Swing buy / hold 3-4 days: daily score {swing_score:+.1f} ({swing_sig}) and intraday confirms ({intra_score:+.1f}). "
            f"Entry near {fmt(price)}, swing stop {fmt(plan['swing_stop'])}, target {fmt(plan['swing_target'])}. "
            f"If it dips but the daily score stays positive, the indicators favour holding for a rebound over 3-4 days."
        )
    elif swing_score >= 20 and intra_score < 0:
        strategy = "SWING_WAIT"
        action = "BUY ON PULLBACK"
        text = (
            f"Daily trend is still positive ({swing_score:+.1f}, {swing_sig}) but intraday momentum is weak ({intra_score:+.1f}). "
            f"Wait for price to reclaim VWAP/EMA9, or buy a small position near support; hold up to 3-4 days, "
            f"stop at {fmt(plan['swing_stop'])}, target {fmt(plan['swing_target'])}."
        )
    elif combined <= -20 or (swing_score <= -20 and intra_score <= -20):
        strategy = "SELL_AVOID"
        action = "SELL / AVOID"
        text = (
            f"Bearish signals dominate (combined {combined:+.1f}, daily {swing_score:+.1f}, intraday {intra_score:+.1f}). "
            f"Avoid new buys; if you hold, consider reducing/exiting and re-enter only after the daily score turns positive."
        )
    else:
        strategy = "WAIT"
        action = "HOLD / WAIT"
        text = (
            f"Mixed signals (daily {swing_score:+.1f} {swing_sig}, intraday {intra_score:+.1f} {intra_sig}). "
            f"No clear edge right now — wait for a BUY/SELL trigger before acting."
        )
    return strategy, action, text + not_open_note


def analyze_symbol(item, daily, intraday, quote, intraday_note=""):
    if len(daily) < 30:
        raise ValueError("Not enough daily history from Avanza for this instrument")
    closes = [b["close"] for b in daily]
    highs = [b["high"] for b in daily]
    lows = [b["low"] for b in daily]
    volumes = [b["volume"] for b in daily]

    quote = quote or {}
    price = quote.get("last")
    if price is None and intraday:
        price = intraday[-1]["close"]
    if price is None:
        price = closes[-1]

    # Daily / swing
    swing_comps, ind = build_swing_components(closes, highs, lows, volumes, price)
    swing_score = weighted_score(swing_comps)
    swing_sig = signal_from_score(swing_score)

    # Intraday / day trade
    intra_comps, intra_ind = build_intraday_components(intraday, swing_score, swing_sig, price)
    intra_score = weighted_score(intra_comps) if intra_comps else 0.0
    intra_sig = signal_from_score(intra_score)

    combined = round(0.6 * swing_score + 0.4 * intra_score, 1)
    overall_sig = signal_from_score(combined)

    atr_d = ind.get("atr") or price * 0.02
    atr_i = intra_ind.get("atr") or price * 0.006
    day_risk = max(1.6 * atr_i, price * 0.004)
    day_stop = max(0.01, price - day_risk)
    day_target = price + 1.5 * day_risk
    swing_risk = max(1.5 * atr_d, price * 0.01)
    swing_stop = max(0.01, price - swing_risk)
    swing_target = price + 2.0 * swing_risk

    plan = {
        "entry": round(price, 2),
        "day_stop": round(day_stop, 2),
        "day_target": round(day_target, 2),
        "day_risk_pct": round(day_risk / price * 100.0, 2) if price else None,
        "day_reward_risk": 1.5,
        "swing_stop": round(swing_stop, 2),
        "swing_target": round(swing_target, 2),
        "swing_risk_pct": round(swing_risk / price * 100.0, 2) if price else None,
        "swing_reward_risk": round(2.0 * swing_risk / swing_risk, 2) if swing_risk else None,
        "atr_daily": round(atr_d, 3),
        "atr_intraday": round(atr_i, 3),
        "vwap": round(intra_ind["vwap"], 3) if intra_ind.get("vwap") else None,
    }

    mkt_open = market_open_approx()
    strategy, action, text = build_recommendation(
        price, swing_score, swing_sig, intra_score, intra_sig, combined, plan, mkt_open
    )

    holding_note = ""
    if strategy in ("SWING_HOLD", "SWING_WAIT"):
        holding_note = (
            f" If you already hold and are down: daily score {swing_score:+.1f} still supports a possible rebound within "
            f"3-4 days; keep the swing stop at {fmt(swing_stop)} and avoid averaging down below it."
        )

    return {
        "orderBookId": item["orderBookId"],
        "name": item["name"],
        "ticker": item.get("ticker", ""),
        "title": item.get("title") or item["name"],
        "currency": quote.get("currency") or item.get("currency") or "",
        "market": quote.get("market") or item.get("market") or "",
        "flag": quote.get("flag") or item.get("flag") or "",
        "query": item.get("query", ""),
        "price": round(price, 3),
        "change_percent": quote.get("changePercent"),
        "change_value": quote.get("changeValue"),
        "updated_at": now_iso(),
        "epoch": time.time(),
        "market_open": mkt_open,
        "daily_bars": len(daily),
        "intraday_bars": len(intraday),
        "intraday_note": intraday_note,
        "swing_score": swing_score,
        "swing_signal": swing_sig,
        "intraday_score": intra_score,
        "intraday_signal": intra_sig,
        "combined_score": combined,
        "overall_signal": overall_sig,
        "strategy": strategy,
        "action": action,
        "recommendation": text + holding_note,
        "trade_plan": plan,
        "swing_components": swing_comps,
        "intraday_components": intra_comps,
        "reasons_bullish": top_reasons(swing_comps + intra_comps, True, 4),
        "reasons_bearish": top_reasons(swing_comps + intra_comps, False, 4),
        "indicators": {
            "sma20": ind.get("sma20"),
            "sma50": ind.get("sma50"),
            "sma200": ind.get("sma200"),
            "ema20": ind.get("ema20"),
            "macd": ind.get("macd"),
            "macd_signal": ind.get("macd_signal"),
            "macd_hist": ind.get("macd_hist"),
            "rsi": ind.get("rsi"),
            "adx": ind.get("adx"),
            "plus_di": ind.get("plus_di"),
            "minus_di": ind.get("minus_di"),
            "atr": ind.get("atr"),
            "mfi": ind.get("mfi"),
            "supertrend": ind.get("supertrend"),
            "supertrend_dir": ind.get("supertrend_dir"),
            "vwap": intra_ind.get("vwap"),
        },
    }


# ---------------------------------------------------------------------------
# Data fetching helpers
# ---------------------------------------------------------------------------


def bar_date(bar):
    return datetime.fromtimestamp(bar["timestamp"] / 1000.0, STOCKHOLM).date()


def latest_session(bars):
    if not bars:
        return []
    last_day = max(bar_date(b) for b in bars)
    return [b for b in bars if bar_date(b) == last_day]


def fetch_market_data(client, orderbook_id):
    daily = [b for b in client.chart(orderbook_id, "one_year", "day") if b["close"] > 0]
    today = now_local().date()
    try:
        t = [b for b in client.chart(orderbook_id, "today", "five_minutes") if bar_date(b) == today]
    except Exception:
        t = []

    if len(t) >= 20:
        return daily, t, "Today's session, 5-minute bars"

    try:
        week = client.chart(orderbook_id, "one_week", "ten_minutes")
        sess = latest_session(week)
    except Exception:
        sess = []

    if sess and len(sess) > len(t):
        day = bar_date(sess[-1])
        if day == today:
            note = "Today's session, 10-minute bars"
        else:
            note = f"Latest session {day.isoformat()} (market closed today or pre-open), 10-minute bars"
        return daily, sess, note
    if t:
        return daily, t, "Today's session, 5-minute bars"
    return daily, [], "No intraday bars available"


def fetch_quote(client, item):
    oid = item["orderBookId"]
    candidates = [item.get("title"), item.get("ticker"), item.get("name"), item.get("query")]
    seen = set()
    for q in candidates:
        q = (q or "").strip()
        if not q or q in seen:
            continue
        seen.add(q)
        try:
            hits = client.search(q, 10)
        except Exception:
            continue
        for h in hits:
            if h["orderBookId"] == oid:
                return h
    return {}


def item_from_hit(hit, query):
    return {
        "orderBookId": hit["orderBookId"],
        "query": query or hit.get("name") or hit.get("title") or "",
        "title": hit.get("title") or hit.get("name") or hit["orderBookId"],
        "name": hit.get("name") or hit.get("title") or hit["orderBookId"],
        "ticker": hit.get("ticker") or "",
        "currency": hit.get("currency") or "",
        "market": hit.get("market") or "",
        "flag": hit.get("flag") or "",
        "added_at": now_iso(),
    }


def clean_error(exc) -> str:
    s = str(exc)
    return s[:300] if s else exc.__class__.__name__


# ---------------------------------------------------------------------------
# Engine: watchlist, background refresh, alerts, state persistence
# ---------------------------------------------------------------------------


class SignalEngine:
    def __init__(self, client: AvanzaClient, state_file: str, refresh_seconds: int = 600, log=print):
        self.client = client
        self.state_file = state_file
        self.refresh_seconds = max(30, int(refresh_seconds))
        self.log = log
        self.lock = threading.RLock()
        self._refresh_lock = threading.Lock()
        self.watchlist = []
        self.analyses = {}
        self.alerts = []
        self.last_refresh = None
        self.refreshing = False
        self.last_error = None
        self._load()
        # If shares were restored from disk, refresh them right after startup instead of
        # showing possibly stale saved analyses for another full interval.
        self.next_refresh_epoch = time.time() + (1.0 if self.watchlist else self.refresh_seconds)

    # -- persistence --------------------------------------------------------
    def _load(self):
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            wl = data.get("watchlist") or []
            self.watchlist = [w for w in wl if isinstance(w, dict) and w.get("orderBookId")]
            an = data.get("analyses") or {}
            self.analyses = an if isinstance(an, dict) else {}
            al = data.get("alerts") or []
            self.alerts = al[-100:][::-1] if isinstance(al, list) else []
            self.last_refresh = data.get("last_refresh")
            if self.watchlist:
                self.log(f"Loaded {len(self.watchlist)} tracked share(s) from previous session")
        except FileNotFoundError:
            pass
        except Exception as e:
            self.log(f"Could not load {self.state_file}: {clean_error(e)}")

    def _save(self):
        with self.lock:
            payload = {
                "watchlist": list(self.watchlist),
                "analyses": dict(self.analyses),
                "alerts": list(reversed(self.alerts[-100:])),
                "last_refresh": self.last_refresh,
            }
        tmp = self.state_file + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_file)
        except Exception as e:
            self.log(f"Could not save state: {clean_error(e)}")

    # -- fetching / analysis ------------------------------------------------
    def _fetch_analysis(self, item: dict) -> dict:
        oid = item["orderBookId"]
        daily, intraday, note = fetch_market_data(self.client, oid)
        quote = fetch_quote(self.client, item)
        if quote:
            item["currency"] = quote.get("currency") or item.get("currency", "")
            item["market"] = quote.get("market") or item.get("market", "")
            item["flag"] = quote.get("flag") or item.get("flag", "")
        return analyze_symbol(item, daily, intraday, quote, note)

    def _store_analysis(self, item: dict, analysis: dict, alert: bool = True):
        oid = item["orderBookId"]
        with self.lock:
            prev = self.analyses.get(oid)
            self.analyses[oid] = analysis
            if alert and prev and prev.get("overall_signal"):
                old = prev["overall_signal"]
                new = analysis["overall_signal"]
                old_action = prev.get("action") or ""
                new_action = analysis.get("action") or ""
                trigger = {"STRONG BUY", "BUY", "SELL", "STRONG SELL"}
                trigger_actions = {"BUY", "STRONG BUY", "SELL / AVOID"}
                overall_changed = old != new and (old in trigger or new in trigger)
                action_changed = (
                    old_action != new_action
                    and (old_action in trigger_actions or new_action in trigger_actions)
                )
                if overall_changed or action_changed:
                    if overall_changed:
                        from_label, to_label = old, new
                        if action_changed and new_action:
                            to_label = f"{new} / {new_action}"
                    else:
                        from_label, to_label = old_action, new_action
                    alert_obj = {
                        "time": analysis["updated_at"],
                        "epoch": time.time(),
                        "orderBookId": oid,
                        "name": analysis["name"],
                        "from": from_label,
                        "to": to_label,
                        "price": analysis["price"],
                        "currency": analysis["currency"],
                        "score": analysis["combined_score"],
                        "message": f"{analysis['name']}: {from_label} -> {to_label} at {analysis['price']} {analysis['currency']}".strip(),
                    }
                    self.alerts.insert(0, alert_obj)
                    self.alerts = self.alerts[:100]
                    self.log(f"ALERT {alert_obj['message']} ({analysis['strategy']})")

    def _store_error(self, item: dict, exc: Exception):
        oid = item["orderBookId"]
        msg = clean_error(exc)
        with self.lock:
            prev = self.analyses.get(oid)
            if prev and prev.get("swing_score") is not None:
                stale = dict(prev)
                stale["error"] = msg
                self.analyses[oid] = stale
            else:
                self.analyses[oid] = {
                    "orderBookId": oid,
                    "name": item.get("name") or item.get("title") or oid,
                    "ticker": item.get("ticker") or "",
                    "currency": item.get("currency") or "",
                    "query": item.get("query") or "",
                    "error": msg,
                    "updated_at": now_iso(),
                }

    def _refresh_item_inner(self, item: dict, alert: bool = True):
        try:
            analysis = self._fetch_analysis(item)
        except Exception as e:
            self._store_error(item, e)
            self.last_error = f"{item.get('name', item.get('orderBookId'))}: {clean_error(e)}"
            self.log(f"ERROR refreshing {item.get('name', item.get('orderBookId'))}: {clean_error(e)}")
            return None
        self._store_analysis(item, analysis, alert=alert)
        return analysis

    def refresh_one(self, item: dict, alert: bool = True):
        with self._refresh_lock:
            return self._refresh_item_inner(item, alert=alert)

    def refresh_all(self) -> bool:
        if not self._refresh_lock.acquire(blocking=False):
            return False
        try:
            with self.lock:
                items = list(self.watchlist)
                self.refreshing = True
            had_error = False
            for item in items:
                res = self._refresh_item_inner(item, alert=True)
                if res is None:
                    had_error = True
            with self.lock:
                self.last_refresh = now_iso()
                self.next_refresh_epoch = time.time() + self.refresh_seconds
                self.refreshing = False
                if not had_error:
                    self.last_error = None
                count = len(self.watchlist)
            self._save()
            if count:
                self.log(f"Refreshed {count} share(s) at {now_local().strftime('%H:%M:%S')}")
            return True
        finally:
            with self.lock:
                self.refreshing = False
            self._refresh_lock.release()

    # -- watchlist actions --------------------------------------------------
    def search_suggestions(self, query: str, limit: int = 8):
        try:
            hits = self.client.search(query, limit)
        except Exception as e:
            self.log(f"Search error: {clean_error(e)}")
            return []
        return hits[:limit]

    def add(self, query: str = "", orderbook_id: str = "") -> bool:
        query = (query or "").strip()
        oid = str(orderbook_id or "").strip()
        if not query and not oid:
            raise ValueError("Type a share name or ticker first")
        hits = self.client.search(query or oid, 15)
        hit = None
        if oid:
            hit = next((h for h in hits if h["orderBookId"] == oid), None)
            if hit is None:
                raise ValueError("That stock was not found in the latest search results, please try again")
        else:
            tradeable = [h for h in hits if h.get("tradeable")]
            pool = tradeable or hits
            if not pool:
                raise ValueError(f"No stock found for '{query}'")
            hit = pool[0]
        item = item_from_hit(hit, query or hit["name"])
        with self.lock:
            if any(w["orderBookId"] == item["orderBookId"] for w in self.watchlist):
                return False
            was_empty = not self.watchlist
            self.watchlist.append(item)
            if was_empty:
                # Start a fresh 10-minute schedule once the first share is tracked.
                self.next_refresh_epoch = time.time() + self.refresh_seconds
        self.log(f"Added {item['name']} ({item['orderBookId']}), fetching data...")
        self.refresh_one(item, alert=False)
        with self.lock:
            self.last_refresh = now_iso()
        self._save()
        return True

    def remove(self, orderbook_id: str):
        with self.lock:
            self.watchlist = [w for w in self.watchlist if w["orderBookId"] != orderbook_id]
            self.analyses.pop(orderbook_id, None)
        self._save()

    def snapshot(self) -> dict:
        with self.lock:
            items = []
            for w in self.watchlist:
                a = self.analyses.get(w["orderBookId"])
                if a is None:
                    a = {
                        "orderBookId": w["orderBookId"],
                        "name": w.get("name") or w.get("title") or w["orderBookId"],
                        "ticker": w.get("ticker") or "",
                        "currency": w.get("currency") or "",
                        "query": w.get("query") or "",
                        "pending": True,
                    }
                items.append(a)
            return {
                "watchlist": items,
                "alerts": list(self.alerts[:50]),
                "refresh_interval": self.refresh_seconds,
                "last_refresh": self.last_refresh,
                "next_refresh_epoch": self.next_refresh_epoch,
                "refreshing": self.refreshing,
                "last_error": self.last_error,
                "now_epoch": time.time(),
                "server_time": now_iso(),
                "market_open": market_open_approx(),
            }


def worker_loop(engine: SignalEngine, stop_event: threading.Event, log=print):
    """Background scheduler: runs refresh_all whenever next_refresh_epoch is due."""
    while not stop_event.is_set():
        with engine.lock:
            has_items = bool(engine.watchlist)
            due = engine.next_refresh_epoch
        now = time.time()
        if has_items and now >= due:
            try:
                engine.refresh_all()
            except Exception as e:
                log(f"Background refresh error: {clean_error(e)}")
                traceback.print_exc()
            continue
        # Sleep in short slices so the loop notices newly added shares and stop requests quickly.
        stop_event.wait(max(0.2, min(1.0, (due - now) if has_items else 1.0)))


# ---------------------------------------------------------------------------
# Local web server
# ---------------------------------------------------------------------------


class DashboardHandler(BaseHTTPRequestHandler):
    engine: SignalEngine = None  # type: ignore[assignment]

    def log_message(self, fmt, *args):  # keep console quiet
        return

    def _send(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, status: int = 200):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1_000_000))
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            try:
                with open(UI_FILE, "rb") as f:
                    html = f.read()
            except FileNotFoundError:
                html = b"<h1>avanza_ui.html not found</h1><p>Keep avanza_ui.html next to avanza.py.</p>"
            self._send(200, html, "text/html; charset=utf-8")
            return
        if path == "/api/state":
            self._json(self.engine.snapshot())
            return
        if path == "/api/search":
            qs = parse_qs(parsed.query)
            q = (qs.get("q") or [""])[0]
            self._json({"hits": self.engine.search_suggestions(q, 8) if q.strip() else []})
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/watchlist":
            body = self._read_json()
            try:
                self.engine.add(query=body.get("query", ""), orderbook_id=body.get("orderBookId", ""))
                self._json(self.engine.snapshot())
            except ValueError as e:
                self._json({"error": str(e)}, 400)
            except Exception as e:
                self._json({"error": "Could not add share: " + clean_error(e)}, 502)
            return
        if path == "/api/refresh":
            try:
                self.engine.refresh_all()
                self._json(self.engine.snapshot())
            except Exception as e:
                self._json({"error": clean_error(e), "state": self.engine.snapshot()}, 500)
            return
        self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/watchlist/"):
            oid = unquote(path[len("/api/watchlist/") :]).strip("/")
            if oid:
                self.engine.remove(oid)
            self._json(self.engine.snapshot())
            return
        self._json({"error": "not found"}, 404)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def print_analysis(a: dict):
    print("=" * 72)
    print(f"{a['name']} ({a.get('ticker', '')})   price {fmt(a['price'])} {a.get('currency', '')}")
    print(
        f"Overall: {a['overall_signal']} (combined {a['combined_score']:+.1f}) | "
        f"Swing: {a['swing_signal']} ({a['swing_score']:+.1f}) | "
        f"Intraday: {a['intraday_signal']} ({a['intraday_score']:+.1f})"
    )
    print(f"Action: {a['action']}  |  Strategy: {a['strategy']}  |  Market open: {a['market_open']}")
    print(a["recommendation"])
    p = a["trade_plan"]
    print(
        f"Plan: entry {p['entry']} | day stop {p['day_stop']} / target {p['day_target']} | "
        f"swing stop {p['swing_stop']} / target {p['swing_target']}"
    )
    print("Bullish: " + ("; ".join(a["reasons_bullish"]) or "-"))
    print("Bearish: " + ("; ".join(a["reasons_bearish"]) or "-"))


def run_analyze(query: str) -> int:
    client = AvanzaClient()
    hits = client.search(query, 10)
    tradeable = [h for h in hits if h.get("tradeable")]
    pool = tradeable or hits
    if not pool:
        print(f"No stock found for '{query}'")
        return 1
    hit = pool[0]
    item = item_from_hit(hit, query)
    daily, intraday, note = fetch_market_data(client, item["orderBookId"])
    quote = fetch_quote(client, item)
    a = analyze_symbol(item, daily, intraday, quote, note)
    print_analysis(a)
    print(f"Data: {a['daily_bars']} daily bars, {a['intraday_bars']} intraday bars ({note})")
    return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="Avanza local technical-signal dashboard")
    ap.add_argument("--host", default="127.0.0.1", help="Host to bind (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8080, help="Port to listen on (default 8080)")
    ap.add_argument("--refresh", type=int, default=600, help="Background refresh interval in seconds (default 600 = 10 min)")
    ap.add_argument("--analyze", metavar="QUERY", help="Analyze one share once in the terminal and exit")
    ap.add_argument("--no-browser", action="store_true", help="Do not open the browser automatically")
    args = ap.parse_args()

    if args.analyze:
        try:
            return run_analyze(args.analyze)
        except Exception as e:
            print("Analysis failed: " + clean_error(e))
            return 1

    engine = SignalEngine(AvanzaClient(), STATE_FILE, refresh_seconds=args.refresh)
    DashboardHandler.engine = engine
    stop_event = threading.Event()
    worker = threading.Thread(target=worker_loop, args=(engine, stop_event, print), daemon=True)
    worker.start()

    httpd = None
    chosen_port = args.port
    for port in range(args.port, args.port + 11):
        try:
            httpd = ThreadingHTTPServer((args.host, port), DashboardHandler)
            chosen_port = port
            break
        except OSError:
            continue
    if httpd is None:
        print(f"Could not bind a port in range {args.port}-{args.port + 10}")
        stop_event.set()
        return 1

    url = f"http://{args.host}:{chosen_port}/"
    print("=" * 72)
    print(" Avanza Signal Dashboard")
    print(f" URL: {url}")
    print(f" Background refresh: every {engine.refresh_seconds} seconds (auto-alerts on signal change)")
    print(" Press Ctrl+C to stop")
    print("=" * 72)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop_event.set()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)

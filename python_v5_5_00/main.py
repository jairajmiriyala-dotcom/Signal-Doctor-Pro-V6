# ============================================================
# SIGNAL DOCTOR PRO V5.4.99 — PIPELINE SYNC & RELEASE POLISH
# ============================================================

import csv
from contextlib import contextmanager
import gzip
import json
import math
import os
import shutil
import time as _time
import threading
import traceback
import hashlib
import uuid
import sqlite3
import logging
import re
import subprocess
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

SDP_BUILD_VERSION = "5.5.00-APK-ONLY-FOREGROUND-SERVICE"
SDP_UI_BUILD_LABEL = "V5_5_00_APK_ONLY_FOREGROUND_SERVICE"

# Firebase project configuration is injected at build/runtime; do not commit API keys.
# Set SDP_FIREBASE_WEB_API_KEY in the build environment or configure the encrypted local vault.
FIREBASE_PROJECT_ID = 'signal-doctor-pro-7adcb'
try:
    from firebase_build_config import FIREBASE_WEB_API_KEY as _BUILD_FIREBASE_WEB_API_KEY
except Exception:
    _BUILD_FIREBASE_WEB_API_KEY = ""

FIREBASE_WEB_API_KEY = (
    os.environ.get("SDP_FIREBASE_WEB_API_KEY", "").strip()
    or str(_BUILD_FIREBASE_WEB_API_KEY or "").strip()
)
# Testing backend endpoints; configure after deploying Firebase Functions.
ADMIN_OVERVIEW_URL = ""

# Embedded signal-quality engine (standalone; no companion module needed)
"""
Signal Doctor Pro — Signal Quality Engine (standalone integration module)
Python 3 compatible; no Kivy dependency.

Scoring is a heuristic ranking system, NOT a probability of profit.
Call evaluate_signal(features) with normalized market features.
"""

# --- 5-minute-scale thresholds (V3.1: previous values were daily-scale) ---
ATR_MIN_PCT = 0.05          # 5m ATR below this = dead/illiquid
ATR_MAX_PCT = 1.50          # 5m ATR above this = disorderly
ATR_WARN_PCT = 0.80         # guardrail: elevated 5m volatility
EXTENSION_GATE_PCT = 2.0    # hard gate: distance from EMA20
EXTENSION_WARN_PCT = 1.0    # guardrail: late-entry risk
MIN_5M_TURNOVER = 200000.0  # avg 5m traded value (Rs) for liquidity_ok


def _num(value, default=None):
    if isinstance(value, bool):
        return default
    try:
        n = float(value)
        if n != n or n in (float("inf"), float("-inf")):
            return default
        return n
    except (TypeError, ValueError):
        return default


def _bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "confirmed", "bullish", "bearish")
    return bool(value)


def evaluate_signal(features):
    """Conservative quality ranking. Scores are not win probabilities."""
    f = features or {}
    direction = str(f.get("direction", "LONG")).upper()
    if direction != "LONG":
        return _result(0, "F", "NO TRADE", "LONG", ["LONG_ONLY_POLICY: SHORT direction is disabled"], {}, False)
    price = _num(f.get("price"))
    if price is None or price <= 0:
        return _result(0, "F", "NO TRADE", direction, ["Missing/invalid price"], {}, False)

    reasons, components, gates = [], {}, []
    total = 0.0
    critical = ("ema9", "ema20", "rsi", "rvol", "vwap", "rr_t1", "atr_pct", "candle_close_location")
    valid_count = sum(_num(f.get(k)) is not None for k in critical)
    data_quality = round(valid_count / len(critical) * 100)

    # Trend alignment (20). Missing EMA/MTF values are never silently treated as neutral.
    ema9, ema20, ema50 = (_num(f.get(k)) for k in ("ema9", "ema20", "ema50"))
    trend_score = 0
    if ema9 is not None and ema20 is not None and ema9 > 0 and ema20 > 0:
        partial = (ema9 > ema20) if direction == "LONG" else (ema9 < ema20)
        if ema50 is not None and ema50 > 0:
            aligned = (ema9 > ema20 > ema50) if direction == "LONG" else (ema9 < ema20 < ema50)
            trend_score = 12 if aligned else (4 if partial else 0)
        else:
            trend_score = 8 if partial else 0
            reasons.append("EMA50 unavailable in early session; trend score uses EMA9/EMA20 only")
    else:
        reasons.append("EMA9/EMA20 trend data incomplete — score capped")
        gates.append("Critical EMA data missing")
    mtf_score = 0
    for key, weight in zip(("trend_1h", "trend_15m", "trend_5m"), (3, 3, 2)):
        val = str(f.get(key, "")).upper()
        wanted = ("BULL", "BULLISH", "LONG") if direction == "LONG" else ("BEAR", "BEARISH", "SHORT")
        opposite = ("BEAR", "BEARISH", "SHORT") if direction == "LONG" else ("BULL", "BULLISH", "LONG")
        if val in wanted:
            mtf_score += weight
        elif val in opposite:
            reasons.append(key.upper() + " conflicts with direction")
    trend_score += mtf_score
    components["trend"] = round(min(20, trend_score), 1)
    total += components["trend"]

    # Momentum (15), range-checked.
    rsi = _num(f.get("rsi")); momentum = 0
    if rsi is None or not 0 <= rsi <= 100:
        reasons.append("RSI missing/invalid"); gates.append("Critical RSI data missing/invalid")
    elif direction == "LONG":
        momentum = 10 if 52 <= rsi <= 68 else (6 if 48 <= rsi < 52 or 68 < rsi <= 74 else (2 if 40 <= rsi < 48 else 0))
    else:
        momentum = 10 if 32 <= rsi <= 48 else (6 if 48 < rsi <= 52 or 26 <= rsi < 32 else (2 if 52 < rsi <= 60 else 0))
    macd = f.get("macd_confirmed")
    if macd is True: momentum += 5
    elif macd is False: reasons.append("MACD does not confirm direction")
    components["momentum"] = round(min(15, momentum), 1); total += components["momentum"]

    # Volume (15); RVOL is compared against previous completed candles by feature builder.
    rvol = _num(f.get("rvol")); volume_score = 0
    if rvol is None or rvol < 0:
        reasons.append("Relative volume missing/invalid"); gates.append("Relative volume unavailable")
    else:
        volume_score = 15 if rvol >= 1.8 else (12 if rvol >= 1.4 else (8 if rvol >= 1.1 else (3 if rvol >= 0.8 else 0)))
    components["volume"] = volume_score; total += volume_score

    # Price action: confirmed breakout only; retest is independently detected.
    breakout = f.get("breakout_confirmed") is True
    retest = f.get("retest_confirmed") is True
    pa = (10 if breakout else 0) + (5 if retest else 0)
    components["price_action"] = pa; total += pa
    if retest and not breakout: reasons.append("Retest flag without breakout — ignored")

    # VWAP direction.
    vwap = _num(f.get("vwap")); vwap_score = 0
    if vwap is None or vwap <= 0:
        reasons.append("VWAP missing/invalid"); gates.append("VWAP unavailable")
    elif (price >= vwap if direction == "LONG" else price <= vwap): vwap_score = 10
    components["vwap"] = vwap_score; total += vwap_score

    # Market/sector context (10). V3.1: when not supplied, the unscored points are
    # removed from the denominator (score is normalized) instead of silently
    # capping every signal at 90 and making A+ unreachable.
    breadth = _num(f.get("market_breadth")); sector = _num(f.get("sector_strength")); context = 0
    breadth_ok = breadth is not None and 0 <= breadth <= 100
    sector_ok = sector is not None and -100 <= sector <= 100
    if breadth_ok:
        context += 5 if (breadth >= 55 if direction == "LONG" else breadth <= 45) else (2 if 45 < breadth < 55 else 0)
    else: reasons.append("Market breadth unavailable (not scored; score normalized)")
    if sector_ok:
        context += 5 if (sector >= 0 if direction == "LONG" else sector <= 0) else 0
    else: reasons.append("Sector strength unavailable (not scored; score normalized)")
    components["market_sector"] = context; total += context
    max_total = 90 + (5 if breadth_ok else 0) + (5 if sector_ok else 0)

    # Risk reward, validated directionally.
    rr = _num(f.get("rr_t1")); rr_score = 0
    if rr is None or rr <= 0:
        reasons.append("T1 risk/reward missing/invalid")
    else:
        rr_score = 10 if rr >= 2.0 else (7 if rr >= 1.5 else (3 if rr >= 1.2 else 0))
        if rr < 1.2: reasons.append("T1 risk/reward below 1.2 — rejected")
    components["risk_reward"] = rr_score; total += rr_score
    if rr is None or rr < 1.2: gates.append("Minimum R:R gate failed")

    # Candle close location, validated as 0..1.
    clv = _num(f.get("candle_close_location")); candle = 0
    if clv is None or not 0 <= clv <= 1:
        reasons.append("Candle close-location missing/invalid")
    else:
        candle = 5 if (clv >= 0.75 if direction == "LONG" else clv <= 0.25) else (2 if (clv >= 0.55 if direction == "LONG" else clv <= 0.45) else 0)
    components["candle"] = candle; total += candle

    # Hard risk gates and validation.
    for flag, message in (("data_fresh", "Market data stale"), ("liquidity_ok", "Liquidity filter failed")):
        if f.get(flag) is False: gates.append(message)
        elif f.get(flag) is None: reasons.append(flag.replace("_", " ").title() + " not supplied")
    spread = _num(f.get("spread_pct"))
    if spread is not None and (spread < 0 or spread > 0.5): gates.append("Spread too wide/invalid (>0.5%)")
    elif spread is None: reasons.append("Spread unavailable: execution-cost risk is not scored")
    extension = _num(f.get("extension_pct"))
    if extension is not None and (extension < 0 or extension > EXTENSION_GATE_PCT):
        gates.append(f"Price overextended from EMA20 (>{EXTENSION_GATE_PCT:g}%)")
    atr_pct = _num(f.get("atr_pct"))
    if atr_pct is None or atr_pct <= 0: reasons.append("ATR unavailable"); gates.append("ATR data unavailable")
    elif not ATR_MIN_PCT <= atr_pct <= ATR_MAX_PCT:
        gates.append(f"5m ATR outside {ATR_MIN_PCT:g}–{ATR_MAX_PCT:g}% range")
    if f.get("data_fresh") is not True: gates.append("Freshness not confirmed")
    if f.get("liquidity_ok") is not True: gates.append("Liquidity not confirmed")

    total = total / max_total * 100.0
    total = int(round(max(0, min(100, total))))
    # Evidence guard: too little core evidence is UNGRADED, never F.
    if data_quality < 50:
        reasons.append(f"Insufficient core technical evidence ({data_quality}%): quality grade withheld")
        return _result(total, "UNGRADED", "DATA UNAVAILABLE", direction, reasons, components, False, data_quality)

    def _action_for(g):
        if g == "A+": return "STRONG BUY" if direction == "LONG" else "STRONG SELL"
        if g in ("A", "B+"): return "BUY" if direction == "LONG" else "SELL"
        if g in ("B", "C"): return "WATCH"
        if g == "D": return "WEAK WATCH"
        return "NO TRADE"

    if gates:
        grade, action = "F", "NO TRADE"
    else:
        grade = "F" if total < 35 else "D" if total < 50 else "C" if total < 60 else "B" if total < 70 else "B+" if total < 80 else "A" if total < 90 else "A+"
        # Evidence ceilings: unavailable higher-timeframe context is reflected in the grade.
        ceilings = []
        hourly_count = _num(f.get("trend_1h_bars"))
        if not f.get("trend_1h") or hourly_count is None or hourly_count < 20:
            ceilings.append(("B+", "1H confirmation/history insufficient"))
        if not f.get("trend_15m") or f.get("trend_15m_provisional"):
            ceilings.append(("A", "15M confirmation unavailable/provisional"))
        if _num(f.get("candle_gap_count"), 0) > 0: ceilings.append(("B+", "recent 5m candle gaps"))
        grade_order = ("F", "D", "C", "B", "B+", "A", "A+")
        for cap, why in ceilings:
            if grade_order.index(grade) > grade_order.index(cap):
                grade = cap
                reasons.append("Grade capped: " + why)
        action = _action_for(grade)
    return _result(total, grade, action, direction, reasons, components, not gates, data_quality)


def _result(score, grade, action, direction, reasons, components, gate_pass, data_quality=None):
    return {
        "score": int(score), "grade": grade, "action": action, "direction": direction,
        "components": components, "reasons": reasons, "gates_passed": bool(gate_pass),
        "data_quality": data_quality, "score_is_probability": False,
    }


# --- Candle-derived feature integration for Signal Doctor Pro ---
def _ema(values, period):
    """EMA with SMA seed and finite-value protection."""
    if period <= 0 or not values or len(values) < period:
        return None
    vals = []
    for v in values:
        n = _num(v)
        if n is None: return None
        vals.append(n)
    alpha = 2.0 / (period + 1.0)
    out = sum(vals[:period]) / period
    for value in vals[period:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


def _ema_series(values, period):
    """Aligned EMA series with leading None values before SMA seed."""
    if period <= 0 or not values or len(values) < period: return []
    vals = [_num(v) for v in values]
    if any(v is None for v in vals): return []
    alpha = 2.0 / (period + 1.0)
    seed = sum(vals[:period]) / period
    out = [None] * (period - 1) + [seed]
    current = seed
    for value in vals[period:]:
        current = alpha * value + (1.0 - alpha) * current
        out.append(current)
    return out


def _macd(values, fast=12, slow=26, signal_period=9):
    """MACD line, signal line and histogram; direction is based on histogram."""
    if fast <= 0 or slow <= fast or signal_period <= 0 or len(values) < slow + signal_period:
        return None
    fast_ema, slow_ema = _ema_series(values, fast), _ema_series(values, slow)
    lines = [f - sl for f, sl in zip(fast_ema, slow_ema) if f is not None and sl is not None]
    if len(lines) < signal_period: return None
    signal_line = _ema(lines, signal_period)
    macd_line = lines[-1]
    if signal_line is None: return None
    return {"line": macd_line, "signal": signal_line, "histogram": macd_line - signal_line}


def _rsi(values, period=14):
    """Wilder RSI using seed averages then Wilder smoothing."""
    if period <= 0 or not values or len(values) < period + 1:
        return None
    vals = [_num(v) for v in values]
    if any(v is None for v in vals): return None
    changes = [vals[i] - vals[i-1] for i in range(1, len(vals))]
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, loss in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    if avg_gain == 0: return 0.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def aggregate_1m_candles(candles, bucket_minutes=5, now_ref=None):
    """Aggregate validated 1-minute bars into complete NSE-open-aligned buckets."""
    now_ref = now_ref or now_ist()
    valid, seen = [], set()
    for c in candles or []:
        try:
            dt = c.get("dt")
            if not isinstance(dt, datetime): 
                dt = parse_iso_timestamp(c.get("timestamp", ""))
            dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
            o, h, lo, cl, vol = (float(c[k]) for k in ("open", "high", "low", "close", "volume"))
            if not all(math.isfinite(x) for x in (o,h,lo,cl,vol)) or min(o,h,lo,cl)<=0 or vol<0 or h<max(o,cl,lo) or lo>min(o,cl):
                continue
            if dt in seen: continue
            seen.add(dt)
            valid.append({"timestamp":c.get("timestamp",dt.isoformat()),"dt":dt,"open":o,"high":h,"low":lo,"close":cl,"volume":vol})
        except Exception:
            continue
    valid.sort(key=lambda x:x["dt"])
    grouped={}
    for c in valid:
        minutes_from_open=(c["dt"].hour*60+c["dt"].minute)-555
        if minutes_from_open<0: continue
        bucket=minutes_from_open//bucket_minutes
        grouped.setdefault((c["dt"].date(),bucket),[]).append(c)
    out=[]
    for key in sorted(grouped):
        bars=sorted(grouped[key],key=lambda x:x["dt"])
        if not bars:
            continue
        # Keep observed evidence even when one or more 1m bars are missing.
        # The bar is explicitly marked incomplete; callers must not treat its
        # open/close as complete-session evidence, but its observed high/low
        # can still reveal a possible level touch that must not be silently lost.
        start=bars[0]["dt"].replace(minute=(bars[0]["dt"].minute//bucket_minutes)*bucket_minutes)
        # Bucket boundaries are NSE-open aligned, not wall-clock multiples.
        bucket_start_minute = 555 + key[1] * bucket_minutes
        start = bars[0]["dt"].replace(hour=bucket_start_minute//60, minute=bucket_start_minute%60, second=0, microsecond=0)
        if start+timedelta(minutes=bucket_minutes)>now_ref:
            continue
        observed_minutes = {x["dt"].replace(second=0,microsecond=0) for x in bars}
        expected_minutes = {start+timedelta(minutes=i) for i in range(bucket_minutes)}
        missing = sorted(x.isoformat() for x in expected_minutes-observed_minutes)
        complete = not missing and len(bars)==bucket_minutes
        out.append({"timestamp":start.isoformat(),"dt":start,"open":bars[0]["open"],
                    "high":max(x["high"] for x in bars),"low":min(x["low"] for x in bars),
                    "close":bars[-1]["close"],"volume":sum(x["volume"] for x in bars),
                    "source":"AGGREGATED_1M","is_complete":complete,
                    "observed_1m_count":len(bars),"missing_1m_timestamps":missing,
                    "evidence_quality":"COMPLETE" if complete else "PARTIAL_1M_EVIDENCE"})
    return out


def _aggregate_candles(candles, bucket_minutes):
    """Aggregate only complete 5m groups; do not promote partial bars."""
    grouped = {}
    for c in candles:
        dt = c.get("dt")
        if dt is None: continue
        bucket = ((dt.hour * 60 + dt.minute) - 555) // bucket_minutes  # anchored to NSE 09:15 open
        grouped.setdefault((dt.date(), bucket), []).append(c)
    expected = max(1, bucket_minutes // 5)
    out = []
    for key in sorted(grouped):
        rows = sorted(grouped[key], key=lambda c: c["dt"])
        if len(rows) != expected: continue
        if any((rows[i]["dt"] - rows[i-1]["dt"]).total_seconds() != 300
               for i in range(1, len(rows))): continue
        out.append({"open": rows[0]["open"], "high": max(x["high"] for x in rows),
                   "low": min(x["low"] for x in rows), "close": rows[-1]["close"],
                   "volume": sum(x.get("volume", 0) for x in rows), "dt": rows[-1]["dt"]})
    return out


def _trend_label(candles, fast=9, slow=20):
    closes = [_num(c.get("close")) for c in candles]
    closes = [x for x in closes if x is not None and x > 0]
    if len(closes) < slow: return ""
    efast, eslow = _ema(closes[-120:], fast), _ema(closes[-120:], slow)
    if efast is None or eslow is None: return ""
    if efast > eslow: return "BULL"
    if efast < eslow: return "BEAR"
    return "NEUTRAL"


def candle_pattern_engine(candles, direction="LONG"):
    """Rule-based candle-pattern candidates on completed OHLC bars; not entry signals."""
    rows=list(candles or [])
    if len(rows)<2: return {"detected":[],"status":"INSUFFICIENT_CANDLES","latest_time":None,"notes":["Need at least two completed bars"]}
    c,p=rows[-1],rows[-2]
    try: o,h,l,cl=[float(c[k]) for k in ("open","high","low","close")]; po,ph,pl,pc=[float(p[k]) for k in ("open","high","low","close")]
    except Exception: return {"detected":[],"status":"INVALID_CANDLE","latest_time":None,"notes":["OHLC unavailable"]}
    rng=max(h-l,1e-9); body=abs(cl-o); upper=h-max(o,cl); lower=min(o,cl)-l
    bodyr=body/rng; ur=upper/rng; lr=lower/rng; clv=(cl-l)/rng; bull=cl>o; bear=cl<o
    detected=[]
    if bodyr<=.10 and ur<=.15 and lr<=.15: detected.append("DOJI")
    if bodyr<=.12 and ur<=.12 and lr>=.65: detected.append("DRAGONFLY DOJI")
    if bodyr<=.12 and lr<=.12 and ur>=.65: detected.append("GRAVESTONE DOJI")
    if .04<bodyr<=.35 and lower>=max(body*2,rng*.45) and ur<=.15 and clv>=.60: detected.append("HAMMER CANDIDATE")
    if .04<bodyr<=.35 and upper>=max(body*2,rng*.45) and lr<=.15 and clv<=.40: detected.append("SHOOTING STAR CANDIDATE")
    if .04<bodyr<=.35 and upper>=max(body*2,rng*.45) and lr<=.15 and clv>=.60: detected.append("INVERTED HAMMER CANDIDATE")
    if .04<bodyr<=.35 and lower>=max(body*2,rng*.45) and ur<=.15 and clv<=.40: detected.append("HANGING MAN CANDIDATE")
    if bull and bear is False and pc<po and cl>=po and o<=pc and body>abs(pc-po): detected.append("BULLISH ENGULFING")
    if bear and po<pc and cl<=po and o>=pc and body>abs(pc-po): detected.append("BEARISH ENGULFING")
    if h>ph and l<pl: detected.append("OUTSIDE BAR")
    if h<=ph and l>=pl: detected.append("INSIDE BAR")
    if bull and bodyr>=.85 and ur<=.08 and lr<=.08: detected.append("BULLISH MARUBOZU")
    if bear and bodyr>=.85 and ur<=.08 and lr<=.08: detected.append("BEARISH MARUBOZU")
    if len(rows)>=3:
        a,b,d=rows[-3:]
        try:
            ao,ac=float(a['open']),float(a['close']); bo,bc=float(b['open']),float(b['close']); do,dc=float(d['open']),float(d['close'])
            ar=abs(ac-ao); br=abs(bc-bo)
            if ac<ao and br<=ar*.6 and dc>do and dc>(ao+ac)/2: detected.append("MORNING STAR CANDIDATE")
            if ac>ao and br<=ar*.6 and dc<do and dc<(ao+ac)/2: detected.append("EVENING STAR CANDIDATE")
            # Require rising/falling closes and substantial bodies to reduce false positives.
            if (ac>ao and bc>bo and dc>do and bc>ac and dc>bc and
                abs(ac-ao)>=abs(ao)*0.002 and abs(bc-bo)>=abs(bo)*0.002 and abs(dc-do)>=abs(do)*0.002):
                detected.append("THREE WHITE SOLDIERS CANDIDATE")
            if (ac<ao and bc<bo and dc<do and bc<ac and dc<bc and
                abs(ac-ao)>=abs(ao)*0.002 and abs(bc-bo)>=abs(bo)*0.002 and abs(dc-do)>=abs(do)*0.002):
                detected.append("THREE BLACK CROWS CANDIDATE")
        except Exception: pass
    stamp=c.get("dt"); stamp=stamp.isoformat() if hasattr(stamp,"isoformat") else str(stamp or "UNKNOWN")
    return {"detected":detected,"status":"CANDIDATE — confirmation and context required" if detected else "NO HEURISTIC PATTERN DETECTED","latest_time":stamp,
            "metrics":{"body_pct":round(bodyr*100,1),"upper_wick_pct":round(ur*100,1),"lower_wick_pct":round(lr*100,1),"close_location_pct":round(clv*100,1)},
            "notes":["Patterns evaluated on completed candles only","Pattern alone is never an entry authorization"]}


def unified_trade_decision(direction, mtf_bull, mtf_bear, breakout, retest, conflicts=None, quality_score=None, entry_score=None, data_fresh=None, freshness_note=None):
    """Unified evidence verdict with hard stale-data protection. Scores are heuristics, never probabilities."""
    direction = str(direction or "MIXED / SIDEWAYS").upper()
    conflicts = list(conflicts or [])
    reasons = []
    # V3.5: stale/unknown freshness is a hard stand-down gate, not a score penalty.
    if data_fresh is not True:
        note = str(freshness_note or ("Market data is stale" if data_fresh is False else "Data freshness was not verified"))
        reasons.append("HARD BLOCK: " + note)
        return {"decision":"WAIT — STALE / UNVERIFIED DATA", "reasons":reasons, "eligible":False, "hard_block":"DATA_FRESHNESS", "data_fresh":data_fresh}
    if direction not in ("BULLISH", "BEARISH"):
        return {"decision":"WAIT — DIRECTION UNRESOLVED", "reasons":["Directional evidence is not decisive"], "eligible":False}
    if mtf_bull and mtf_bear:
        reasons.append(f"Timeframe conflict: {mtf_bull} bullish vs {mtf_bear} bearish")
    if conflicts:
        reasons.extend(conflicts)
    if not breakout: reasons.append("Breakout confirmation missing")
    if not retest: reasons.append("Retest confirmation missing")
    if quality_score is not None and quality_score < 50: reasons.append(f"Technical setup quality weak ({quality_score}/100)")
    if entry_score is not None and entry_score < 50: reasons.append(f"Entry readiness weak ({entry_score}/100)")
    if mtf_bull and mtf_bear:
        decision = "WAIT — MULTI-TIMEFRAME CONFLICT"
    elif conflicts:
        decision = "WAIT — EVIDENCE CONFLICT"
    elif not breakout or not retest:
        decision = "WAIT — BREAKOUT / RETEST NOT CONFIRMED"
    elif (quality_score is not None and quality_score < 50) or (entry_score is not None and entry_score < 50):
        decision = "REJECT — SETUP QUALITY INSUFFICIENT"
    else:
        decision = f"TRADE-ELIGIBLE CANDIDATE — {direction}"
    return {"decision":decision, "reasons":reasons or ["Required evidence checks passed"], "eligible":decision.startswith("TRADE-ELIGIBLE")}


def breakout_strength_engine(candles, direction="LONG"):
    """Transparent evidence score, not probability. Uses latest bar and 20 prior bars."""
    rows=list(candles or []); direction=str(direction).upper()
    if len(rows)<22: return {"score":None,"label":"INSUFFICIENT HISTORY","components":{},"notes":["Requires 20 prior bars plus latest completed candle"]}
    c=rows[-1]; prior=rows[-21:-1]
    try:
        o,h,l,cl,vol=[float(c[k]) for k in ("open","high","low","close","volume")]
        level=max(float(x["high"]) for x in prior) if direction=="LONG" else min(float(x["low"]) for x in prior)
        avgvol=sum(float(x.get("volume",0) or 0) for x in prior)/20; rvol=vol/avgvol if avgvol>0 else None
        rng=max(h-l,1e-9); bodyp=abs(cl-o)/rng; clv=(cl-l)/rng; favorable=clv if direction=="LONG" else 1-clv
        beyond=((cl-level)/level*100 if direction=="LONG" else (level-cl)/level*100) if level else 0
        crossed=cl>level if direction=="LONG" else cl<level
        comps={"level_distance":round(max(0,min(20,beyond/.25*20))) if crossed else 0,
               "body_strength":round(max(0,min(20,bodyp/.65*20))),"directional_close":round(max(0,min(20,favorable*20))),
               "volume_expansion":round(max(0,min(20,(rvol or 0)/2*20))),
               "range_expansion":10 if rng>sum(float(x["high"])-float(x["low"]) for x in prior[-10:])/10 else 0,
               "retest_hold":10 if (rows[-2]["low"]<=level*1.003 and cl>=level if direction=="LONG" else rows[-2]["high"]>=level*.997 and cl<=level) else 0}
        score=sum(comps.values())
        label=("NO BREAKOUT / FAILED OR UNCONFIRMED" if not crossed else "WEAK" if score<30 else "FRAGILE" if score<50 else "MODERATE" if score<70 else "STRONG" if score<85 else "VERY STRONG")
        return {"score":score,"label":label,"level":round(level,4),"close_beyond_pct":round(beyond,3),"rvol":round(rvol,2) if rvol is not None else None,
                "close_location_pct":round(favorable*100,1),"components":comps,"notes":["Score uses completed candle vs 20-bar level","Heuristic evidence score, not win probability"]}
    except Exception as exc: return {"score":None,"label":"CALCULATION UNAVAILABLE","components":{},"notes":[str(exc)]}


def features_from_5m_candles(signal, candles, hourly_candles=None):
    """Derive guarded 5m features and optional independently-fetched hourly context."""
    rows_by_dt = {}
    duplicate_count = 0
    for c in candles or []:
        try:
            vals = [_num(c.get(k)) for k in ("open", "high", "low", "close", "volume")]
            dt = c.get("dt")
            if any(v is None for v in vals) or not isinstance(dt, datetime): continue
            dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
            o, h, lo, cl, vol = vals
            if min(o, h, lo, cl) <= 0 or vol < 0 or h < max(o, cl, lo) or lo > min(o, cl): continue
            row = dict(c, dt=dt, open=o, high=h, low=lo, close=cl, volume=vol)
            if dt in rows_by_dt: duplicate_count += 1
            rows_by_dt[dt] = row  # last valid row for a duplicate timestamp wins
        except Exception: continue
    rows = sorted(rows_by_dt.values(), key=lambda c: c["dt"])
    # Upstox candle timestamps mark candle start; exclude a still-forming 5m bar.
    if rows:
        last_dt = rows[-1]["dt"]
        now_ref = gtei_now_utc().astimezone(last_dt.tzinfo) if last_dt.tzinfo else gtei_now_utc()
        closed_rows = [c for c in rows if c["dt"] + timedelta(minutes=5) <= now_ref]
    else:
        closed_rows = []
    direction = str(signal.get("direction", "LONG")).upper()
    if direction not in ("LONG", "SHORT"): direction = "LONG"
    warnings = []
    if duplicate_count: warnings.append(f"Removed {duplicate_count} duplicate timestamp candle(s)")
    # V8.4 adaptive evidence: do not abort all feature extraction merely because
    # MACD(12,26,9) is not mature. Basic candle/EMA/RSI/VWAP features are computed
    # independently; each indicator remains None until its own history gate passes.
    rows = closed_rows
    if len(rows) < 3:
        warnings.append(f"Insufficient completed candles: {len(rows)}; minimum 3 for basic candle behaviour")
        return {"symbol": signal.get("stock"), "direction": direction,
                "price": rows[-1]["close"] if rows else None, "data_fresh": False,
                "liquidity_ok": False, "rr_t1": _rr_t1(signal), "feature_warnings": warnings,
                "candles_valid": len(rows), "data_quality": 0,
                "ml_behaviour": {"score": None, "coverage_pct": 0, "behaviour": "INSUFFICIENT_EVIDENCE", "direction": direction, "is_probability": False},
                "candlestick_patterns": candle_pattern_engine(rows, direction), "breakout_strength": breakout_strength_engine(rows, direction),
                "last_candle_time": rows[-1]["dt"].isoformat() if rows else "UNAVAILABLE", "data_age_minutes": None}
    if len(rows) < 35:
        warnings.append(f"MACD unavailable: {len(rows)} completed candles; requires 35 for MACD(12,26,9). Other features remain eligible.")
    candle_patterns = candle_pattern_engine(rows, direction)
    breakout_strength = breakout_strength_engine(rows, direction)
    closes = [c["close"] for c in rows]
    price = closes[-1]
    e9, e20 = _ema(closes[-120:], 9), _ema(closes[-120:], 20)
    e50 = _ema(closes[-120:], 50) if len(closes) >= 50 else None
    if e50 is None:
        warnings.append("EMA50 unavailable: early-session trend uses EMA9/EMA20")
    rsi = _rsi(closes[-100:], 14)
    macd_data = _macd(closes[-100:], 12, 26, 9)
    macd_hist = macd_data["histogram"] if macd_data else None
    macd_confirmed = (macd_hist is not None and
                      (macd_hist > 0 if direction == "LONG" else macd_hist < 0))
    vol_sum = sum(c["volume"] for c in rows)
    vwap = (sum(((c["high"]+c["low"]+c["close"])/3)*c["volume"] for c in rows) / vol_sum) if vol_sum > 0 else None
    prior_vols = [c["volume"] for c in rows[-21:-1]]
    avg_vol = sum(prior_vols)/len(prior_vols) if len(prior_vols) == 20 else None
    rvol = rows[-1]["volume"] / avg_vol if avg_vol and avg_vol > 0 else None
    t15bars, intraday_hourly = _aggregate_candles(rows, 15), _aggregate_candles(rows, 60)
    # V3.1: a 15M trend needs 20 bars (5 hours) for EMA9/20. Before that, a clearly
    # labelled provisional EMA3/8 reading is used so the field is not empty all morning.
    t15 = _trend_label(t15bars, 9, 20)
    t15_provisional = False
    if not t15 and len(t15bars) >= 8:
        t15 = _trend_label(t15bars, 3, 8)
        t15_provisional = bool(t15)
    hourly_rows = []
    for c in hourly_candles or []:
        try:
            vals = [_num(c.get(k)) for k in ("open", "high", "low", "close", "volume")]
            dt = c.get("dt")
            if not isinstance(dt, datetime) or any(v is None for v in vals): continue
            dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
            o, h, lo, cl, vol = vals
            if min(o, h, lo, cl) <= 0 or vol < 0 or h < max(o, cl, lo) or lo > min(o, cl): continue
            hourly_rows.append(dict(c, dt=dt, open=o, high=h, low=lo, close=cl, volume=vol))
        except Exception: continue
    if hourly_rows:
        hourly_now = now_ist()
        hourly_rows = [c for c in hourly_rows if c["dt"] + timedelta(hours=1) <= hourly_now]
    hourly_rows.sort(key=lambda c: c["dt"])
    hourly_dedup = {}
    for c in hourly_rows: hourly_dedup[c["dt"]] = c
    hourly_rows = [hourly_dedup[dt] for dt in sorted(hourly_dedup)]
    if hourly_rows:
        t60bars, hourly_source = hourly_rows, "HISTORICAL"
    else:
        t60bars, hourly_source = intraday_hourly, "INTRADAY_FALLBACK"
    if hourly_source == "HISTORICAL":
        t60 = _trend_label(t60bars, 9, 20)
        if not t60 and len(t60bars) >= 5: t60 = _trend_label(t60bars, 3, 5)  # provisional fallback
    else:
        t60 = _trend_label(t60bars, 3, 5)
    hourly_bar_count = len(t60bars)
    hourly_context = hourly_pattern_context(t60bars, direction, hourly_source)
    t5 = ("BULL" if e9 > e20 else "BEAR" if e9 < e20 else "NEUTRAL") if e9 is not None and e20 is not None else None
    prior = rows[-21:-1]
    breakout_level = ((max(c["high"] for c in prior) if direction == "LONG" else min(c["low"] for c in prior)) if len(prior) >= 10 else None)
    breakout = (price > breakout_level if direction == "LONG" else price < breakout_level) if breakout_level is not None else None
    # Sequential retest: breakout -> pullback touch -> latest-candle directional confirmation.
    retest = False
    retest_level = None
    retest_base = rows[-26:-6]
    retest_seq = rows[-6:-1]  # five completed bars before the latest candle
    if len(retest_base) == 20 and len(retest_seq) >= 4:
        retest_level = (max(c["high"] for c in retest_base) if direction == "LONG"
                        else min(c["low"] for c in retest_base))
        breakout_bars = retest_seq[:2]
        pullback_bars = retest_seq[2:4]
        crossed = any(c["close"] > retest_level if direction == "LONG"
                      else c["close"] < retest_level for c in breakout_bars)
        touched = any(c["low"] <= retest_level * 1.003 if direction == "LONG"
                      else c["high"] >= retest_level * 0.997 for c in pullback_bars)
        held = price >= retest_level if direction == "LONG" else price <= retest_level
        retest = bool(crossed and touched and held)
    trs = []
    for idx in range(max(1, len(rows)-14), len(rows)):
        c = rows[idx]; prev_close = rows[idx-1]["close"]
        trs.append(max(c["high"]-c["low"], abs(c["high"]-prev_close), abs(c["low"]-prev_close)))
    atr_pct = sum(trs)/len(trs)/price*100 if trs and price > 0 else None
    # Latest completed candle feature vector. Direction-normalized evidence is
    # advisory and deliberately does not override the existing validation grade.
    last_bar = rows[-1]
    bar_range = max(last_bar["high"] - last_bar["low"], 1e-12)
    body_pct = abs(last_bar["close"] - last_bar["open"]) / bar_range * 100.0
    upper_wick_pct = (last_bar["high"] - max(last_bar["open"], last_bar["close"])) / bar_range * 100.0
    lower_wick_pct = (min(last_bar["open"], last_bar["close"]) - last_bar["low"]) / bar_range * 100.0
    momentum_now = (last_bar["close"] / rows[-2]["close"] - 1.0) * 100.0 if len(rows) >= 2 and rows[-2]["close"] else None
    momentum_prev = (rows[-2]["close"] / rows[-3]["close"] - 1.0) * 100.0 if len(rows) >= 3 and rows[-3]["close"] else None
    prev_e9 = _ema(closes[-121:-1], 9) if len(closes) >= 10 else None
    prev_e20 = _ema(closes[-121:-1], 20) if len(closes) >= 21 else None
    ml_features = {
        "body_pct": body_pct, "upper_wick_pct": upper_wick_pct, "lower_wick_pct": lower_wick_pct,
        "close_position_pct": ((price - last_bar["low"]) / bar_range) * 100.0, "momentum_pct": momentum_now,
        "momentum_acceleration_pct": (momentum_now - momentum_prev) if momentum_now is not None and momentum_prev is not None else None,
        "volume_ratio20": rvol,
        "ema9_slope_pct": ((e9 / prev_e9 - 1.0) * 100.0) if prev_e9 else None,
        "ema20_slope_pct": ((e20 / prev_e20 - 1.0) * 100.0) if prev_e20 else None,
        "close_vs_ema9_pct": ((price / e9 - 1.0) * 100.0) if e9 else None,
        "close_vs_ema20_pct": ((price / e20 - 1.0) * 100.0) if e20 else None,
        "consecutive_bullish": sum(1 for c in reversed(rows) if c["close"] > c["open"]),
        "consecutive_bearish": sum(1 for c in reversed(rows) if c["close"] < c["open"]),
        "atr14_pct": atr_pct,
    }
    # Consecutive counts must stop at the first opposite/doji candle.
    for key, predicate in (("consecutive_bullish", lambda c: c["close"] > c["open"]), ("consecutive_bearish", lambda c: c["close"] < c["open"])):
        count = 0
        for c in reversed(rows):
            if not predicate(c): break
            count += 1
        ml_features[key] = count
    ml_snapshot = ml_candle_behaviour(ml_features, direction)
    ml_prediction = ml_predict_outcome(ml_features)
    extension = abs(price/e20 - 1)*100 if e20 and e20 > 0 else None
    cr = max(0.01, rows[-1]["high"] - rows[-1]["low"])
    clv = max(0.0, min(1.0, (price - rows[-1]["low"]) / cr))
    fresh = False
    age = None
    try:
        dt = rows[-1]["dt"]
        now = gtei_now_utc().astimezone(dt.tzinfo) if dt.tzinfo else gtei_now_utc()
        age = now - dt
        fresh = dt.date() == now.date() and timedelta(minutes=-2) <= age < timedelta(minutes=20)
    except Exception:
        warnings.append("Last candle timestamp invalid")
    recent_rows = rows[-21:]
    candle_gap_count = sum(1 for i in range(1, len(recent_rows))
                         if recent_rows[i]["dt"].date() == recent_rows[i-1]["dt"].date()
                         and (recent_rows[i]["dt"] - recent_rows[i-1]["dt"]).total_seconds() > 300)
    if candle_gap_count: warnings.append(f"Recent 5m history contains {candle_gap_count} gap(s)")
    if rvol is None: warnings.append("RVOL baseline unavailable")
    if not t15: warnings.append("15M trend unavailable: fewer than 8 completed aggregate candles")
    elif t15_provisional: warnings.append("15M trend provisional (EMA3/EMA8): fewer than 20 aggregate candles")
    if not t60: warnings.append(f"1H trend unavailable: only {hourly_bar_count} valid hourly candles")
    elif hourly_bar_count < 20: warnings.append(f"1H trend provisional: only {hourly_bar_count} candles from {hourly_source}; grade capped")
    if vwap is None: warnings.append("VWAP unavailable: volume missing/zero")
    if not fresh: warnings.append("Data stale or outside current session")
    liquidity_ok = bool(avg_vol and avg_vol > 0 and avg_vol * price >= MIN_5M_TURNOVER)
    if avg_vol and avg_vol > 0 and not liquidity_ok:
        warnings.append(f"Low turnover: avg 5m traded value Rs {avg_vol * price:,.0f} < Rs {MIN_5M_TURNOVER:,.0f}")
    return {
        "symbol": signal.get("stock"), "direction": direction, "price": price,
        "ema9": e9, "ema20": e20, "ema50": e50, "vwap": vwap, "rsi": rsi,
        "macd_confirmed": macd_confirmed, "macd_histogram": macd_hist, "rvol": rvol,
        "breakout_confirmed": breakout if breakout is not None else None, "retest_confirmed": bool(retest) if len(rows) >= 26 else None,
        "breakout_level": breakout_level, "retest_level": retest_level,
        "trend_1h": t60, "trend_1h_bars": hourly_bar_count, "trend_1h_source": hourly_source,
        "trend_1h_strength": hourly_context.get("strength"),
        "trend_1h_alignment": hourly_context.get("alignment"),
        "trend_1h_structure": hourly_context.get("structure"),
        "trend_1h_ema20": hourly_context.get("ema20"),
        "trend_1h_ema50": hourly_context.get("ema50"),
        "trend_1h_slope_pct": hourly_context.get("ema20_slope_pct"),
        "trend_1h_rsi14": hourly_context.get("rsi14"),
        "trend_15m": t15, "trend_15m_provisional": t15_provisional, "trend_5m": t5,
        "rr_t1": _rr_t1(signal), "candle_close_location": clv,
        "data_fresh": fresh, "liquidity_ok": liquidity_ok,
        "atr_pct": atr_pct, "extension_pct": extension,
        "candles_valid": len(rows), "candle_gap_count": candle_gap_count,
        "last_candle_time": rows[-1]["dt"].isoformat() if rows else "UNAVAILABLE",
        "data_age_minutes": round(age.total_seconds()/60, 2) if rows and isinstance(age, timedelta) else None,
        "data_quality": None, "feature_warnings": warnings,
        "ml_behaviour": ml_snapshot, "ml_prediction": ml_prediction,
        "ml_features": dict(ml_features),
        "win_probability": win_probability_predict(ml_features),
        "candlestick_patterns": candle_patterns, "breakout_strength": breakout_strength,
    }


def _rr_t1(signal):
    try:
        entry, sl, t1 = (float(signal[k]) for k in ("entry", "sl", "t1"))
        risk = abs(entry-sl)
        return abs(t1-entry)/risk if risk > 0 else None
    except Exception:
        return None


from kivy.app import App
from kivy.base import ExceptionManager, ExceptionHandler
from kivy.clock import Clock
from kivy.core.clipboard import Clipboard
from kivy.core.window import Window
from kivy.effects.dampedscroll import DampedScrollEffect
from kivy.graphics import Color, Line, Rectangle, RoundedRectangle, Mesh
from kivy.metrics import dp
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.button import Button
from kivy.uix.gridlayout import GridLayout
from kivy.uix.label import Label
from kivy.uix.screenmanager import FadeTransition, NoTransition, Screen, ScreenManager
from kivy.uix.scrollview import ScrollView
from kivy.uix.textinput import TextInput
from kivy.uix.widget import Widget
from kivy.uix.popup import Popup
from kivy.uix.spinner import Spinner
from kivy.uix.filechooser import FileChooserListView
from kivy.utils import escape_markup, get_color_from_hex

APP_TITLE = "SIGNAL DOCTOR PRO V5.5.00 — APK-ONLY BACKGROUND SERVICE"

try:
    from android.storage import app_storage_path
    BASE_DIR = Path(app_storage_path())
except Exception:
    BASE_DIR = Path(__file__).resolve().parent
BASE_DIR.mkdir(parents=True, exist_ok=True)

TOKEN_FILE = BASE_DIR / "signal_doctor_upstox_token.enc"  # shared by all signed-in accounts
TOKEN_KEY_FILE = BASE_DIR / "signal_doctor_token.key"  # shared app-level encryption key
CREDENTIAL_VAULT_FILE = BASE_DIR / "signal_doctor_credentials.vault"
AUTH_SESSION_FILE = BASE_DIR / "signal_doctor_firebase_session.enc"
LEGACY_TOKEN_FILE = BASE_DIR / "signal_doctor_upstox_token.txt"
SIGNALS_FILE = BASE_DIR / "signal_doctor_active_signals.json"
SIGNALS_BACKUP = BASE_DIR / "signal_doctor_active_signals.json.bak"
SETTINGS_FILE = BASE_DIR / "signal_doctor_settings.json"
JOURNAL_FILE = BASE_DIR / "signal_doctor_journal.csv"
CANDLE_TRACK_FILE = BASE_DIR / "signal_doctor_5m_evidence.json"
CANDLE_1M_TRACK_FILE = BASE_DIR / "signal_doctor_1m_sequence_evidence.json"
SEQUENCE_DATASET_FILE = BASE_DIR / "signal_doctor_sequence_outcomes.csv"
SEQUENCE_REJECTIONS_FILE = BASE_DIR / "signal_doctor_sequence_rejections.csv"
BACKEND_DB_FILE = BASE_DIR / "signal_doctor_backend.db"
BACKEND_SCHEMA_VERSION = 2
SEQUENCE_MODEL_DIR = BASE_DIR / "sequence_models"
INSTRUMENTS_FILE = BASE_DIR / "upstox_nse_instruments.json.gz"
CRASH_LOG_FILE = BASE_DIR / "signal_doctor_crash_log.txt"
CRASH_LOG_MAX_BYTES = 512 * 1024

# Local private data is namespaced by the authenticated Firebase UID.
# Firebase configuration and the encrypted auth-session vault remain device-global.
USER_DATA_DIR = None
USER_TOKEN_KEY_FILE = TOKEN_KEY_FILE  # intentionally app-global, not UID-scoped

def activate_user_storage(firebase_uid):
    """Switch every user-owned local artifact to an isolated UID namespace.

    No legacy shared files are auto-imported: their original owner cannot be
    established safely. They remain untouched in BASE_DIR for manual recovery.
    """
    uid = str(firebase_uid or "").strip()
    if not uid:
        raise RuntimeError("Cannot activate local storage without a Firebase UID.")
    digest = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:32]
    user_dir = BASE_DIR / "accounts" / digest
    user_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(user_dir, 0o700)
    except Exception:
        pass
    global USER_DATA_DIR
    global SIGNALS_FILE, SIGNALS_BACKUP, SETTINGS_FILE, JOURNAL_FILE
    global CANDLE_TRACK_FILE, CANDLE_1M_TRACK_FILE, SEQUENCE_DATASET_FILE
    global SEQUENCE_REJECTIONS_FILE, BACKEND_DB_FILE, SEQUENCE_MODEL_DIR
    global SIGNAL_AUDIT_DATASET_FILE
    USER_DATA_DIR = user_dir
    # Upstox token vault is intentionally NOT switched with the user namespace.
    # All authenticated accounts use the same app-owner-managed token.
    SIGNALS_FILE = user_dir / "signal_doctor_active_signals.json"
    SIGNALS_BACKUP = user_dir / "signal_doctor_active_signals.json.bak"
    SETTINGS_FILE = user_dir / "signal_doctor_settings.json"
    JOURNAL_FILE = user_dir / "signal_doctor_journal.csv"
    CANDLE_TRACK_FILE = user_dir / "signal_doctor_5m_evidence.json"
    CANDLE_1M_TRACK_FILE = user_dir / "signal_doctor_1m_sequence_evidence.json"
    SEQUENCE_DATASET_FILE = user_dir / "signal_doctor_sequence_outcomes.csv"
    SEQUENCE_REJECTIONS_FILE = user_dir / "signal_doctor_sequence_rejections.csv"
    BACKEND_DB_FILE = user_dir / "signal_doctor_backend.db"
    SEQUENCE_MODEL_DIR = user_dir / "sequence_models"
    SIGNAL_AUDIT_DATASET_FILE = user_dir / "signal_doctor_signal_audit_intelligence.csv"
    SEQUENCE_MODEL_DIR.mkdir(parents=True, exist_ok=True)
    return user_dir

NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
NIFTY500_CONSTITUENTS_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"
NIFTY500_FALLBACK_URL = "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
NIFTY500_CACHE_FILE = BASE_DIR / "nifty500_constituents.csv"
INTRADAY_URL = "https://api.upstox.com/v3/historical-candle/intraday/{instrument_key}/minutes/1"
INTRADAY_1M_URL = INTRADAY_URL  # master feed: 1-minute OHLCV
HISTORICAL_HOURLY_URL = "https://api.upstox.com/v3/historical-candle/{instrument_key}/hours/1/{to_date}/{from_date}"
HISTORICAL_1M_URL = "https://api.upstox.com/v3/historical-candle/{instrument_key}/minutes/1/{to_date}/{from_date}"
HISTORICAL_5M_URL = "https://api.upstox.com/v3/historical-candle/{instrument_key}/minutes/5/{to_date}/{from_date}"
LTP_URL = "https://api.upstox.com/v3/market-quote/ltp"

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
AUTO_REFRESH_SECONDS = 300
REQUEST_TIMEOUT = 20

MARKET_OPEN_TEXT = "MARKET OPEN — LIVE REVIEW"
MARKET_CLOSED_TEXT = "MARKET CLOSED — LAST CANDLE REVIEW"

# NSE trading holidays (YYYY-MM-DD). Populated from settings key "holidays"
# in signal_doctor_settings.json; edit that list each year.
# 2027 weekday trading holidays. Verify against NSE circulars and update yearly.
NSE_HOLIDAYS = {
    "2027-01-26", "2027-03-10", "2027-03-22", "2027-03-26", "2027-04-14",
    "2027-04-15", "2027-04-19", "2027-05-17", "2027-06-16", "2027-10-29",
}


# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------

def safe_float(value, default=0.0):
    try:
        v = float(str(value).strip().replace("%", "").replace(",", ""))
    except Exception:
        return default
    return v if math.isfinite(v) else default


def is_price_on_tick(price, tick_size, tolerance=1e-6):
    p = safe_float(price, 0.0)
    tick = safe_float(tick_size, 0.0)
    if p <= 0 or tick <= 0:
        return False
    return abs(p / tick - round(p / tick)) <= tolerance


# ------------------------------------------------------------
# GTEI V1.0 + PZ CLOSED LOOP V1.0 — Global Timestamp & Event Integrity Engine
# All device-generated time originates from this UTC clock. Legacy
# now_text() remains IST-formatted for backwards compatibility with
# existing UI/CSV/date parsers; canonical event storage is UTC ISO-8601.
# ------------------------------------------------------------
GTEI_VERSION = "1.0"
GTEI_DISPLAY_TZ = IST
GTEI_STORAGE_TZ = timezone.utc


def gtei_now_utc():
    """Single authoritative device clock; always returns aware UTC."""
    return datetime.now(timezone.utc)


def gtei_to_utc(value, assume_tz=IST):
    """Normalize datetime/ISO text to aware UTC. Naive legacy values assume IST."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except Exception:
                    continue
            if dt is None:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=assume_tz)
    return dt.astimezone(timezone.utc)


def gtei_utc_iso(value=None):
    dt = gtei_to_utc(value) if value is not None else gtei_now_utc()
    if dt is None:
        return None
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def gtei_ist_text(value):
    dt = gtei_to_utc(value)
    return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST") if dt else "TIME UNAVAILABLE"


def gtei_event_time(event_time=None, signal=None):
    """Return normalized event time and its provenance without inventing market time."""
    raw = event_time
    source = "EXPLICIT_EVENT_TIME" if raw else "FALLBACK_DEVICE_TIME"
    if raw is None and isinstance(signal, dict):
        raw = signal.get("market_data_asof") or signal.get("created_at")
        if raw:
            source = "SIGNAL_OR_MARKET_REFERENCE"
    normalized = gtei_utc_iso(raw) if raw else None
    if not normalized:
        normalized = gtei_utc_iso()
        source = "DEVICE_OBSERVATION_TIME"
    return normalized, source


def now_ist():
    return gtei_now_utc().astimezone(IST)


def now_text():
    # Compatibility adapter: existing screens and legacy files expect IST text.
    return now_ist().strftime("%Y-%m-%d %H:%M:%S")


def fmt(value):
    return f"{value:.2f}"


def clamp(value, low=1.0, high=99.0):
    return round(max(low, min(high, value)), 1)


def body_size(c):
    return abs(c["close"] - c["open"])


def candle_range(c):
    return max(0.01, c["high"] - c["low"])


def is_green(c):
    return c["close"] > c["open"]


def is_red(c):
    return c["close"] < c["open"]


def is_trading_day(n=None):
    n = n or now_ist()
    return n.weekday() < 5 and n.strftime("%Y-%m-%d") not in NSE_HOLIDAYS


def in_market_hours():
    n = now_ist()
    return is_trading_day(n) and time(9, 15) <= n.time() <= time(15, 30)


def in_refresh_window():
    """Auto-refresh window: includes a 15-minute grace period after the close so the
    final 15:25 bar (complete at 15:30:00) is captured for the EOD audit."""
    n = now_ist()
    return is_trading_day(n) and time(9, 15) <= n.time() <= time(15, 45)


def market_state(last_candle_dt=None):
    n = now_ist()
    fresh = True
    if last_candle_dt is not None:
        age = n - last_candle_dt
        fresh = (last_candle_dt.date() == n.date()
                 and -timedelta(minutes=2) <= age < timedelta(minutes=20))
    return MARKET_OPEN_TEXT if (in_market_hours() and fresh) else MARKET_CLOSED_TEXT


_STORAGE_LOCK = threading.RLock()


def atomic_write(path, text):
    with _STORAGE_LOCK:
        tmp = path.with_name(path.name + ".tmp")
        if isinstance(text, (bytes, bytearray)):
            with tmp.open("wb") as h:
                h.write(bytes(text))
                h.flush()
                os.fsync(h.fileno())
        else:
            with tmp.open("w", encoding="utf-8") as h:
                h.write(str(text))
                h.flush()
                os.fsync(h.fileno())
        os.replace(tmp, path)


def http_get(url, retries=3, **kw):
    delay = 1.0
    for attempt in range(retries):
        last = attempt == retries - 1
        try:
            r = requests.get(url, **kw)
            code = getattr(r, "status_code", 200)
            if code in (429, 500, 502, 503, 504) and not last:
                wait = delay
                try:
                    ra = float((getattr(r, "headers", None) or {}).get("Retry-After", ""))
                    if ra > 0:
                        wait = min(ra, 30.0)
                except (TypeError, ValueError):
                    pass
                _time.sleep(wait)
                delay *= 2
                continue
            r.raise_for_status()
            return r
        except (requests.ConnectionError, requests.Timeout):
            if last:
                raise
            _time.sleep(delay)
            delay *= 2
    raise RuntimeError("HTTP retries exhausted")


# Signal Lifecycle V1: validation snapshots are never terminal outcomes.
LIFECYCLE_VERSION = "1.0"
FINAL_OUTCOMES = {"T1_HIT", "T2_HIT", "SL_HIT", "EXPIRED_NO_ENTRY", "FINALIZED"}

def lifecycle_defaults(signal):
    signal.setdefault("lifecycle_version", LIFECYCLE_VERSION)
    signal.setdefault("validation_state", "NOT_VALIDATED")
    signal.setdefault("tracking_state", "NOT_STARTED")
    signal.setdefault("session_state", "IN_SESSION")
    signal.setdefault("audit_state", "NOT_DUE")
    signal.setdefault("final_outcome", "")
    signal.setdefault("is_finalized", False)
    signal.setdefault("finalized_at", "")
    signal.setdefault("setup_state", "UNASSESSED")
    signal.setdefault("execution_state", "NOT_TRIGGERED")
    signal.setdefault("entry_triggered", False)
    signal.setdefault("t1_hit", False)
    signal.setdefault("t2_hit", False)
    signal.setdefault("sl_hit", False)
    signal.setdefault("post_t1_stop_hit", False)
    signal.setdefault("post_t1_stop_time", "")
    signal.setdefault("ambiguous_sequence", False)
    signal.setdefault("lifecycle_events", [])
    return signal

def lifecycle_event(signal, event_type, detail=None, event_time=None):
    lifecycle_defaults(signal)
    event_raw = event_time or now_text()
    event_utc = gtei_utc_iso(event_raw)
    event = {"event_type": str(event_type), "event_time": gtei_ist_text(event_utc),
              "event_time_utc": event_utc, "event_time_ist": gtei_ist_text(event_utc),
              "processed_at_utc": gtei_utc_iso(), "timestamp_source": "EXPLICIT_EVENT_TIME" if event_time else "DEVICE_OBSERVATION_TIME",
              "gtei_version": GTEI_VERSION, "detail": detail or {}}
    events = signal.setdefault("lifecycle_events", [])
    # processed_at_utc changes on every call, so comparing whole dictionaries is
    # not idempotent. Use the source event identity (type + normalized event time).
    event_key = (event["event_type"].strip().upper(), event["event_time_utc"])
    duplicate = any(
        isinstance(old, dict)
        and (str(old.get("event_type", "")).strip().upper(),
             str(old.get("event_time_utc") or gtei_utc_iso(old.get("event_time") or ""))) == event_key
        for old in events
    )
    if not duplicate:
        events.append(event)
    return next((old for old in reversed(events) if isinstance(old, dict)
                 and str(old.get("event_type", "")).strip().upper() == event_key[0]
                 and str(old.get("event_time_utc") or "") == event_key[1]), event)

def lifecycle_finalized(signal):
    """Interpret persisted finalization flags without treating the string 'false' as true."""
    if not isinstance(signal, dict):
        return False
    value = signal.get("is_finalized", False)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "finalized", "complete", "completed")
    return bool(value)


def lifecycle_integrity_audit(signal):
    """Return deterministic lifecycle integrity findings for release/paper-trade QA.

    This is diagnostic only: it never changes state, creates timestamps, or fabricates
    outcomes. Missing evidence is reported as a finding rather than inferred.
    """
    if not isinstance(signal, dict):
        return {"ok": False, "status": "INVALID_SIGNAL", "errors": ["Signal is not a mapping"]}
    errors, warnings = [], []
    sid = str(signal.get("signal_id") or signal.get("id") or "").strip()
    if not sid:
        errors.append("MISSING_SIGNAL_ID")
    direction = str(signal.get("direction") or "").upper()
    if direction not in ("LONG", "SHORT"):
        errors.append("INVALID_DIRECTION")
    def _audit_bool(value):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "y", "confirmed", "hit")
        return bool(value)
    entry_hit = _audit_bool(signal.get("watchlist_entry_triggered")) or _audit_bool(signal.get("entry_triggered"))
    entry_time = signal.get("entry_triggered_at") or signal.get("fill_at") or signal.get("watchlist_entry_triggered_at")
    fill_price = safe_float(signal.get("watchlist_entry_fill_price", signal.get("fill_price")), None)
    if entry_hit and not entry_time:
        errors.append("ENTRY_CONFIRMED_WITHOUT_TIMESTAMP")
    if entry_hit and (fill_price is None or fill_price <= 0):
        warnings.append("ENTRY_CONFIRMED_WITHOUT_VERIFIED_FILL_PRICE")
    if not entry_hit and any(_audit_bool(signal.get(k)) for k in ("watchlist_t1_hit", "watchlist_t2_hit", "watchlist_sl_hit", "t1_hit", "t2_hit", "sl_hit", "post_t1_stop_hit")):
        errors.append("MILESTONE_RECORDED_BEFORE_ENTRY")
    if _audit_bool(signal.get("post_t1_stop_hit")) and not any(
            _audit_bool(signal.get(k)) for k in ("t1_hit", "t2_hit", "watchlist_t1_hit", "watchlist_t2_hit")):
        errors.append("POST_T1_STOP_WITHOUT_TARGET_1_EVIDENCE")
    if _audit_bool(signal.get("post_t1_stop_hit")) and not signal.get("post_t1_stop_time"):
        errors.append("POST_T1_STOP_WITHOUT_TIMESTAMP")
    milestone_specs = (("t1", "watchlist_t1_hit", "watchlist_t1_hit_at", "t1_hit_at"),
                       ("t2", "watchlist_t2_hit", "watchlist_t2_hit_at", "t2_hit_at"),
                       ("sl", "watchlist_sl_hit", "watchlist_sl_hit_at", "sl_hit_at"))
    hit_count = 0
    entry_dt = None
    if entry_time:
        try:
            entry_dt = parse_iso_timestamp(entry_time)
            if entry_dt.tzinfo is None:
                entry_dt = entry_dt.replace(tzinfo=IST)
            else:
                entry_dt = entry_dt.astimezone(IST)
        except Exception:
            warnings.append("ENTRY_TIMESTAMP_UNPARSEABLE")
    for label, flag, watch_time, canonical_time in milestone_specs:
        hit = _audit_bool(signal.get(flag)) or _audit_bool(signal.get(label + "_hit"))
        hit_time = signal.get(watch_time) or signal.get(canonical_time)
        if hit and not hit_time:
            errors.append(label.upper() + "_HIT_WITHOUT_TIMESTAMP")
        if hit and hit_time and entry_dt is not None:
            try:
                milestone_dt = parse_iso_timestamp(hit_time)
                if milestone_dt.tzinfo is None:
                    milestone_dt = milestone_dt.replace(tzinfo=IST)
                else:
                    milestone_dt = milestone_dt.astimezone(IST)
                if milestone_dt < entry_dt:
                    errors.append(label.upper() + "_HIT_BEFORE_ENTRY")
            except Exception:
                warnings.append(label.upper() + "_TIMESTAMP_UNPARSEABLE")
        hit_count += int(hit)
    if hit_count > 1 and not (signal.get("watchlist_replay_ambiguous") or signal.get("ambiguous_sequence")):
        warnings.append("MULTIPLE_TERMINAL_MILESTONES_REQUIRE_CHRONOLOGY_AUDIT")
    if lifecycle_finalized(signal) and not (signal.get("audited_at") or signal.get("finalized_at")):
        errors.append("FINALIZED_WITHOUT_AUDIT_TIMESTAMP")
    outcome = str(signal.get("final_outcome") or signal.get("watchlist_audit_outcome_label") or "").strip()
    if lifecycle_finalized(signal) and not outcome:
        errors.append("FINALIZED_WITHOUT_OUTCOME_LABEL")
    return {"ok": not errors, "status": "PASS" if not errors else "FAIL",
            "signal_id": sid, "errors": errors, "warnings": warnings,
            "entry_confirmed": entry_hit, "milestone_hits": hit_count,
            "finalized": lifecycle_finalized(signal)}


def canonical_validation_state(report):
    """Classify a validation snapshot; never finalizes the signal."""
    verdict = str(report.get("verdict", "") or "").upper()
    status = str(report.get("status", "") or "").upper()
    if "INVALIDATED" in verdict or "INVALIDATED" in status or "STOP BREACHED BEFORE ENTRY" in verdict:
        return "SETUP_INVALIDATED_BEFORE_ENTRY"
    if report.get("ambiguous_sequence"):
        return "SEQUENCE_AMBIGUOUS"
    if report.get("entry_triggered"):
        return "ENTRY_TRIGGERED_TRACKING"
    return "WAITING_FOR_ENTRY"


def is_final_verdict(verdict, t2):
    v = str(verdict or "").strip().upper()
    return (
        v in ("T2 HIT", "SL HIT")
        or v.startswith(("T1 HIT — STOPPED", "AMBIGUOUS",
                         "GAP ENTRY — TARGET ALREADY PASSED", "EXPIRED"))
        or (v == "T1 HIT" and t2 is None)
    )


def valid_record(item):
    def positive_price(v):
        return (not isinstance(v, bool) and isinstance(v, (int, float))
                and math.isfinite(v) and v > 0)

    def optional_percent(v):
        return (not isinstance(v, bool) and isinstance(v, (int, float))
                and math.isfinite(v) and 0 <= v <= 100)

    try:
        if not isinstance(item, dict) or not str(item.get("stock", "")).strip():
            return False
        direction = item.get("direction")
        if direction not in ("LONG", "SHORT"):
            return False
        if not all(positive_price(item.get(k)) for k in ("entry", "sl", "t1")):
            return False
        t2 = item.get("t2")
        if t2 is not None and not positive_price(t2):
            return False
        entry, sl, t1 = item["entry"], item["sl"], item["t1"]
        if direction == "LONG":
            if not sl < entry < t1 or (t2 is not None and not t1 < t2):
                return False
        else:
            if not sl > entry > t1 or (t2 is not None and not t2 < t1):
                return False
        for key in ("original_score", "original_t1_chance", "original_t2_chance",
                    "original_sl_chance"):
            if key in item and item[key] is not None and not optional_percent(item[key]):
                return False
        parse_signal_datetime(item)
        return True
    except Exception:
        return False


def journal_fingerprint(signal, report, policy):
    return "|".join(str(x) for x in (
        policy, signal["entry"], signal["sl"], signal["t1"], signal["t2"], report["verdict"],
        report["entry_trigger_time"], report["t1_hit_time"], report["t2_hit_time"],
        report["sl_hit_time"], report["post_t1_stop_time"]))


POLICIES = ("BREAKEVEN", "ORIGINAL_SL", "NONE")
POLICY_HELP = {
    "BREAKEVEN": "After T1, stop is set to fill price. T2 is tracked.",
    "ORIGINAL_SL": "After T1, original SL remains active.",
    "NONE": "After T1, no stop is tracked.",
}


def realized_r_for(signal, report, policy):
    """Realized R for outcomes whose exit price is determinable; else None.

    Assumes the whole position is held to the final exit (no partial booking at T1).
    """
    verdict = str(report.get("verdict", "")).upper()
    fill = _num(report.get("fill_price")) or _num(signal.get("entry"))
    sl = _num(signal.get("sl"))
    if not fill or sl is None:
        return None
    risk = abs(fill - sl)
    if risk <= 0:
        return None

    def rr(level):
        lv = _num(level)
        return None if lv is None else round(abs(lv - fill) / risk, 3)

    if verdict == "T2 HIT":
        return rr(signal.get("t2"))
    if verdict == "SL HIT":
        return -1.0
    if verdict == "T1 HIT" and signal.get("t2") is None:
        return rr(signal.get("t1"))
    if verdict.startswith("T1 HIT — STOPPED"):
        if policy == "BREAKEVEN":
            return 0.0
        if policy == "ORIGINAL_SL":
            return -1.0
    return None



def _is_android_runtime():
    try:
        from kivy.utils import platform
        return platform == "android"
    except Exception:
        return False


class _AndroidKeystoreAESGCM:
    """AES-GCM backed by a non-exportable Android Keystore key."""

    def __init__(self, alias):
        from jnius import autoclass, cast
        self.autoclass = autoclass
        self.cast = cast
        self.alias = alias

        KeyStore = autoclass("java.security.KeyStore")
        self.ks = KeyStore.getInstance("AndroidKeyStore")
        self.ks.load(None)

        if not self.ks.containsAlias(alias):
            KeyGenerator = autoclass("javax.crypto.KeyGenerator")
            KeyProperties = autoclass("android.security.keystore.KeyProperties")
            Builder = autoclass(
                "android.security.keystore.KeyGenParameterSpec$Builder"
            )
            purpose = (
                int(KeyProperties.PURPOSE_ENCRYPT)
                | int(KeyProperties.PURPOSE_DECRYPT)
            )
            builder = Builder(alias, purpose)
            builder.setBlockModes(cast("java.lang.String[]", ["GCM"]))
            builder.setEncryptionPaddings(
                cast("java.lang.String[]", ["NoPadding"])
            )
            builder.setRandomizedEncryptionRequired(False)
            builder.setUserAuthenticationRequired(False)
            generator = KeyGenerator.getInstance("AES", "AndroidKeyStore")
            generator.init(builder.build())
            generator.generateKey()

        self.key = self.ks.getKey(alias, None)

    @staticmethod
    def _java_bytes(data):
        from array import array
        return array("b", (x if x < 128 else x - 256 for x in bytes(data)))

    @staticmethod
    def _python_bytes(data):
        return bytes((int(x) & 255 for x in data))

    def _cipher(self, mode, nonce, aad):
        Cipher = self.autoclass("javax.crypto.Cipher")
        GCMParameterSpec = self.autoclass(
            "javax.crypto.spec.GCMParameterSpec"
        )
        cipher = Cipher.getInstance("AES/GCM/NoPadding")
        spec = GCMParameterSpec(128, self._java_bytes(nonce))
        cipher.init(mode, self.key, spec)
        cipher.updateAAD(self._java_bytes(aad))
        return cipher

    def encrypt(self, nonce, data, aad):
        if len(nonce) != 12:
            raise ValueError("AES-GCM nonce must be 12 bytes")
        Cipher = self.autoclass("javax.crypto.Cipher")
        cipher = self._cipher(
            int(Cipher.ENCRYPT_MODE), nonce, aad
        )
        result = cipher.doFinal(self._java_bytes(data))
        return self._python_bytes(result)

    def decrypt(self, nonce, data, aad):
        if len(nonce) != 12:
            raise ValueError("AES-GCM nonce must be 12 bytes")
        Cipher = self.autoclass("javax.crypto.Cipher")
        cipher = self._cipher(
            int(Cipher.DECRYPT_MODE), nonce, aad
        )
        result = cipher.doFinal(self._java_bytes(data))
        return self._python_bytes(result)


def _vault_key():
    """Android Keystore on Android; app-private AES key on desktop."""
    if _is_android_runtime():
        return _AndroidKeystoreAESGCM(
            "SignalDoctorPro.FirebaseVault.V2"
        )
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as exc:
        raise RuntimeError(
            "Credential vault requires cryptography (AES-GCM)."
        ) from exc
    if TOKEN_KEY_FILE.exists():
        key = TOKEN_KEY_FILE.read_bytes()
        if len(key) != 32:
            raise RuntimeError(
                "Credential vault key is damaged. Re-enter credentials after recovery."
            )
    else:
        key = os.urandom(32)
        fd = os.open(
            str(TOKEN_KEY_FILE),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600
        )
        with os.fdopen(fd, "wb") as f:
            f.write(key)
            f.flush()
            os.fsync(f.fileno())
    try:
        os.chmod(TOKEN_KEY_FILE, 0o600)
    except Exception:
        pass
    return AESGCM(key)


def load_credential_vault():
    if not CREDENTIAL_VAULT_FILE.exists():
        return {"firebase_api_key": "", "firebase_project_id": ""}
    raw = CREDENTIAL_VAULT_FILE.read_bytes()
    android = _is_android_runtime()
    if android and raw.startswith(b"SDCV1"):
        raise RuntimeError(
            "Legacy Firebase vault cannot be opened with Android Keystore. "
            "Your old vault was preserved. Re-enter Firebase credentials."
        )
    if not android and raw.startswith(b"SDCV2"):
        raise RuntimeError(
            "This vault was encrypted by Android Keystore and cannot be opened on desktop."
        )
    expected = b"SDCV2" if android else b"SDCV1"
    if not raw.startswith(expected) or len(raw) < 34:
        raise RuntimeError(
            "Credential vault format invalid; credentials must be re-entered."
        )
    try:
        data = _vault_key().decrypt(
            raw[5:17], raw[17:],
            b"SignalDoctorProCredentialVaultV1"
        )
        result = json.loads(data.decode("utf-8"))
        return {
            "firebase_api_key": str(result.get("firebase_api_key", "")),
            "firebase_project_id": str(result.get("firebase_project_id", ""))
        }
    except Exception as exc:
        raise RuntimeError(
            "Unable to decrypt credential vault. Re-enter credentials; "
            "the existing vault file was preserved."
        ) from exc



def save_credential_vault(credentials):
    clean = {
        "firebase_api_key": str(credentials.get("firebase_api_key", "")),
        "firebase_project_id": str(credentials.get("firebase_project_id", ""))
    }
    android = _is_android_runtime()
    cipher = _vault_key()
    nonce = os.urandom(12)
    payload = cipher.encrypt(
        nonce,
        json.dumps(clean).encode("utf-8"),
        b"SignalDoctorProCredentialVaultV1"
    )
    prefix = b"SDCV2" if android else b"SDCV1"
    atomic_write(CREDENTIAL_VAULT_FILE, prefix + nonce + payload)
    try:
        os.chmod(CREDENTIAL_VAULT_FILE, 0o600)
    except Exception:
        pass


def load_settings():
    cfg = {
        "post_t1_policy": "BREAKEVEN", "risk_per_trade": 0.0, "holidays": [],
        "firebase_api_key": "", "firebase_project_id": "",
        # Generative AI is disabled in V5.4.44. ML models run locally via scikit-learn.
        "holly_ai_mode": "DISABLED", "upstox_shadow_mode": False,
    }
    data = {}
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if data.get("post_t1_policy") in POLICIES: cfg["post_t1_policy"] = data["post_t1_policy"]
        cfg["risk_per_trade"] = max(0.0, safe_float(data.get("risk_per_trade", 0), 0.0))
        hol = []
        for h in data.get("holidays", []) or []:
            try: datetime.strptime(str(h), "%Y-%m-%d"); hol.append(str(h))
            except ValueError: continue
        cfg["holidays"] = hol
        cfg["holly_ai_mode"] = "DISABLED"
        cfg["upstox_shadow_mode"] = bool(data.get("upstox_shadow_mode", False))
    except Exception: pass
    # One-time migration: move legacy Firebase values from plaintext settings to vault.
    legacy_creds = {"firebase_api_key": str(data.get("firebase_api_key", "")), "firebase_project_id": str(data.get("firebase_project_id", ""))}
    try:
        vault = load_credential_vault()
        if any(legacy_creds.values()) and not any(vault.values()):
            save_credential_vault(legacy_creds); vault = legacy_creds
        cfg.update(vault)
        if any(legacy_creds.values()):
            save_settings(cfg)  # rewrites settings without plaintext credential fields
    except Exception:
        cfg.update({"firebase_api_key": "", "firebase_project_id": ""})
    NSE_HOLIDAYS.clear(); NSE_HOLIDAYS.update(cfg["holidays"])
    return cfg



def save_settings(cfg):
    # Credentials are deliberately excluded from settings.json; only vault ciphertext stores them.
    safe_cfg = {k: v for k, v in cfg.items() if k not in ("firebase_api_key", "firebase_project_id")}
    atomic_write(SETTINGS_FILE, json.dumps(safe_cfg, indent=2))


def export_file(name, data):
    try:
        from jnius import autoclass
    except Exception:
        autoclass = None
    if autoclass is not None:
        PythonActivity = autoclass("org.kivy.android.PythonActivity")
        ContentValues = autoclass("android.content.ContentValues")
        Downloads = autoclass("android.provider.MediaStore$Downloads")
        resolver = PythonActivity.mActivity.getContentResolver()
        values = ContentValues()
        values.put("_display_name", name)
        values.put("mime_type", "text/csv")
        values.put("relative_path", "Download")
        uri = resolver.insert(Downloads.EXTERNAL_CONTENT_URI, values)
        if uri is None:
            raise RuntimeError("Android refused to create the file")
        stream = resolver.openOutputStream(uri)
        try:
            stream.write(bytearray(data))
        finally:
            stream.close()
        return f"Downloads/{name}"
    folder = Path.home() / "Downloads"
    if not folder.exists():
        folder = BASE_DIR / "exports"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    target.write_bytes(data)
    return str(target)


def friendly_error(exc):
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        if code in (401, 403):
            return "Upstox token invalid or expired. The app owner must refresh the shared token configuration."
        if code == 429:
            return "Upstox rate limit hit. Wait a minute."
        return f"Upstox HTTP {code}."
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return "Network connection issue. Check internet."
    return str(exc)


def parse_iso_timestamp(value):
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST)


def normalize_time(text):
    t = str(text).strip().replace(".", ":").replace(" ", "")
    if not t:
        n = now_ist()
        return f"{n.hour:02d}:{(n.minute // 5) * 5:02d}"
    if ":" not in t:
        if t.isdigit() and len(t) in (3, 4):
            t = t[:-2] + ":" + t[-2:]
        else:
            raise ValueError("Time example: 14:55 or 1455")
    try:
        h, m = t.split(":", 1)
        h, m = int(h), int(m)
    except ValueError:
        raise ValueError("Time example: 14:55 or 1455")
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("Time out of range")
    return f"{h:02d}:{m:02d}"


def parse_signal_datetime(signal):
    text = f"{signal['signal_date']} {signal['signal_time']}"
    try:
        fmt_ = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
        return datetime.strptime(text, fmt_).replace(tzinfo=IST)
    except ValueError as exc:
        raise ValueError("Date YYYY-MM-DD, Time HH:MM") from exc


FIELD_ALIASES = {
    "stock": "stock", "symbol": "stock",
    "direction": "direction", "dir": "direction", "side": "direction",
    "signal date": "signal_date", "date": "signal_date",
    "signal time": "signal_time", "time": "signal_time",
    "entry": "entry",
    "sl": "sl", "stop loss": "sl", "stop-loss": "sl", "stoploss": "sl",
    "t1": "t1", "target1": "t1", "target 1": "t1",
    "t2": "t2", "target2": "t2", "target 2": "t2",
    "original score": "original_score", "score": "original_score",
    "original t1 chance": "original_t1_chance", "t1 chance": "original_t1_chance",
    "original t2 chance": "original_t2_chance", "t2 chance": "original_t2_chance",
    "original sl chance": "original_sl_chance", "sl chance": "original_sl_chance",
    "instrument key": "instrument_key",
}


def build_signal(raw):
    stock = str(raw.get("stock", "")).strip().upper()
    if not stock:
        raise ValueError("Stock is required")

    entry = safe_float(raw.get("entry"))
    sl = safe_float(raw.get("sl"))
    t1 = safe_float(raw.get("t1"))
    t2_text = str(raw.get("t2", "")).strip()
    t2 = safe_float(t2_text) if t2_text else None
    if not all(v > 0 for v in (entry, sl, t1)) or (t2 is not None and t2 <= 0):
        raise ValueError("Prices must be positive numbers")

    direction = str(raw.get("direction", "")).strip().upper()
    direction = {"BUY": "LONG", "SELL": "SHORT"}.get(direction, direction)
    if not direction:
        direction = "LONG" if sl < entry else "SHORT"
    if direction != "LONG":
        raise ValueError("LONG-only policy: SHORT signals are disabled")

    if direction == "LONG" and not (sl < entry < t1 and (t2 is None or t1 < t2)):
        raise ValueError("LONG geometry: SL < Entry < T1 < T2")
    if direction == "SHORT" and not (sl > entry > t1 and (t2 is None or t1 > t2)):
        raise ValueError("SHORT geometry: SL > Entry > T1 > T2")

    date_text = str(raw.get("signal_date", "")).strip() or now_ist().strftime("%Y-%m-%d")
    # Integrity patch: reject malformed dates before IDs/storage/UI can propagate them.
    try:
        parsed_date = datetime.strptime(date_text, "%Y-%m-%d")
        if parsed_date.strftime("%Y-%m-%d") != date_text:
            raise ValueError
    except Exception:
        raise ValueError("Signal date must be valid YYYY-MM-DD (example: 2026-11-26)")
    time_text = normalize_time(raw.get("signal_time", ""))
    try:
        datetime.strptime(time_text, "%H:%M")
    except Exception:
        raise ValueError("Signal time must be valid HH:MM (24-hour format)")
    immutable_key = "|".join(str(x) for x in (stock, direction, date_text, time_text,
                                                   entry, sl, t1, t2))
    stable_signal_id = hashlib.sha256(immutable_key.encode("utf-8")).hexdigest()[:32]
    signal = {
        "id": stable_signal_id,
        "stock": stock,
        "direction": direction,
        "signal_date": date_text,
        "signal_time": time_text,
        "entry": entry, "sl": sl, "t1": t1, "t2": t2,
        "original_score": safe_float(raw.get("original_score", 0)),
        "original_t1_chance": safe_float(raw.get("original_t1_chance", 55)),
        "original_t2_chance": safe_float(raw.get("original_t2_chance", 35)),
        "original_sl_chance": safe_float(raw.get("original_sl_chance", 25)),
        "instrument_key": str(raw.get("instrument_key", "")).strip(),
        "created_at": now_text(),
        "signal_created_at": now_text(),
        "signal_id": stable_signal_id,
        "status": "ACTIVE", "last_verdict": "NOT VALIDATED",
        "validation_state": "NOT_VALIDATED", "tracking_state": "NOT_STARTED",
        "session_state": "IN_SESSION", "audit_state": "NOT_DUE",
        "final_outcome": "", "is_finalized": False, "finalized_at": "",
        "lifecycle_version": LIFECYCLE_VERSION, "lifecycle_events": [],
        "last_cmp": 0.0, "max_price_seen": 0.0, "min_price_seen": 0.0,
        "mfe": 0.0, "mae": 0.0,
    }
    parse_signal_datetime(signal)
    canonical_event_append(signal, "SIGNAL_CREATED", {"symbol": stock, "entry": entry, "sl": sl, "t1": t1, "t2": t2}, event_time=signal["signal_created_at"], state="SIGNAL_CREATED")
    return signal


def parse_signal_text(text):
    raw = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        left, right = line.split(":", 1)
        key = FIELD_ALIASES.get(left.strip().lower())
        if key:
            raw[key] = right.strip()
    if not raw.get("stock"):
        raise ValueError("Clipboard has no 'Stock: SYMBOL' line")
    return build_signal(raw)


# ------------------------------------------------------------
# Local backend repository (Firebase-independent; cloud adapter can be added later)
# ------------------------------------------------------------

@contextmanager
def db_session(*args, **kwargs):
    """Commit or roll back, then close (sqlite3's own context manager never closes)."""
    db = sqlite3.connect(*args, **kwargs)
    try:
        with db:
            yield db
    finally:
        db.close()


_PZ_DIAG_SCHEMA = ("CREATE TABLE IF NOT EXISTS pz_pipeline_diagnostics("
                   "id INTEGER PRIMARY KEY AUTOINCREMENT, cycle TEXT, uid TEXT, stage TEXT, reason TEXT, "
                   "symbol TEXT, signal_id TEXT, detail TEXT, created_at TEXT)")


def backend_init():
    """Create the local durable backend schema. Uses one short-lived connection per call."""
    BACKEND_DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS backend_meta (
            key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS profit_zone_evidence (
            zone_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, direction TEXT NOT NULL CHECK(direction='LONG'),
            model_version TEXT, market_data_asof TEXT NOT NULL, observed_at TEXT NOT NULL,
            p_t1 REAL, p_t2 REAL, rank REAL, entry REAL, stop_loss REAL,
            target1 REAL, target2 REAL, payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_profit_zone_symbol_time
            ON profit_zone_evidence(symbol,market_data_asof);
        CREATE TABLE IF NOT EXISTS canonical_event_ledger (
            event_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL, zone_id TEXT,
            event_type TEXT NOT NULL, event_time TEXT NOT NULL,
            processed_at TEXT NOT NULL, model_version TEXT,
            payload_json TEXT NOT NULL,
            event_time_utc TEXT, event_time_ist TEXT,
            received_at_utc TEXT, processed_at_utc TEXT,
            timestamp_source TEXT, timeframe TEXT, event_status TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_canonical_events_signal_time
            ON canonical_event_ledger(signal_id,event_time);
        CREATE TABLE IF NOT EXISTS canonical_signal_state (
            signal_id TEXT PRIMARY KEY, zone_id TEXT, model_version TEXT,
            direction TEXT NOT NULL CHECK(direction='LONG'),
            state TEXT NOT NULL, signal_created_at TEXT,
            market_data_asof TEXT, entry_triggered_at TEXT, fill_at TEXT,
            t1_hit_at TEXT, t2_hit_at TEXT, sl_hit_at TEXT,
            completed_at TEXT, audited_at TEXT, updated_at TEXT NOT NULL,
            state_event_time_utc TEXT, payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS signal_records (
            signal_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, signal_date TEXT,
            signal_time TEXT, direction TEXT, lifecycle_state TEXT,
            payload_json TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS journal_events (
            event_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL,
            checked_at TEXT NOT NULL, status TEXT, verdict TEXT,
            payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_journal_signal_time
            ON journal_events(signal_id, checked_at);
        CREATE TABLE IF NOT EXISTS audited_outcomes (
            signal_id TEXT PRIMARY KEY, outcome_label TEXT NOT NULL,
            realized_r REAL, audited_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS wallet_accounts (
            account_id TEXT PRIMARY KEY, initial_capital REAL NOT NULL,
            cash_balance REAL NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            reset_count INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS wallet_orders (
            order_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL, symbol TEXT NOT NULL,
            side TEXT NOT NULL, quantity INTEGER NOT NULL, order_type TEXT NOT NULL,
            trigger_price REAL NOT NULL, fill_price REAL, status TEXT NOT NULL,
            created_at TEXT NOT NULL, filled_at TEXT, reason TEXT, payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wallet_orders_status ON wallet_orders(status, created_at);
        CREATE TABLE IF NOT EXISTS wallet_positions (
            position_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE, symbol TEXT NOT NULL,
            side TEXT NOT NULL, quantity INTEGER NOT NULL, entry_price REAL NOT NULL,
            last_price REAL NOT NULL, stop_loss REAL, target1 REAL, target2 REAL,
            status TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT,
            realized_pnl REAL NOT NULL DEFAULT 0, unrealized_pnl REAL NOT NULL DEFAULT 0,
            exit_reason TEXT, payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS wallet_ledger (
            ledger_id TEXT PRIMARY KEY, event_type TEXT NOT NULL, signal_id TEXT,
            amount REAL NOT NULL, balance_after REAL NOT NULL, created_at TEXT NOT NULL,
            note TEXT, payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_wallet_ledger_time ON wallet_ledger(created_at);
        CREATE TABLE IF NOT EXISTS adaptive_observations (
            observation_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL, symbol TEXT NOT NULL,
            direction TEXT NOT NULL, zone_key TEXT NOT NULL, outcome TEXT NOT NULL,
            realized_r REAL, probability_pct REAL, observed_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS watchlist_symbols (
            account_id TEXT NOT NULL, symbol TEXT NOT NULL, added_at TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(account_id,symbol)
        );
        CREATE TABLE IF NOT EXISTS watchlist_observations (
            observation_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, symbol TEXT NOT NULL,
            signal_id TEXT, observed_at TEXT NOT NULL, ltp REAL NOT NULL,
            direction TEXT, entry_price REAL, stop_loss REAL, target1 REAL, target2 REAL,
            probability_pct REAL, zone_key TEXT, outcome_label TEXT, realized_r REAL,
            features_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_watchlist_obs_symbol_time
            ON watchlist_observations(account_id,symbol,observed_at);
        CREATE INDEX IF NOT EXISTS idx_watchlist_obs_signal
            ON watchlist_observations(account_id,signal_id,outcome_label);
        CREATE TABLE IF NOT EXISTS overnight_candidates (
            target_date TEXT NOT NULL, asof_date TEXT NOT NULL, symbol TEXT NOT NULL,
            rank REAL, payload_json TEXT NOT NULL, created_at TEXT NOT NULL,
            live_zone_match INTEGER NOT NULL DEFAULT 0, live_leader_match INTEGER NOT NULL DEFAULT 0,
            matched_at TEXT, PRIMARY KEY(target_date,symbol)
        );
        CREATE INDEX IF NOT EXISTS idx_overnight_target_rank
            ON overnight_candidates(target_date,rank DESC);
        CREATE TABLE IF NOT EXISTS backend_errors (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            component TEXT NOT NULL, message TEXT NOT NULL
        );
        """)
        # Additive migration: existing installations retain all legacy event rows.
        event_cols = {row[1] for row in db.execute("PRAGMA table_info(canonical_event_ledger)").fetchall()}
        for col, sql_type in (("event_time_utc", "TEXT"), ("event_time_ist", "TEXT"),
                              ("received_at_utc", "TEXT"), ("processed_at_utc", "TEXT"),
                              ("timestamp_source", "TEXT"), ("timeframe", "TEXT"),
                              ("event_status", "TEXT")):
            if col not in event_cols:
                db.execute(f"ALTER TABLE canonical_event_ledger ADD COLUMN {col} {sql_type}")
        state_cols = {row[1] for row in db.execute("PRAGMA table_info(canonical_signal_state)").fetchall()}
        if "state_event_time_utc" not in state_cols:
            db.execute("ALTER TABLE canonical_signal_state ADD COLUMN state_event_time_utc TEXT")
        # Backfill legacy state ordering from updated_at. Historical event time is
        # unknown for old snapshots, so updated_at is explicitly a conservative fallback.
        db.execute("UPDATE canonical_signal_state SET state_event_time_utc=COALESCE(state_event_time_utc, updated_at)")
        # Backfill legacy event timestamps as IST-origin values, normalized to UTC.
        legacy_rows = db.execute("SELECT event_id,event_time,processed_at FROM canonical_event_ledger WHERE event_time_utc IS NULL OR processed_at_utc IS NULL").fetchall()
        for event_id, event_time_legacy, processed_legacy in legacy_rows:
            ev_utc = gtei_utc_iso(event_time_legacy)
            pr_utc = gtei_utc_iso(processed_legacy)
            ev_ist = gtei_ist_text(event_time_legacy)
            db.execute("UPDATE canonical_event_ledger SET event_time_utc=COALESCE(event_time_utc,?), event_time_ist=COALESCE(event_time_ist,?), processed_at_utc=COALESCE(processed_at_utc,?), timestamp_source=COALESCE(timestamp_source,'LEGACY_IST_ASSUMED'), event_status=COALESCE(event_status,'MIGRATED') WHERE event_id=?",
                       (ev_utc, ev_ist, pr_utc, event_id))
        db.execute("INSERT OR REPLACE INTO backend_meta(key,value) VALUES(?,?)",
                   ("schema_version", "5-gtei-source-event-ordered-lifecycle-state-explainability"))
        db.execute("INSERT OR REPLACE INTO backend_meta(key,value) VALUES(?,?)", ("gtei_version", GTEI_VERSION))
        db.commit()
    return str(BACKEND_DB_FILE)


def canonical_event_append(signal, event_type, payload=None, event_time=None, state=None):
    """Append one idempotent, timestamped event to the shared local event ledger.

    event_time is the source market/event time where known; processed_at is always
    the device processing time. The ledger is append-only and keyed deterministically.
    """
    if not isinstance(signal, dict):
        raise ValueError("Canonical event requires a signal mapping")
    sid = str(signal.get("signal_id") or signal.get("id") or "").strip()
    if not sid:
        raise ValueError("Canonical event requires signal_id")
    if str(signal.get("direction", "LONG")).upper() != "LONG":
        raise ValueError("LONG-only policy: canonical ledger rejects SHORT")
    et = str(event_type or "").strip().upper()
    if not et:
        raise ValueError("Canonical event type is required")
    source_time_utc, timestamp_source = gtei_event_time(event_time, signal)
    source_time_ist = gtei_ist_text(source_time_utc)
    received_utc = gtei_utc_iso()
    processed_utc = gtei_utc_iso()
    processed_ist = gtei_ist_text(processed_utc)
    # Keep legacy columns readable by older app builds; canonical columns are UTC.
    source_time = source_time_ist.replace(" IST", "")
    processed = processed_ist.replace(" IST", "")
    body = dict(payload or {})
    body.setdefault("gtei_version", GTEI_VERSION)
    body.setdefault("timestamp_source", timestamp_source)
    body.setdefault("event_time_utc", source_time_utc)
    body.setdefault("event_time_ist", source_time_ist)
    body.setdefault("processed_at_utc", processed_utc)
    body.setdefault("timeframe", signal.get("timeframe") or signal.get("candle_interval") or "UNKNOWN")
    zone_id = str(signal.get("zone_id") or signal.get("profit_zone_id") or "") or None
    model_version = str(signal.get("model_version") or signal.get("profit_zone_model_version") or "") or None
    event_key = hashlib.sha256("|".join((sid, et, source_time)).encode("utf-8")).hexdigest()
    backend_init()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("INSERT OR IGNORE INTO canonical_event_ledger(event_id,signal_id,zone_id,event_type,event_time,processed_at,model_version,payload_json,event_time_utc,event_time_ist,received_at_utc,processed_at_utc,timestamp_source,timeframe,event_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (event_key, sid, zone_id, et, source_time, processed, model_version,
                    json.dumps(body, default=str), source_time_utc, source_time_ist,
                    received_utc, processed_utc, timestamp_source,
                    str(body.get("timeframe") or "UNKNOWN"),
                    str(body.get("event_status") or "RECORDED")))
        prior = db.execute("SELECT state,state_event_time_utc FROM canonical_signal_state WHERE signal_id=?", (sid,)).fetchone()
        current_state = state or (prior[0] if prior else "ZONE_DISCOVERED")
        # Order lifecycle state by market/source event time, not by arrival time.
        # This prevents delayed historical replay events from rolling back live state.
        db.execute("""INSERT INTO canonical_signal_state(
            signal_id,zone_id,model_version,direction,state,signal_created_at,market_data_asof,
            entry_triggered_at,fill_at,t1_hit_at,t2_hit_at,sl_hit_at,completed_at,audited_at,
            updated_at,state_event_time_utc,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(signal_id) DO UPDATE SET
            zone_id=COALESCE(excluded.zone_id,canonical_signal_state.zone_id),
            model_version=COALESCE(excluded.model_version,canonical_signal_state.model_version),
            state=CASE WHEN canonical_signal_state.state_event_time_utc IS NULL OR excluded.state_event_time_utc >= canonical_signal_state.state_event_time_utc THEN excluded.state ELSE canonical_signal_state.state END,
            state_event_time_utc=CASE WHEN canonical_signal_state.state_event_time_utc IS NULL OR excluded.state_event_time_utc >= canonical_signal_state.state_event_time_utc THEN excluded.state_event_time_utc ELSE canonical_signal_state.state_event_time_utc END,
            market_data_asof=COALESCE(excluded.market_data_asof,canonical_signal_state.market_data_asof),
            entry_triggered_at=COALESCE(excluded.entry_triggered_at,canonical_signal_state.entry_triggered_at),
            fill_at=COALESCE(excluded.fill_at,canonical_signal_state.fill_at),
            t1_hit_at=COALESCE(excluded.t1_hit_at,canonical_signal_state.t1_hit_at),
            t2_hit_at=COALESCE(excluded.t2_hit_at,canonical_signal_state.t2_hit_at),
            sl_hit_at=COALESCE(excluded.sl_hit_at,canonical_signal_state.sl_hit_at),
            completed_at=COALESCE(excluded.completed_at,canonical_signal_state.completed_at),
            audited_at=COALESCE(excluded.audited_at,canonical_signal_state.audited_at),
            updated_at=MAX(excluded.updated_at,canonical_signal_state.updated_at),
            payload_json=excluded.payload_json""",
                   (sid, zone_id, model_version, "LONG", current_state,
                    signal.get("signal_created_at") or signal.get("created_at"),
                    signal.get("market_data_asof"), signal.get("entry_triggered_at"),
                    signal.get("fill_at"), signal.get("t1_hit_at"), signal.get("t2_hit_at"),
                    signal.get("sl_hit_at"), signal.get("completed_at"), signal.get("audited_at"),
                    processed, source_time_utc, json.dumps(body, default=str)))
    signal["canonical_state"] = state or signal.get("canonical_state") or et
    signal["canonical_event_id"] = event_key
    return event_key


def record_profit_zone_evidence(zone):
    """Persist LONG zone evidence independently from executed-trade outcomes."""
    if not isinstance(zone, dict) or str(zone.get("direction", "")).upper() != "LONG":
        return {"saved": False, "reason": "LONG_ONLY_POLICY"}
    symbol = str(zone.get("symbol") or "").upper().strip()
    asof = str(zone.get("last_candle") or zone.get("price_timestamp") or "")
    if not symbol or not asof:
        return {"saved": False, "reason": "ZONE_IDENTITY_OR_MARKET_TIMESTAMP_MISSING"}
    version = str(zone.get("model_version") or "UNVERSIONED")
    # Stable identity shared with the scan deduplicator; excludes refresh timestamp.
    zone_id = pz_stable_zone_id(zone)
    zone["zone_id"] = zone_id
    zone["model_version"] = version
    backend_init()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("""INSERT OR IGNORE INTO profit_zone_evidence(
            zone_id,symbol,direction,model_version,market_data_asof,observed_at,p_t1,p_t2,rank,
            entry,stop_loss,target1,target2,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (zone_id,symbol,"LONG",version,asof,now_text(),safe_float(zone.get("p_t1"),None),
             safe_float(zone.get("p_t2"),None),safe_float(zone.get("rank"),None),
             safe_float(zone.get("entry"),None),safe_float(zone.get("sl"),None),
             safe_float(zone.get("t1"),None),safe_float(zone.get("t2"),None),json.dumps(zone,default=str)))
    return {"saved": True, "zone_id": zone_id, "model_version": version}


def pz_pipeline_record(cycle, uid, stage, reason, symbol="", signal_id="", detail=""):
    """Durable stage diagnostics. Never raises: logging must not stop monitoring."""
    try:
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            db.execute(_PZ_DIAG_SCHEMA)
            db.execute("INSERT INTO pz_pipeline_diagnostics(cycle,uid,stage,reason,symbol,signal_id,detail,created_at) VALUES(?,?,?,?,?,?,?,?)",
                       (str(cycle), str(uid), str(stage), str(reason), str(symbol or ""),
                        str(signal_id or ""), str(detail or "")[:1000], now_text()))
            db.execute("DELETE FROM pz_pipeline_diagnostics WHERE id <= (SELECT MAX(id) FROM pz_pipeline_diagnostics) - 5000")
    except Exception:
        logging.exception("Pipeline diagnostic could not be saved")


def pz_pipeline_recent_diagnostics(uid, limit=12):
    try:
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            db.row_factory = sqlite3.Row
            db.execute(_PZ_DIAG_SCHEMA)
            rows = db.execute("SELECT * FROM pz_pipeline_diagnostics WHERE uid=? ORDER BY id DESC LIMIT ?",
                              (str(uid), int(limit))).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        logging.exception("Pipeline diagnostics could not be read")
        return []


def backend_record_error(component, message):
    try:
        backend_init()
        with db_session(str(BACKEND_DB_FILE), timeout=10) as db:
            db.execute("INSERT INTO backend_errors(created_at,component,message) VALUES(?,?,?)",
                       (now_text(), str(component)[:100], str(message)[:1000]))
            db.commit()
    except Exception:
        pass


def backend_upsert_signals(signals):
    try:
        backend_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            for signal in signals or []:
                if not isinstance(signal, dict):
                    continue
                sid = str(signal.get("signal_id") or signal.get("id") or "").strip()
                if not sid:
                    continue
                db.execute("""INSERT INTO signal_records
                    (signal_id,symbol,signal_date,signal_time,direction,lifecycle_state,payload_json,updated_at)
                    VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(signal_id) DO UPDATE SET
                    symbol=excluded.symbol,signal_date=excluded.signal_date,signal_time=excluded.signal_time,
                    direction=excluded.direction,lifecycle_state=excluded.lifecycle_state,
                    payload_json=excluded.payload_json,updated_at=excluded.updated_at""",
                    (sid,str(signal.get("stock") or ""),str(signal.get("signal_date") or ""),
                     str(signal.get("signal_time") or ""),str(signal.get("direction") or ""),
                     str(signal.get("audit_state") or signal.get("tracking_state") or ""),
                     json.dumps(signal,ensure_ascii=False,default=str),now_text()))
            db.commit()
    except Exception as exc:
        backend_record_error("SIGNAL_UPSERT", exc)


def backend_append_journal(row):
    try:
        backend_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            db.execute("INSERT OR IGNORE INTO journal_events(event_id,signal_id,checked_at,status,verdict,payload_json) VALUES(?,?,?,?,?,?)",
                (str(row.get("event_id") or ""),str(row.get("signal_id") or ""),
                 str(row.get("checked_at") or now_text()),str(row.get("status") or ""),
                 str(row.get("verdict") or ""),json.dumps(row,ensure_ascii=False,default=str)))
            db.commit()
    except Exception as exc:
        backend_record_error("JOURNAL_APPEND", exc)


def backend_upsert_audited_outcome(signal_id, label, realized_r, payload):
    try:
        backend_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            db.execute("""INSERT INTO audited_outcomes(signal_id,outcome_label,realized_r,audited_at,payload_json)
                VALUES(?,?,?,?,?) ON CONFLICT(signal_id) DO UPDATE SET
                outcome_label=excluded.outcome_label,realized_r=excluded.realized_r,
                audited_at=excluded.audited_at,payload_json=excluded.payload_json""",
                (str(signal_id),str(label),_num(realized_r),now_text(),json.dumps(payload,ensure_ascii=False,default=str)))
            # Promote every pre-outcome watchlist snapshot for this signal into labelled ML evidence.
            db.execute("UPDATE watchlist_observations SET outcome_label=?,realized_r=? WHERE signal_id=?",
                       (str(label),_num(realized_r),str(signal_id)))
            db.commit()
    except Exception as exc:
        backend_record_error("AUDITED_OUTCOME", exc)


def backend_health():
    """Return counts and local database integrity without requiring network access."""
    try:
        backend_init()
        with db_session(str(BACKEND_DB_FILE), timeout=10) as db:
            integrity=db.execute("PRAGMA integrity_check").fetchone()[0]
            counts={name:db.execute("SELECT COUNT(*) FROM "+name).fetchone()[0]
                    for name in ("signal_records","journal_events","audited_outcomes","backend_errors")}
        return {"ok":integrity=="ok","integrity":integrity,"counts":counts,"database":str(BACKEND_DB_FILE)}
    except Exception as exc:
        return {"ok":False,"integrity":"ERROR","reason":str(exc)}


# ------------------------------------------------------------
# Virtual wallet + automatic paper execution + adaptive evidence layer
# ------------------------------------------------------------

WALLET_INITIAL_CAPITAL = 100000.0
WALLET_RISK_FRACTION = 0.01  # 1% of current equity per paper position
PAPER_SLIPPAGE_BPS = 5.0       # adverse simulated fill: 0.05% per side
PAPER_FEE_RATE = 0.0003        # simulated all-in fee estimate: 0.03% per side
PAPER_T1_BOOK_FRACTION = 0.50  # close half at T1; remainder stays for T2/SL
# Profit-zone screening assumptions. These are conservative estimates, not broker quotes.
PZ_ESTIMATED_SPREAD_BPS_PER_SIDE = 2.5
PZ_MIN_NET_T1_RR = 1.0
PZ_MIN_NET_T1_RETURN_PCT = 0.05



def wallet_recent_activity(account_id="default", limit=10):
    """Return recent durable paper-execution ledger events for the wallet audit panel."""
    backend_init()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT event_type,signal_id,amount,balance_after,created_at,note,payload_json "
            "FROM wallet_ledger ORDER BY created_at DESC LIMIT ?",
            (max(1, min(int(limit), 50)),)
        ).fetchall()
        return [dict(r) for r in rows]


def wallet_ensure(account_id="default"):
    backend_init()
    now = now_text()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("INSERT OR IGNORE INTO wallet_accounts(account_id,initial_capital,cash_balance,created_at,updated_at) VALUES(?,?,?,?,?)",
                   (str(account_id), WALLET_INITIAL_CAPITAL, WALLET_INITIAL_CAPITAL, now, now))
        db.commit()
    return wallet_snapshot(account_id)


def wallet_snapshot(account_id="default"):
    backend_init()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.row_factory = sqlite3.Row
        a = db.execute("SELECT * FROM wallet_accounts WHERE account_id=?", (str(account_id),)).fetchone()
        if not a:
            return wallet_ensure(account_id)
        positions = [dict(r) for r in db.execute("SELECT * FROM wallet_positions WHERE status='OPEN' ORDER BY opened_at DESC")]
        orders = [dict(r) for r in db.execute("SELECT * FROM wallet_orders ORDER BY created_at DESC LIMIT 30")]
        realized = db.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM wallet_positions").fetchone()[0]
        unrealized = db.execute("SELECT COALESCE(SUM(unrealized_pnl),0) FROM wallet_positions WHERE status='OPEN'").fetchone()[0]
        # Cash-funded positions contribute their full cost basis; leveraged manual
        # positions contribute only the margin locked by the simulator.
        position_cost = 0.0
        for p in positions:
            try:
                pp = json.loads(p.get("payload_json") or "{}")
            except Exception:
                pp = {}
            if pp.get("manual") and pp.get("margin_locked") is not None:
                position_cost += safe_float(pp.get("margin_locked"), 0.0)
            else:
                position_cost += float(p.get("entry_price") or 0)*int(p.get("quantity") or 0)
        return {"account_id":str(account_id),"initial_capital":float(a["initial_capital"]),
                "cash_balance":float(a["cash_balance"]),"realized_pnl":float(realized or 0),
                "unrealized_pnl":float(unrealized or 0),"equity":float(a["cash_balance"])+position_cost+float(unrealized or 0),
                "positions":positions,"orders":orders,"reset_count":int(a["reset_count"])}



def wallet_manual_open(symbol, side, quantity, entry_price, stop_loss=None, target1=None, target2=None,
                      account_id="default", leverage=1, slippage_bps=None):
    """Open a simulated manual position with isolated virtual margin and adverse fills."""
    symbol=str(symbol or "").strip().upper()
    side=str(side or "").strip().upper()
    qty=int(safe_float(quantity, 0))
    entry=safe_float(entry_price, None)
    sl=safe_float(stop_loss, None) if stop_loss not in (None, "") else None
    t1=safe_float(target1, None) if target1 not in (None, "") else None
    t2=safe_float(target2, None) if target2 not in (None, "") else None
    lev=safe_float(leverage, None)
    slip_bps=safe_float(slippage_bps, PAPER_SLIPPAGE_BPS) if slippage_bps not in (None, "") else PAPER_SLIPPAGE_BPS
    if not symbol or not re.fullmatch(r"[A-Z0-9&._-]{1,30}", symbol):
        return {"executed":False,"reason":"Enter a valid NSE symbol."}
    if side not in ("LONG", "SHORT"):
        return {"executed":False,"reason":"Side must be LONG or SHORT."}
    if qty < 1 or qty > 10000000 or entry is None or entry <= 0:
        return {"executed":False,"reason":"Quantity and entry price must be positive."}
    if lev is None or lev < 1 or lev > 10 or abs(lev-round(lev)) > 1e-9:
        return {"executed":False,"reason":"Leverage must be a whole number from 1x to 10x."}
    if slip_bps is None or slip_bps < 0 or slip_bps > 200:
        return {"executed":False,"reason":"Slippage must be between 0 and 200 basis points."}
    if sl is not None and (sl <= 0 or (side=="LONG" and sl>=entry) or (side=="SHORT" and sl<=entry)):
        return {"executed":False,"reason":"Stop loss must be below entry for LONG and above entry for SHORT."}
    if t1 is not None and (t1 <= 0 or (side=="LONG" and t1<=entry) or (side=="SHORT" and t1>=entry)):
        return {"executed":False,"reason":"T1 must be above entry for LONG and below entry for SHORT."}
    if t2 is not None and (t2 <= 0 or (side=="LONG" and t1 is not None and t2<=t1) or (side=="SHORT" and t1 is not None and t2>=t1)):
        return {"executed":False,"reason":"T2 must be beyond T1 in the trade direction."}
    backend_init(); wallet_ensure(account_id)
    now=now_text(); sid="MANUAL-"+str(uuid.uuid4()); oid=str(uuid.uuid4()); pid=str(uuid.uuid4())
    slip=slip_bps/10000.0
    fill=entry*(1.0+slip if side=="LONG" else 1.0-slip)
    notional=fill*qty
    margin=notional/lev
    fee=notional*PAPER_FEE_RATE
    payload={"execution_mode":"MANUAL_PAPER","manual":True,"original_quantity":qty,
             "remaining_quantity":qty,"t1_booked":False,"realized_net_pnl":0.0,
             "entry_fee_total":fee,"entry_fee_remaining":fee,"estimated_fee_rate":PAPER_FEE_RATE,
             "slippage_bps":slip_bps,"leverage":int(lev),"notional":notional,
             "margin_locked":margin,"zone_key":"MANUAL"}
    with db_session(str(BACKEND_DB_FILE),timeout=15) as db:
        db.row_factory=sqlite3.Row; db.execute("BEGIN IMMEDIATE")
        a=db.execute("SELECT cash_balance FROM wallet_accounts WHERE account_id=?",(str(account_id),)).fetchone()
        cash=float(a[0]) if a else WALLET_INITIAL_CAPITAL
        if not a:
            db.execute("INSERT INTO wallet_accounts(account_id,initial_capital,cash_balance,created_at,updated_at) VALUES(?,?,?,?,?)",(str(account_id),WALLET_INITIAL_CAPITAL,cash,now,now))
        required=margin+fee
        if required>cash:
            db.rollback(); return {"executed":False,"reason":f"Insufficient cash: required margin + entry fee ₹{required:,.2f}; available ₹{cash:,.2f}."}
        db.execute("INSERT INTO wallet_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (oid,sid,symbol,"BUY" if side=="LONG" else "SELL",qty,"MANUAL_MARKET",entry,fill,"FILLED",now,now,"MANUAL_USER_ENTRY",json.dumps(payload)))
        db.execute("INSERT INTO wallet_positions(position_id,signal_id,symbol,side,quantity,entry_price,last_price,stop_loss,target1,target2,status,opened_at,unrealized_pnl,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (pid,sid,symbol,side,qty,fill,fill,sl,t1,t2,"OPEN",now,0.0,json.dumps(payload)))
        after=cash-required
        db.execute("UPDATE wallet_accounts SET cash_balance=?,updated_at=? WHERE account_id=?",(after,now,str(account_id)))
        db.execute("INSERT INTO wallet_ledger(ledger_id,event_type,signal_id,amount,balance_after,created_at,note,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()),"MANUAL_PAPER_ENTRY",sid,-required,after,now,
                    f"MANUAL {side} {symbol} x{qty} @ {fill:.2f}; {int(lev)}x; margin {margin:.2f}; slip {slip_bps:g}bps; fee {fee:.2f}",json.dumps(payload)))
        db.commit()
    return {"executed":True,"signal_id":sid,"symbol":symbol,"side":side,"quantity":qty,
            "fill_price":round(fill,4),"leverage":int(lev),"notional":round(notional,2),
            "margin_locked":round(margin,2),"entry_fee":round(fee,2),"slippage_bps":slip_bps}


def wallet_manual_close(signal_id, exit_price, account_id="default"):
    """Close a manual position, release locked margin and charge adverse exit costs."""
    px=safe_float(exit_price,None)
    if px is None or px<=0: return {"closed":False,"reason":"Exit price must be positive."}
    backend_init(); now=now_text()
    with db_session(str(BACKEND_DB_FILE),timeout=15) as db:
        db.row_factory=sqlite3.Row; db.execute("BEGIN IMMEDIATE")
        p=db.execute("SELECT * FROM wallet_positions WHERE signal_id=? AND status='OPEN'",(str(signal_id),)).fetchone()
        if not p: db.rollback(); return {"closed":False,"reason":"Open position not found."}
        payload=json.loads(p["payload_json"] or "{}")
        if not payload.get("manual"): db.rollback(); return {"closed":False,"reason":"Only manual positions can be closed here."}
        qty=int(p["quantity"]); entry=float(p["entry_price"]); side=p["side"]
        slip_bps=safe_float(payload.get("slippage_bps"),PAPER_SLIPPAGE_BPS)
        slip=slip_bps/10000.0
        fill=px*(1.0-slip if side=="LONG" else 1.0+slip)
        gross=((fill-entry)*qty) if side=="LONG" else ((entry-fill)*qty)
        fee=fill*qty*safe_float(payload.get("estimated_fee_rate"),PAPER_FEE_RATE)
        entry_fee=safe_float(payload.get("entry_fee_remaining"),0.0)
        margin=safe_float(payload.get("margin_locked"),entry*qty)
        net=gross-fee-entry_fee
        a=db.execute("SELECT cash_balance FROM wallet_accounts WHERE account_id=?",(str(account_id),)).fetchone()
        cash=float(a[0]) if a else WALLET_INITIAL_CAPITAL
        # Release collateral and add/subtract the full leveraged P&L; entry fee was
        # already debited when the position was opened.
        after=cash+margin+gross-fee
        payload.update({"manual_exit_price":px,"manual_exit_fill":fill,"realized_net_pnl":net,
                        "exit_fee":fee,"entry_fee_remaining":0.0,"margin_locked":0.0})
        db.execute("UPDATE wallet_accounts SET cash_balance=?,updated_at=? WHERE account_id=?",(after,now,str(account_id)))
        db.execute("UPDATE wallet_positions SET quantity=0,last_price=?,unrealized_pnl=0,realized_pnl=?,status='CLOSED',closed_at=?,exit_reason='MANUAL_EXIT',payload_json=? WHERE signal_id=?",(fill,net,now,json.dumps(payload),str(signal_id)))
        db.execute("INSERT INTO wallet_ledger(ledger_id,event_type,signal_id,amount,balance_after,created_at,note,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()),"MANUAL_PAPER_EXIT",str(signal_id),margin+gross-fee,after,now,
                    f"MANUAL EXIT {p['symbol']} x{qty} @ {fill:.2f}; {payload.get('leverage',1)}x; net P&L {net:.2f}; slip {slip_bps:g}bps",json.dumps(payload)))
        db.commit()
    return {"closed":True,"realized_pnl":round(net,2),"fill_price":round(fill,4),
            "released_margin":round(margin,2),"exit_fee":round(fee,2)}

def wallet_reset(account_id="default"):
    """Reset capital and cancel pending orders; retain historical ledger and closed trade audit."""
    backend_init(); now=now_text(); event=str(uuid.uuid4())
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("UPDATE wallet_positions SET status='RESET_CLOSED',closed_at=?,exit_reason='WALLET_RESET' WHERE status='OPEN'",(now,))
        db.execute("UPDATE wallet_orders SET status='CANCELLED',reason='WALLET_RESET' WHERE status='PENDING'")
        db.execute("UPDATE wallet_accounts SET initial_capital=?,cash_balance=?,updated_at=?,reset_count=reset_count+1 WHERE account_id=?",
                   (WALLET_INITIAL_CAPITAL,WALLET_INITIAL_CAPITAL,now,str(account_id)))
        db.execute("INSERT INTO wallet_ledger(ledger_id,event_type,amount,balance_after,created_at,note,payload_json) VALUES(?,?,?,?,?,?,?)",
                   (event,"RESET",WALLET_INITIAL_CAPITAL,WALLET_INITIAL_CAPITAL,now,"User requested virtual wallet reset", "{}"))
        db.commit()
    return wallet_snapshot(account_id)


PAPER_ALLOWED_GRADES = frozenset(("A+", "A", "B+", "B"))
PAPER_MIN_DATA_COMPLETENESS = 75.0


def paper_signal_qualification(signal):
    """Fail-closed qualification for paper entries; never infer missing evidence."""
    if not isinstance(signal, dict):
        return {"eligible": False, "reasons": ["SIGNAL_NOT_A_MAPPING"]}
    if str(signal.get("direction", "")).upper() != "LONG":
        return {"eligible": False, "reasons": ["LONG_ONLY_POLICY_SHORT_DISABLED"]}
    quality = signal.get("technical_quality") if isinstance(signal.get("technical_quality"), dict) else {}
    grade = str(signal.get("quality_grade") or signal.get("grade") or quality.get("grade") or "").upper().strip()
    completeness = safe_float(signal.get("data_completeness", quality.get("data_quality")), None)
    reasons = []
    if grade not in PAPER_ALLOWED_GRADES:
        reasons.append("GRADE_NOT_ALLOWED_OR_MISSING")
    if completeness is None or completeness < PAPER_MIN_DATA_COMPLETENESS:
        reasons.append("DATA_COMPLETENESS_BELOW_75_OR_MISSING")
    gates_passed = signal.get("quality_gates_passed", quality.get("gates_passed"))
    if gates_passed is not True:
        reasons.append("QUALITY_HARD_GATES_NOT_PASSED")
    if signal.get("market_data_fresh") is not True:
        reasons.append("MARKET_DATA_FRESHNESS_NOT_CONFIRMED")
    ml_validation = signal.get("ml_validation") if isinstance(signal.get("ml_validation"), dict) else {}
    if ml_validation.get("applicable") is not False and ml_validation.get("eligible") is not True:
        reasons.append("ML_VALIDATION_NOT_PASSED: " + str(ml_validation.get("status") or "MODEL_UNAVAILABLE"))
    if signal.get("profit_zone_alignment") is not True:
        reasons.append("PROFIT_ZONE_ALIGNMENT_NOT_CONFIRMED")
    if signal.get("duplicate_signal") is True:
        reasons.append("DUPLICATE_SIGNAL")
    if signal.get("expired") is True:
        reasons.append("SIGNAL_EXPIRED")
    entry = safe_float(signal.get("entry"), None)
    stop = safe_float(signal.get("sl"), None)
    if entry is None or stop is None or entry <= 0 or stop <= 0 or entry == stop:
        reasons.append("INVALID_ENTRY_OR_STOP")
    return {"eligible": not reasons, "grade": grade or "UNRATED",
            "data_completeness": completeness, "reasons": reasons}


def wallet_auto_execute_signal(signal, ltp, account_id="default"):
    """Create a simulated paper entry with adverse slippage and estimated entry charges."""
    if not isinstance(signal,dict) or not safe_float(ltp,0) or safe_float(ltp,0)<=0:
        return {"executed":False,"reason":"LIVE_PRICE_UNAVAILABLE"}
    qualification = paper_signal_qualification(signal)
    if not qualification["eligible"]:
        return {"executed":False,"reason":"PAPER_QUALIFICATION_FAILED",
                "qualification":qualification}
    sid=str(signal.get("signal_id") or signal.get("id") or "").strip()
    symbol=str(signal.get("stock") or signal.get("symbol") or "").strip().upper()
    side=str(signal.get("direction") or "").upper()
    entry=safe_float(signal.get("entry"),None); sl=safe_float(signal.get("sl"),None)
    if not sid or not symbol or side != "LONG" or entry is None or sl is None or entry<=0 or sl<=0 or abs(entry-sl)<=0:
        return {"executed":False,"reason":"SIGNAL_MISSING_VALID_ENTRY_OR_STOP"}
    if lifecycle_finalized(signal) or (str(signal.get("status","ACTIVE")).upper() not in ("ACTIVE","VALIDATED","READY","TRACKING","") or signal.get("validation_state") not in ("VALIDATED", None, "")):
        return {"executed":False,"reason":"SIGNAL_NOT_ACTIVE"}
    px=float(ltp); t1=safe_float(signal.get("t1"),None)
    reached = (px >= entry and (t1 is None or px < t1) and px > sl) if side=="LONG" else (
              px <= entry and (t1 is None or px > t1) and px < sl)
    if not reached:
        if (side=="LONG" and px<=sl) or (side=="SHORT" and px>=sl): reason="STOP_ALREADY_BREACHED_BEFORE_ENTRY"
        elif (side=="LONG" and t1 is not None and px>=t1) or (side=="SHORT" and t1 is not None and px<=t1): reason="TARGET_ALREADY_REACHED_NO_LATE_ENTRY"
        else: reason="WAITING_FOR_ENTRY"
        return {"executed":False,"reason":reason}
    backend_init(); now=now_text(); order_id=str(uuid.uuid4()); pos_id=str(uuid.uuid4())
    risk_per_share=abs(entry-sl)
    slip=PAPER_SLIPPAGE_BPS/10000.0
    fill_px=px*(1.0+slip if side=="LONG" else 1.0-slip)
    risk_per_share=abs(fill_px-sl)
    with db_session(str(BACKEND_DB_FILE),timeout=15) as db:
        db.row_factory=sqlite3.Row
        # Serialize the check-and-insert sequence. The UNIQUE wallet_positions.signal_id
        # constraint remains the final guard; BEGIN IMMEDIATE closes the race window.
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM wallet_positions WHERE signal_id=?",(sid,)).fetchone():
            return {"executed":False,"reason":"ALREADY_EXECUTED"}
        if db.execute("SELECT 1 FROM wallet_orders WHERE signal_id=? AND status='PENDING'",(sid,)).fetchone():
            return {"executed":False,"reason":"ORDER_ALREADY_PENDING"}
        acct=db.execute("SELECT cash_balance FROM wallet_accounts WHERE account_id=?",(str(account_id),)).fetchone()
        if not acct:
            db.execute("INSERT INTO wallet_accounts(account_id,initial_capital,cash_balance,created_at,updated_at) VALUES(?,?,?,?,?)",
                       (str(account_id),WALLET_INITIAL_CAPITAL,WALLET_INITIAL_CAPITAL,now,now)); cash=WALLET_INITIAL_CAPITAL
        else: cash=float(acct[0])
        qty=min(int((cash*WALLET_RISK_FRACTION)//risk_per_share),int(cash//(fill_px*(1.0+PAPER_FEE_RATE)))) if risk_per_share>0 and fill_px>0 else 0
        if qty<1:
            return {"executed":False,"reason":"INSUFFICIENT_VIRTUAL_CAPITAL_FOR_RISK_SIZED_ORDER"}
        notional=qty*fill_px
        entry_fee=notional*PAPER_FEE_RATE
        cash_after=cash-notional-entry_fee
        if cash_after < -0.00001:
            return {"executed":False,"reason":"INSUFFICIENT_VIRTUAL_CASH_AFTER_ESTIMATED_CHARGES"}
        zone=str(signal.get("market_regime") or signal.get("trend_regime") or signal.get("setup_type") or "UNCLASSIFIED").upper()
        # Stamp the actual observed paper-entry event before freezing the order snapshot.
        signal["fill_at"] = now
        signal["entry_triggered_at"] = signal.get("entry_triggered_at") or now
        signal["execution_state"] = "PAPER_FILLED"
        signal["paper_execution_mode"] = "AUTO_PAPER"
        payload={"execution_mode":"AUTO_PAPER","trigger_price":entry,"observed_ltp":px,"fill_price":fill_px,
                 "entry_triggered_at":signal.get("entry_triggered_at"),
                 "risk_budget_fraction":WALLET_RISK_FRACTION,"signal_snapshot":signal,
                 "paper_qualification":qualification,
                 "probability_pct":safe_float(signal.get("win_probability_pct") or signal.get("probability_pct"),None),
                 "zone_key":zone,"original_quantity":qty,"remaining_quantity":qty,
                 "t1_booked":False,"realized_net_pnl":0.0,"entry_fee_total":entry_fee,
                 "entry_fee_remaining":entry_fee,"estimated_fee_rate":PAPER_FEE_RATE,
                 "slippage_bps":PAPER_SLIPPAGE_BPS,"partial_exit_fraction":PAPER_T1_BOOK_FRACTION}
        db.execute("INSERT INTO wallet_orders VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (order_id,sid,symbol,"BUY" if side=="LONG" else "SELL",qty,"MARKET_ON_ENTRY_TRIGGER",entry,fill_px,"FILLED",now,now,"AUTO_ENTRY_REACHED",json.dumps(payload)))
        db.execute("INSERT INTO wallet_positions(position_id,signal_id,symbol,side,quantity,entry_price,last_price,stop_loss,target1,target2,status,opened_at,unrealized_pnl,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (pos_id,sid,symbol,side,qty,fill_px,fill_px,safe_float(signal.get("sl"),None),safe_float(signal.get("t1"),None),safe_float(signal.get("t2"),None),"OPEN",now,0,json.dumps(payload)))
        db.execute("UPDATE wallet_accounts SET cash_balance=?,updated_at=? WHERE account_id=?",(cash_after,now,str(account_id)))
        db.execute("INSERT INTO wallet_ledger(ledger_id,event_type,signal_id,amount,balance_after,created_at,note,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()),"PAPER_ENTRY",sid,-(notional+entry_fee),cash_after,now,
                    f"{side} {symbol} x{qty} @ {fill_px:.2f} (LTP {px:.2f}; fee {entry_fee:.2f})",json.dumps(payload)))
        db.commit()
    signal["fill_at"] = now
    signal["entry_triggered_at"] = signal.get("entry_triggered_at") or signal.get("market_data_asof") or now
    canonical_event_append(signal, "PAPER_EXECUTED", {"order_id": order_id, "fill_price": round(fill_px,4), "quantity": qty, "account_id": str(account_id)}, event_time=signal["entry_triggered_at"], state="PAPER_EXECUTED")
    return {"executed":True,"order_id":order_id,"signal_id":sid,"symbol":symbol,"side":side,
            "quantity":qty,"observed_ltp":px,"fill_price":round(fill_px,4),"entry_fee":round(entry_fee,2)}


def wallet_mark_price(signal_id, ltp, account_id="default"):
    """Mark positions; book 50% at T1, then close remainder at T2/SL with costs."""
    px=safe_float(ltp,None)
    if px is None or px<=0: return {"updated":False}
    backend_init(); now=now_text(); result={"updated":False,"closed":False}
    with db_session(str(BACKEND_DB_FILE),timeout=15) as db:
        db.row_factory=sqlite3.Row
        # One writer at a time across Watchlist and the independent paper monitor.
        db.execute("BEGIN IMMEDIATE")
        p=db.execute("SELECT * FROM wallet_positions WHERE signal_id=? AND status='OPEN'",(str(signal_id),)).fetchone()
        if not p: return result
        side=p["side"]; qty=int(p["quantity"]); entry=float(p["entry_price"])
        payload=json.loads(p["payload_json"] or "{}")
        sl=safe_float(p["stop_loss"],None); t1=safe_float(p["target1"],None); t2=safe_float(p["target2"],None)
        stop_hit=sl is not None and ((side=="LONG" and px<=sl) or (side=="SHORT" and px>=sl))
        t2_hit=t2 is not None and ((side=="LONG" and px>=t2) or (side=="SHORT" and px<=t2))
        t1_hit=t1 is not None and ((side=="LONG" and px>=t1) or (side=="SHORT" and px<=t1))
        slip=safe_float(payload.get("slippage_bps"),PAPER_SLIPPAGE_BPS)/10000.0
        fee_rate=safe_float(payload.get("estimated_fee_rate"),PAPER_FEE_RATE)
        # Conservative adverse exit fill: sell lower for LONG, buy higher for SHORT.
        exit_fill=px*(1.0-slip if side=="LONG" else 1.0+slip)
        # T1 is a one-time partial-booking event. Once booked, a price that
        # remains above T1 must NOT liquidate the remaining position repeatedly;
        # the runner stays open for T2 or SL.
        t1_new_hit = bool(t1_hit and not payload.get("t1_booked"))
        if stop_hit or t2_hit or t1_new_hit:
            if stop_hit:
                close_qty=qty; exit_reason="SL_HIT"
            elif t2_hit:
                close_qty=qty; exit_reason="T2_HIT"
            elif t1_new_hit and qty >= 2:
                close_qty=max(1,int(qty*safe_float(payload.get("partial_exit_fraction"),PAPER_T1_BOOK_FRACTION)))
                exit_reason="T1_PARTIAL"
            else:
                close_qty=qty; exit_reason="T1_HIT"
            gross=((exit_fill-entry)*close_qty) if side=="LONG" else ((entry-exit_fill)*close_qty)
            entry_fee_remaining=safe_float(payload.get("entry_fee_remaining"),0.0)
            entry_fee_alloc=entry_fee_remaining*(close_qty/qty) if qty else 0.0
            exit_fee=abs(exit_fill*close_qty)*fee_rate
            net_leg=gross-entry_fee_alloc-exit_fee
            cash_row=db.execute("SELECT cash_balance FROM wallet_accounts WHERE account_id=?",(str(account_id),)).fetchone()
            cash_now=float(cash_row[0]) if cash_row else WALLET_INITIAL_CAPITAL
            # Release the entry cost basis for the closed quantity and add net realized result.
            entry_cost=entry*close_qty
            cash_after=cash_now+entry_cost+gross-exit_fee
            total_net=safe_float(payload.get("realized_net_pnl"),0.0)+net_leg
            remaining=qty-close_qty
            payload.update({"realized_net_pnl":total_net,
                            "entry_fee_remaining":max(0.0,entry_fee_remaining-entry_fee_alloc),
                            "last_exit_fill":exit_fill,"last_exit_fee":exit_fee,
                            "last_exit_slippage_bps":slip*10000.0})
            # Preserve observed event order for downstream audit/sequence labels.
            if exit_reason == "T1_PARTIAL": payload.setdefault("t1_hit_at", now)
            elif exit_reason == "T2_HIT": payload.setdefault("t2_hit_at", now)
            elif exit_reason == "SL_HIT": payload.setdefault("sl_hit_at", now)
            elif exit_reason == "T1_HIT": payload.setdefault("t1_hit_at", now)
            db.execute("UPDATE wallet_accounts SET cash_balance=?,updated_at=? WHERE account_id=?",
                       (cash_after,now,str(account_id)))
            db.execute("INSERT INTO wallet_ledger(ledger_id,event_type,signal_id,amount,balance_after,created_at,note,payload_json) VALUES(?,?,?,?,?,?,?,?)",
                       (str(uuid.uuid4()),"PAPER_PARTIAL_EXIT" if remaining else "PAPER_EXIT",
                        str(signal_id),entry_cost+gross-exit_fee,cash_after,now,
                        f"{exit_reason} {p['symbol']} x{close_qty} @ {exit_fill:.2f}; net leg {net_leg:.2f}",
                        json.dumps({"exit_reason":exit_reason,"observed_ltp":px,"exit_fill":exit_fill,
                                    "quantity_closed":close_qty,"remaining_quantity":remaining,
                                    "gross_pnl":gross,"entry_fee_allocated":entry_fee_alloc,
                                    "exit_fee":exit_fee,"net_pnl_leg":net_leg,"payload":payload})))
            if remaining:
                payload["t1_booked"]=True
                db.execute("UPDATE wallet_positions SET quantity=?,last_price=?,unrealized_pnl=?,realized_pnl=?,payload_json=? WHERE signal_id=?",
                           (remaining,px,((px-entry)*remaining if side=="LONG" else (entry-px)*remaining),
                            total_net,json.dumps(payload),str(signal_id)))
                result={"updated":True,"closed":False,"partial":True,"exit_reason":exit_reason,
                        "quantity_closed":close_qty,"remaining_quantity":remaining,"realized_pnl":round(total_net,2)}
            else:
                db.execute("UPDATE wallet_positions SET quantity=0,last_price=?,unrealized_pnl=0,realized_pnl=?,status='CLOSED',closed_at=?,exit_reason=?,payload_json=? WHERE signal_id=?",
                           (exit_fill,total_net,now,exit_reason,json.dumps(payload),str(signal_id)))
                try:
                    order=db.execute("SELECT payload_json FROM wallet_orders WHERE signal_id=? AND status='FILLED' ORDER BY filled_at LIMIT 1",(str(signal_id),)).fetchone()
                    op=json.loads(order[0]) if order else {}
                    sig=op.get("signal_snapshot") or {}
                    zone=str(op.get("zone_key") or "UNCLASSIFIED").upper()
                    prob=safe_float(op.get("probability_pct"),None)
                    outcome="WIN" if total_net>0 else ("LOSS" if total_net<0 else "FLAT")
                    risk=abs(entry-safe_float(p["stop_loss"],entry))*safe_float(payload.get("original_quantity"),qty)
                    db.execute("INSERT OR IGNORE INTO adaptive_observations(observation_id,signal_id,symbol,direction,zone_key,outcome,realized_r,probability_pct,observed_at,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (str(uuid.uuid4()),str(signal_id),str(p["symbol"]),str(side),zone,outcome,
                                (total_net/risk if risk>0 else None),prob,now,
                                json.dumps({"exit_reason":exit_reason,"signal_snapshot":sig,"exit_price":exit_fill,
                                            "net_realized_pnl":total_net,"payload":payload})))
                except Exception as adaptive_exc:
                    backend_record_error("ADAPTIVE_OBSERVATION",adaptive_exc)
                result={"updated":True,"closed":True,"exit_reason":exit_reason,"realized_pnl":round(total_net,2)}
        else:
            move=(px-entry) if side=="LONG" else (entry-px)
            unreal=move*qty
            estimated_exit_fee=abs(px*qty)*fee_rate
            unreal_net=unreal-estimated_exit_fee
            db.execute("UPDATE wallet_positions SET last_price=?,unrealized_pnl=? WHERE signal_id=?",
                       (px,unreal_net,str(signal_id)))
            result={"updated":True,"closed":False,"unrealized_pnl":round(unreal_net,2)}
        db.commit()
    # Closed paper trades become supervised Profit Zone feedback only after the
    # wallet fill and final exit have both been persisted.
    if result.get("closed"):
        try:
            with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
                order_row = db.execute(
                    "SELECT payload_json FROM wallet_orders WHERE signal_id=? AND status='FILLED' ORDER BY filled_at LIMIT 1",
                    (str(signal_id),)).fetchone()
            order_payload = json.loads(order_row[0]) if order_row else {}
            signal_snapshot = dict(order_payload.get("signal_snapshot") or {})
            signal_snapshot["entry_triggered_at"] = (signal_snapshot.get("entry_triggered_at")
                or order_payload.get("entry_triggered_at") or order_payload.get("filled_at"))
            exit_reason = str(result.get("exit_reason") or "")
            trade_payload = {
                "entry_triggered": True,
                "entry_trigger_time": signal_snapshot.get("entry_triggered_at"),
                "t1_hit": bool(payload.get("t1_booked") or exit_reason in ("T1_HIT", "T2_HIT")),
                "t2_hit": exit_reason == "T2_HIT",
                "sl_hit": exit_reason == "SL_HIT",
                "t1_hit_time": payload.get("t1_hit_at", ""),
                "t2_hit_time": payload.get("t2_hit_at", ""),
                "sl_hit_time": payload.get("sl_hit_at", ""),
                "fill_price": safe_float(order_payload.get("fill_price"), entry),
                "realized_r": safe_float(result.get("realized_pnl"), 0.0) /
                    max(1e-9, abs(entry - safe_float(p["stop_loss"], entry)) *
                        max(1, int(payload.get("original_quantity", qty)))),
                "audited_at": now_text(),
                "audit_status": "PAPER_LEDGER_FINALIZED",
                "sequence_resolution": "POLL_OBSERVED_EXIT; NOT_TICK_EXACT",
            }
            signal_snapshot["completed_at"] = now_text()
            signal_snapshot["audited_at"] = trade_payload["audited_at"]
            feedback = pz_record_audited_outcome(signal_snapshot, trade_payload, account_id=account_id)
            if feedback.get("saved"):
                # Automatic retraining uses the chronological holdout gate below.
                user_root = USER_DATA_DIR
                if user_root is not None:
                    threading.Thread(
                        target=lambda: ProfitZoneEngine(user_root).train(),
                        name="pz-audited-feedback-retrain", daemon=True).start()
            result["profit_zone_feedback"] = feedback
            # Feed the same verified paper outcome into the candle ML and sequence ML
            # datasets. Both functions are idempotent by immutable signal_id.
            try:
                result["ml_feedback"] = paper_trade_feedback_to_ml(
                    signal_snapshot, trade_payload, account_id=account_id)
            except Exception as ml_feedback_exc:
                backend_record_error("PAPER_ML_FEEDBACK", ml_feedback_exc)
                result["ml_feedback"] = {"saved": False, "reason": friendly_error(ml_feedback_exc)}
        except Exception as feedback_exc:
            backend_record_error("PZ_PAPER_COMPLETION_FEEDBACK", feedback_exc)
            result["profit_zone_feedback"] = {"saved": False, "reason": friendly_error(feedback_exc)}
    return result


def watchlist_add_symbol(account_id, symbol):
    symbol = str(symbol or "").strip().upper().replace(".NS", "")
    if not symbol or len(symbol) > 30 or not all(ch.isalnum() or ch in "-&" for ch in symbol):
        raise ValueError("Enter a valid NSE symbol, for example RELIANCE or HDFCBANK")
    backend_init()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("INSERT OR IGNORE INTO watchlist_symbols(account_id,symbol,added_at,enabled) VALUES(?,?,?,1)",
                   (str(account_id), symbol, now_text()))
        db.commit()
    return symbol


def watchlist_remove_symbol(account_id, symbol):
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("DELETE FROM watchlist_symbols WHERE account_id=? AND symbol=?",
                   (str(account_id), str(symbol).upper()))
        db.commit()


def watchlist_get_symbols(account_id):
    backend_init()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        return [r[0] for r in db.execute(
            "SELECT symbol FROM watchlist_symbols WHERE account_id=? AND enabled=1 ORDER BY symbol",
            (str(account_id),)).fetchall()]


def watchlist_apply_live_ltp(signal, ltp, observed_at=None):
    """Record LTP as supplementary evidence only; completed candles own milestones."""
    if not isinstance(signal, dict) or lifecycle_finalized(signal):
        return {"updated": False, "reason": "Signal unavailable or finalized"}
    px = safe_float(ltp, None)
    if px is None or px <= 0:
        return {"updated": False, "reason": "Invalid LTP"}
    try:
        observed_dt = parse_iso_timestamp(observed_at) if observed_at else now_ist()
        signal_dt = parse_signal_datetime(signal)
    except Exception:
        return {"updated": False, "reason": "Missing or invalid observation/signal timestamp"}
    if observed_dt < signal_dt:
        return {"updated": False, "reason": "Price observation predates signal"}
    now = observed_dt.isoformat(timespec="seconds")
    entry = safe_float(signal.get("entry"), None)
    sl = safe_float(signal.get("sl"), None)
    t1 = safe_float(signal.get("t1"), None)
    t2 = safe_float(signal.get("t2"), None)
    if entry is None or sl is None or t1 is None:
        return {"updated": False, "reason": "Invalid frozen price levels"}
    # Do not promote a single sampled quote into an official lifecycle event.
    # It is retained as secondary evidence for diagnostics and ML observation rows.
    live_flags = {
        "entry_candidate": px >= entry,
        "t1_candidate": px >= t1,
        "t2_candidate": bool(t2 is not None and px >= t2),
        "sl_candidate": px <= sl,
    }
    signal["last_live_ltp"] = px
    signal["last_live_ltp_at"] = now
    signal["watchlist_quote_source"] = "UPSTOX_1M_CANDLE_CLOSE"
    signal["watchlist_live_observation"] = {**live_flags, "price": px, "observed_at": now,
                                             "source": "UPSTOX_1M_COMPLETED_CANDLE", "tick_exact": False}
    signal["watchlist_last_event_check_at"] = now
    return {"updated": True, "events": [], **live_flags,
            "entry_triggered": bool(signal.get("watchlist_entry_triggered")),
            "t1_hit": bool(signal.get("watchlist_t1_hit")),
            "t2_hit": bool(signal.get("watchlist_t2_hit")),
            "sl_hit": bool(signal.get("watchlist_sl_hit")), "tick_exact": False}


def watchlist_apply_candle_history(signal, candles):
    """Replay each completed Upstox 1-minute candle in timestamp order.

    Watchlist lifecycle uses 1m OHLC evidence directly. It must not aggregate
    into 5m bars, because that delays milestone detection and can hide the exact
    minute in which T1/T2/SL was first reached. Other audit paths retain 5m logic.
    """
    if not isinstance(signal, dict) or lifecycle_finalized(signal):
        return {"updated": False, "reason": "Signal unavailable or finalized"}
    try:
        signal_dt = parse_signal_datetime(signal)
        completed_1m = []
        now_ref = now_ist()
        seen = set()
        for candle in candles or []:
            try:
                candle_dt = candle.get("dt") or parse_iso_timestamp(candle.get("timestamp", ""))
                if candle_dt.tzinfo is None:
                    candle_dt = candle_dt.replace(tzinfo=IST)
                else:
                    candle_dt = candle_dt.astimezone(IST)
                candle_close_dt = candle_dt + timedelta(minutes=1)
                if candle_close_dt > now_ref or candle_close_dt <= signal_dt:
                    continue
                # Do not use a candle that began before the signal was generated.
                # Its OHLC can contain pre-signal movement and falsely trigger entry/T1/T2.
                if candle_dt < signal_dt:
                    continue
                o, h, lo, cl, vol = (
                    safe_float(candle.get(k), None)
                    for k in ("open", "high", "low", "close", "volume")
                )
                if any(v is None for v in (o, h, lo, cl, vol)):
                    continue
                if min(o, h, lo, cl) <= 0 or vol < 0 or h < max(o, cl, lo) or lo > min(o, cl):
                    continue
                key = candle_dt.replace(second=0, microsecond=0)
                if key in seen:
                    continue
                seen.add(key)
                # Keep Upstox candle-start time in dt for completion checks;
                # expose candle-close time as the event timestamp in the UI.
                completed_1m.append(dict(
                    candle, dt=candle_dt,
                    timestamp=candle_close_dt.isoformat(timespec="seconds"),
                    open=o, high=h, low=lo, close=cl, volume=vol,
                    is_complete=True, evidence_quality="COMPLETE_1M"
                ))
            except Exception:
                continue
        completed_1m.sort(key=lambda c: c["dt"])
        rows = build_candle_lifecycle(
            signal, completed_1m,
            include_overlapping_signal_bucket=True,
            candle_interval_minutes=1
        )
    except Exception as exc:
        return {"updated": False, "reason": str(exc)}
    if not rows:
        return {"updated": False, "reason": "No eligible completed 1-minute candles"}
    final = rows[-1]
    signal["watchlist_level_prices"] = {
        "entry": safe_float(signal.get("entry"), None),
        "t1": safe_float(signal.get("t1"), None),
        "t2": safe_float(signal.get("t2"), None),
        "sl": safe_float(signal.get("sl"), None),
    }
    signal["watchlist_entry_fill_price"] = safe_float(final.get("fill_price"), None)
    signal["watchlist_replay_signal_id"] = str(
        signal.get("signal_id") or signal.get("id") or
        (str(signal.get("stock") or signal.get("symbol") or "") + "|" +
         str(signal.get("signal_date") or "") + "|" +
         str(signal.get("signal_time") or "") + "|" +
         str(signal.get("direction") or ""))
    )
    signal["watchlist_replay_first_candle_at"] = (
        completed_1m[0].get("timestamp") if completed_1m else None)
    signal["watchlist_replay_last_candle_at"] = final.get("timestamp") or final.get("dt")
    signal["watchlist_replay_evidence_count"] = len(completed_1m)
    signal["watchlist_replay_ambiguous"] = bool(final.get("ambiguous"))
    signal["watchlist_replay_ambiguity_reason"] = (
        str(final.get("ambiguity_reason") or
            ((final.get("reasons") or [""])[-1] if final.get("ambiguous") else "")))
    signal["watchlist_replay_verdict"] = str(final.get("verdict") or "")
    signal["watchlist_replay_reconciliation_version"] = "5.4.95"
    mapping = (
        ("entry_triggered", "watchlist_entry_triggered", "entry_triggered_at", "ENTRY_TRIGGERED"),
        ("t1_hit", "watchlist_t1_hit", "watchlist_t1_hit_at", "T1_HIT_OBSERVED"),
        ("t2_hit", "watchlist_t2_hit", "watchlist_t2_hit_at", "T2_HIT_OBSERVED"),
        ("sl_hit", "watchlist_sl_hit", "watchlist_sl_hit_at", "SL_HIT_OBSERVED"),
        ("post_t1_stop_hit", "post_t1_stop_hit", "post_t1_stop_time", "POST_T1_STOP_HIT_OBSERVED"),
    )
    changed = []
    event_time_keys = {
        "entry_triggered": "entry_trigger_time",
        "t1_hit": "t1_hit_time",
        "t2_hit": "t2_hit_time",
        "sl_hit": "sl_hit_time",
        "post_t1_stop_hit": "post_t1_stop_time",
    }

    def _lifecycle_dt(value):
        if value in (None, ""):
            return None
        try:
            parsed = parse_iso_timestamp(value)
            return parsed.replace(tzinfo=IST) if parsed.tzinfo is None else parsed.astimezone(IST)
        except Exception:
            return None

    # The entry anchor is the actual confirmed fill/trigger timestamp, not the
    # signal creation time or the current CMP timestamp.
    entry_row = next((row for row in rows if row.get("entry_triggered")), None)
    entry_event_value = (
        (entry_row or {}).get("entry_trigger_time")
        or signal.get("entry_triggered_at")
        or signal.get("fill_at")
        or signal.get("watchlist_entry_triggered_at")
    )
    entry_anchor_dt = _lifecycle_dt(entry_event_value)
    signal["watchlist_replay_entry_anchor_at"] = (
        entry_anchor_dt.isoformat(timespec="seconds") if entry_anchor_dt else "")
    signal["watchlist_replay_post_entry_evidence_count"] = (
        sum(1 for row in completed_1m
            if entry_anchor_dt is not None
            and _lifecycle_dt(row.get("timestamp")) is not None
            and _lifecycle_dt(row.get("timestamp")) >= entry_anchor_dt)
        if entry_anchor_dt is not None else 0
    )
    chronology_violations = list(signal.get("watchlist_chronology_violations") or [])

    for result_key, flag_key, time_key, event_type in mapping:
        first_hit_row = next((row for row in rows if row.get(result_key)), None)
        was_already_hit = bool(signal.get(flag_key))
        existing_event_time = signal.get(time_key) or signal.get(
            {"t1_hit": "t1_hit_at", "t2_hit": "t2_hit_at", "sl_hit": "sl_hit_at"}.get(result_key, "")
        )
        existing_event_dt = _lifecycle_dt(existing_event_time)

        # Reject a previously persisted milestone if its own evidence timestamp
        # precedes the actual entry. This fixes stale flags from older replay builds.
        if (result_key != "entry_triggered" and was_already_hit
                and entry_anchor_dt is not None and existing_event_dt is not None
                and existing_event_dt < entry_anchor_dt):
            violation = {
                "milestone": result_key.upper(),
                "reason": "MILESTONE_BEFORE_CONFIRMED_ENTRY",
                "milestone_time": str(existing_event_time),
                "entry_time": str(entry_event_value),
                "source": "V5.4.93_CHRONOLOGY_GUARD",
            }
            chronology_violations.append(violation)
            signal[flag_key] = False
            signal.pop(time_key, None)
            canonical_time_key = {
                "t1_hit": "t1_hit_at", "t2_hit": "t2_hit_at", "sl_hit": "sl_hit_at",
                "post_t1_stop_hit": "post_t1_stop_time"
            }.get(result_key)
            if canonical_time_key:
                signal.pop(canonical_time_key, None)
            lifecycle_event(signal, "MILESTONE_REJECTED_PRE_ENTRY", violation,
                            now_ist().isoformat(timespec="seconds"))
            changed.append("REJECTED_" + result_key.upper())
            was_already_hit = False
            existing_event_time = None
            existing_event_dt = None

        replay_hit_row = first_hit_row
        replay_event_time = (
            (replay_hit_row or {}).get(event_time_keys[result_key])
            or (replay_hit_row or {}).get("timestamp")
        )
        replay_event_dt = _lifecycle_dt(replay_event_time)

        # Existing hits may be retained only when their timestamp is valid and
        # not before entry. Missing timestamps are not accepted as proof.
        existing_chronologically_valid = (
            was_already_hit and existing_event_dt is not None
            and (result_key == "entry_triggered" or entry_anchor_dt is None
                 or existing_event_dt >= entry_anchor_dt)
        )
        replay_chronologically_valid = bool(final.get(result_key))
        if (result_key != "entry_triggered" and replay_chronologically_valid
                and entry_anchor_dt is not None and replay_event_dt is not None
                and replay_event_dt < entry_anchor_dt):
            replay_chronologically_valid = False

        confirmed = replay_chronologically_valid or existing_chronologically_valid
        if not confirmed:
            # If the replay no longer confirms a milestone and its prior timestamp
            # cannot be validated, mark it unverified rather than leaving a false hit.
            if was_already_hit and existing_event_dt is None:
                signal[flag_key] = False
                signal.pop(time_key, None)
                canonical_time_key = {
                    "t1_hit": "t1_hit_at", "t2_hit": "t2_hit_at", "sl_hit": "sl_hit_at",
                    "post_t1_stop_hit": "post_t1_stop_time"
                }.get(result_key)
                if canonical_time_key:
                    signal.pop(canonical_time_key, None)
                chronology_violations.append({
                    "milestone": result_key.upper(),
                    "reason": "MILESTONE_TIMESTAMP_MISSING_OR_INVALID",
                    "source": "V5.4.93_CHRONOLOGY_GUARD",
                })
                changed.append("UNVERIFIED_" + result_key.upper())
            continue

        signal[flag_key] = True
        event_time = replay_event_time if replay_chronologically_valid else existing_event_time
        if event_time:
            try:
                event_time = parse_iso_timestamp(event_time).isoformat(timespec="seconds")
            except Exception:
                event_time = str(event_time)
        if event_time:
            signal[time_key] = event_time
        if result_key == "entry_triggered":
            signal["execution_state"] = "TRIGGERED"
        if not was_already_hit:
            lifecycle_event(signal, event_type, {
                "source": "UPSTOX_COMPLETED_1M_CANDLE_REPLAY",
                "tick_exact": False,
                "evidence_timestamp": event_time,
                "candle_replay_verdict": final.get("verdict", ""),
            }, event_time)
            changed.append(event_type)

    if chronology_violations:
        signal["watchlist_chronology_violations"] = chronology_violations[-50:]
        signal["watchlist_chronology_status"] = "REVIEW_REQUIRED"
    elif final.get("ambiguous"):
        signal["watchlist_chronology_status"] = "AMBIGUOUS_SEQUENCE"
    else:
        signal["watchlist_chronology_status"] = "PASS"
    if final.get("entry_triggered"):
        signal["watchlist_entry_triggered"] = True
        signal["execution_state"] = "TRIGGERED"
    signal["watchlist_candle_replay_at"] = now_ist().isoformat(timespec="seconds")
    signal["watchlist_candle_replay_verdict"] = final.get("verdict", "")
    signal["watchlist_lifecycle_explainability"] = pz_lifecycle_explainability(signal, rows)
    signal["watchlist_lifecycle_explainability"]["replay_candle_count"] = len(rows)
    signal["watchlist_lifecycle_explainability"]["ambiguous_sequence"] = bool(final.get("ambiguous"))
    try:
        lifecycle_learning_upsert(signal, stage="CANDLE_REPLAY")
    except Exception as exc:
        write_crash_log("LIFECYCLE LEARNING REPLAY", exc)
    return {"updated": True, "events": changed, "entry_triggered": bool(final.get("entry_triggered")),
            "t1_hit": bool(final.get("t1_hit")), "t2_hit": bool(final.get("t2_hit")),
            "sl_hit": bool(final.get("sl_hit")), "ambiguous": bool(final.get("ambiguous")),
            "ambiguity_reason": signal.get("watchlist_replay_ambiguity_reason", ""),
            "verdict": final.get("verdict", ""),
            "signal_id": signal.get("watchlist_replay_signal_id", ""),
            "entry_anchor_at": signal.get("watchlist_replay_entry_anchor_at", ""),
            "post_entry_evidence_count": signal.get("watchlist_replay_post_entry_evidence_count", 0)}


def watchlist_record_observation(account_id, symbol, ltp, signal=None, extra_features=None):
    """Persist point-in-time, pre-outcome market features; labels are attached only after audit."""
    sig = signal if isinstance(signal, dict) else {}
    sid = str(sig.get("signal_id") or sig.get("id") or "").strip() or None
    direction = str(sig.get("direction") or "").upper() or None
    entry = safe_float(sig.get("entry"), None)
    sl = safe_float(sig.get("sl"), None)
    t1 = safe_float(sig.get("t1"), None)
    t2 = safe_float(sig.get("t2"), None)
    prob = safe_float(sig.get("win_probability_pct") or sig.get("probability_pct"), None)
    zone = str(sig.get("market_regime") or sig.get("trend_regime") or sig.get("setup_type") or "UNCLASSIFIED").upper()
    features = sig.get("ml_features") if isinstance(sig.get("ml_features"), dict) else {}
    features = dict(features)
    if isinstance(extra_features, dict): features.update(extra_features)
    q = sig.get("technical_quality") if isinstance(sig.get("technical_quality"), dict) else {}
    grade = str(q.get("grade") or sig.get("quality_grade") or sig.get("grade") or "UNGRADED").upper()
    features.update({"ltp": float(ltp), "entry_distance_pct": ((float(ltp)/entry-1)*100 if entry else None),
                     "distance_to_sl_pct": ((float(ltp)/sl-1)*100 if sl else None),
                     "distance_to_t1_pct": ((t1/float(ltp)-1)*100 if t1 and ltp else None),
                     "signal_status": str(sig.get("status") or "WATCHLIST_ONLY"),
                     "quality_grade": grade, "grade_score": grade_score_value(grade),
                     "quality_score": q.get("score"), "data_completeness": q.get("data_quality"),
                     "quality_gate_passed": bool(q.get("gates_passed")),
                     "entry_triggered": bool(sig.get("watchlist_entry_triggered") or sig.get("execution_state") == "TRIGGERED"),
                     "t1_hit": bool(sig.get("watchlist_t1_hit")), "t2_hit": bool(sig.get("watchlist_t2_hit")),
                     "sl_hit": bool(sig.get("watchlist_sl_hit")),
                     "outcome_observation_source": "UPSTOX_LTP_POLL"})
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("INSERT INTO watchlist_observations(observation_id,account_id,symbol,signal_id,observed_at,ltp,direction,entry_price,stop_loss,target1,target2,probability_pct,zone_key,features_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (str(uuid.uuid4()), str(account_id), str(symbol).upper(), sid, now_text(), float(ltp), direction,
                    entry, sl, t1, t2, prob, zone, json.dumps(features, default=str)))
        # Once a signal has a canonical audited outcome, label all its earlier snapshots.
        if sid:
            db.execute("UPDATE watchlist_observations SET outcome_label=(SELECT outcome_label FROM audited_outcomes WHERE signal_id=?), realized_r=(SELECT realized_r FROM audited_outcomes WHERE signal_id=?) WHERE account_id=? AND signal_id=? AND outcome_label IS NULL AND EXISTS(SELECT 1 FROM audited_outcomes WHERE signal_id=?)",
                       (sid, sid, str(account_id), sid, sid))
        db.commit()
    if sid:
        try:
            lifecycle_learning_upsert(sig, stage="OBSERVATION",
                features={"observed_at": now_text(), "ltp": ltp,
                          "supervised_ml_status": "PENDING_AUDITED_OUTCOME"})
        except Exception as exc:
            write_crash_log("LIFECYCLE LEARNING OBSERVATION", exc)

def watchlist_observation_stats(account_id):
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        total = db.execute("SELECT COUNT(*) FROM watchlist_observations WHERE account_id=?", (str(account_id),)).fetchone()[0]
        labelled = db.execute("SELECT COUNT(*) FROM watchlist_observations WHERE account_id=? AND outcome_label IS NOT NULL", (str(account_id),)).fetchone()[0]
        symbols = db.execute("SELECT COUNT(*) FROM watchlist_symbols WHERE account_id=? AND enabled=1", (str(account_id),)).fetchone()[0]
    return {"observations": int(total), "labelled": int(labelled), "symbols": int(symbols)}




def adaptive_evidence_summary():
    """Learn outcome statistics from completed paper trades and audited signals."""
    backend_init()
    with db_session(str(BACKEND_DB_FILE),timeout=15) as db:
        db.row_factory=sqlite3.Row
        rows=[dict(r) for r in db.execute("SELECT direction,zone_key,outcome,realized_r,probability_pct FROM adaptive_observations")]
    groups={}
    for row in rows:
        key=f"{str(row.get('direction') or 'UNKNOWN').upper()} | {str(row.get('zone_key') or 'UNCLASSIFIED').upper()}"
        g=groups.setdefault(key,{"samples":0,"wins":0,"realized_r":[],"probabilities":[]})
        g["samples"]+=1
        if str(row.get("outcome") or "").upper()=="WIN": g["wins"]+=1
        if row.get("realized_r") is not None: g["realized_r"].append(float(row["realized_r"]))
        if row.get("probability_pct") is not None: g["probabilities"].append(float(row["probability_pct"]))
    ranked=[]
    for key,g in groups.items():
        n=g["samples"]; win_rate=(g["wins"]/n*100) if n else 0
        avg_r=(sum(g["realized_r"])/len(g["realized_r"])) if g["realized_r"] else None
        eligible=n>=30 and avg_r is not None
        recommendation=("CANDIDATE PROFIT ZONE — validate out-of-sample" if eligible and avg_r>0 and win_rate>=50
                        else "WEAK ZONE — avoid promotion" if eligible and (avg_r<=0 or win_rate<50)
                        else "INSUFFICIENT EVIDENCE")
        ranked.append({"zone":key,"samples":n,"win_rate_pct":round(win_rate,1),"average_r":round(avg_r,3) if avg_r is not None else None,
                       "mean_model_probability_pct":round(sum(g["probabilities"])/len(g["probabilities"]),1) if g["probabilities"] else None,
                       "eligible_for_review":eligible,"recommendation":recommendation})
    ranked.sort(key=lambda x:(x["eligible_for_review"],x["average_r"] if x["average_r"] is not None else -999),reverse=True)
    return {"paper_trade_count":len(rows),"zones":ranked,
            "policy":"Hybrid adaptive evidence layer; minimum 30 completed trades per direction/zone. Suggestions only until chronological out-of-sample validation. Existing lifecycle and calibrated T1-before-SL probability engine are unchanged."}



# Generative AI/Holly AI is intentionally excluded from V5.4.44.


# ------------------------------------------------------------
# Storage
# ------------------------------------------------------------

class Storage:
    warning = ""

    @staticmethod
    def _read_list(path):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return data if isinstance(data, list) else None

    @staticmethod
    def load_signals():
        loaded = Storage._read_list(SIGNALS_FILE) if SIGNALS_FILE.exists() else None
        if loaded is None and SIGNALS_FILE.exists():
            try:
                SIGNALS_FILE.replace(SIGNALS_FILE.with_name(
                    SIGNALS_FILE.name + ".corrupt-" + now_ist().strftime("%Y%m%d%H%M%S")))
            except Exception:
                pass
            loaded = Storage._read_list(SIGNALS_BACKUP)
            Storage.warning = "Recovered signals from backup."
        elif loaded is None:
            loaded = Storage._read_list(SIGNALS_BACKUP)
        if loaded is None:
            return []
        today = now_ist().strftime("%Y-%m-%d")
        out, skipped = [], 0
        for item in loaded:
            if not isinstance(item, dict):
                continue
            # Never migrate a missing legacy date as TODAY: that could revive a stale trade.
            for k, v in (("signal_date", "1970-01-01"), ("signal_time", "09:15"),
                         ("status", "ACTIVE"), ("last_verdict", "NOT VALIDATED"),
                         ("last_cmp", 0.0), ("max_price_seen", 0.0),
                         ("min_price_seen", 0.0), ("mfe", 0.0), ("mae", 0.0),
                         ("instrument_key", "")):
                item.setdefault(k, v)
            item.setdefault("id", "|".join(str(item.get(k, "")) for k in (
                "stock", "direction", "signal_date", "signal_time")))
            if not item.get("signal_id"):
                seed = "|".join(str(item.get(k, "")) for k in (
                    "stock", "direction", "signal_date", "signal_time", "entry", "sl", "t1", "t2"))
                item["signal_id"] = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
            lifecycle_defaults(item)
            if not valid_record(item):
                skipped += 1
                continue
            # Legacy terminal-looking verdicts are not treated as audited final outcomes.
            # They remain evidence snapshots until a future EOD audit explicitly finalizes them.
            if item.get("signal_date") != today and not lifecycle_finalized(item):
                item["session_state"] = "CLOSED"
                item["tracking_state"] = "STOPPED_SESSION_END"
                item["audit_state"] = "AUDIT_PENDING"
                item["status"] = "AUDIT_PENDING"
                item.setdefault("audit_pending_at", now_text())
            out.append(item)
        if skipped:
            Storage.warning = (Storage.warning + " " if Storage.warning else "") + \
                f"Skipped {skipped} invalid saved signal(s)."
        return out

    @staticmethod
    def save_signals(signals):
        with _STORAGE_LOCK:
            Storage._save_signals_unlocked(signals)

    @staticmethod
    def _save_signals_unlocked(signals):
        if SIGNALS_FILE.exists() and Storage._read_list(SIGNALS_FILE) is not None:
            try:
                shutil.copy2(SIGNALS_FILE, SIGNALS_BACKUP)
            except Exception:
                pass
        atomic_write(SIGNALS_FILE, json.dumps(signals, indent=2, ensure_ascii=False))
        backend_upsert_signals(signals)

    @staticmethod
    def _token_cipher():
        """Android Keystore AES-GCM; desktop uses the existing file-key fallback."""
        if _is_android_runtime():
            return _AndroidKeystoreAESGCM(
                "SignalDoctorPro.UpstoxToken.V2"
            )
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception as exc:
            raise RuntimeError(
                "AES-GCM runtime import failed: "
                + type(exc).__name__ + ": " + str(exc)
            ) from exc
        key_path = USER_TOKEN_KEY_FILE
        if key_path.exists():
            key = key_path.read_bytes()
            if len(key) != 32:
                raise RuntimeError(
                    "The shared Upstox token encryption key is damaged; "
                    "the app owner must reconfigure it."
                )
        else:
            key = os.urandom(32)
            fd = os.open(
                str(key_path),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(key)
                handle.flush()
                os.fsync(handle.fileno())
        try:
            os.chmod(key_path, 0o600)
        except Exception:
            pass
        return AESGCM(key)

    @staticmethod
    def save_token(token):
        value = str(token or "").strip()
        if not value:
            raise ValueError("Token is empty")
        android = _is_android_runtime()
        cipher = Storage._token_cipher()
        nonce = os.urandom(12)
        encrypted = cipher.encrypt(
            nonce,
            value.encode("utf-8"),
            b"SignalDoctorProTokenV1"
        )
        prefix = b"SDPT2" if android else b"SDPT1"
        atomic_write(TOKEN_FILE, prefix + nonce + encrypted)
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except Exception:
            pass

    @staticmethod
    def load_token():
        if not TOKEN_FILE.exists():
            if LEGACY_TOKEN_FILE.exists():
                legacy_value = LEGACY_TOKEN_FILE.read_text(
                    encoding="utf-8"
                ).strip()
                if legacy_value:
                    Storage.save_token(legacy_value)
                    # Remove plaintext only after encrypted save succeeded.
                    LEGACY_TOKEN_FILE.unlink()
                return legacy_value
            return ""

        payload = TOKEN_FILE.read_bytes()
        android = _is_android_runtime()

        if android and payload.startswith(b"SDPT1"):
            raise RuntimeError(
                "Legacy token encryption cannot be opened with Android Keystore. "
                "The old token file was preserved. Enter and save your Upstox token again."
            )
        if not android and payload.startswith(b"SDPT2"):
            raise RuntimeError(
                "This token was encrypted by Android Keystore and cannot be opened on desktop."
            )

        expected = b"SDPT2" if android else b"SDPT1"
        if not payload.startswith(expected) or len(payload) < 34:
            raise RuntimeError(
                "Saved token format is invalid. Re-enter and save your token."
            )

        cipher = Storage._token_cipher()
        try:
            return cipher.decrypt(
                payload[5:17],
                payload[17:],
                b"SignalDoctorProTokenV1"
            ).decode("utf-8").strip()
        except Exception as exc:
            raise RuntimeError(
                "Cannot decrypt saved token. Re-enter and save it; "
                "the original token file was preserved."
            ) from exc

    JOURNAL_FIELDS = [
        "schema_version", "event_id", "signal_id", "checked_at", "market_state",
        "stock", "direction", "signal_date", "signal_time", "entry", "fill_price",
        "cmp", "ltp_available", "last_candle_time", "sl", "t1", "t2",
        "entry_triggered", "entry_trigger_time", "t1_hit", "t1_hit_time",
        "t2_hit", "t2_hit_time", "sl_hit", "sl_hit_time", "ambiguous_sequence",
        "mfe", "mae", "max_price_seen", "min_price_seen", "verdict", "status",
        "live_score", "live_t1_chance", "live_t2_chance", "live_sl_risk", "reason",
        "post_t1_policy", "realized_r"
    ]

    @staticmethod
    def append_journal(signal, r):
        """Append one schema-stable event; rotate incompatible legacy CSVs safely."""
        fields = Storage.JOURNAL_FIELDS
        signal_id = str(signal.get("signal_id") or signal.get("id") or "")
        checked = now_text()
        policy = r.get("post_t1_policy", "")
        realized = realized_r_for(signal, r, policy)
        event_payload = "|".join(str(x) for x in (
            signal_id, r.get("last_candle_time"), r.get("verdict"), r.get("status"),
            r.get("entry_trigger_time"), r.get("t1_hit_time"), r.get("t2_hit_time"),
            r.get("sl_hit_time"), r.get("fill_price"), r.get("ambiguous_sequence"), policy))
        event_id = hashlib.sha256(event_payload.encode("utf-8")).hexdigest()[:24]
        row = {
            "schema_version": "3", "event_id": event_id, "signal_id": signal_id,
            "checked_at": checked, "market_state": r.get("market_state", ""),
            "stock": signal.get("stock", ""), "direction": signal.get("direction", ""),
            "signal_date": signal.get("signal_date", ""), "signal_time": signal.get("signal_time", ""),
            "entry": signal.get("entry", ""), "fill_price": r.get("fill_price", ""),
            "cmp": r.get("cmp", ""), "ltp_available": bool(r.get("ltp_available", False)),
            "last_candle_time": r.get("last_candle_time", ""),
            "sl": signal.get("sl", ""), "t1": signal.get("t1", ""), "t2": signal.get("t2", ""),
            "entry_triggered": r.get("entry_triggered", False),
            "entry_trigger_time": r.get("entry_trigger_time", ""),
            "t1_hit": r.get("t1_hit", False), "t1_hit_time": r.get("t1_hit_time", ""),
            "t2_hit": r.get("t2_hit", False), "t2_hit_time": r.get("t2_hit_time", ""),
            "sl_hit": r.get("sl_hit", False), "sl_hit_time": r.get("sl_hit_time", ""),
            "ambiguous_sequence": r.get("ambiguous_sequence", False),
            "mfe": r.get("mfe", 0), "mae": r.get("mae", 0),
            "max_price_seen": r.get("max_price_seen", 0), "min_price_seen": r.get("min_price_seen", 0),
            "verdict": r.get("verdict", ""), "status": r.get("status", ""),
            "live_score": r.get("live_score", 0), "live_t1_chance": r.get("live_t1_chance", 0),
            "live_t2_chance": r.get("live_t2_chance", 0), "live_sl_risk": r.get("live_sl_risk", 0),
            "reason": " | ".join(r.get("reasons", [])),
            "post_t1_policy": policy,
            "realized_r": "" if realized is None else realized,
        }
        with _STORAGE_LOCK:
            if JOURNAL_FILE.exists():
                with JOURNAL_FILE.open("r", newline="", encoding="utf-8-sig") as src:
                    reader = csv.reader(src)
                    old_header = next(reader, [])
                    if old_header == fields:
                        for old in reader:
                            if len(old) >= 2 and old[1] == event_id:
                                return False
                        needs_rotate = False
                    else:
                        needs_rotate = bool(old_header)
                if needs_rotate:
                    stamp = now_ist().strftime("%Y%m%d-%H%M%S")
                    legacy = JOURNAL_FILE.with_name(
                        JOURNAL_FILE.stem + ".legacy-" + stamp + JOURNAL_FILE.suffix)
                    suffix = 1
                    while legacy.exists():
                        legacy = JOURNAL_FILE.with_name(
                            JOURNAL_FILE.stem + f".legacy-{stamp}-{suffix}" + JOURNAL_FILE.suffix)
                        suffix += 1
                    JOURNAL_FILE.replace(legacy)
            with JOURNAL_FILE.open("a", newline="", encoding="utf-8") as h:
                writer = csv.DictWriter(h, fieldnames=fields, extrasaction="ignore")
                if h.tell() == 0:
                    writer.writeheader()
                writer.writerow(row)
        backend_append_journal(row)
        return True


def write_crash_log(context, exc):
    try:
        with _STORAGE_LOCK:
            if CRASH_LOG_FILE.exists() and CRASH_LOG_FILE.stat().st_size > CRASH_LOG_MAX_BYTES:
                old = CRASH_LOG_FILE.with_name(CRASH_LOG_FILE.name + ".old")
                os.replace(CRASH_LOG_FILE, old)
            with CRASH_LOG_FILE.open("a", encoding="utf-8") as h:
                h.write("\n" + "=" * 70 + "\n" + now_text() + " | " + str(context) + "\n")
                h.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    except Exception:
        pass


class _CrashHandler(ExceptionHandler):
    def handle_exception(self, inst):
        write_crash_log("UNEXPECTED KIVY UI EXCEPTION", inst)
        return ExceptionManager.PASS


ExceptionManager.add_handler(_CrashHandler())


# ------------------------------------------------------------
# Upstox client
# ------------------------------------------------------------

class UpstoxClient:
    _symbol_map = None
    _instrument_meta = {}
    _map_time = 0.0
    _hourly_cache = {}
    _hourly_cache_time = {}
    _load_lock = threading.Lock()
    # Shared pacing across all UpstoxClient instances used by the 500-symbol scan.
    _live_request_lock = threading.Lock()
    _live_last_request = 0.0
    _live_min_request_interval = 0.35

    def __init__(self, token=""):
        self.token = token.strip()

    def headers(self):
        h = {"Accept": "application/json", "Content-Type": "application/json", "Api-Version": "2"}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _download_instruments(self):
        r = http_get(NSE_INSTRUMENTS_URL, timeout=REQUEST_TIMEOUT)
        try:
            items = json.loads(gzip.decompress(r.content).decode("utf-8"))
        except Exception as exc:
            raise ValueError("Invalid instrument file format") from exc
        if not isinstance(items, list):
            raise ValueError("Invalid instrument file format")
        tmp = INSTRUMENTS_FILE.with_name(INSTRUMENTS_FILE.name + ".tmp")
        tmp.write_bytes(r.content)
        os.replace(tmp, INSTRUMENTS_FILE)

    @staticmethod
    def _instrument_file_ok():
        return INSTRUMENTS_FILE.exists() and INSTRUMENTS_FILE.stat().st_size > 1000

    @staticmethod
    def _instrument_file_stale():
        try:
            return _time.time() - INSTRUMENTS_FILE.stat().st_mtime > 86400
        except OSError:
            return True

    def _load_map(self):
        if UpstoxClient._symbol_map is not None and _time.time() - UpstoxClient._map_time < 86400:
            return UpstoxClient._symbol_map
        with UpstoxClient._load_lock:
            # Re-check: another thread may have finished loading while we waited.
            if UpstoxClient._symbol_map is not None and _time.time() - UpstoxClient._map_time < 86400:
                return UpstoxClient._symbol_map
            # V3.1: refresh the on-disk file daily; fall back to the old copy if offline.
            if not self._instrument_file_ok():
                self._download_instruments()
            elif self._instrument_file_stale():
                try:
                    self._download_instruments()
                except Exception as exc:
                    write_crash_log("INSTRUMENT REFRESH (using cached file)", exc)
            try:
                with gzip.open(INSTRUMENTS_FILE, "rt", encoding="utf-8") as h:
                    items = json.load(h)
            except Exception:
                self._download_instruments()
                with gzip.open(INSTRUMENTS_FILE, "rt", encoding="utf-8") as h:
                    items = json.load(h)
            equity_rows = [i for i in items if isinstance(i, dict)
                           and str(i.get("segment", "")).upper() == "NSE_EQ"
                           and str(i.get("instrument_type", "")).upper() == "EQ"
                           and i.get("instrument_key") and i.get("trading_symbol")]
            UpstoxClient._symbol_map = {
                str(i.get("trading_symbol", "")).upper(): i["instrument_key"]
                for i in equity_rows
            }
            UpstoxClient._instrument_meta = {
                str(i.get("trading_symbol", "")).upper(): {
                    "instrument_key": i.get("instrument_key", ""),
                    "tick_size": (safe_float(i.get("tick_size", 0), 0) / 100.0 if str(i.get("segment", "")).upper() == "NSE_EQ" and safe_float(i.get("tick_size", 0), 0) >= 1 else safe_float(i.get("tick_size", 0), 0)),
                    "lot_size": safe_float(i.get("lot_size", 0), 0),
                    "name": str(i.get("name", "")),
                } for i in equity_rows
            }
            UpstoxClient._map_time = _time.time()
            return UpstoxClient._symbol_map

    def resolve_instrument_details(self, symbol):
        self._load_map()
        details = dict(UpstoxClient._instrument_meta.get(symbol.upper().strip(), {}))
        if not details:
            raise ValueError(f"NSE instrument details not found for {symbol}")
        return details

    def fetch_1min_candles(self, instrument_key):
        """Fetch current-session 1-minute OHLCV from Upstox V3 with paced retries."""
        if not self.token:
            raise RuntimeError("Upstox access token is missing. Provision a fresh token before live scan.")

        url = INTRADAY_1M_URL.format(instrument_key=quote(instrument_key, safe=""))
        started = _time.time()

        # A NIFTY-500 scan makes hundreds of requests. Pace requests globally so
        # multiple client instances/scan callbacks do not burst the Upstox API.
        with UpstoxClient._live_request_lock:
            wait = UpstoxClient._live_min_request_interval - (
                _time.time() - UpstoxClient._live_last_request
            )
            if wait > 0:
                _time.sleep(wait)
            try:
                r = http_get(
                    url,
                    retries=5,
                    headers=self.headers(),
                    timeout=(5, 20),
                )
            finally:
                UpstoxClient._live_last_request = _time.time()

        if r.status_code == 401:
            raise RuntimeError("Upstox HTTP 401: access token expired or unauthorized. Refresh the token.")
        if r.status_code == 403:
            raise RuntimeError("Upstox HTTP 403: intraday candle access denied. Check API permissions.")
        r.raise_for_status()

        try:
            payload = r.json()
        except Exception as exc:
            raise ValueError("Upstox returned invalid JSON for the 1-minute candle feed") from exc
        if not isinstance(payload, dict):
            raise ValueError("Upstox returned an unexpected 1-minute feed response")
        if payload.get("status") not in (None, "success"):
            raise RuntimeError("Upstox 1-minute feed status: " + str(payload.get("status")))
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError("Upstox 1-minute feed data field is invalid")
        raw = data.get("candles") or []
        if not isinstance(raw, list):
            raise ValueError("Upstox 1-minute feed candles field is not a list")

        candles, latest_ok, seen = [], now_ist() + timedelta(minutes=2), set()
        invalid_rows = 0
        for row in raw:
            try:
                if not isinstance(row, (list, tuple)) or len(row) < 6:
                    invalid_rows += 1
                    continue
                dt = parse_iso_timestamp(row[0])
                o, h, lo, cl, vol = (float(row[i]) for i in range(1, 6))
                if (not all(math.isfinite(x) for x in (o, h, lo, cl, vol))
                        or min(o, h, lo, cl) <= 0 or vol < 0
                        or h < max(o, cl, lo) or lo > min(o, cl)
                        or dt > latest_ok or dt in seen):
                    invalid_rows += 1
                    continue
                seen.add(dt)
                candles.append({
                    "timestamp": row[0], "dt": dt, "open": o, "high": h,
                    "low": lo, "close": cl, "volume": vol
                })
            except Exception:
                invalid_rows += 1

        candles.sort(key=lambda c: c["dt"])
        if not candles:
            raise ValueError(
                "No valid intraday 1-minute candles received"
                + (f" (rejected {invalid_rows} invalid rows)" if invalid_rows else "")
            )
        self.last_1m_fetch_seconds = round(_time.time() - started, 2)
        self.last_1m_invalid_rows = invalid_rows
        self.last_1m_candles = candles
        return candles


    def fetch_5min_candles(self, instrument_key):
        """Compatibility method: 1m master feed aggregated into complete 5m bars."""
        self.last_1m_candles = self.fetch_1min_candles(instrument_key)
        candles = aggregate_1m_candles(self.last_1m_candles, 5)
        if not candles:
            latest = self.last_1m_candles[-1].get("timestamp", "unknown")
            raise ValueError(
                "1-minute feed is present, but no completed NSE-aligned 5-minute candle "
                f"is available yet (latest 1m bar: {latest}). This is a warm-up/deferred "
                "scan condition, not a broken feed."
            )
        return candles

    def fetch_historical_1min_candles(self, instrument_key, trading_date):
        """Fetch date-specific historical 1-minute bars for user-entered past sessions."""
        day = datetime.strptime(str(trading_date), "%Y-%m-%d").date()
        url = HISTORICAL_1M_URL.format(instrument_key=quote(instrument_key, safe=""),
                                      to_date=day.isoformat(), from_date=day.isoformat())
        r = http_get(url, retries=2, headers=self.headers(), timeout=REQUEST_TIMEOUT)
        r.raise_for_status()
        raw = r.json().get("data", {}).get("candles", [])
        rows, seen = [], set()
        for row in raw:
            try:
                if len(row) < 6: continue
                dt = parse_iso_timestamp(row[0])
                o,h,lo,cl,vol = (float(row[i]) for i in range(1,6))
                if (dt.date()!=day or dt in seen or not all(math.isfinite(v) for v in (o,h,lo,cl,vol))
                    or min(o,h,lo,cl)<=0 or vol<0 or h<max(o,cl,lo) or lo>min(o,cl)): continue
                seen.add(dt)
                rows.append({"timestamp":row[0],"dt":dt,"open":o,"high":h,"low":lo,"close":cl,"volume":vol})
            except Exception: continue
        rows.sort(key=lambda x:x["dt"])
        if not rows: raise ValueError("No historical 1-minute candles returned for %s. Check date, trading day, and Upstox API access." % day.isoformat())
        self.last_1m_candles = rows
        candles = aggregate_1m_candles(rows, 5)
        if not candles: raise ValueError("Historical data received, but no completed 5-minute bars could be aggregated.")
        return candles

    def fetch_historical_5min_range(self, instrument_key, from_date, to_date):
        """Fetch completed 5-minute OHLCV directly from Upstox V3 (no local candle DB fallback).

        Upstox V3 permits a maximum one-month request window for 1–15 minute
        intervals. The caller therefore requests at most 29 calendar days plus
        the inclusive end date. Returned timestamps are candle-start timestamps.
        """
        if not self.token:
            raise RuntimeError("Upstox access token is missing. Save and validate a fresh token before the overnight scan.")
        start = datetime.strptime(str(from_date), "%Y-%m-%d").date()
        end = datetime.strptime(str(to_date), "%Y-%m-%d").date()
        if end < start:
            raise ValueError("Historical 5-minute range end date is before start date.")
        if (end - start).days > 30:
            raise ValueError("Upstox V3 5-minute history is limited to one month per request. Request a shorter window.")
        url = HISTORICAL_5M_URL.format(
            instrument_key=quote(instrument_key, safe=""),
            to_date=end.isoformat(), from_date=start.isoformat())
        with UpstoxClient._live_request_lock:
            wait = UpstoxClient._live_min_request_interval - (_time.time() - UpstoxClient._live_last_request)
            if wait > 0:
                _time.sleep(wait)
            try:
                response = http_get(url, retries=3, headers=self.headers(), timeout=REQUEST_TIMEOUT)
            finally:
                UpstoxClient._live_last_request = _time.time()
        if response.status_code == 401:
            raise RuntimeError("Upstox HTTP 401: access token expired. Refresh the token and retry the overnight scan.")
        if response.status_code == 403:
            raise RuntimeError("Upstox HTTP 403: historical candle access denied for this API app.")
        if response.status_code == 429:
            raise RuntimeError("Upstox HTTP 429: historical data rate limit reached. Wait before retrying.")
        response.raise_for_status()
        try:
            payload = response.json()
        except Exception as exc:
            raise ValueError("Upstox V3 historical 5-minute response was not valid JSON.") from exc
        if not isinstance(payload, dict) or payload.get("status") not in (None, "success"):
            raise RuntimeError("Upstox V3 historical 5-minute API returned an unsuccessful response: " + str((payload or {}).get("status")))
        raw = (payload.get("data") or {}).get("candles") or []
        if not isinstance(raw, list):
            raise ValueError("Upstox V3 historical 5-minute candles field is invalid.")
        rows, seen = [], set()
        for candle in raw:
            try:
                if not isinstance(candle, (list, tuple)) or len(candle) < 6:
                    continue
                dt = parse_iso_timestamp(candle[0])
                o, h, lo, close, volume = (float(candle[i]) for i in range(1, 6))
                if (dt.date() < start or dt.date() > end or dt in seen
                    or not all(math.isfinite(v) for v in (o, h, lo, close, volume))
                    or min(o, h, lo, close) <= 0 or volume < 0
                    or h < max(o, lo, close) or lo > min(o, close)):
                    continue
                # Exclude bars that have not fully closed as of the current clock.
                if dt + timedelta(minutes=5) > now_ist():
                    continue
                # NSE regular session: the last valid 5-minute candle starts at 15:25.
                if dt.time() < datetime.strptime("09:15", "%H:%M").time() or dt.time() > datetime.strptime("15:25", "%H:%M").time():
                    continue
                seen.add(dt)
                rows.append((dt.isoformat(timespec="seconds"), o, h, lo, close, volume))
            except Exception:
                continue
        rows.sort(key=lambda x: parse_iso_timestamp(x[0]))
        if not rows:
            raise ValueError("Upstox V3 returned no valid completed 5-minute candles for the requested date range.")
        return rows

    def fetch_hourly_candles(self, instrument_key, lookback_days=45):
        """Fetch historical 1-hour candles for multi-day trend context (Upstox V3)."""
        cached = UpstoxClient._hourly_cache.get(instrument_key)
        cached_at = UpstoxClient._hourly_cache_time.get(instrument_key, 0.0)
        if cached is not None and _time.time() - cached_at < 900:
            return list(cached)
        end_date = now_ist().date()
        start_date = end_date - timedelta(days=max(10, min(int(lookback_days), 90)))
        url = HISTORICAL_HOURLY_URL.format(
            instrument_key=quote(instrument_key, safe=""),
            to_date=end_date.isoformat(), from_date=start_date.isoformat())
        response = http_get(url, retries=2, headers=self.headers(), timeout=12)
        data = response.json().get("data", {}).get("candles", [])
        rows, seen = [], set()
        for row in data:
            try:
                if len(row) < 6: continue
                dt = parse_iso_timestamp(row[0])
                o, h, lo, cl, vol = (_num(row[i]) for i in range(1, 6))
                if any(v is None for v in (o, h, lo, cl, vol)): continue
                if min(o, h, lo, cl) <= 0 or vol < 0 or h < max(o, cl, lo) or lo > min(o, cl): continue
                if dt in seen: continue
                seen.add(dt)
                rows.append({"timestamp": row[0], "dt": dt, "open": o, "high": h,
                            "low": lo, "close": cl, "volume": vol})
            except Exception: continue
        rows.sort(key=lambda c: c["dt"])
        UpstoxClient._hourly_cache[instrument_key] = list(rows)
        UpstoxClient._hourly_cache_time[instrument_key] = _time.time()
        return rows

    def fetch_ltp(self, instrument_key):
        """Fetch V3 LTP and turn authentication failures into actionable messages."""
        if not self.token:
            raise RuntimeError("Upstox access token is missing. Open MORE → UPSTOX ACCESS TOKEN and save a fresh token.")
        r = requests.get(LTP_URL, params={"instrument_key": instrument_key},
                         headers=self.headers(), timeout=REQUEST_TIMEOUT)
        if r.status_code == 401:
            raise RuntimeError("Upstox rejected the access token (HTTP 401). It is usually expired or revoked. Generate a fresh daily access token, save it under MORE → UPSTOX ACCESS TOKEN, validate it, then refresh prices.")
        if r.status_code == 403:
            raise RuntimeError("Upstox denied LTP access (HTTP 403). Check API app permissions and the account linked to this access token.")
        r.raise_for_status()
        payload = r.json() if r.content else {}
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        if not data:
            return None
        first = next(iter(data.values()))
        for k in ("last_price", "ltp", "last_traded_price"):
            if k in first:
                v = safe_float(first[k], 0.0)
                return v if v > 0 else None
        return None


# ------------------------------------------------------------
# Validation engine
# ------------------------------------------------------------

class CandleValidator:
    def __init__(self, policy="BREAKEVEN"):
        self.policy = policy if policy in POLICIES else "BREAKEVEN"

    def validate(self, signal, all_candles, ltp=None, candle_interval_minutes=5):
        if not isinstance(signal, dict) or signal.get("direction") != "LONG":
            raise ValueError("LONG-only policy: validator accepts LONG signals only")
        try:
            entry, sl, t1 = (_num(signal.get(k)) for k in ("entry", "sl", "t1"))
            t2_raw = signal.get("t2")
            t2 = _num(t2_raw) if t2_raw is not None else None
            if t2_raw is not None and t2 is None:
                raise ValueError("Invalid T2 price")
            if None in (entry, sl, t1) or min(entry, sl, t1) <= 0:
                raise ValueError("Signal price levels are invalid")
            if signal["direction"] == "LONG" and not (sl < entry < t1 and (t2 is None or t1 < t2)):
                raise ValueError("Invalid LONG price geometry")
            if signal["direction"] == "SHORT" and not (sl > entry > t1 and (t2 is None or t1 > t2)):
                raise ValueError("Invalid SHORT price geometry")
        except TypeError as exc:
            raise ValueError("Signal price levels are invalid") from exc
        valid_candles = []
        for c in all_candles or []:
            try:
                dt = c.get("dt")
                if not isinstance(dt, datetime): continue
                dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
                o, h, lo, cl, vol = (_num(c.get(k)) for k in ("open", "high", "low", "close", "volume"))
                if any(v is None for v in (o, h, lo, cl, vol)): continue
                if min(o, h, lo, cl) <= 0 or vol < 0 or h < max(o, cl, lo) or lo > min(o, cl): continue
                valid_candles.append(dict(c, dt=dt, open=o, high=h, low=lo, close=cl, volume=vol))
            except Exception:
                continue
        valid_candles.sort(key=lambda c: c["dt"])
        if valid_candles:
            dedup = {}
            for candle in valid_candles: dedup[candle["dt"]] = candle
            valid_candles = [dedup[dt] for dt in sorted(dedup)]
        if not valid_candles:
            raise ValueError("No valid candles available for validation")
        # Upstox timestamps are candle START times. A candle is eligible only
        # after its full configured interval has elapsed. Existing callers retain
        # the 5m default; the live Watchlist lifecycle explicitly passes 1m.
        try:
            interval_minutes = max(1, int(candle_interval_minutes))
        except Exception:
            interval_minutes = 5
        now_ref = now_ist()
        completed_candles = [c for c in valid_candles
                             if c["dt"] + timedelta(minutes=interval_minutes) <= now_ref]
        if not completed_candles:
            raise ValueError(f"No completed {interval_minutes}-minute candles yet; forming candles cannot trigger outcomes")
        all_candles = completed_candles
        ltp = _num(ltp)
        if ltp is None or ltp <= 0: ltp = None
        signal_dt = parse_signal_datetime(signal)
        last_day = all_candles[-1]["dt"].date()
        if signal_dt.date() != last_day:
            raise ValueError(
                f"Upstox intraday data covers latest session ({last_day}). "
                f"Signal Date {signal_dt.date()} does not match."
            )
        eligible = [c for c in all_candles if c["dt"] >= signal_dt]
        if not eligible:
            if not signal.get("auto_generated"):
                raise ValueError("No candles at or after Signal Time.")
            # A just-created auto signal has no later candle yet: it is waiting, not broken.
            # No pre-signal candle is used to decide any outcome.
            r = self._add_structure(self._blank(ltp if ltp is not None else all_candles[-1]["close"],
                                                all_candles[-1]["dt"]), all_candles)
            r.update(verdict="WAIT — ENTRY NOT TRIGGERED", status="WAITING",
                     reasons=["No completed candle since signal time yet"])
            return r
        if signal["direction"] == "LONG":
            return self._validate_long(signal, eligible, all_candles, ltp, short=False)
        return self._validate_short(signal, eligible, all_candles, ltp)

    @staticmethod
    def _blank(cmp_value, last_dt):
        return {
            "cmp": round(cmp_value, 2), "market_state": market_state(last_dt),
            "entry_triggered": False, "entry_trigger_time": "",
            "t1_hit": False, "t1_hit_time": "", "t2_hit": False, "t2_hit_time": "",
            "sl_hit": False, "sl_hit_time": "", "ambiguous_sequence": False,
            "post_t1_stop_hit": False, "post_t1_stop_time": "",
            "fill_price": 0.0, "mfe": 0.0, "mae": 0.0,
            "excursion_uncertain": False,
            "max_price_seen": 0.0, "min_price_seen": 0.0,
            "immediate_support": 0.0, "immediate_resistance": 0.0,
            "warning_level": 0.0, "structure_exit": 0.0, "volume_ratio": 1.0,
            "live_score": 0.0, "live_t1_chance": 0.0, "live_t2_chance": 0.0,
            "live_sl_risk": 0.0, "verdict": "", "status": "", "reasons": [],
        }

    @staticmethod
    def _structure(eligible):
        recent = eligible[-8:]
        latest = eligible[-1]
        previous = eligible[-2] if len(eligible) >= 2 else latest
        vols = [c["volume"] for c in eligible[-12:]]
        prev_vols = vols[:-1]
        avg = sum(prev_vols) / len(prev_vols) if prev_vols else max(1.0, latest["volume"])
        return recent, latest, previous, (latest["volume"] / avg if avg else 1.0)

    def _add_structure(self, r, eligible):
        recent, latest, previous, vr = self._structure(eligible)
        r["immediate_support"] = round(min(c["low"] for c in recent[-4:]), 2)
        r["immediate_resistance"] = round(max(c["high"] for c in recent[-4:]), 2)
        r["warning_level"] = round(min(c["low"] for c in recent[-3:]), 2)
        r["structure_exit"] = round(min(previous["low"], min(c["low"] for c in recent[-4:])), 2)
        r["volume_ratio"] = round(vr, 2)
        return r

    def _validate_long(self, signal, eligible, all_candles, ltp, short):
        # NOTE: SHORT trades arrive here price-inverted (see _validate_short), so every
        # "long" comparison below (is_green, highs, lows) is correct for both sides.
        last = all_candles[-1]
        cmp_value = ltp if ltp is not None else last["close"]
        r = self._blank(cmp_value, last["dt"])
        entry, sl, t1, t2 = signal["entry"], signal["sl"], signal["t1"], signal["t2"]

        fill = entry
        highs, lows = [], []
        terminal = None
        amb_note = ""

        for c in eligible:
            first = not r["entry_triggered"]
            unordered = False
            entry_gap = False
            if first:
                if c["high"] < entry:
                    if c["low"] <= sl:
                        terminal = "INVALIDATED"
                        amb_note = "Original stop level was breached before entry trigger; setup is invalidated."
                        break
                    continue
                r["entry_triggered"] = True
                r["entry_trigger_time"] = c["timestamp"]
                gap = c["open"] >= entry
                fill = c["open"] if gap else entry
                r["fill_price"] = fill
                entry_gap = gap
                unordered = not gap
                if unordered:
                    r["excursion_uncertain"] = True
                if gap and c is eligible[0]:
                    r["reasons"].append(
                        "Entry filled at candle open: price was already beyond entry at signal time. "
                        "Valid for a stop-entry order only; not representative of a limit-pullback entry.")
                if entry_gap and fill >= t1:
                    break

            highs.append(c["high"])
            lows.append(c["low"])

            t1_before = r["t1_hit"]
            hit_t1 = c["high"] >= t1
            hit_t2 = t2 is not None and c["high"] >= t2
            hit_sl = (not t1_before) and c["low"] <= sl
            level = (fill if self.policy == "BREAKEVEN"
                     else sl if self.policy == "ORIGINAL_SL" else None)
            post_stop = bool(t1_before and t2 is not None and level is not None
                             and c["low"] <= level)
            if level is None:
                dipped = False
            elif first and entry_gap:
                dipped = c["low"] < level
            else:
                dipped = c["low"] <= level
            t1_stop_unclear = bool(hit_t1 and not t1_before and t2 is not None
                                   and level is not None and not hit_sl and dipped)
            entry_target_unclear = bool(unordered and (hit_t1 or hit_t2))
            entry_stop_unclear = bool(unordered and hit_sl)
            if entry_stop_unclear:
                r["ambiguous_sequence"] = True
                terminal = "ENTRY_UNCLEAR"
                amb_note = "Entry and stop-loss touched in the same candle; trade sequence is unknown."
                break
            if entry_target_unclear:
                r["ambiguous_sequence"] = True
                terminal = "ENTRY_UNCLEAR"
                amb_note = "Entry and target touched in the same candle."
                break
            if t1_stop_unclear:
                r["ambiguous_sequence"] = True
                terminal = "AMBIGUOUS"
                amb_note = "T1 and the post-T1 stop level touched in the same candle; sequence is unknown."
                break
            if t1_before and hit_t2 and post_stop:
                r["ambiguous_sequence"] = True
                terminal = "AMBIGUOUS"
                amb_note = "T2 and the post-T1 stop touched in the same candle; sequence is unknown."
                break

            if hit_t1 and not r["t1_hit"]:
                r["t1_hit"], r["t1_hit_time"] = True, c["timestamp"]
            if hit_t2 and not r["t2_hit"]:
                r["t2_hit"], r["t2_hit_time"] = True, c["timestamp"]
            if hit_sl and not r["sl_hit"]:
                r["sl_hit"], r["sl_hit_time"] = True, c["timestamp"]

            if hit_sl and (hit_t1 or hit_t2):
                r["ambiguous_sequence"] = True
                terminal = "AMBIGUOUS"
                amb_note = "Target and SL touched in the same candle."
                break
            if post_stop:
                terminal = "T1_STOP"
                r["post_t1_stop_hit"], r["post_t1_stop_time"] = True, c["timestamp"]
                break
            if hit_sl:
                terminal = "SL"
                break
            if hit_t2:
                terminal = "T2"
                break
            if hit_t1:
                terminal = "T1"
                if t2 is None:
                    break

        if terminal == "INVALIDATED":
            r["verdict"] = "INVALIDATED — STOP BREACHED BEFORE ENTRY"
            r["status"] = "INVALIDATED — SETUP CANCELLED"
            r["reasons"].append(amb_note)
            r["max_price_seen"] = round(max((c["high"] for c in eligible), default=0.0), 2)
            r["min_price_seen"] = round(min((c["low"] for c in eligible), default=0.0), 2)
            return self._add_structure(r, eligible)

        if r["entry_triggered"] and fill >= t1:
            r["max_price_seen"] = round(max(highs), 2) if highs else round(fill, 2)
            r["min_price_seen"] = round(min(lows), 2) if lows else round(fill, 2)
            r["verdict"] = "GAP ENTRY — TARGET ALREADY PASSED"
            r["status"] = "INVALID SETUP"
            r["reasons"].append(f"Actual entry fill {fmt(fill)} was at or beyond T1 {fmt(t1)}")
            return self._add_structure(r, eligible)

        if not r["entry_triggered"]:
            recent, latest, previous, vr = self._structure(eligible)
            r["immediate_support"] = round(min(c["low"] for c in recent[-4:]), 2)
            r["immediate_resistance"] = round(max(c["high"] for c in recent[-4:]), 2)
            r["warning_level"] = round(entry, 2)
            r["structure_exit"] = round(sl, 2)
            r["volume_ratio"] = round(vr, 2)
            r["verdict"] = "WAIT — ENTRY NOT TRIGGERED"
            r["status"] = "WAITING"
            r["reasons"] = ["Price has not touched entry since signal time"]
            return r

        r["max_price_seen"] = round(max(highs), 2)
        r["min_price_seen"] = round(min(lows), 2)
        r["mfe"] = round(max(0.0, max(highs) - fill), 2)
        r["mae"] = round(max(0.0, fill - min(lows)), 2)

        if terminal in ("AMBIGUOUS", "ENTRY_UNCLEAR"):
            r.update(verdict="AMBIGUOUS SEQUENCE", status="MANUAL REVIEW")
            r["reasons"] += [amb_note]
        elif terminal == "T2":
            r.update(verdict="T2 HIT", status="SUCCESS — T2 CONVERTED", live_score=100.0,
                     live_t1_chance=99.0, live_t2_chance=99.0, live_sl_risk=1.0)
        elif terminal == "T1":
            r.update(verdict="T1 HIT", status="SUCCESS — T1 CONVERTED", live_score=95.0,
                     live_t1_chance=99.0, live_sl_risk=1.0,
                     live_t2_chance=0.0 if t2 is None
                     else clamp(safe_float(signal.get("original_t2_chance"), 50.0) + 15))
        elif terminal == "T1_STOP":
            r.update(verdict="T1 HIT — STOPPED AFTER T1",
                     status=f"T1 BANKED — {self.policy} STOP HIT",
                     live_score=60.0, live_t1_chance=99.0, live_t2_chance=1.0, live_sl_risk=1.0)
        elif terminal == "SL":
            r.update(verdict="SL HIT", status="FAILED — ORIGINAL SL HIT", live_score=0.0,
                     live_t1_chance=1.0, live_t2_chance=1.0, live_sl_risk=99.0)
        else:
            self._dynamic(r, signal, eligible, short)
            return self._add_structure(r, eligible)
        return self._add_structure(r, eligible)

    def _dynamic(self, r, signal, eligible, short):
        recent, latest, previous, vr = self._structure(eligible)
        cmp_value = r["cmp"]
        entry, sl, t1 = signal["entry"], signal["sl"], signal["t1"]
        fill = r["fill_price"] or entry
        score, reasons = 50.0, []
        orig = signal.get("original_score", 0) or 0
        if orig > 0:
            score += (max(0.0, min(100.0, orig)) - 50.0) * 0.2

        risk = fill - sl
        dist = (cmp_value - fill) / risk if risk > 0 else 0.0
        score += max(-12.0, min(10.0, dist * 20.0))
        if dist > 0:
            reasons.append("Price is beyond fill in trade direction")
        elif dist < -0.1:
            reasons.append("Price has fallen back to or past fill")

        gap = abs(fill - entry)
        if gap > 0.005:
            gap_pct = (gap / risk * 100.0) if risk > 0 else 0.0
            reasons.append(f"Fill is {gap:.2f} {'above' if fill > entry else 'below'} entry ({gap_pct:.0f}% of risk)")

        if is_green(latest):
            score += 5
            reasons.append("Latest candle supports the trade")
        elif is_red(latest):
            score -= 5
            reasons.append("Latest candle is against the trade")

        if vr >= 1.5:
            if is_green(latest):
                score += 6
                reasons.append(f"Volume expansion with the trade ({vr:.1f}x)")
            elif is_red(latest):
                score -= 8
                reasons.append(f"Volume expansion against the trade ({vr:.1f}x)")

        if t1 != fill and (cmp_value - fill) / (t1 - fill) >= 0.5:
            score += 6
            reasons.append("Over halfway to T1")

        if risk > 0 and (cmp_value - sl) / risk < 0.3:
            score -= 10
            reasons.append("Price is close to stop loss")

        if latest["close"] < previous["low"]:
            score -= 6
            reasons.append("Closed beyond previous candle's adverse extreme")

        score = max(0.0, min(100.0, score))
        for limit, verdict, status in (
            (82, "PASS — STRONG HOLD", "ACTIVE"),
            (68, "PASS — ACTIVE HOLD", "ACTIVE"),
            (55, "HOLD WITH CAUTION", "ACTIVE — CAUTION"),
            (42, "EXIT WARNING", "EXIT WARNING"),
        ):
            if score >= limit:
                break
        else:
            verdict, status = "EXIT — BREAKOUT FAILED", "FAILED TO CONVERT"

        r["verdict"], r["status"] = verdict, status
        r["live_score"] = round(score, 1)
        r["live_t1_chance"] = clamp(safe_float(signal.get("original_t1_chance"), 50.0) + (score - 60) * 0.65)
        r["live_t2_chance"] = clamp(safe_float(signal.get("original_t2_chance"), 50.0) + (score - 60) * 0.45)
        r["live_sl_risk"] = clamp(safe_float(signal.get("original_sl_chance"), 50.0) - (score - 60) * 0.45)
        r["reasons"] += reasons

    def _validate_short(self, signal, eligible, all_candles, ltp):
        inv_signal = dict(signal, direction="LONG", entry=-signal["entry"], sl=-signal["sl"],
                          t1=-signal["t1"],
                          t2=None if signal["t2"] is None else -signal["t2"])

        def inv(c):
            return {"timestamp": c["timestamp"], "dt": c["dt"], "open": -c["open"],
                    "high": -c["low"], "low": -c["high"], "close": -c["close"],
                    "volume": c["volume"]}

        r = self._validate_long(inv_signal, [inv(c) for c in eligible],
                                [inv(c) for c in all_candles],
                                -ltp if ltp is not None else None, short=True)

        def flip(v):
            # V3.1: avoid "-0.0" in journal/CSV when a level is unset (0.0).
            return round(-v, 2) if v else 0.0

        for k in ("max_price_seen", "min_price_seen", "immediate_support",
                  "immediate_resistance", "warning_level", "structure_exit", "fill_price"):
            r[k] = flip(r[k])
        r["max_price_seen"], r["min_price_seen"] = r["min_price_seen"], r["max_price_seen"]
        r["immediate_support"], r["immediate_resistance"] = (
            r["immediate_resistance"], r["immediate_support"])
        r["cmp"] = round(ltp if ltp is not None else all_candles[-1]["close"], 2)
        return r


# ------------------------------------------------------------
# Pattern, Decision & Journal Intelligence (read-only layer)
# ------------------------------------------------------------

def hourly_pattern_context(hourly_rows, direction, source="HISTORICAL"):
    """Describe completed 1H context; never modifies the frozen quality grade."""
    rows = sorted((x for x in (hourly_rows or []) if isinstance(x, dict)
                   and isinstance(x.get("dt"), datetime)), key=lambda x: x["dt"])
    if not rows:
        return {"trend": "UNKNOWN", "strength": "UNKNOWN", "alignment": "UNKNOWN",
                "source": "UNAVAILABLE", "bars": 0, "structure": "UNKNOWN",
                "ema20": None, "ema50": None, "ema20_slope_pct": None,
                "rsi14": None, "note": "No completed hourly candles"}
    closes = [_num(x.get("close")) for x in rows]
    if any(x is None or x <= 0 for x in closes):
        return {"trend": "UNKNOWN", "strength": "UNKNOWN", "alignment": "UNKNOWN",
                "source": source, "bars": len(rows), "structure": "UNKNOWN",
                "ema20": None, "ema50": None, "ema20_slope_pct": None,
                "rsi14": None, "note": "Invalid hourly close data"}
    e20, e50 = _ema(closes, 20), _ema(closes, 50)
    slope = None
    if len(closes) >= 25:
        old = _ema(closes[:-5], 20)
        if old and e20:
            slope = (e20 / old - 1.0) * 100.0
    if e20 is None:
        trend = "UNKNOWN"
    elif e50 is not None and closes[-1] > e20 > e50 and (slope or 0) > 0:
        trend = "BULLISH"
    elif e50 is not None and closes[-1] < e20 < e50 and (slope or 0) < 0:
        trend = "BEARISH"
    elif closes[-1] > e20 and (slope or 0) > 0:
        trend = "BULLISH"
    elif closes[-1] < e20 and (slope or 0) < 0:
        trend = "BEARISH"
    else:
        trend = "SIDEWAYS"
    recent = rows[-6:]
    highs = [x["high"] for x in recent if _num(x.get("high")) is not None]
    lows = [x["low"] for x in recent if _num(x.get("low")) is not None]
    structure = "UNKNOWN"
    if len(highs) >= 4 and len(lows) >= 4:
        hh = highs[-1] > highs[-3] and highs[-2] > highs[-4]
        hl = lows[-1] > lows[-3] and lows[-2] > lows[-4]
        lh = highs[-1] < highs[-3] and highs[-2] < highs[-4]
        ll = lows[-1] < lows[-3] and lows[-2] < lows[-4]
        structure = "HH/HL" if hh and hl else "LH/LL" if lh and ll else "MIXED"
    rsi = _rsi(closes[-100:], 14)
    aligned = (trend == "BULLISH" and direction == "LONG") or (trend == "BEARISH" and direction == "SHORT")
    opposed = (trend == "BEARISH" and direction == "LONG") or (trend == "BULLISH" and direction == "SHORT")
    alignment = "ALIGNED" if aligned else "COUNTER_TREND" if opposed else "NEUTRAL" if trend == "SIDEWAYS" else "UNKNOWN"
    if trend == "SIDEWAYS":
        strength = "SIDEWAYS"
    elif slope is None or abs(slope) < 0.08:
        strength = "WEAK"
    elif abs(slope) >= 0.35 and len(rows) >= 50:
        strength = "STRONG"
    else:
        strength = "MODERATE"
    return {"trend": trend, "strength": strength, "alignment": alignment,
            "source": source, "bars": len(rows), "structure": structure,
            "ema20": round(e20, 4) if e20 is not None else None,
            "ema50": round(e50, 4) if e50 is not None else None,
            "ema20_slope_pct": round(slope, 4) if slope is not None else None,
            "rsi14": round(rsi, 2) if rsi is not None else None,
            "note": "Completed hourly bars only; context does not alter base grade"}


def decision_consistency_audit(features, quality, guardrails, report, signal):
    """Separate directional thesis, setup quality, and entry readiness; expose conflicts."""
    f, q, g, r, s = features or {}, quality or {}, guardrails or {}, report or {}, signal or {}
    direction = str(f.get("direction", q.get("direction", s.get("direction", "UNKNOWN")))).upper()
    qscore = _num(q.get("score"))
    entry = _num(g.get("entry_readiness_score", g.get("entry_score")))
    if entry is None:
        entry = _num(f.get("entry_readiness_score"))
    breakout = f.get("breakout_confirmed") is True
    retest = f.get("retest_confirmed") is True
    macd = f.get("macd_confirmed")
    macd_label = "UNKNOWN" if macd is None else ("ALIGNED" if macd is True else "CONFLICT")
    side = str(s.get("direction", "UNKNOWN")).upper()
    thesis = "DIRECTIONAL BIAS " + direction
    readiness = "ENTRY READINESS UNKNOWN" if entry is None else ("ENTRY READY" if entry >= 70 else "ENTRY DEVELOPING" if entry >= 50 else "ENTRY NOT READY")
    if breakout and retest:
        confirmation = "BREAKOUT + RETEST CONFIRMED"
    elif breakout:
        confirmation = "BREAKOUT CONFIRMED; RETEST PENDING"
    elif retest:
        confirmation = "RETEST FLAGGED; BREAKOUT NOT CONFIRMED (CHECK LEVEL LOGIC)"
    else:
        confirmation = "BREAKOUT AND RETEST UNCONFIRMED"
    conflicts = []
    if direction in ("BULLISH", "BEARISH") and side in ("LONG", "SHORT"):
        expected = "BULLISH" if side == "LONG" else "BEARISH"
        if direction != expected:
            conflicts.append(f"Directional thesis ({direction}) conflicts with signal side ({side})")
    if macd_label == "CONFLICT":
        conflicts.append(f"MACD is opposing/uncorroborated against {direction} directional thesis")
    if qscore is not None and qscore < 50:
        conflicts.append(f"Technical setup quality is weak ({qscore:.0f}/100); this does not negate directional bias")
    if entry is not None and entry < 50:
        conflicts.append(f"Entry readiness is low ({entry:.0f}/100); direction alone is not an entry trigger")
    return {
        "directional_thesis": thesis, "technical_quality": qscore, "entry_readiness": entry,
        "entry_state": readiness, "confirmation_state": confirmation,
        "macd_state": macd_label, "conflicts": conflicts,
        "breakout_confirmed": breakout, "retest_confirmed": retest,
    }


def pattern_decision_intelligence(features, quality, guardrails, report):
    """Explain setup evidence and outcome contributors without claiming causation."""
    f, q, g, r = features or {}, quality or {}, guardrails or {}, report or {}
    direction = str(f.get("direction", q.get("direction", "LONG"))).upper()
    components = q.get("components", {}) or {}
    strengths, weaknesses, patterns, tags = [], [], [], list(g.get("tags", []))

    # Trend / timeframe structure
    t1h, t15, t5 = (str(f.get(k, "UNKNOWN")).upper() for k in ("trend_1h", "trend_15m", "trend_5m"))
    aligned = ("BULL" in t1h and "BULL" in t15 and "BULL" in t5) if direction == "LONG" else ("BEAR" in t1h and "BEAR" in t15 and "BEAR" in t5)
    counter = f.get("trend_1h_alignment") == "COUNTER_TREND"
    if aligned:
        strengths.append("5m/15m/1H trend alignment supports the signal")
        patterns.append("MULTI-TIMEFRAME ALIGNMENT")
        tags.append("MTF_ALIGNED")
    elif counter:
        weaknesses.append("1H context conflicts with the trade direction")
        patterns.append("HIGHER-TIMEFRAME COUNTER-TREND")
        tags.append("HTF_CONFLICT")
    else:
        weaknesses.append("Timeframe trend alignment is partial or unavailable")
        tags.append("MTF_PARTIAL")

    # Short-term EMA structure
    e9, e20 = _num(f.get("ema9")), _num(f.get("ema20"))
    if e9 is not None and e20 is not None:
        if (e9 > e20 if direction == "LONG" else e9 < e20):
            strengths.append("EMA9/EMA20 short-term structure agrees with direction")
            tags.append("EMA_TREND_SUPPORT")
        else:
            weaknesses.append("EMA9/EMA20 structure opposes direction")
            tags.append("EMA_CONFLICT")

    # VWAP positioning
    price, vwap = _num(f.get("price")), _num(f.get("vwap"))
    if price is not None and vwap is not None:
        if (price >= vwap if direction == "LONG" else price <= vwap):
            strengths.append("Price is on the favorable side of VWAP")
            tags.append("VWAP_SUPPORT")
        else:
            weaknesses.append("Price is on the adverse side of VWAP")
            tags.append("VWAP_CONFLICT")

    # Momentum and participation
    rsi, rvol = _num(f.get("rsi")), _num(f.get("rvol"))
    if f.get("macd_confirmed") is True:
        strengths.append("MACD momentum confirms direction")
        tags.append("MACD_CONFIRMATION")
    elif f.get("macd_confirmed") is False:
        weaknesses.append("MACD histogram does not confirm direction")
        tags.append("MACD_CONFLICT")
    if rvol is not None:
        if rvol >= 1.4:
            strengths.append(f"Participation is elevated (RVOL {rvol:.2f}x)")
            tags.append("STRONG_VOLUME")
        elif rvol < 0.8:
            weaknesses.append(f"Participation is weak (RVOL {rvol:.2f}x)")
            tags.append("WEAK_RVOL")
    if rsi is not None:
        if (52 <= rsi <= 68 if direction == "LONG" else 32 <= rsi <= 48):
            strengths.append(f"RSI {rsi:.1f} is in the directional momentum zone")
            tags.append("RSI_MOMENTUM")
        elif (rsi > 74 if direction == "LONG" else rsi < 26):
            weaknesses.append(f"RSI {rsi:.1f} suggests momentum may be stretched")
            tags.append("RSI_EXTREME")

    # Expanded price action engines: breakout score and candle candidates.
    bp = f.get("breakout_strength", {}) or {}; cp = f.get("candlestick_patterns", {}) or {}
    if bp.get("score") is not None:
        patterns.append("BREAKOUT STRENGTH: " + str(bp.get("label")))
        if bp.get("score", 0) >= 70: strengths.append(f"Breakout strength {bp.get('score')}/100 ({bp.get('label')})")
        elif bp.get("score", 0) < 50: weaknesses.append(f"Breakout evidence weak/fragile ({bp.get('score')}/100)")
    for pat in cp.get("detected", []): patterns.append("CANDLE: " + pat); tags.append("CANDLE_PATTERN_" + pat.replace(" ", "_").replace("-", "_"))
    # Price pattern confirmation
    if f.get("breakout_confirmed") is True:
        patterns.append("BREAKOUT CONFIRMED")
        strengths.append("Breakout evidence is detected")
        tags.append("BREAKOUT")
    if f.get("retest_confirmed") is True:
        patterns.append("BREAKOUT RETEST")
        strengths.append("Retest-and-hold evidence is detected")
        tags.append("RETEST")
    clv = _num(f.get("candle_close_location"))
    if clv is not None:
        favorable = clv >= 0.75 if direction == "LONG" else clv <= 0.25
        mild = clv >= 0.45 if direction == "LONG" else clv <= 0.55
        if favorable:
            strengths.append("Signal candle closes near its directional extreme")
            tags.append("STRONG_CANDLE_CLOSE")
        elif mild:
            weaknesses.append("Signal candle close is not strongly directional")
            tags.append("WEAK_CANDLE_CLOSE")

    rr = _num(f.get("rr_t1"))
    if rr is not None:
        if rr >= 2.0:
            strengths.append(f"T1 reward/risk is attractive ({rr:.2f}R)")
            tags.append("GOOD_RR")
        elif rr < 1.2:
            weaknesses.append(f"T1 reward/risk is below the minimum ({rr:.2f}R)")
            tags.append("POOR_RR")
    atr = _num(f.get("atr_pct"))
    if atr is not None and atr > ATR_WARN_PCT:
        weaknesses.append(f"5m volatility is elevated (ATR {atr:.2f}%)")
        tags.append("VOLATILITY_SPIKE")
    ext = _num(f.get("extension_pct"))
    if ext is not None and ext > EXTENSION_WARN_PCT:
        weaknesses.append(f"Price is extended from EMA20 ({ext:.2f}%) — late-entry risk")
        tags.append("LATE_ENTRY")

    # Component score context (scoring is heuristic, not a probability).
    max_by_map = {"trend": 20, "momentum": 15, "volume": 15, "price_action": 15, "vwap": 10,
                  "market_sector": 10, "risk_reward": 10, "candle": 5}
    for name, val in components.items():
        n = _num(val)
        if n is None: continue
        max_by = max_by_map.get(name)
        if name == "market_sector" and f.get("market_breadth") is None and f.get("sector_strength") is None:
            continue  # unscored context is not a "weakness"
        if max_by and n >= max_by * 0.75:
            strengths.append(f"{name.replace('_', ' ').title()} component scored strongly ({n:g}/{max_by})")
        elif max_by and n <= max_by * 0.25:
            weaknesses.append(f"{name.replace('_', ' ').title()} component is weak ({n:g}/{max_by})")

    # Lifecycle/outcome contribution — observed path only, no causal claims.
    verdict = str(r.get("verdict", "UNKNOWN")).upper()
    excursion = r.get("excursion_intelligence", {}) or {}
    mfe_r, mae_r = _num(excursion.get("mfe_r")), _num(excursion.get("mae_r"))
    outcome_notes = []

    def _exc_notes():
        if mfe_r is not None: outcome_notes.append(f"Maximum favorable excursion: {mfe_r:.2f}R")
        if mae_r is not None: outcome_notes.append(f"Maximum adverse excursion: {mae_r:.2f}R")

    if verdict in ("T2 HIT", "SL HIT"):
        outcome_notes.append("Resolved outcome: " + verdict + ". This is an observed result, not proof of a single cause.")
        _exc_notes()
        tags.append("RESOLVED_T2" if verdict == "T2 HIT" else "RESOLVED_SL")
    elif verdict.startswith("T1 HIT — STOPPED AFTER T1"):
        outcome_notes.append("Lifecycle records a stop after T1; this is distinct from a full T2 win.")
        _exc_notes()
        tags.append("T1_STOPPED_AFTER")
    elif verdict == "T1 HIT":
        outcome_notes.append("T1 was reached; the trade is not treated as a fully resolved win unless the lifecycle confirms closure.")
        _exc_notes()
        tags.append("T1_REACHED")
    elif "AMBIGUOUS" in verdict:
        outcome_notes.append("Outcome path is ambiguous; do not attribute success/failure from candle ordering.")
        tags.append("OUTCOME_AMBIGUOUS")
    else:
        outcome_notes.append("Outcome is unresolved/ongoing; listed contributors are setup evidence only.")
    if mfe_r is not None and mae_r is not None:
        if mfe_r >= 1.0 and mae_r < 1.0:
            outcome_notes.append("Observed excursion favored the trade before a full-risk adverse move.")
        elif mae_r >= 1.0:
            outcome_notes.append("Observed adverse excursion reached at least 1R; risk pressure was substantial.")

    evidence_keys = {
        "trend_5m": f.get("trend_5m"), "trend_15m": f.get("trend_15m"),
        "trend_1h": f.get("trend_1h"), "ema9": f.get("ema9"),
        "ema20": f.get("ema20"), "macd_confirmed": f.get("macd_confirmed"),
        "rvol": f.get("rvol"), "vwap": f.get("vwap"), "price": f.get("price"),
        "candle_close_location": f.get("candle_close_location"),
        "breakout_confirmed": f.get("breakout_confirmed"),
        "retest_confirmed": f.get("retest_confirmed"), "rr_t1": f.get("rr_t1"),
        "atr_pct": f.get("atr_pct"), "extension_pct": f.get("extension_pct"),
    }
    available = [k for k, v in evidence_keys.items() if v is not None]
    unavailable = [k for k, v in evidence_keys.items() if v is None]
    major = ("trend_5m", "trend_15m", "trend_1h", "ema9", "ema20", "macd_confirmed",
             "rvol", "vwap", "price", "candle_close_location")
    major_missing = [k for k in major if evidence_keys.get(k) is None]
    weakness_status = "NO_CONFLICTS_DETECTED" if not weaknesses and not major_missing else "CONFLICTS_OR_MISSING_EVIDENCE"
    return {
        "patterns": list(dict.fromkeys(patterns)),
        "strengths": list(dict.fromkeys(strengths))[:12],
        "weaknesses": list(dict.fromkeys(weaknesses))[:12],
        "outcome_notes": outcome_notes,
        "cause_tags": sorted(set(tags)),
        "evidence_available": available,
        "evidence_unavailable": unavailable,
        "major_evidence_missing": major_missing,
        "evidence_coverage_pct": round(len(available) / max(1, len(evidence_keys)) * 100),
        "weakness_status": weakness_status,
        "breakout_level": _num(f.get("breakout_level")),
        "retest_level": _num(f.get("retest_level")),
        "breakout_strength": bp, "candlestick_patterns": cp,
        "components": components,
        "quality_score": _num(q.get("score")),
        "quality_grade": q.get("grade"),
        "quality_action": q.get("action"),
        "decision_guardrails": list(g.get("warnings", [])),
        "disclaimer": "Contributor labels are evidence-based heuristics, not causal proof or a win-probability forecast.",
    }


def market_structure_engine(candles, direction):
    """Recent swing/range heuristic. Expects COMPLETED candles only."""
    rows = [c for c in (candles or []) if all(_num(c.get(k)) is not None for k in ("open", "high", "low", "close"))]
    if len(rows) < 12:
        return {"status": "INSUFFICIENT_DATA", "regime": "UNKNOWN", "structure": "UNKNOWN",
                "trend_strength": "UNKNOWN", "breakout": None, "range_high": None,
                "range_low": None, "directional_alignment": None,
                "notes": ["Need at least 12 valid OHLC candles"]}
    cs = [float(c["close"]) for c in rows]
    hs = [float(c["high"]) for c in rows]
    ls = [float(c["low"]) for c in rows]
    n = min(24, len(rows))
    base = cs[-n]                                   # V3.1: was base[0] -> TypeError on a float
    move = ((cs[-1] - base) / base * 100) if base else 0.0
    avg_rng = sum(h - l for h, l in zip(hs[-n:], ls[-n:])) / n / cs[-1] * 100 if cs[-1] else 0.0
    regime = ("SIDEWAYS / RANGE" if abs(move) < max(.35, avg_rng * .45)
              else "TRENDING UP" if move > 0 else "TRENDING DOWN")
    strength = ("STRONG" if abs(move) >= max(1.0, avg_rng * 1.2)
                else "MODERATE" if abs(move) >= max(.4, avg_rng * .5) else "WEAK")
    hh = hs[-1] > hs[-4] and hs[-2] > hs[-6]
    hl = ls[-1] > ls[-4] and ls[-2] > ls[-6]
    lh = hs[-1] < hs[-4] and hs[-2] < hs[-6]
    ll = ls[-1] < ls[-4] and ls[-2] < ls[-6]
    struct = "HH/HL" if hh and hl else "LH/LL" if lh and ll else "MIXED"
    prior_hi = max(hs[-n:-3])
    prior_lo = min(ls[-n:-3])
    breakout = cs[-1] > prior_hi if direction == "LONG" else cs[-1] < prior_lo
    aligned = (regime == "TRENDING UP" and direction == "LONG") or (regime == "TRENDING DOWN" and direction == "SHORT")
    return {"status": "OK", "regime": regime, "structure": struct, "trend_strength": strength,
            "move_pct": round(move, 3), "avg_bar_range_pct": round(avg_rng, 3),
            "range_high": round(prior_hi, 4), "range_low": round(prior_lo, 4),
            "breakout": bool(breakout), "directional_alignment": aligned,
            "notes": ["Simple recent swing/range heuristic; not a formal pivot or order-flow model"]}


def entry_quality_engine(features, signal, structure):
    f, sig = features or {}, signal or {}
    d = str(sig.get("direction", f.get("direction", "LONG"))).upper()
    score = 0
    plus, risks, tags = [], [], []
    p, e = _num(f.get("price")), _num(sig.get("entry"))
    e = e if e is not None else p

    if p and e:
        deviation = abs(p - e) / e * 100
        if deviation <= .35:
            score += 20
            plus.append(f"Near signal entry ({deviation:.2f}%)")
            tags.append("ENTRY_NEAR_SIGNAL")
        elif deviation <= .8:
            score += 12
            risks.append(f"Moderate entry deviation ({deviation:.2f}%)")
        else:
            score += 3
            risks.append(f"Entry deviation/chase risk ({deviation:.2f}%)")
            tags.append("ENTRY_DEVIATION")
    else:
        risks.append("Entry deviation unavailable")

    ext = _num(f.get("extension_pct"))
    if ext is not None:
        if ext <= 0.4:
            score += 20
            plus.append(f"EMA extension {ext:.2f}% (tight)")
        elif ext <= EXTENSION_WARN_PCT:
            score += 12
            plus.append(f"EMA extension {ext:.2f}% (acceptable)")
        else:
            score += 2
            risks.append(f"EMA extension {ext:.2f}% (late-entry risk)")
            tags.append("LATE_ENTRY")
    else:
        risks.append("EMA extension unavailable")

    vwap = _num(f.get("vwap"))
    if p is not None and vwap is not None:
        ok = p >= vwap if d == "LONG" else p <= vwap
        if ok:
            score += 15
            plus.append("VWAP supports entry")
        else:
            risks.append("VWAP conflicts with entry")
    else:
        risks.append("VWAP position unavailable")

    rr = _num(f.get("rr_t1"))
    if rr is not None:
        score += 20 if rr >= 2 else 12 if rr >= 1.5 else 5 if rr >= 1.2 else 0
        (plus if rr >= 1.5 else risks).append(f"T1 reward/risk {rr:.2f}R")
    else:
        risks.append("T1 reward/risk unavailable")

    if f.get("trend_1h_alignment") == "ALIGNED":
        score += 15
        plus.append("1H context aligned")
    elif f.get("trend_1h_alignment") == "COUNTER_TREND":
        risks.append("1H trend conflicts")
    else:
        risks.append("MTF evidence incomplete")

    rv = _num(f.get("rvol"))
    if rv is not None:
        score += 10 if rv >= 1.4 else 6 if rv >= 1 else 0
        (plus if rv >= 1.4 else risks).append(f"RVOL {rv:.2f}x")
    else:
        risks.append("RVOL unavailable")

    align = (structure or {}).get("directional_alignment")
    if align is True:
        score += 10
        plus.append("Market regime directionally aligned")
    elif align is False:
        risks.append("Market regime conflicts")
    else:
        risks.append("Regime unavailable")

    score = max(0, min(100, score))
    label = "HIGH" if score >= 80 else "MODERATE" if score >= 60 else "LOW" if score >= 40 else "POOR"
    return {"score": score, "label": label, "strengths": plus, "risks": risks,
            "tags": sorted(set(tags)),
            "note": "Heuristic entry assessment, not probability or financial advice"}


def failure_intelligence(report, features):
    verdict = str((report or {}).get('verdict', 'UNKNOWN')).upper()
    f = features or {}
    candidates, tags = [], []
    if 'SL HIT' in verdict or 'FAILED' in verdict:
        candidates.append('SL outcome recorded; candidate factors are hypotheses, not proven causes')
        if f.get('trend_1h_alignment') == 'COUNTER_TREND':
            candidates.append('Higher-timeframe conflict'); tags.append('FAIL_HTF_CONFLICT')
        rv = _num(f.get('rvol'))
        if rv is not None and rv < .8:
            candidates.append('Low volume participation'); tags.append('FAIL_LOW_VOLUME')
        ex = _num(f.get('extension_pct'))
        if ex is not None and ex > EXTENSION_WARN_PCT:
            candidates.append('Late/extended entry risk'); tags.append('FAIL_LATE_ENTRY')
        if f.get('macd_confirmed') is False:
            candidates.append('MACD directional confirmation absent'); tags.append('FAIL_MOMENTUM')
        if not tags:
            candidates.append('Insufficient feature evidence to isolate a failure contributor')
    elif 'AMBIGUOUS' in verdict:
        candidates = ['Ambiguous candle sequence; manual review required']; tags = ['OUTCOME_AMBIGUOUS']
    elif 'T1 HIT' in verdict or 'T2 HIT' in verdict:
        candidates = ['Target outcome recorded; contributing factors are descriptive, not causal']
    else:
        candidates = ['No terminal failure outcome; attribution not applicable']
    return {'verdict': verdict, 'candidate_contributors': candidates, 'tags': tags,
            'certainty': 'LOW — heuristic attribution'}


def v3_intelligence_engine(features, signal, report, candles):
    d = str((signal or {}).get('direction', (features or {}).get('direction', 'LONG'))).upper()
    structure = market_structure_engine(candles, d)
    entry = entry_quality_engine(features, signal, structure)
    failure = failure_intelligence(report, features)
    quality = _num((report or {}).get('technical_quality', {}).get('score'), 0) or 0
    rank = round(quality * .6 + entry['score'] * .4, 1)
    return {'market_structure': structure, 'entry_quality': entry, 'failure_intelligence': failure,
            'rank_score': rank,
            'rank_label': 'TOP SETUP' if rank >= 80 else 'WATCHLIST' if rank >= 60 else 'WAIT / REVIEW',
            'disclaimer': 'Rule-based analytics; not predictive and no guaranteed outcomes.'}


def decision_guardrails(features, direction):
    f = features or {}
    warnings, tags = [], []
    rvol, rr = _num(f.get("rvol")), _num(f.get("rr_t1"))
    if rvol is None:
        warnings.append("RVOL UNKNOWN — volume baseline unavailable")
    elif rvol < 0.8:
        warnings.append("LOW RVOL — participation is weak"); tags.append("WEAK_RVOL")
    if rr is None or rr < 1.2:
        warnings.append("POOR R:R — minimum 1.2:1 not met"); tags.append("POOR_RR")
    if f.get("trend_1h_alignment") == "COUNTER_TREND":
        warnings.append("1H COUNTER-TREND — require stronger 5m confirmation"); tags.append("HTF_CONFLICT")
    if f.get("trend_1h") in ("SIDEWAYS", "NEUTRAL"):
        warnings.append("1H SIDEWAYS / NEUTRAL — trend edge is limited"); tags.append("CHOP_ZONE")
    if f.get("vwap") is not None and f.get("price") is not None:
        conflict = f["price"] < f["vwap"] if direction == "LONG" else f["price"] > f["vwap"]
        if conflict:
            warnings.append("VWAP CONFLICT — price is on the adverse side"); tags.append("VWAP_CONFLICT")
    if f.get("ema9") is not None and f.get("ema20") is not None:
        conflict = f["ema9"] < f["ema20"] if direction == "LONG" else f["ema9"] > f["ema20"]
        if conflict:
            warnings.append("EMA CONFLICT — short-term trend opposes setup"); tags.append("EMA_CONFLICT")
    atr = _num(f.get("atr_pct"))
    if atr is not None and atr > ATR_WARN_PCT:
        warnings.append(f"5m VOLATILITY ELEVATED (ATR {atr:.2f}%) — widen monitoring, not stop levels"); tags.append("VOLATILITY_SPIKE")
    ext = _num(f.get("extension_pct"))
    if ext is not None and ext > EXTENSION_WARN_PCT:
        warnings.append("EXTENDED FROM EMA20 — late-entry risk"); tags.append("LATE_ENTRY")
    if f.get("liquidity_ok") is False:
        warnings.append("LOW TURNOVER — fills/slippage risk"); tags.append("LOW_LIQUIDITY")
    if f.get("data_fresh") is not True:
        warnings.append("DATA NOT CONFIRMED FRESH — stand down"); tags.append("STALE_DATA")
    return {"warnings": warnings, "tags": sorted(set(tags)),
            "decision": "STAND DOWN" if any(x in tags for x in ("STALE_DATA", "POOR_RR")) else
                        "CAUTION" if warnings else "NO EXTRA WARNING"}


def _journal_truth(value):
    return str(value or "").strip().lower() in ("true", "1", "yes", "y")

def _journal_outcome_r(row):
    """Derive only outcomes supported by journal evidence; never turn T1-touch into a win when T2 exists."""
    r = _num(row.get("realized_r"))
    if r is not None:
        return r, "RESOLVED"
    verdict = str(row.get("verdict") or "").strip().upper()
    if "AMBIGUOUS" in verdict or _journal_truth(row.get("ambiguous_sequence")):
        return None, "AMBIGUOUS"
    if "INVALIDATED" in verdict or "SETUP CANCELLED" in verdict:
        return None, "INVALIDATED"
    if verdict.startswith("EXPIRED — NO ENTRY"):
        return None, "NO_ENTRY"
    if verdict.startswith("SESSION END — POSITION UNRESOLVED"):
        return None, "UNRESOLVED_CLOSE"
    entry = _num(row.get("fill_price")) or _num(row.get("entry"))
    sl = _num(row.get("sl"))
    t1 = _num(row.get("t1"))
    t2 = _num(row.get("t2"))
    risk = abs(entry - sl) if entry is not None and sl is not None else 0.0
    if verdict == "T2 HIT" or _journal_truth(row.get("t2_hit")):
        if risk > 0 and t2 is not None and entry is not None:
            return abs(t2-entry)/risk, "RESOLVED"
        return None, "PENDING"
    if verdict == "SL HIT" or (_journal_truth(row.get("sl_hit")) and _journal_truth(row.get("entry_triggered"))):
        return -1.0, "RESOLVED"
    if "T1 HIT — STOPPED" in verdict:
        policy = str(row.get("post_t1_policy") or "").upper()
        if policy == "BREAKEVEN": return 0.0, "RESOLVED"
        if policy == "ORIGINAL_SL": return -1.0, "RESOLVED"
        return None, "PENDING"
    if verdict == "T1 HIT" and (t2 is None or t2 <= 0):
        if risk > 0 and t1 is not None and entry is not None:
            return abs(t1-entry)/risk, "RESOLVED"
    if _journal_truth(row.get("t1_hit")):
        return None, "PARTIAL_T1"
    return None, "PENDING"

def _journal_signal_records(path):
    """Collapse append-only review events without allowing a later stale/EOD row to erase a terminal outcome."""
    events = {}
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as h:
            for row in csv.DictReader(h):
                sid = (row.get("signal_id") or "").strip()
                if not sid:
                    continue
                events.setdefault(sid, []).append(row)
    except Exception as exc:
        return [], "Journal read error: " + str(exc)
    selected = []
    for sid, rows in events.items():
        rows.sort(key=lambda x: str(x.get("checked_at") or ""))
        latest = dict(rows[-1])
        # Preserve cumulative evidence flags across all review rows.
        for flag in ("entry_triggered", "t1_hit", "t2_hit", "sl_hit", "ambiguous_sequence"):
            latest[flag] = any(_journal_truth(x.get(flag)) for x in rows)
        # Prefer the strongest outcome evidence; later DATA STALE/EOD rows cannot erase it.
        ranked = []
        for row in rows:
            r, state = _journal_outcome_r(row)
            priority = {"RESOLVED": 6, "AMBIGUOUS": 5, "INVALIDATED": 4, "NO_ENTRY": 4,
                        "PARTIAL_T1": 3, "UNRESOLVED_CLOSE": 2, "PENDING": 1}.get(state, 0)
            # terminal evidence first, then timestamp among equivalent states
            ranked.append((priority, str(row.get("checked_at") or ""), row, r, state))
        best = max(ranked, key=lambda x: (x[0], x[1]))
        chosen = dict(latest)
        # Keep latest descriptive metadata, but outcome fields from strongest evidence.
        outcome_row = best[2]
        for field in ("verdict", "status", "realized_r", "fill_price", "entry", "sl", "t1", "t2",
                      "post_t1_policy", "entry_triggered", "t1_hit", "t2_hit", "sl_hit",
                      "ambiguous_sequence", "entry_trigger_time", "t1_hit_time", "t2_hit_time", "sl_hit_time"):
            if field in outcome_row and outcome_row.get(field) not in (None, ""):
                chosen[field] = outcome_row.get(field)
        chosen["_outcome_r"] = best[3]
        chosen["_outcome_state"] = best[4]
        chosen["_events"] = len(rows)
        chosen["_trade_time"] = (chosen.get("signal_date") or "") + " " + (chosen.get("signal_time") or "")
        selected.append(chosen)
    return selected, ""

def journal_analytics(path):
    """Outcome analytics from append-only events, preserving terminal evidence across later refresh rows."""
    result = {"signals": 0, "resolved": 0, "wins": 0, "losses": 0, "scratches": 0,
              "ambiguous": 0, "open_or_unknown": 0, "no_entry": 0, "unresolved_at_close": 0,
              "win_rate": None,
              "avg_win_r": None, "avg_loss_r": None, "expectancy_r": None,
              "profit_factor": None, "max_drawdown_r": None,
              "longest_win_streak": 0, "longest_loss_streak": 0,
              "grade_counts": {}, "notes": []}
    if not path.exists():
        result["notes"].append("Journal file not found")
        return result
    records, error = _journal_signal_records(path)
    if error:
        result["notes"].append(error)
        return result
    outcomes, chronological = [], []
    for row in records:
        result["signals"] += 1
        state = row.get("_outcome_state", "PENDING")
        outcome_r = row.get("_outcome_r")
        if state == "AMBIGUOUS":
            result["ambiguous"] += 1
        elif state == "NO_ENTRY":
            result["no_entry"] += 1
        elif state == "UNRESOLVED_CLOSE":
            result["unresolved_at_close"] += 1
        elif state in ("PENDING", "PARTIAL_T1", "INVALIDATED") or outcome_r is None:
            result["open_or_unknown"] += 1
        else:
            outcomes.append(float(outcome_r))
            chronological.append((row.get("_trade_time") or row.get("signal_time") or row.get("checked_at", ""), float(outcome_r)))
    wins=[x for x in outcomes if x>0]; losses=[x for x in outcomes if x<0]
    result["wins"],result["losses"]=len(wins),len(losses)
    result["scratches"]=len(outcomes)-len(wins)-len(losses)
    result["resolved"]=len(outcomes)
    if outcomes:
        result["win_rate"]=round(len(wins)/len(outcomes)*100,1)
        result["expectancy_r"]=round(sum(outcomes)/len(outcomes),3)
    if wins: result["avg_win_r"]=round(sum(wins)/len(wins),3)
    if losses: result["avg_loss_r"]=round(abs(sum(losses)/len(losses)),3)
    if losses: result["profit_factor"]=round(sum(wins)/abs(sum(losses)),3) if wins else 0.0
    chronological.sort(key=lambda x:x[0])
    equity=peak=max_dd=0.0; cw=cl=lw=ll=0
    for _,value in chronological:
        equity+=value; peak=max(peak,equity); max_dd=max(max_dd,peak-equity)
        if value>0: cw+=1; cl=0
        elif value<0: cl+=1; cw=0
        else: cw=cl=0
        lw,ll=max(lw,cw),max(ll,cl)
    result["max_drawdown_r"]=round(max_dd,3)
    result["longest_win_streak"],result["longest_loss_streak"]=lw,ll
    result["notes"].append("Outcomes are reconciled across all review events per signal; later stale/EOD rows cannot erase a confirmed terminal result.")
    result["notes"].append("T1 reached with T2 still pending is partial, not a completed win. Invalidated-before-entry is not counted as a trade outcome.")
    result["notes"].append("Drawdown and streaks are ordered by signal date/time. Ambiguous and unresolved records are excluded.")
    return result


def setup_history_analytics(path):
    """Historical outcomes grouped by symbol+direction; event rows reconciled per signal."""
    groups={}
    if not path.exists():
        return {"groups":[],"note":"Journal file not found."}
    records,error=_journal_signal_records(path)
    if error: return {"groups":[],"note":error}
    for row in records:
        key=(str(row.get("stock") or "UNKNOWN").strip().upper(),
             str(row.get("direction") or "UNKNOWN").strip().upper())
        g=groups.setdefault(key,{"count":0,"resolved":0,"wins":0,"losses":0,"scratch":0,
            "open":0,"partial_t1":0,"invalidated":0,"no_entry":0,"unresolved_close":0,"ambiguous":0,"t1":0,"t2":0,"sl":0,"rs":[]})
        g["count"]+=1
        g["t1"]+=_journal_truth(row.get("t1_hit"))
        g["t2"]+=_journal_truth(row.get("t2_hit"))
        g["sl"]+=_journal_truth(row.get("sl_hit"))
        state=row.get("_outcome_state","PENDING"); r=row.get("_outcome_r")
        if state=="AMBIGUOUS": g["ambiguous"]+=1
        elif state=="INVALIDATED": g["invalidated"]+=1
        elif state=="PARTIAL_T1": g["partial_t1"]+=1
        elif state=="NO_ENTRY": g["no_entry"]+=1
        elif state=="UNRESOLVED_CLOSE": g["unresolved_close"]+=1
        elif state=="RESOLVED" and r is not None:
            g["resolved"]+=1; g["rs"].append(float(r))
            if r>0:g["wins"]+=1
            elif r<0:g["losses"]+=1
            else:g["scratch"]+=1
        else:g["open"]+=1
    out=[]
    for (symbol,direction),g in sorted(groups.items(),key=lambda kv:(-kv[1]["count"],kv[0])):
        den=max(1,g["resolved"])
        g["win_pct"]=round(g["wins"]/den*100,1) if g["resolved"] else None
        g["loss_pct"]=round(g["losses"]/den*100,1) if g["resolved"] else None
        g["t1_pct"]=round(g["t1"]/max(1,g["count"])*100,1)
        g["t2_pct"]=round(g["t2"]/max(1,g["count"])*100,1)
        g["sl_pct"]=round(g["sl"]/max(1,g["count"])*100,1)
        g["expectancy_r"]=round(sum(g["rs"])/len(g["rs"]),3) if g["rs"] else None
        g.pop("rs",None); g["symbol"],g["direction"]=symbol,direction; out.append(g)
    return {"groups":out,"note":"Reconciled across all journal events per signal. T1-only with T2 pending is partial, invalidated-before-entry is not a trade, and ambiguous sequences are separate. Grouping remains symbol + direction proxy."}


def excursion_metrics(signal, report):
    fill = _num(report.get("fill_price")) or _num(signal.get("entry"))
    risk = abs(fill - _num(signal.get("sl"))) if fill and _num(signal.get("sl")) else 0
    mfe = max(0.0, _num(report.get("mfe"), 0.0) or 0.0)
    mae = max(0.0, _num(report.get("mae"), 0.0) or 0.0)
    return {"mfe_r": round(mfe / risk, 3) if risk else None,
            "mae_r": round(mae / risk, 3) if risk else None,
            "risk_per_share": round(risk, 4) if risk else None,
            "mfe_price": round(mfe, 4), "mae_price": round(mae, 4),
            "left_on_table_r": None,
            "note": "Left-on-table requires a confirmed exit price; use the journal's realized_r column."}


# ------------------------------------------------------------
# Professional FinTech UI Theme & Widgets
# ------------------------------------------------------------

THEME = {
    "bg": "#000000",
    "card": "#101010",
    "border": "#262626",
    "text": "#F8FAFC",
    "muted": "#929292",
    "green": "#00D68F",
    "green_dark": "#064E3B",
    "blue": "#00B98A",
    "blue_dark": "#064E3B",
    "red": "#FF4D5A",
    "red_dark": "#6B2028",
    "orange": "#FFB547",
    "purple": "#8B5CF6",
    "input": "#080808",
}


def rgba(h):
    return get_color_from_hex(h)


def grow_to_content(widget, base_height):
    """Keep the declared height, but grow when the children need more room."""
    def fit(*_):
        if all(child.size_hint_y is None for child in widget.children):
            widget.height = max(base_height, widget.minimum_height)
    widget.bind(minimum_height=fit)
    return widget


class RoundedPanel(BoxLayout):
    """Card with a preferred height that grows so its content never overlaps."""
    def __init__(self, bg=None, border=None, radius=12, **kw):
        super().__init__(**kw)
        self._r = radius
        with self.canvas.before:
            self._bg_color = Color(*rgba(bg or THEME["card"]))
            self._bg = RoundedRectangle(pos=self.pos, size=self.size, radius=[radius])
            self._line_color = Color(*rgba(border or THEME["border"]))
            self._line = Line(rounded_rectangle=[self.x, self.y, self.width, self.height, radius], width=1)
        self.bind(pos=self._sync, size=self._sync)
        if self.orientation == "vertical" and self.size_hint_y is None and "height" in kw:
            grow_to_content(self, kw["height"])

    def _sync(self, *_):
        self._bg.pos, self._bg.size = self.pos, self.size
        self._line.rounded_rectangle = [self.x, self.y, self.width, self.height, self._r]


class PolishedButton(Button):
    def __init__(self, accent, **kw):
        super().__init__(**kw)
        self.background_normal = self.background_down = ""
        self.background_color = (0, 0, 0, 0)
        r, g, b = rgba(accent)[:3]
        light = 0.299 * r + 0.587 * g + 0.114 * b > 0.5
        self.color = self.disabled_color = rgba("#04130D" if light else THEME["text"])
        self.font_size = "12sp"
        self.bold = True
        self.halign = "center"
        self.valign = "middle"
        self.size_hint_y = None
        self.height = dp(46)
        self.bind(size=self._fit_button_text)
        with self.canvas.before:
            self._fill = Color(*rgba(accent))
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(10)])
        self._base = tuple(self._fill.rgba)
        self.bind(pos=self._sync, size=self._sync, state=self._feedback, disabled=self._feedback)

    def _fit_button_text(self, *_):
        self.text_size = (max(dp(24), self.width - getattr(self, "pad_x", dp(14))),
                          max(dp(20), self.height - dp(8)))

    def _sync(self, *_):
        self._rect.pos, self._rect.size = self.pos, self.size

    def _feedback(self, *_):
        r, g, b, a = self._base
        k = 0.75 if self.state == "down" else 1.0
        self._fill.rgba = (r * k, g * k, b * k, a * (0.45 if self.disabled else 1.0))


class LeftLabel(Label):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.markup = True
        self.halign, self.valign = "left", "middle"
        self.color = rgba(THEME["text"])
        self._base_h = kw.get("height")
        self.bind(size=self._wrap, texture_size=self._grow)
        self._wrap()

    def _wrap(self, *_):
        # Recompute wrapping whenever the parent allocates a new width.
        self.text_size = (max(1, self.width - dp(2)), None) if self._base_h else self.size

    def _grow(self, *_):
        if self._base_h and self.height > 0:
            self.height = max(self._base_h, self.texture_size[1])


class AutoHeightLabel(Label):
    """Left-aligned markup label that grows to fit its text (V3.1: replaces the
    fixed-height activity log, which clipped long reports)."""

    def __init__(self, min_height=64, **kw):
        super().__init__(**kw)
        self.markup = True
        self.halign, self.valign = "left", "top"
        self.color = rgba(THEME["text"])
        self.size_hint_y = None
        self._min_h = dp(min_height)
        self.height = self._min_h
        self.bind(width=self._width_changed)
        self.bind(texture_size=self._fit)

    def _width_changed(self, widget, *_):
        widget.text_size = (max(1, widget.width), None)
        Clock.schedule_once(lambda _dt: self._fit(widget, widget.texture_size), 0)

    def _fit(self, _w, ts):
        # Render-integrity guard: height follows actual wrapped texture, not fixed estimates.
        try:
            measured = float(ts[1]) if ts and len(ts) > 1 else 0.0
        except Exception:
            measured = 0.0
        self.height = max(self._min_h, measured + dp(16))


def section_header(text, color):
    return LeftLabel(text=f"[b][color={color}]{text}[/color][/b]",
                     size_hint_y=None, height=dp(26), font_size="13sp")


class StatusBadge(Label):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.markup = True
        self.halign = self.valign = "center"
        self.font_size = "11sp"
        self.size_hint_y = None
        self.height = dp(26)
        self.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
        with self.canvas.before:
            self._c = Color(*rgba(THEME["blue_dark"]))
            self._rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[8])
        self.bind(pos=self._sync, size=self._sync)

    def _sync(self, *_):
        self._rect.pos, self._rect.size = self.pos, self.size

    def update(self, text, bg):
        self.text = f"[b][color={THEME['text']}]{text}[/color][/b]"
        self._c.rgba = rgba(bg)


class Tile(RoundedPanel):
    HEIGHT = 58

    def __init__(self, title, accent):
        super().__init__(orientation="vertical", spacing=dp(2), padding=[dp(8), dp(6)],
                         size_hint_y=None, height=dp(self.HEIGHT), bg="#0D131D", border=accent)
        self.accent = accent
        self.add_widget(LeftLabel(text=f"[color={THEME['muted']}][size=10sp]{title}[/size][/color]",
                                  size_hint_y=None, height=dp(18)))
        self.value = LeftLabel(text="-", size_hint_y=None, height=dp(24))
        self.add_widget(self.value)

    def update(self, value, color=None):
        self.value.text = f"[b][color={color or self.accent}][size=15sp]{value}[/size][/color][/b]"


class ResultTile(RoundedPanel):
    HEIGHT = 48

    def __init__(self, title, accent=None):
        super().__init__(orientation="horizontal", spacing=dp(5), padding=[dp(8), dp(5)],
                         size_hint_y=None, height=dp(self.HEIGHT), bg="#0D131D")
        self.add_widget(LeftLabel(text=f"[color={THEME['text']}][size=11sp]{title}[/size][/color]"))
        self.value = Label(text="—", markup=True, size_hint_x=None, width=dp(60),
                           halign="center", valign="middle", font_size="12sp")
        self.value.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
        self.add_widget(self.value)

    def update(self, state, color=None):
        if state is None or str(state).upper() in ("UNKNOWN", "—", "NONE"):
            self.value.text = f"[b][color={THEME['muted']}]—[/color][/b]"
            return
        truth = state is True or str(state).upper() in ("TRUE", "YES", "1", "HIT")
        text = "YES" if truth else "NO"
        self.value.text = f"[b][color={THEME['green'] if truth else THEME['red']}]{text}[/color][/b]"


class Banner(RoundedPanel):
    def __init__(self):
        super().__init__(orientation="horizontal", spacing=dp(8), padding=[dp(10), dp(8)],
                         size_hint_y=None, height=dp(50), bg="#111B2D", border=THEME["blue"], radius=12)
        self.label = LeftLabel(text="[b]READY FOR VALIDATION[/b]", font_size="13sp")
        self.badge = StatusBadge(size_hint_x=None, width=dp(105))
        self.badge.update("READY", THEME["blue_dark"])
        self.add_widget(self.label)
        self.add_widget(self.badge)

    def update(self, title, badge, bg, border, badge_bg):
        self.label.text = f"[b]{title}[/b]"
        self._bg_color.rgba = rgba(bg)
        self._line_color.rgba = rgba(border)
        self.badge.update(badge, badge_bg)


# ------------------------------------------------------------
# Application UI Architecture
# ------------------------------------------------------------


class DirectionPieChart(BoxLayout):
    """Responsive evidence bars built with a real layout container (fixes blank charts)."""
    def __init__(self, **kwargs):
        kwargs.setdefault("orientation", "vertical")
        kwargs.setdefault("spacing", dp(3))
        kwargs.setdefault("padding", dp(3))
        super().__init__(**kwargs)
        self.items = []
        self.center_title = "Waiting"
        self.subtitle = ""
        self.bind(size=self._redraw)

    def set_data(self, items, center_title, subtitle=""):
        self.items = [(str(n), max(0.0, float(v)), color) for n, v, color in items]
        self.center_title = str(center_title)
        self.subtitle = str(subtitle)
        self._redraw()

    def _redraw(self, *_):
        self.clear_widgets()
        if self.width < dp(70):
            return
        total = sum(v for _, v, _ in self.items)
        # Header is centered and kept separate from bars/legends.
        header = Label(text=self.center_title, color=rgba(THEME["text"]), font_size=dp(11),
                      size_hint=(1, None), height=dp(24), halign="center", valign="middle")
        header.text_size = (self.width-dp(8), dp(24))
        self.add_widget(header)
        if not self.items or total <= 0:
            msg = Label(text=self.subtitle or "Waiting for linked data", color=rgba("#929292"),
                       font_size=dp(10), size_hint=(1, None), height=dp(20))
            self.add_widget(msg)
            return
        row_h = dp(25)
        bar_h = dp(7)
        for name, value, color in self.items:
            pct = 100*value/total if total else 0
            row = BoxLayout(orientation="vertical", spacing=dp(2), size_hint=(1,None), height=row_h)
            lbl = Label(text=f"{name}: {value:g} ({pct:.0f}%)", color=rgba("#CBD5E1"),
                       font_size=dp(9), size_hint=(1,None), height=dp(12), halign="left", valign="middle")
            lbl.text_size=(self.width-dp(10), dp(12))
            row.add_widget(lbl)
            track = Widget(size_hint=(1,None), height=bar_h)
            with track.canvas:
                Color(*rgba("#273449")); RoundedRectangle(pos=track.pos, size=track.size, radius=[dp(4)])
                if pct > 0:
                    Color(*rgba(color)); RoundedRectangle(pos=track.pos, size=(max(dp(2), track.width*pct/100),track.height), radius=[dp(4)])
            track.bind(pos=lambda w, *_, pct=pct, color=color: self._draw_bar(w, pct, color), size=lambda w, *_, pct=pct, color=color: self._draw_bar(w, pct, color))
            row.add_widget(track)
            self.add_widget(row)
        if self.subtitle:
            sub = Label(text=self.subtitle, color=rgba("#929292"), font_size=dp(8),
                        size_hint=(1,None), height=dp(12), halign="center", valign="middle")
            sub.text_size=(self.width-dp(8), dp(12))
            self.add_widget(sub)
        heights = sum(child.height for child in self.children)
        self.height = (heights + self.spacing * max(0, len(self.children) - 1)
                       + self.padding[1] + self.padding[3])

    @staticmethod
    def _draw_bar(widget, pct, color):
        widget.canvas.clear()
        with widget.canvas:
            Color(*rgba("#273449")); RoundedRectangle(pos=widget.pos, size=widget.size, radius=[dp(4)])
            if pct > 0:
                Color(*rgba(color)); RoundedRectangle(pos=widget.pos, size=(max(dp(2), widget.width*pct/100), widget.height), radius=[dp(4)])


class SequenceMetricBar(BoxLayout):
    """A numeric, fixed-scale horizontal evidence bar; optionally split buyer/seller."""
    def __init__(self, title, mode="single", **kwargs):
        super().__init__(orientation="vertical", spacing=dp(2), size_hint_y=None, height=dp(34), **kwargs)
        self.title = title
        self.mode = mode
        self.value = None
        self.second = None
        self.caption = Label(text=title + ": —", color=rgba("#CBD5E1"), font_size=dp(9),
                             size_hint=(1, None), height=dp(13), halign="left", valign="middle")
        self.caption.bind(size=lambda w, *_: setattr(w, "text_size", w.size))
        self.add_widget(self.caption)
        self.track = Widget(size_hint=(1, None), height=dp(9))
        self.track.bind(pos=self._draw, size=self._draw)
        self.add_widget(self.track)

    def set_value(self, value, second=None, suffix=""):
        self.value, self.second = value, second
        if self.mode == "split":
            if value is None or second is None:
                self.caption.text = self.title + ": —"
            else:
                self.caption.text = "%s: BUYERS %.1f%%  |  SELLERS %.1f%%" % (self.title, value, second)
        else:
            self.caption.text = "%s: %s%s" % (self.title, "—" if value is None else ("%.1f" % value), suffix)
        self._draw()

    def _draw(self, *_):
        w = self.track
        w.canvas.clear()
        with w.canvas:
            Color(*rgba("#263244")); RoundedRectangle(pos=w.pos, size=w.size, radius=[dp(5)])
            if self.mode == "split" and self.value is not None and self.second is not None:
                total = max(0.0, float(self.value)) + max(0.0, float(self.second))
                if total > 0:
                    bw = w.width * max(0.0, float(self.value)) / total
                    Color(*rgba("#16A675")); RoundedRectangle(pos=w.pos, size=(bw, w.height), radius=[dp(5)])
                    Color(*rgba("#E05252")); RoundedRectangle(pos=(w.x+bw, w.y), size=(max(0,w.width-bw),w.height), radius=[dp(5)])
            elif self.value is not None:
                pct = max(0.0, min(100.0, float(self.value)))
                col = "#3985FF" if pct >= 60 else ("#D99A2B" if pct >= 40 else "#E05252")
                Color(*rgba(col)); RoundedRectangle(pos=w.pos, size=(max(dp(2), w.width*pct/100.0), w.height), radius=[dp(5)])


class SequenceHorizonCard(RoundedPanel):
    """Compact visual card for one 3/5/10-candle horizon."""
    def __init__(self, horizon, **kwargs):
        super().__init__(orientation="vertical", spacing=dp(4), padding=dp(7),
                         size_hint_y=None, height=dp(188), bg="#0F1724", border="#29364A", **kwargs)
        self.horizon = str(horizon)
        self.heading = Label(text=self.horizon + "-CANDLE | WAITING FOR DATA", color=rgba("#A78BFA"),
                             bold=True, font_size=dp(11), size_hint=(1,None), height=dp(18),
                             halign="left", valign="middle")
        self.heading.bind(size=lambda w, *_: setattr(w,"text_size",w.size))
        self.add_widget(self.heading)
        self.score_bar = SequenceMetricBar("Behaviour evidence score")
        self.pressure_bar = SequenceMetricBar("Buyer / seller pressure", mode="split")
        self.volume_bar = SequenceMetricBar("Relative volume", mode="single")
        self.efficiency_bar = SequenceMetricBar("Directional efficiency", mode="single")
        for bar in (self.score_bar, self.pressure_bar, self.volume_bar, self.efficiency_bar):
            self.add_widget(bar)

    def set_item(self, item):
        if not item or not item.get("available"):
            reason = (item or {}).get("reason", "WAITING FOR 1-MINUTE CANDLES")
            self.heading.text = "%s-CANDLE | %s" % (self.horizon, str(reason).replace("_", " "))
            for bar in (self.score_bar, self.pressure_bar, self.volume_bar, self.efficiency_bar):
                bar.set_value(None, None) if bar.mode == "split" else bar.set_value(None)
            return
        behaviour = str(item.get("behaviour", "UNKNOWN")).replace("_", " ")
        self.heading.text = "%s-CANDLE | %s" % (self.horizon, behaviour)
        self.score_bar.set_value(item.get("score"), suffix=" / 100")
        self.pressure_bar.set_value(item.get("buyer_pressure"), item.get("seller_pressure"))
        vr = item.get("last_volume_ratio")
        # Display volume against a fixed 2.0x scale; the numeric label retains the true ratio.
        self.volume_bar.set_value(None if vr is None else min(100.0, max(0.0, float(vr)/2.0*100.0)))
        if vr is not None:
            self.volume_bar.caption.text = "Relative volume: %.3fx  (bar scale: 0–2.0x)" % float(vr)
        eff = item.get("directional_efficiency")
        self.efficiency_bar.set_value(None if eff is None else max(0.0,min(1.0,float(eff)))*100.0,
                                      suffix=("%% (%.3f)" % float(eff)) if eff is not None else "")


class FullSessionPatternCard(RoundedPanel):
    """Compact, responsive full-session structure card with separate late-state evidence."""
    def __init__(self, **kwargs):
        super().__init__(orientation="vertical", spacing=dp(5), padding=dp(8),
                         size_hint_y=None, bg="#101010", border="#262626", **kwargs)
        self.bind(minimum_height=self.setter("height"))
        self.add_widget(section_header("FULL SESSION PRICE-ACTION PATTERN", THEME["orange"]))
        self.pattern_label=AutoHeightLabel(min_height=dp(36), text="Waiting for sufficient completed 1-minute candles.",
            font_size="12sp", color=rgba("#F8FAFC"), bold=True)
        self.add_widget(self.pattern_label)
        self.phase_label=AutoHeightLabel(min_height=dp(30), text="Session phases will appear after evidence capture.",
            font_size="11sp", color=rgba("#CBD5E1"))
        self.add_widget(self.phase_label)
        self.chart = SignalCandlestickChart(size_hint_y=None, height=dp(168))
        self.add_widget(self.chart)
        self.live_label=LeftLabel(text="[b]LATEST PHASE:[/b] WAITING FOR DATA", size_hint_y=None,
            height=dp(22), font_size="11sp")
        self.add_widget(self.live_label)
        bars=GridLayout(cols=1, spacing=dp(7), size_hint_y=None, height=dp(157))
        self.drawdown_bar=SequenceMetricBar("Peak-to-trough sell-off")
        self.recovery_bar=SequenceMetricBar("Recovery progress")
        self.close_bar=SequenceMetricBar("Close location in session range")
        self.late_bar=SequenceMetricBar("Late-session range share")
        for bar in (self.drawdown_bar,self.recovery_bar,self.close_bar,self.late_bar):
            bars.add_widget(bar)
        self.add_widget(bars)
        self.metrics_label=AutoHeightLabel(min_height=dp(34),
            text="O/H/L/C and session evidence will appear here.", font_size="11sp", color=rgba("#929292"))
        self.add_widget(self.metrics_label)

    def set_item(self, item):
        if not item or not item.get("available"):
            self.pattern_label.text="[color=#FBBF24]%s[/color]" % escape_markup((item or {}).get("pattern","INSUFFICIENT SESSION DATA"))
            self.phase_label.text=escape_markup((item or {}).get("reason","Waiting for completed session candles."))
            self.live_label.text="[b]LATEST PHASE:[/b] WAITING FOR DATA"
            self.chart.update_chart([], {}, {})
            for bar in (self.drawdown_bar,self.recovery_bar,self.close_bar,self.late_bar): bar.set_value(None)
            self.metrics_label.text="Session metrics unavailable until valid OHLCV evidence is captured."
            return
        pattern=str(item.get("pattern","UNKNOWN")).replace("→", " > ")
        self.pattern_label.text="[b][color=#F59E0B]%s[/color][/b]" % escape_markup(pattern)
        self.phase_label.text=escape_markup(str(item.get("phases","—")).replace("→", " > "))
        # Preserve the entire session by aggregating it into <=60 OHLC buckets for legibility.
        source = list(item.get("chart_rows") or [])
        if source:
            bucket_count = min(60, len(source))
            plotted = []
            for bi in range(bucket_count):
                a = bi * len(source) // bucket_count
                b = max(a + 1, (bi + 1) * len(source) // bucket_count)
                chunk = source[a:b]
                plotted.append({"open": chunk[0]["open"], "high": max(x["high"] for x in chunk),
                    "low": min(x["low"] for x in chunk), "close": chunk[-1]["close"],
                    "volume": sum(x.get("volume", 0) or 0 for x in chunk),
                    "timestamp": chunk[0].get("timestamp", "")})
            self.chart.update_chart(plotted, {}, {})
        else:
            self.chart.update_chart([], {}, {})
        self.live_label.text="[b]LATEST PHASE:[/b] [color=#60A5FA]%s[/color]  |  [b]BIAS:[/b] %s" % (
            escape_markup(str(item.get("live_state","UNKNOWN"))), escape_markup(str(item.get("bias","UNKNOWN"))))
        self.drawdown_bar.set_value(min(100.0,max(0.0,float(item.get("selloff_pct",0) or 0)/5.0*100.0)))
        self.drawdown_bar.caption.text="Peak-to-trough sell-off: %s%% (0–5%% scale)" % item.get("selloff_pct","—")
        self.recovery_bar.set_value(min(100.0,max(0.0,float(item.get("recovery_ratio",0) or 0)/2.0*100.0)))
        self.recovery_bar.caption.text="Recovery progress: %sx (0–2.0x scale)" % item.get("recovery_ratio","—")
        self.close_bar.set_value(item.get("close_location_pct"),suffix="%")
        self.late_bar.set_value(item.get("late_range_pct"),suffix="%")
        self.metrics_label.text=("O/H/L/C: %s / %s / %s / %s   |   Net: %s%%   |   Evidence: %s/100   |   Date: %s   |   Bars: %s" % (
            item.get("open","—"),item.get("high","—"),item.get("low","—"),item.get("close","—"),
            item.get("net_return_pct","—"),item.get("evidence_score","—"),item.get("session_date","—"),item.get("count",0)))


class SignalCandlestickChart(Widget):
    """Compact 5-minute OHLC + volume chart with signal levels and time labels."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.candles = []
        self.signal = {}
        self.report = {}
        self._labels = []
        self.bind(size=self._redraw, pos=self._redraw)

    def update_chart(self, candles, signal, report):
        self.candles = list(candles or [])[-60:]
        self.signal = dict(signal or {})
        self.report = dict(report or {})
        self._redraw()

    def _clear_labels(self):
        for child in list(self.children):
            self.remove_widget(child)
        self._labels = []

    def _add_label(self, text, x, y, w, h, color="#929292", size=9):
        lab = Label(text=str(text), color=rgba(color), font_size=dp(size),
                  size_hint=(None, None), size=(w, h),
                  halign="center", valign="middle")
        lab.text_size = lab.size
        lab.pos = (x, y)
        self.add_widget(lab)
        self._labels.append(lab)

    def _redraw(self, *_):
        self.canvas.clear(); self._clear_labels()
        if not self.candles or self.width < dp(80) or self.height < dp(100):
            with self.canvas:
                Color(*rgba("#101010")); RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(8)])
            self._add_label("CHART DATA UNAVAILABLE", self.x, self.y + self.height/2-dp(10), self.width, dp(20), "#F59E0B", 11)
            return
        rows = []
        for c in self.candles:
            try:
                o, h, l, cl = (float(c[k]) for k in ("open", "high", "low", "close"))
                if min(o, h, l, cl) <= 0 or h < max(o, cl, l) or l > min(o, cl): continue
                rows.append((c, o, h, l, cl, max(0, float(c.get("volume", 0) or 0))))
            except Exception: pass
        if not rows:
            self._add_label("INVALID CANDLE DATA", self.x, self.y+self.height/2-dp(10), self.width, dp(20), "#F59E0B", 11); return
        left, right, bottom, top = dp(46), dp(88), dp(42), dp(24)
        plot_x = self.x+left; plot_w = max(dp(20), self.width-left-right)
        label_x = plot_x+plot_w+dp(4)
        label_w = max(dp(46), right-dp(8))
        plot_y = self.y+bottom; plot_h = max(dp(50), self.height-bottom-top)
        vol_h = plot_h*0.24; price_h = plot_h-vol_h-dp(10)
        lo = min(r[3] for r in rows); hi = max(r[2] for r in rows)
        levels = []
        sig = self.signal
        for key, label, col in (("entry", "ENTRY", "#60A5FA"), ("sl", "SL", "#EF4444"), ("t1", "T1", "#22C55E"), ("t2", "T2", "#34D399")):
            v = sig.get(key)
            try: v = float(v)
            except Exception: continue
            if lo <= v <= hi: levels.append((label, v, col))
        try:
            fillv = float(self.report.get("fill_price"))
            if fillv > 0 and self.report.get("entry_triggered"): levels.append(("FILL", fillv, "#A78BFA"))
        except Exception: pass
        try:
            cmpv = float(self.report.get("cmp"))
            if cmpv > 0: levels.append(("CMP", cmpv, "#F59E0B"))
        except Exception: pass
        if levels:
            lo = min(lo, min(v for _, v, _ in levels)); hi = max(hi, max(v for _, v, _ in levels))
        span = max(hi-lo, 0.00001); lo -= span*0.06; hi += span*0.06; span = hi-lo
        xstep = plot_w/max(1, len(rows)); candle_w = max(dp(2.0), min(dp(6.5), xstep*0.72))
        vmax = max((r[5] for r in rows), default=1) or 1
        def py(v): return plot_y+vol_h+dp(8)+(v-lo)/span*price_h
        with self.canvas:
            Color(*rgba("#101010")); RoundedRectangle(pos=self.pos, size=self.size, radius=[dp(8)])
            Color(*rgba("#263244")); Line(points=[plot_x, plot_y+vol_h+dp(8), plot_x+plot_w, plot_y+vol_h+dp(8)], width=1)
            for tick in range(5):
                v = lo+span*tick/4; yy = py(v)
                Color(*rgba("#263244")); Line(points=[plot_x, yy, plot_x+plot_w, yy], width=0.6)
                self._add_label(f"{v:.2f}", self.x, yy-dp(7), left-dp(4), dp(14), "#9CA3AF", 8)
            for i, (c, o, h, l, cl, vol) in enumerate(rows):
                cx = plot_x+xstep*(i+0.5); bullish = cl >= o; col = "#00D68F" if bullish else "#F87171"
                Color(*rgba(col)); Line(points=[cx, py(l), cx, py(h)], width=1.1)
                y1, y2 = py(o), py(cl); Rectangle(pos=(cx-candle_w/2, min(y1, y2)), size=(candle_w, max(dp(1.5), abs(y2-y1))))
                vh = vol/ vmax*vol_h; Rectangle(pos=(cx-candle_w/2, plot_y), size=(candle_w, max(dp(1), vh)))
            # Draw clear right-side price tags. Stagger nearby labels so ENTRY/T1/T2
            # don't collide when levels are tightly clustered.
            ordered_levels = sorted(levels, key=lambda item: py(item[1]))
            tag_positions = []
            floor_y = self.y+bottom
            for _, v, _ in ordered_levels:
                tag_y = max(floor_y, py(v)-dp(7))
                tag_positions.append(tag_y)
                floor_y = tag_y+dp(15)
            ceiling_y = self.y+self.height-top-dp(15)
            for i in range(len(tag_positions)-1, -1, -1):
                tag_positions[i] = min(tag_positions[i], ceiling_y)
                ceiling_y = tag_positions[i]-dp(15)
            for (label, v, col), tag_y in zip(ordered_levels, tag_positions):
                yy = py(v); Color(*rgba(col)); Line(points=[plot_x, yy, plot_x+plot_w, yy], width=1.0, dash_length=dp(4), dash_offset=dp(3))
                self._add_label(f"{label} {v:.2f}", label_x, tag_y, label_w, dp(14), col, 7)
            # Signal-time marker: V3.1 compares real datetimes (the old string slice
            # never matched). Marks the latest visible candle at/before signal time.
            try:
                hh, mm = str(sig.get("signal_time", ""))[:5].split(":")
                target = int(hh) * 60 + int(mm)
                idxs = [i for i, r in enumerate(rows)
                        if isinstance(r[0].get("dt"), datetime)
                        and r[0]["dt"].hour * 60 + r[0]["dt"].minute <= target]
                if idxs:
                    xx = plot_x+xstep*(idxs[-1]+0.5); Color(*rgba("#F59E0B"))
                    Line(points=[xx, plot_y+vol_h+dp(8), xx, plot_y+vol_h+dp(8)+price_h], width=1, dash_length=dp(3))
            except Exception: pass
        self._add_label("PRICE", plot_x, self.y+self.height-dp(16), dp(42), dp(14), "#64748B", 7)
        self._add_label("VOL", plot_x, plot_y-dp(1), dp(30), dp(14), "#64748B", 7)
        if rows:
            for idx in sorted(set([0, len(rows)//2, len(rows)-1])):
                ts = rows[idx][0].get("dt") or rows[idx][0].get("timestamp") or rows[idx][0].get("time") or ""
                txt = str(ts)[11:16] if len(str(ts)) > 10 else str(ts)[:5]
                xx = plot_x+xstep*(idx+0.5)
                self._add_label(txt, xx-dp(28), self.y+dp(3), dp(56), dp(15), "#9CA3AF", 8)


# =============================================================
# FIREBASE AUTH + FIRESTORE REST CLIENT (Firebase Auth tokens are kept in memory)
# =============================================================
class FirebaseCloud:
    def __init__(self, api_key, project_id):
        self.api_key = (api_key or "").strip()
        self.project_id = (project_id or "").strip()
        self.id_token = self.refresh_token = self.uid = self.email = ""
        self.expires_at = 0.0
        self.session_persistence_error = ""

    @property
    def is_authenticated(self):
        return bool(self.id_token and self.refresh_token and self.uid)

    def _require_config(self):
        if not self.api_key or not self.project_id:
            raise RuntimeError("Firebase configuration is missing. Check source configuration or encrypted vault.")

    def _save_session(self):
        if not self.refresh_token or not self.uid:
            return
        try:
            data = json.dumps({
                "refresh_token": self.refresh_token,
                "uid": self.uid,
                "email": self.email
            }).encode("utf-8")
            android = _is_android_runtime()
            cipher = (
                _AndroidKeystoreAESGCM("SignalDoctorPro.FirebaseSession.V2")
                if android else _vault_key()
            )
            nonce = os.urandom(12)
            encrypted = cipher.encrypt(
                nonce, data, b"SignalDoctorProFirebaseSessionV1"
            )
            prefix = b"SDFS2" if android else b"SDFS1"
            atomic_write(AUTH_SESSION_FILE, prefix + nonce + encrypted)
            try:
                os.chmod(AUTH_SESSION_FILE, 0o600)
            except Exception:
                pass
            self.session_persistence_error = ""
        except Exception as exc:
            # Never store refresh tokens in plaintext. Allow the current Firebase
            # login to continue, but disclose that auto-login after restart is unavailable.
            self.session_persistence_error = str(exc)
            # Preserve any previously saved encrypted session on write failure.
            # Never delete the old session merely because a new save failed.

    def _clear_saved_session(self):
        try: AUTH_SESSION_FILE.unlink(missing_ok=True)
        except Exception: pass

    def restore_session(self):
        self._require_config()
        if not AUTH_SESSION_FILE.exists():
            return False
        try:
            raw = AUTH_SESSION_FILE.read_bytes()
            android = _is_android_runtime()

            if android and raw.startswith(b"SDFS1"):
                self.session_persistence_error = (
                    "Legacy Firebase session preserved. Please login again."
                )
                return False

            if not android and raw.startswith(b"SDFS2"):
                self.session_persistence_error = (
                    "Android Keystore session cannot be restored on desktop."
                )
                return False

            expected = b"SDFS2" if android else b"SDFS1"
            if not raw.startswith(expected) or len(raw) < 34:
                raise ValueError("Invalid saved session")

            cipher = (
                _AndroidKeystoreAESGCM("SignalDoctorPro.FirebaseSession.V2")
                if android else _vault_key()
            )
            plain = cipher.decrypt(
                raw[5:17], raw[17:],
                b"SignalDoctorProFirebaseSessionV1"
            )
            saved = json.loads(plain.decode("utf-8"))
            self.refresh_token = str(saved.get("refresh_token", ""))
            self.uid = str(saved.get("uid", ""))
            self.email = str(saved.get("email", ""))
            if not self.refresh_token or not self.uid:
                raise ValueError("Incomplete saved session")
        except Exception as exc:
            # Preserve the encrypted file for recovery/diagnostics.
            # Clear only in-memory credentials; do not call logout() here.
            self.id_token = ""
            self.refresh_token = ""
            self.uid = ""
            self.email = ""
            self.expires_at = 0.0
            self.session_persistence_error = (
                "Saved Firebase session could not be decrypted or validated: "
                + str(exc)
                + ". Existing encrypted session file was preserved."
            )
            return False
        # Keep the encrypted refresh token if the device is offline. A transient
        # network error must not silently sign the user out or destroy the session.
        try:
            self.refresh_session()
        except Exception as exc:
            message = str(exc).upper()
            if "INVALID_REFRESH_TOKEN" in message or "TOKEN_EXPIRED" in message or "USER_NOT_FOUND" in message:
                self.logout()
                return False
            raise
        return self.is_authenticated

    def refresh_session(self):
        self._require_config()
        if not self.refresh_token:
            raise RuntimeError("No saved Firebase session. Please login.")
        url = f"https://securetoken.googleapis.com/v1/token?key={quote(self.api_key, safe='')}"
        r = requests.post(url, data={"grant_type":"refresh_token", "refresh_token":self.refresh_token}, timeout=20)
        data = r.json() if r.content else {}
        if not r.ok:
            raise RuntimeError("Firebase session expired/revoked: " + str(data.get("error", {}).get("message", f"HTTP {r.status_code}")))
        self.id_token = data.get("id_token", "")
        self.refresh_token = data.get("refresh_token", self.refresh_token)
        self.uid = data.get("user_id", self.uid)
        self.expires_at = _time.time() + max(60, int(data.get("expires_in", "3600")) - 60)
        if not self.id_token or not self.uid:
            raise RuntimeError("Firebase did not return a valid refreshed session.")
        self._save_session()
        return True

    def ensure_session(self):
        if not self.is_authenticated:
            raise RuntimeError("Please login to Firebase first.")
        if self.expires_at and _time.time() >= self.expires_at:
            self.refresh_session()

    def _auth_request(self, endpoint, payload):
        self._require_config()
        url = f"https://identitytoolkit.googleapis.com/v1/{endpoint}?key={quote(self.api_key, safe='')}"
        r = requests.post(url, json=payload, timeout=20)
        data = r.json() if r.content else {}
        if not r.ok:
            msg = data.get("error", {}).get("message", f"HTTP {r.status_code}")
            raise RuntimeError(str(msg).replace("EMAIL_EXISTS", "Email already registered").replace("INVALID_PASSWORD", "Invalid email/password").replace("INVALID_LOGIN_CREDENTIALS", "Invalid email/password"))
        self.id_token = data.get("idToken", "")
        self.refresh_token = data.get("refreshToken", "")
        self.uid = data.get("localId", "")
        self.email = data.get("email", self.email)
        self.expires_at = _time.time() + max(60, int(data.get("expiresIn", "3600")) - 60)
        if self.id_token and self.refresh_token and self.uid:
            self._save_session()
        return data

    def signup(self, email, password):
        return self._auth_request("accounts:signUp", {"email":email, "password":password, "returnSecureToken":True})

    def login(self, email, password):
        return self._auth_request("accounts:signInWithPassword", {"email":email, "password":password, "returnSecureToken":True})

    def reset_password(self, email):
        self._require_config()
        url = f"https://identitytoolkit.googleapis.com/v1/accounts:sendOobCode?key={quote(self.api_key, safe='')}"
        r = requests.post(url, json={"requestType":"PASSWORD_RESET", "email":email}, timeout=20)
        data = r.json() if r.content else {}
        if not r.ok: raise RuntimeError(data.get("error", {}).get("message", f"HTTP {r.status_code}"))
        return True

    def logout(self):
        self.id_token = self.refresh_token = self.uid = self.email = ""
        self.expires_at = 0.0
        self._clear_saved_session()

    def cloud_backup(self, signals, settings):
        self.ensure_session(); self._require_config()
        doc_path = f"users/{self.uid}/privateData/latest"
        url = f"https://firestore.googleapis.com/v1/projects/{quote(self.project_id, safe='')}/databases/(default)/documents/{doc_path}?updateMask.fieldPaths=payload"
        account_payload = {
            "owner_uid": self.uid,
            "signals": signals,
            "settings": {
                "risk_per_trade": settings.get("risk_per_trade", 0),
                "post_t1_policy": settings.get("post_t1_policy", "BREAKEVEN")
            }
        }
        payload = {"fields":{"payload":{"stringValue":json.dumps(account_payload,ensure_ascii=False)}}}
        r = requests.patch(url, headers={"Authorization":f"Bearer {self.id_token}","Content-Type":"application/json"}, json=payload, timeout=25)
        data = r.json() if r.content else {}
        if not r.ok: raise RuntimeError(data.get("error",{}).get("message",f"Firestore HTTP {r.status_code}"))
        return True

    def cloud_restore(self):
        self.ensure_session(); self._require_config()
        url = f"https://firestore.googleapis.com/v1/projects/{quote(self.project_id, safe='')}/databases/(default)/documents/users/{self.uid}/privateData/latest"
        r = requests.get(url, headers={"Authorization":f"Bearer {self.id_token}"}, timeout=25)
        data = r.json() if r.content else {}
        if r.status_code == 404: raise RuntimeError("No cloud backup found for this account yet.")
        if not r.ok: raise RuntimeError(data.get("error",{}).get("message",f"Firestore HTTP {r.status_code}"))
        restored = json.loads(data.get("fields",{}).get("payload",{}).get("stringValue","{}"))
        if not isinstance(restored, dict):
            raise RuntimeError("Cloud backup format is invalid.")
        owner_uid = str(restored.get("owner_uid") or "")
        if owner_uid and owner_uid != self.uid:
            raise RuntimeError("Account ownership mismatch. Restore blocked to protect private data.")
        return restored

    def admin_overview(self, endpoint=""):
        self.ensure_session()
        url = (endpoint or ADMIN_OVERVIEW_URL).strip()
        if not url.startswith("https://"): raise RuntimeError("Admin backend URL is not configured. Set ADMIN_OVERVIEW_URL in the testing build.")
        r = requests.post(url, headers={"Authorization":f"Bearer {self.id_token}","Content-Type":"application/json"}, json={}, timeout=20)
        data = r.json() if r.content else {}
        if not r.ok or not data.get("ok"): raise RuntimeError(data.get("error",f"Admin authorization failed (HTTP {r.status_code})"))
        if data.get("role") != "owner": raise RuntimeError("Owner role required")
        return data



def _load_candle_evidence():
    try:
        data = json.loads(CANDLE_TRACK_FILE.read_text(encoding="utf-8")) if CANDLE_TRACK_FILE.exists() else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _save_candle_evidence(data):
    tmp = CANDLE_TRACK_FILE.with_suffix(CANDLE_TRACK_FILE.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, CANDLE_TRACK_FILE)

def _load_json_map(path):
    try:
        value=json.loads(Path(path).read_text(encoding="utf-8")) if Path(path).exists() else {}
        return value if isinstance(value,dict) else {}
    except Exception:
        return {}

def _save_json_map(path, value):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix(path.suffix+".tmp")
    tmp.write_text(json.dumps(value,ensure_ascii=False,default=str),encoding="utf-8")
    os.replace(tmp,path)

def _sequence_window_features(candles, window):
    """Causal OHLCV features from the last N completed candles only."""
    rows=list(candles or [])[-int(window):]
    if len(rows)<int(window):
        return {"available":False,"window":int(window),"count":len(rows),"reason":"NEED_%d_COMPLETED_CANDLES"%int(window)}
    parsed=[]
    for x in rows:
        try:
            o,h,l,c,v=(float(x[k]) for k in ("open","high","low","close","volume"))
            if min(o,h,l,c)<=0 or h<max(o,l,c) or l>min(o,c) or v<0: raise ValueError()
            parsed.append((o,h,l,c,v))
        except Exception:
            return {"available":False,"window":int(window),"count":len(rows),"reason":"INVALID_OHLCV"}
    bull=bear=0; bodies=[]; upper=[]; lower=[]; ranges=[]; volumes=[]; closes=[]
    buy_pressure=sell_pressure=0.0
    for o,h,l,c,v in parsed:
        r=max(h-l,1e-12); b=abs(c-o)/r; up=max(0,h-max(o,c))/r; lo=max(0,min(o,c)-l)/r
        bodies.append(b); upper.append(up); lower.append(lo); ranges.append(r); volumes.append(v); closes.append(c)
        if c>o: bull+=1
        elif c<o: bear+=1
        # Close-location weighted range, volume weighted but capped against outliers.
        vol_weight=min(3.0, v/(sum(volumes[:-1])/len(volumes[:-1]))) if len(volumes)>1 and sum(volumes[:-1])>0 else 1.0
        pressure=((c-l)/r-0.5)*2.0*vol_weight
        buy_pressure+=max(0.0,pressure); sell_pressure+=max(0.0,-pressure)
    first=parsed[0][0]; last=parsed[-1][3]
    net_pct=(last-first)/first*100.0 if first else 0.0
    path=sum(abs(closes[i]-closes[i-1]) for i in range(1,len(closes)))
    efficiency=abs(last-closes[0])/path if path>0 else 0.0
    avg_range=sum(ranges)/len(ranges); first_half=sum(ranges[:max(1,len(ranges)//2)])/max(1,len(ranges)//2)
    second=ranges[len(ranges)//2:]; second_half=sum(second)/len(second) if second else first_half
    compression=(second_half/first_half) if first_half>0 else None
    vol_avg=sum(volumes[:-1])/max(1,len(volumes)-1)
    volume_ratio=volumes[-1]/vol_avg if vol_avg>0 else None
    # Directional score is an evidence ranking, not a win probability.
    directional=max(-1.0,min(1.0,net_pct/max(0.05,avg_range/first*100*len(rows))))
    body_strength=sum(bodies)/len(bodies)
    buy_share=buy_pressure/(buy_pressure+sell_pressure) if buy_pressure+sell_pressure>0 else 0.5
    raw=50+35*directional+15*(buy_share-0.5)*2
    score=max(0.0,min(100.0,raw))
    label="BULLISH_PRESSURE" if score>=65 else "BEARISH_PRESSURE" if score<=35 else "BALANCED_OR_CONSOLIDATING"
    if compression is not None and compression<0.70 and abs(net_pct)<max(0.08,avg_range/first*100): label="VOLATILITY_COMPRESSION"
    if compression is not None and compression>1.35: label="VOLATILITY_EXPANSION_"+label
    return {"available":True,"window":int(window),"count":len(rows),"bull_candles":bull,"bear_candles":bear,
        "buyer_pressure":round(buy_share*100,1),"seller_pressure":round((1-buy_share)*100,1),
        "avg_body_ratio":round(body_strength*100,1),"avg_upper_wick":round(sum(upper)/len(upper)*100,1),
        "avg_lower_wick":round(sum(lower)/len(lower)*100,1),"net_return_pct":round(net_pct,4),
        "directional_efficiency":round(efficiency,3),"last_volume_ratio":round(volume_ratio,3) if volume_ratio is not None else None,
        "range_compression_ratio":round(compression,3) if compression is not None else None,
        "score":round(score,1),"behaviour":label,"is_probability":False,
        "features":{"bull_count":bull,"bear_count":bear,"buyer_pressure":round(buy_share*100,3),
            "seller_pressure":round((1-buy_share)*100,3),"avg_body_ratio":round(body_strength*100,3),
            "avg_upper_wick":round(sum(upper)/len(upper)*100,3),"avg_lower_wick":round(sum(lower)/len(lower)*100,3),
            "net_return_pct":round(net_pct,5),"directional_efficiency":round(efficiency,5),
            "last_volume_ratio":round(volume_ratio,5) if volume_ratio is not None else None,
            "range_compression_ratio":round(compression,5) if compression is not None else None}}

def build_candle_behaviour_intelligence(candles, direction="UNKNOWN"):
    """Build independent 3/5/10 completed-candle analytics plus a transparent fusion summary."""
    side=str(direction or "UNKNOWN").upper()
    side_sign=1.0 if side=="LONG" else -1.0 if side=="SHORT" else 0.0
    engines={str(n):_sequence_window_features(candles,n) for n in (3,5,10)}
    for item in engines.values():
        if item.get("available"):
            item.setdefault("features",{})["trade_side_sign"]=side_sign
    valid=[v for v in engines.values() if v.get("available")]
    if not valid:
        return {"engines":engines,"unified":{"state":"INSUFFICIENT_EVIDENCE","reason":"At least 10 completed candles are required for all horizons."}}
    scores=[v["score"] for v in valid]
    spread=max(scores)-min(scores) if len(scores)>1 else 0
    avg=sum(scores)/len(scores)
    state="BULLISH_ALIGNMENT" if avg>=62 and spread<25 else "BEARISH_ALIGNMENT" if avg<=38 and spread<25 else "HORIZON_CONFLICT" if spread>=25 else "MIXED_OR_NEUTRAL"
    return {"engines":engines,"unified":{"state":state,"average_evidence_score":round(avg,1),"score_spread":round(spread,1),
        "available_horizons":len(valid),"decision_role":"RESEARCH_EVIDENCE_ONLY_NOT_A_TRADE_INSTRUCTION"}}

def _adaptive_outcome_snapshot(signal, evidence_rows, report=None, excursion_rows=None):
    """Summarize adaptive lifecycle using 1m excursions and validator lifecycle flags."""
    report=report or {}; direction=str(signal.get("direction") or "").upper()
    entry=safe_float(signal.get("entry"),None); sl=safe_float(signal.get("sl"),None)
    lifecycle_rows=list(evidence_rows or [])
    entry_rows=[r for r in lifecycle_rows if r.get("entry_triggered")]
    if not entry_rows and not report.get("entry_triggered"):
        return {"state":"WAITING_FOR_ENTRY","mfe_r":None,"mae_r":None,"realised_r":None}
    first_entry=entry_rows[0] if entry_rows else {}
    fill=safe_float(first_entry.get("fill_price"),safe_float(report.get("fill_price"),entry))
    if direction not in ("LONG","SHORT") or fill is None or sl is None or fill==sl:
        return {"state":"OUTCOME_NOT_AVAILABLE","mfe_r":None,"mae_r":None,"realised_r":None}
    risk=abs(fill-sl); rows=list(excursion_rows or lifecycle_rows)
    entry_ts=str(first_entry.get("entry_trigger_time") or first_entry.get("timestamp") or report.get("entry_trigger_time") or "")
    try:
        entry_dt=parse_iso_timestamp(entry_ts)
        entry_dt=entry_dt.replace(tzinfo=IST) if entry_dt.tzinfo is None else entry_dt.astimezone(IST)
    except Exception:
        entry_dt=None
    after=[]
    for row in rows:
        try:
            row_dt=parse_iso_timestamp(row.get("timestamp") or row.get("dt") or "")
            row_dt=row_dt.replace(tzinfo=IST) if row_dt.tzinfo is None else row_dt.astimezone(IST)
            if entry_dt is None or row_dt>=entry_dt: after.append(row)
        except Exception:
            continue
    if not after: return {"state":"ENTRY_TRIGGERED_WAITING_FOR_POST_ENTRY_EVIDENCE","mfe_r":None,"mae_r":None,"realised_r":None}
    highs=[safe_float(r.get("high"),None) for r in after]; lows=[safe_float(r.get("low"),None) for r in after]
    highs=[x for x in highs if x is not None]; lows=[x for x in lows if x is not None]
    if not highs or not lows: return {"state":"INSUFFICIENT_OHLC","mfe_r":None,"mae_r":None,"realised_r":None}
    if direction=="LONG": mfe=(max(highs)-fill)/risk; mae=(fill-min(lows))/risk
    else: mfe=(fill-min(lows))/risk; mae=(max(highs)-fill)/risk
    terminal="AMBIGUOUS" if report.get("ambiguous_sequence") else "T2" if report.get("t2_hit") else "T1" if report.get("t1_hit") else "SL" if report.get("sl_hit") else "SESSION_END_PENDING_AUDIT" if not lifecycle_finalized(signal) else "SESSION_END"
    realised=safe_float(report.get("realised_r",report.get("realized_r",signal.get("realised_r",signal.get("realized_r")))),None)
    return {"state":terminal,"mfe_r":round(max(0,mfe),3),"mae_r":round(max(0,mae),3),"realised_r":realised,
        "entry_price":fill,"initial_risk_points":risk,"evidence_candles_after_entry":len(after),
        "note":"MFE/MAE from observed OHLC range; intrabar event ordering remains ambiguous where multiple levels occur in one candle."}

def pz_indicator_snapshot(candles):
    """Calculate candle indicators from supplied chronological OHLCV evidence.

    Values are None until their minimum history is present. VWAP is explicitly
    scoped to the supplied replay window; callers must not label it session VWAP
    unless the supplied rows cover the complete session.
    """
    bars = list(candles or [])
    closes = [safe_float(c.get("close"), None) for c in bars]
    highs = [safe_float(c.get("high"), None) for c in bars]
    lows = [safe_float(c.get("low"), None) for c in bars]
    volumes = [safe_float(c.get("volume"), None) for c in bars]
    valid = all(v is not None for v in closes[-1:]) and all(v is not None for v in highs[-1:] + lows[-1:])
    if not valid:
        return {"status": "INVALID_CANDLE_EVIDENCE", "ema9": None, "ema20": None,
                "rsi14": None, "vwap_replay_window": None, "rvol20": None,
                "momentum_3bar_pct": None, "atr14_pct": None}
    close_values = [v for v in closes if v is not None]
    ema9 = _ema(close_values[-120:], 9) if len(close_values) >= 9 else None
    ema20 = _ema(close_values[-120:], 20) if len(close_values) >= 20 else None
    rsi14 = _rsi(close_values[-100:], 14) if len(close_values) >= 15 else None
    vwap = None
    # VWAP resets to the current candle's date/session; prior-session seed bars
    # remain available for EMA/RSI but cannot leak into today's VWAP.
    session_indices = list(range(len(bars)))
    try:
        last_stamp = str(bars[-1].get("timestamp") or bars[-1].get("dt") or "")
        last_day = last_stamp[:10]
        session_indices = [i for i, item in enumerate(bars)
                           if str(item.get("timestamp") or item.get("dt") or "")[:10] == last_day]
    except Exception:
        pass
    if session_indices and all(volumes[i] is not None and highs[i] is not None and lows[i] is not None and closes[i] is not None for i in session_indices):
        total_vol = sum(max(0.0, volumes[i]) for i in session_indices)
        if total_vol > 0:
            vwap = sum(((highs[i] + lows[i] + closes[i]) / 3.0) * max(0.0, volumes[i])
                       for i in session_indices) / total_vol
    rvol = None
    if len(volumes) >= 21 and all(v is not None for v in volumes[-21:]):
        baseline = sum(max(0.0, v) for v in volumes[-21:-1]) / 20.0
        if baseline > 0:
            rvol = max(0.0, volumes[-1]) / baseline
    momentum = ((close_values[-1] / close_values[-4] - 1.0) * 100.0
                if len(close_values) >= 4 and close_values[-4] else None)
    atr_pct = None
    if len(bars) >= 14 and all(v is not None for v in highs[-14:] + lows[-14:] + closes[-15:]):
        trs = []
        start = len(bars) - 14
        for i in range(start, len(bars)):
            prev_close = closes[i-1] if i > 0 else closes[i]
            trs.append(max(highs[i]-lows[i], abs(highs[i]-prev_close), abs(lows[i]-prev_close)))
        if closes[-1] > 0:
            atr_pct = (sum(trs) / len(trs)) / closes[-1] * 100.0
    return {"status": "AVAILABLE" if len(bars) >= 21 else "WARMING_UP",
            "bars_available": len(bars), "ema9": round(ema9, 5) if ema9 is not None else None,
            "ema20": round(ema20, 5) if ema20 is not None else None,
            "rsi14": round(rsi14, 2) if rsi14 is not None else None,
            "vwap_replay_window": round(vwap, 5) if vwap is not None else None,
            "vwap_scope": "SUPPLIED_REPLAY_WINDOW_NOT_GUARANTEED_FULL_SESSION",
            "rvol20": round(rvol, 3) if rvol is not None else None,
            "momentum_3bar_pct": round(momentum, 4) if momentum is not None else None,
            "atr14_pct": round(atr_pct, 4) if atr_pct is not None else None,
            "close": close_values[-1]}


def pz_indicator_condition_status(snapshot):
    """Directional LONG context checks; explicitly not original zone-selection gates."""
    if not isinstance(snapshot, dict):
        return {}
    checks = {}
    e9, e20 = snapshot.get("ema9"), snapshot.get("ema20")
    checks["EMA9_ABOVE_EMA20"] = ("UNAVAILABLE" if e9 is None or e20 is None else
                                    "MAINTAINED" if e9 > e20 else "BROKEN")
    close, vwap = snapshot.get("close"), snapshot.get("vwap_replay_window")
    checks["CLOSE_ABOVE_REPLAY_WINDOW_VWAP"] = ("UNAVAILABLE" if close is None or vwap is None else
                                                  "MAINTAINED" if close > vwap else "BROKEN")
    rsi = snapshot.get("rsi14")
    checks["RSI_BULLISH_MOMENTUM_50_TO_70"] = ("UNAVAILABLE" if rsi is None else
                                                 "MAINTAINED" if 50.0 <= rsi <= 70.0 else "BROKEN")
    rvol = snapshot.get("rvol20")
    checks["RVOL20_AT_LEAST_1"] = ("UNAVAILABLE" if rvol is None else
                                    "MAINTAINED" if rvol >= 1.0 else "BROKEN")
    momentum = snapshot.get("momentum_3bar_pct")
    checks["POSITIVE_3BAR_MOMENTUM"] = ("UNAVAILABLE" if momentum is None else
                                         "MAINTAINED" if momentum > 0 else "BROKEN")
    return checks


def build_candle_lifecycle(signal, candles, include_overlapping_signal_bucket=False, candle_interval_minutes=5):
    """Build tracker rows by replaying the authoritative CandleValidator.
    Every row is a cumulative replay through that candle, so TRACK cannot
    disagree with the validator's entry/SL/T1/T2/ambiguity decisions.
    """
    try:
        signal_dt = parse_signal_datetime(signal)
    except Exception:
        signal_dt = None
    ordered=[]
    for c in sorted(candles or [], key=lambda x: x.get("dt") or datetime.min.replace(tzinfo=IST)):
        dt=c.get("dt")
        if not isinstance(dt, datetime):
            continue
        dt=dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
        if signal_dt and dt < signal_dt:
            try:
                interval_minutes = max(1, int(candle_interval_minutes))
            except Exception:
                interval_minutes = 5
            if not include_overlapping_signal_bucket or dt + timedelta(minutes=interval_minutes) <= signal_dt:
                continue
        ordered.append(dict(c,dt=dt))
    rows=[]
    validator=CandleValidator("BREAKEVEN")
    for idx,c in enumerate(ordered):
        prefix=ordered[:idx+1]
        try:
            result=validator.validate(signal, prefix, ltp=c.get("close"),
                                           candle_interval_minutes=candle_interval_minutes)
            status=result.get("status","")
            verdict=result.get("verdict","")
            # Keep only validator-confirmed lifecycle flags. Missing T2 is not a hit.
            flags={
                "entry_triggered":bool(result.get("entry_triggered")),
                "t1_hit":bool(result.get("t1_hit")),
                "t2_hit":bool(result.get("t2_hit")) if signal.get("t2") is not None else False,
                "sl_hit":bool(result.get("sl_hit")),
                "post_t1_stop_hit":bool(result.get("post_t1_stop_hit")),
                "ambiguous":bool(result.get("ambiguous_sequence")),
                "verdict":verdict,"status":status,
                "fill_price":result.get("fill_price",0),
                "entry_trigger_time":result.get("entry_trigger_time",""),
                "t1_hit_time":result.get("t1_hit_time",""),
                "t2_hit_time":result.get("t2_hit_time",""),
                "sl_hit_time":result.get("sl_hit_time",""),
                "post_t1_stop_time":result.get("post_t1_stop_time",""),
                "ambiguity_reason": (str((result.get("reasons") or [""])[-1])
                                     if result.get("ambiguous_sequence") else ""),
            }
        except Exception as exc:
            flags={"entry_triggered":False,"t1_hit":False,"t2_hit":False,
                   "sl_hit":False,"post_t1_stop_hit":False,"ambiguous":False,"verdict":"EVIDENCE INSUFFICIENT",
                   "status":str(exc),"fill_price":0,"entry_trigger_time":"",
                   "t1_hit_time":"","t2_hit_time":"","sl_hit_time":"","post_t1_stop_time":"","ambiguity_reason":""}
        o,h,l,cl,vol=(safe_float(c.get(k),0) for k in ("open","high","low","close","volume"))
        rng=max(h-l,1e-12)
        body=abs(cl-o)/rng
        close_pos=(cl-l)/rng
        indicator_seed = list(signal.get("zone_indicator_seed_candles") or [])
        indicator_snapshot = pz_indicator_snapshot(indicator_seed + ordered[:idx+1])
        indicator_checks = pz_indicator_condition_status(indicator_snapshot)
        rows.append({"timestamp":c.get("timestamp",c["dt"].isoformat()),"dt":c["dt"].isoformat(),
            "open":o,"high":h,"low":l,"close":cl,"volume":vol,
            "candle":"BULLISH" if cl>o else "BEARISH" if cl<o else "DOJI",
            "momentum":indicator_snapshot.get("momentum_3bar_pct"),
            "volume_ratio":indicator_snapshot.get("rvol20"),
            "ema9_sma":indicator_snapshot.get("ema9"),"ema20_sma":indicator_snapshot.get("ema20"),
            "above_ema9":bool(indicator_snapshot.get("ema9") is not None and cl > indicator_snapshot.get("ema9")),
            "above_ema20":bool(indicator_snapshot.get("ema20") is not None and cl > indicator_snapshot.get("ema20")),
            "indicator_snapshot":indicator_snapshot,"indicator_condition_checks":indicator_checks,
            "entry_crossed":flags["entry_triggered"],**flags,
            "body_pct":round(body*100,2),"close_position_pct":round(close_pos*100,2),
            "evidence_quality":c.get("evidence_quality","COMPLETE" if c.get("is_complete",True) else "PARTIAL_1M_EVIDENCE")})
    return rows



def audit_evidence_coverage(signal, evidence_rows, accept_partial=False):
    """Require every expected completed 5m slot through the session close.

    accept_partial is used only for authoritative end-of-day historical data, where an
    absent 1m minute normally means no trades printed (thin stocks), not a feed hole.
    Limitation: assumes the regular 09:15-15:30 session (75 slots); early-close and
    special sessions will not reach full coverage."""
    try:
        signal_dt = parse_signal_datetime(signal)
        day = signal_dt.date()
        start_min = 555
        sig_min = signal_dt.hour * 60 + signal_dt.minute
        first_bucket = max(0, (sig_min - start_min + 4) // 5)
        expected = []
        for bucket in range(first_bucket, 75):
            minute = start_min + bucket * 5
            expected.append(datetime.combine(day, datetime.min.time()).replace(
                hour=minute // 60, minute=minute % 60, tzinfo=IST))
        got = {}
        for row in evidence_rows or []:
            dt = parse_iso_timestamp(row.get("timestamp") or row.get("dt", ""))
            dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
            got[dt] = row
        missing = [dt for dt in expected if dt not in got]
        partial = [dt for dt in expected if dt in got
                   and got[dt].get("evidence_quality") not in (None, "COMPLETE")]
        return {"complete": not missing and (accept_partial or not partial),
                "missing": len(missing), "partial": len(partial), "expected": len(expected),
                "last_expected": expected[-1].isoformat() if expected else ""}
    except Exception as exc:
        return {"complete": False, "reason": str(exc)}


def _rows_to_candles(rows):
    out = []
    for row in rows or []:
        try:
            dt = parse_iso_timestamp(row.get("timestamp") or row.get("dt", ""))
            out.append({"timestamp": row.get("timestamp", dt.isoformat()), "dt": dt,
                        **{k: safe_float(row.get(k), 0.0) for k in ("open", "high", "low", "close", "volume")}})
        except Exception:
            continue
    return out


def finalize_audited_signal(signal, candles, policy="BREAKEVEN"):
    """Replay full-session evidence and freeze the signal.

    Only real, candle-proven outcomes are recorded as outcomes. Heuristic live verdicts
    (HOLD / EXIT WARNING / EXIT - BREAKOUT FAILED) are never frozen: a trade that reached
    neither stop nor target is recorded as a session-end state with no R value."""
    lifecycle_defaults(signal)
    if str(signal.get("direction", "")).upper() != "LONG":
        return {"ok": False, "reason": "LONG-only policy: audit rejects SHORT signals"}
    if lifecycle_finalized(signal):
        return {"ok": True, "already_finalized": True, "report": signal.get("final_report", {})}
    if signal.get("audit_state") != "AUDIT_PENDING":
        return {"ok": False, "reason": "Signal must enter AUDIT_PENDING before finalization"}
    if not candles:
        return {"ok": False, "reason": "No full-session candle evidence; keep AUDIT_PENDING"}
    try:
        report = CandleValidator(policy).validate(signal, candles, ltp=None)
    except Exception as exc:
        return {"ok": False, "reason": "Audit replay failed: " + str(exc)}
    verdict_u = str(report.get("verdict", "")).upper()
    if report.get("ambiguous_sequence"):
        audit_status = "FINALIZED_AMBIGUOUS"
    elif not report.get("entry_triggered") and "INVALIDATED" in verdict_u:
        audit_status = "FINALIZED_SETUP_INVALIDATED"
    elif is_final_verdict(report.get("verdict", ""), signal.get("t2")):
        audit_status = "FINALIZED_OUTCOME"
    else:
        audit_status = "FINALIZED_SESSION_END"
        if not report.get("entry_triggered"):
            report["verdict"], report["status"] = "EXPIRED — NO ENTRY", "SESSION ENDED WITHOUT ENTRY"
            audit_status = "FINALIZED_NO_ENTRY"
        elif report.get("t1_hit"):
            report["verdict"] = "T1 HIT — T2 NOT REACHED (SESSION END)"
            report["status"] = "T1 REACHED; NO FURTHER TARGET OR STOP BEFORE CLOSE"
        else:
            report["verdict"] = "SESSION END — POSITION UNRESOLVED"
            report["status"] = "ENTRY TRIGGERED; NEITHER TARGET NOR STOP REACHED"
        # Preserve an evidence-confirmed T1 conversion. A session-end audit may
        # leave T2 unresolved, but must never erase the already observed T1 event.
        if report.get("t1_hit"):
            report["live_score"] = 95.0  # lifecycle display score; NOT setup quality or probability
            report["live_t1_chance"] = None  # T1 is already HIT; no forward estimate applies
            report["live_t2_chance"] = None if signal.get("t2") is not None else None
            report["live_sl_risk"] = None  # post-T1 stop outcome depends on policy and later evidence
            report.setdefault("reasons", []).append(
                "T1 was confirmed by candle replay; T2/stop outcome remains unresolved at session end")
        else:
            report["live_score"] = report["live_t1_chance"] = None
            report["live_t2_chance"] = report["live_sl_risk"] = None
            report.setdefault("reasons", []).append(
                "Session ended: no heuristic live verdict is recorded as an outcome")
    frozen = dict(report)
    frozen["audit_status"] = audit_status
    frozen["audited_at"] = now_text()
    frozen["post_t1_policy"] = policy
    frozen["ltp_available"] = False
    signal["final_report"] = frozen
    signal["entry_triggered"] = bool(frozen.get("entry_triggered"))
    signal["t1_hit"] = bool(frozen.get("t1_hit"))
    signal["t2_hit"] = bool(frozen.get("t2_hit"))
    signal["sl_hit"] = bool(frozen.get("sl_hit"))
    signal["post_t1_stop_hit"] = bool(frozen.get("post_t1_stop_hit"))
    signal["post_t1_stop_time"] = frozen.get("post_t1_stop_time") or ""
    signal["ambiguous_sequence"] = bool(frozen.get("ambiguous_sequence"))
    signal["final_outcome"] = str(frozen.get("verdict", ""))
    signal["audit_state"] = audit_status
    signal["is_finalized"] = True
    signal["finalized_at"] = now_text()
    signal["audited_at"] = frozen["audited_at"]
    signal["completed_at"] = frozen.get("t2_hit_time") or frozen.get("t1_hit_time") or frozen.get("sl_hit_time") or frozen.get("audited_at")
    canonical_event_append(signal, "EXECUTION_AUDITED", {"audit_status": audit_status, "verdict": frozen.get("verdict", ""), "entry_triggered": frozen.get("entry_triggered"), "ambiguous_sequence": frozen.get("ambiguous_sequence"), "realized_r": frozen.get("realized_r")}, event_time=signal["audited_at"], state="EXECUTION_AUDITED")
    lifecycle_event(signal, "AUDIT_FINALIZED", {"audit_status": audit_status, "verdict": frozen.get("verdict", "")})
    return {"ok": True, "already_finalized": False, "report": frozen}


def run_signal_audit(signal, stored_rows, policy="BREAKEVEN", fetch_historical=None):
    """One audit attempt. Uses stored evidence if it covers the whole session; otherwise
    re-fetches the day's historical 1m data (if a fetcher is supplied) so a stale or
    interrupted capture can never leave a signal stranded in AUDIT_PENDING."""
    coverage = (audit_evidence_coverage(signal, stored_rows) if stored_rows
                else {"complete": False, "reason": "No stored candle evidence"})
    candles, source, new_rows = None, "STORED_EVIDENCE", None
    if coverage.get("complete"):
        candles = _rows_to_candles(stored_rows)
    elif fetch_historical is not None:
        try:
            fetched = fetch_historical(signal)
        except Exception as exc:
            return {"ok": False, "reason": "Historical refetch failed: " + friendly_error(exc)}
        new_rows = build_candle_lifecycle(signal, fetched)
        coverage = audit_evidence_coverage(signal, new_rows, accept_partial=True)
        if coverage.get("complete"):
            candles, source = fetched, "HISTORICAL_REFETCH"
            signal["audit_partial_bars"] = coverage.get("partial", 0)
    if not candles:
        return {"ok": False, "reason": f"Evidence coverage incomplete: {coverage}", "new_rows": new_rows}
    result = finalize_audited_signal(signal, candles, policy)
    result["source"], result["new_rows"] = source, new_rows
    if result.get("ok") and not result.get("already_finalized"):
        signal["audit_data_source"] = source
    return result


# ============================================================
# V5.4 — ML BEHAVIOUR INTELLIGENCE (LEAKAGE-SAFE FOUNDATION)
# ============================================================
ML_FEATURE_COLUMNS = (
    "body_pct", "upper_wick_pct", "lower_wick_pct", "close_position_pct",
    "momentum_pct", "momentum_acceleration_pct", "volume_ratio20",
    "ema9_slope_pct", "ema20_slope_pct", "close_vs_ema9_pct",
    "close_vs_ema20_pct", "consecutive_bullish", "consecutive_bearish", "atr14_pct",
    # Pre-outcome signal-quality inputs: let the model learn how each grade behaves.
    "grade_score", "grade_data_completeness", "grade_gate_passed",
)
ML_FORBIDDEN_FEATURES = {
    "entry_triggered_asof", "t1_hit_asof", "t2_hit_asof", "sl_hit_asof",
    "ambiguous_asof", "fill_price_asof", "final_outcome_label",
    "label_status", "finalized_at", "timestamp", "signal_date", "signal_time",
    "signal_id", "symbol", "direction", "entry", "stop_loss", "target1", "target2",
}
ML_MODEL_FILE = BASE_DIR / "signal_doctor_ml_behaviour.pkl"
ML_DATASET_FILE = BASE_DIR / "signal_doctor_ml_candle_training.csv"


# V5.4.54 — ALL-FINALIZED-SIGNAL AUDIT REGISTRY (NOT A SUPERVISED LABEL SET)
# Every finalized audit is recorded here, including no-entry, invalidated,
# ambiguous and session-unresolved cases. The supervised ML dataset above remains
# restricted to verified paper executions with decisive, non-ambiguous outcomes.
SIGNAL_AUDIT_DATASET_FILE = BASE_DIR / "signal_doctor_signal_audit_intelligence.csv"
GRADE_RESPONSE_DATASET_FILE = BASE_DIR / "signal_doctor_grade_response_learning.csv"
_GRADE_RESPONSE_LOCK = threading.RLock()
GRADE_SCORE_MAP = {"A+": 100, "A": 90, "B+": 80, "B": 70, "C": 60, "D": 45, "F": 20}
GRADE_RESPONSE_COLUMNS = (
    "validation_id", "signal_id", "symbol", "direction", "validated_at",
    "grade", "grade_score", "quality_score", "data_completeness", "gate_passed",
    "zone_quality", "market_regime", "entry", "stop_loss", "target1", "target2",
    "entry_triggered", "t1_hit", "t2_hit", "sl_hit", "ambiguous_sequence",
    "outcome_label", "t1_label", "t2_label", "sl_label", "post_t1_stop_hit", "post_t1_stop_label", "realized_r", "label_status", "recorded_at"
)


# V5.4.64 — Full lifecycle collection ledger. Pending rows are retained but never
# treated as supervised labels until the final audit attaches a decisive outcome.
LIFECYCLE_LEARNING_FILE = BASE_DIR / "signal_doctor_adaptive_lifecycle_learning.csv"
_LIFECYCLE_LEARNING_LOCK = threading.RLock()
LIFECYCLE_LEARNING_COLUMNS = (
    "signal_id","symbol","direction","signal_time","last_stage","last_updated_at",
    "grade","grade_score","quality_score","data_completeness","gate_passed",
    "zone_id","zone_quality","market_regime","entry_price","t1_price","t2_price","sl_price",
    "entry_fill_price","entry_triggered","entry_triggered_at","t1_hit","t1_hit_at",
    "t2_hit","t2_hit_at","sl_hit","sl_hit_at","post_t1_stop_hit","post_t1_stop_at","post_t1_stop_label","replay_status","replay_source",
    "replay_candle_count","replay_ambiguous","replay_verdict","observation_count",
    "last_observed_at","last_observed_price","outcome_label","realized_r",
    "ambiguous_sequence","label_status","supervised_ml_eligible","supervised_ml_status"
)

def lifecycle_learning_upsert(signal, stage="OBSERVATION", report=None, features=None):
    """Idempotently retain the latest full lifecycle state for every signal."""
    import csv as _csv
    sig = signal if isinstance(signal, dict) else {}
    rep = report if isinstance(report, dict) else {}
    feat = features if isinstance(features, dict) else {}
    sid = str(sig.get("signal_id") or sig.get("id") or "").strip()
    if not sid:
        return {"saved": False, "reason": "MISSING_SIGNAL_ID"}
    quality = sig.get("technical_quality") if isinstance(sig.get("technical_quality"), dict) else {}
    path = Path(LIFECYCLE_LEARNING_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LIFECYCLE_LEARNING_LOCK:
        rows = []
        if path.exists() and path.stat().st_size:
            with path.open("r", newline="", encoding="utf-8-sig") as fh:
                rows = list(_csv.DictReader(fh))
        old = next((r for r in rows if str(r.get("signal_id") or "") == sid), {})
        def val(key, *values):
            for value in values:
                if value not in (None, ""):
                    return value
            return old.get(key, "")
        is_final_audit = bool(lifecycle_finalized(sig) and
                              (stage == "FINAL_AUDIT" or rep.get("audit_status") or sig.get("audited_at")))
        lifecycle_labels = _audit_lifecycle_labels(rep, sig) if is_final_audit else None
        label = (lifecycle_labels["lifecycle_outcome_label"] if lifecycle_labels
                 else str(old.get("outcome_label") or ""))
        obs_count = int(safe_float(old.get("observation_count"), 0) or 0) + (1 if stage == "OBSERVATION" else 0)
        row = {
            "signal_id": sid, "symbol": val("symbol", sig.get("stock"), sig.get("symbol")),
            "direction": val("direction", sig.get("direction")),
            "signal_time": val("signal_time", sig.get("created_at"), sig.get("signal_datetime"),
                               (str(sig.get("signal_date", ""))+" "+str(sig.get("signal_time", ""))).strip()),
            "last_stage": stage, "last_updated_at": now_text(),
            "grade": val("grade", quality.get("grade"), sig.get("quality_grade"), sig.get("grade")),
            "grade_score": val("grade_score", grade_score_value(quality.get("grade") or sig.get("quality_grade") or sig.get("grade"))),
            "quality_score": val("quality_score", quality.get("score"), sig.get("technical_score")),
            "data_completeness": val("data_completeness", quality.get("data_quality"), sig.get("data_completeness")),
            "gate_passed": val("gate_passed", quality.get("gates_passed"), sig.get("gate_passed")),
            "zone_id": val("zone_id", sig.get("zone_id")),
            "zone_quality": val("zone_quality", sig.get("zone_quality"), sig.get("profit_zone_quality")),
            "market_regime": val("market_regime", sig.get("market_regime"), sig.get("trend_regime")),
            "entry_price": val("entry_price", sig.get("entry")), "t1_price": val("t1_price", sig.get("t1")),
            "t2_price": val("t2_price", sig.get("t2")), "sl_price": val("sl_price", sig.get("sl")),
            "entry_fill_price": val("entry_fill_price", sig.get("watchlist_entry_fill_price"), rep.get("fill_price")),
            "entry_triggered": int(_bool(sig.get("watchlist_entry_triggered")) or _bool(rep.get("entry_triggered")) or old.get("entry_triggered") == "1"),
            "entry_triggered_at": val("entry_triggered_at", sig.get("entry_triggered_at"), rep.get("entry_trigger_time")),
            "t1_hit": int(_bool(sig.get("watchlist_t1_hit")) or _bool(rep.get("t1_hit")) or old.get("t1_hit") == "1"),
            "t1_hit_at": val("t1_hit_at", sig.get("watchlist_t1_hit_at"), rep.get("t1_hit_time")),
            "t2_hit": int(_bool(sig.get("watchlist_t2_hit")) or _bool(rep.get("t2_hit")) or old.get("t2_hit") == "1"),
            "t2_hit_at": val("t2_hit_at", sig.get("watchlist_t2_hit_at"), rep.get("t2_hit_time")),
            "sl_hit": int(_bool(sig.get("watchlist_sl_hit")) or _bool(rep.get("sl_hit")) or old.get("sl_hit") == "1"),
            "sl_hit_at": val("sl_hit_at", sig.get("watchlist_sl_hit_at"), rep.get("sl_hit_time")),
            "post_t1_stop_hit": int(_bool(sig.get("post_t1_stop_hit")) or _bool(rep.get("post_t1_stop_hit")) or old.get("post_t1_stop_hit") == "1"),
            "post_t1_stop_at": val("post_t1_stop_at", sig.get("post_t1_stop_time"), rep.get("post_t1_stop_time")),
            "post_t1_stop_label": (lifecycle_labels["post_t1_stop_label"] if lifecycle_labels else val("post_t1_stop_label")),
            "replay_status": val("replay_status", sig.get("watchlist_replay_data_status")),
            "replay_source": val("replay_source", sig.get("watchlist_replay_source")),
            "replay_candle_count": val("replay_candle_count", sig.get("watchlist_replay_candle_count"), sig.get("watchlist_replay_evidence_count")),
            "replay_ambiguous": int(_bool(sig.get("watchlist_replay_ambiguous")) or _bool(rep.get("ambiguous_sequence"))),
            "replay_verdict": val("replay_verdict", sig.get("watchlist_replay_verdict"), sig.get("watchlist_candle_replay_verdict"), rep.get("verdict")),
            "observation_count": obs_count,
            "last_observed_at": val("last_observed_at", feat.get("observed_at"), now_text() if stage == "OBSERVATION" else None),
            "last_observed_price": val("last_observed_price", feat.get("ltp")),
            "outcome_label": label,
            "realized_r": val("realized_r", rep.get("realized_r"), rep.get("realised_r")),
            "ambiguous_sequence": int(_bool(rep.get("ambiguous_sequence")) or old.get("ambiguous_sequence") == "1"),
            "label_status": (lifecycle_labels["label_status"] if lifecycle_labels else val("label_status", "PENDING_OUTCOME")),
            "supervised_ml_eligible": val("supervised_ml_eligible", feat.get("supervised_ml_eligible")),
            "supervised_ml_status": val("supervised_ml_status", feat.get("supervised_ml_status")),
        }
        rows = [r for r in rows if str(r.get("signal_id") or "") != sid]
        rows.append({k: str(row.get(k, "")) if row.get(k) is not None else "" for k in LIFECYCLE_LEARNING_COLUMNS})
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            writer = _csv.DictWriter(fh, fieldnames=LIFECYCLE_LEARNING_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp, path)
    return {"saved": True, "signal_id": sid, "stage": stage, "observation_count": obs_count}

def lifecycle_learning_rows_by_signal_id():
    """Read the canonical lifecycle ledger once and index rows by immutable signal_id."""
    import csv as _csv
    path = Path(LIFECYCLE_LEARNING_FILE)
    if not path.exists() or not path.stat().st_size:
        return {}
    try:
        with _LIFECYCLE_LEARNING_LOCK:
            with path.open("r", newline="", encoding="utf-8-sig") as fh:
                rows = list(_csv.DictReader(fh))
        indexed = {str(r.get("signal_id") or "").strip(): dict(r) for r in rows
                   if str(r.get("signal_id") or "").strip()}
        # Merge the durable SQL audit ledger as a fallback/source of outcome labels.
        # CSV lifecycle rows retain richer per-milestone timestamps when available.
        try:
            backend_init()
            with db_session(str(BACKEND_DB_FILE), timeout=10) as db:
                db_rows = db.execute(
                    "SELECT signal_id,outcome_label,realized_r,audited_at,payload_json FROM audited_outcomes"
                ).fetchall()
            for db_row in db_rows:
                sid = str(db_row[0] or "").strip()
                if not sid:
                    continue
                target = indexed.setdefault(sid, {"signal_id": sid})
                try:
                    payload = json.loads(db_row[4] or "{}")
                except Exception:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                target.setdefault("label_status", "AUDITED_FINAL")
                target.setdefault("last_stage", "FINAL_AUDIT")
                target.setdefault("outcome_label", db_row[1] or payload.get("outcome_label", ""))
                target.setdefault("realized_r", db_row[2] if db_row[2] is not None else payload.get("realized_r", ""))
                target.setdefault("last_updated_at", db_row[3] or payload.get("audited_at", ""))
                for key in ("entry_triggered", "entry_triggered_at", "entry_fill_price",
                            "t1_hit", "t1_hit_at", "t2_hit", "t2_hit_at", "sl_hit", "sl_hit_at",
                            "post_t1_stop_hit", "post_t1_stop_time"):
                    if target.get(key) in (None, "") and payload.get(key) not in (None, ""):
                        target[key] = payload.get(key)
        except Exception as db_exc:
            write_crash_log("AUDITED OUTCOME LEDGER READ", db_exc)
        return indexed
    except Exception as exc:
        write_crash_log("LIFECYCLE LEDGER READ", exc)
        return {}


def lifecycle_apply_audited_ledger(signal, ledger_row):
    """Merge only explicit audited event flags/timestamps; never infer a hit."""
    if not isinstance(signal, dict) or not isinstance(ledger_row, dict):
        return False
    status = str(ledger_row.get("label_status") or "").upper()
    stage = str(ledger_row.get("last_stage") or "").upper()
    if not status.startswith("AUDITED") and stage not in ("FINAL_AUDIT", "PAPER_TRADE_FINAL_AUDIT"):
        return False
    changed = False
    mappings = (
        ("entry_triggered", "watchlist_entry_triggered", True),
        ("entry_triggered_at", "entry_triggered_at", False),
        ("entry_fill_price", "watchlist_entry_fill_price", False),
        ("t1_hit", "watchlist_t1_hit", True),
        ("t1_hit_at", "watchlist_t1_hit_at", False),
        ("t2_hit", "watchlist_t2_hit", True),
        ("t2_hit_at", "watchlist_t2_hit_at", False),
        ("sl_hit", "watchlist_sl_hit", True),
        ("sl_hit_at", "watchlist_sl_hit_at", False),
        ("post_t1_stop_hit", "post_t1_stop_hit", True),
        ("post_t1_stop_time", "post_t1_stop_time", False),
    )
    for source_key, target_key, is_flag in mappings:
        raw = ledger_row.get(source_key)
        if raw in (None, ""):
            continue
        if is_flag:
            value = str(raw).strip().lower() in ("1", "true", "yes")
            if value and not bool(signal.get(target_key)):
                signal[target_key] = True
                changed = True
        elif signal.get(target_key) in (None, ""):
            signal[target_key] = raw
            changed = True
    if signal.get("watchlist_entry_triggered") and str(signal.get("execution_state") or "").upper() != "TRIGGERED":
        signal["execution_state"] = "TRIGGERED"
        changed = True
    for source_key, target_key in (
        ("outcome_label", "watchlist_audit_outcome_label"),
        ("realized_r", "watchlist_audited_realized_r"),
        ("last_updated_at", "watchlist_audited_at"),
    ):
        value = ledger_row.get(source_key)
        if value not in (None, "") and signal.get(target_key) in (None, ""):
            signal[target_key] = value
            changed = True
    return changed


def lifecycle_learning_stats():
    import csv as _csv
    path = Path(LIFECYCLE_LEARNING_FILE)
    if not path.exists() or not path.stat().st_size:
        return {"signals":0,"labelled":0,"pending":0,"ambiguous":0,"entry":0,"t1":0,"t2":0,"sl":0,"observations":0}
    with _LIFECYCLE_LEARNING_LOCK:
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(_csv.DictReader(fh))
    return {
        "signals":len(rows),
        "labelled":sum(1 for r in rows if r.get("label_status") == "AUDITED_FINAL"),
        "pending":sum(1 for r in rows if r.get("label_status") == "PENDING_OUTCOME"),
        "ambiguous":sum(1 for r in rows if "AMBIGUOUS" in str(r.get("label_status",""))),
        "entry":sum(1 for r in rows if r.get("entry_triggered") == "1"),
        "t1":sum(1 for r in rows if r.get("t1_hit") == "1"),
        "t2":sum(1 for r in rows if r.get("t2_hit") == "1"),
        "sl":sum(1 for r in rows if r.get("sl_hit") == "1"),
        "post_t1_stop":sum(1 for r in rows if r.get("post_t1_stop_hit") == "1"),
        "observations":sum(int(safe_float(r.get("observation_count"),0) or 0) for r in rows),
    }

def grade_score_value(grade):
    return GRADE_SCORE_MAP.get(str(grade or "").upper().strip(), 0)

def grade_response_record_validation(signal, report):
    """Record every validation grade, including gate-blocked and non-traded signals."""
    import csv as _csv
    sig = signal if isinstance(signal, dict) else {}
    rep = report if isinstance(report, dict) else {}
    tq = rep.get("technical_quality") if isinstance(rep.get("technical_quality"), dict) else {}
    sid = str(sig.get("signal_id") or sig.get("id") or "").strip()
    if not sid:
        return {"saved": False, "reason": "Missing signal id"}
    validated_at = str(sig.get("last_checked_at") or rep.get("validated_at") or now_text())
    validation_id = sid + "|" + validated_at
    grade = str(tq.get("grade") or sig.get("quality_grade") or "UNGRADED").upper()
    row = {
        "validation_id": validation_id, "signal_id": sid,
        "symbol": str(sig.get("stock") or sig.get("symbol") or "").upper(),
        "direction": str(sig.get("direction") or "").upper(),
        "validated_at": validated_at, "grade": grade,
        "grade_score": grade_score_value(grade),
        "quality_score": tq.get("score", ""),
        "data_completeness": tq.get("data_quality", ""),
        "gate_passed": int(tq.get("gates_passed") is True),
        "zone_quality": (sig.get("zone_quality") or sig.get("profit_zone_quality") or ""),
        "market_regime": str(sig.get("market_regime") or sig.get("trend_regime") or ""),
        "entry": sig.get("entry", ""), "stop_loss": sig.get("sl", ""),
        "target1": sig.get("t1", ""), "target2": sig.get("t2", ""),
        "entry_triggered": "", "t1_hit": "", "t2_hit": "", "sl_hit": "",
        "ambiguous_sequence": "", "outcome_label": "", "realized_r": "",
        "label_status": "PENDING_OUTCOME", "recorded_at": now_text()
    }
    path = Path(GRADE_RESPONSE_DATASET_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _GRADE_RESPONSE_LOCK:
        existing = []
        if path.exists() and path.stat().st_size:
            with path.open("r", newline="", encoding="utf-8-sig") as fh:
                existing = list(_csv.DictReader(fh))
        if not any(str(x.get("validation_id")) == validation_id for x in existing):
            existing.append({k: str(v) if v is not None else "" for k, v in row.items()})
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            writer = _csv.DictWriter(fh, fieldnames=GRADE_RESPONSE_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows([{k: x.get(k, "") for k in GRADE_RESPONSE_COLUMNS} for x in existing])
        os.replace(tmp, path)
    return {"saved": True, "grade": grade, "validation_id": validation_id}

def _audit_lifecycle_labels(report, signal=None):
    """Resolve independent lifecycle labels with strict event chronology.

    Original SL and post-T1 policy stop are separate events. A post-T1 stop
    confirms that T1 was reached first; it must not be misreported as the
    original stop-loss being hit.
    """
    r = dict(report) if isinstance(report, dict) else {}
    sig = signal if isinstance(signal, dict) else {}
    keys = ("entry_triggered", "entry_trigger_time", "t1_hit", "t1_hit_time",
            "t2_hit", "t2_hit_time", "sl_hit", "sl_hit_time",
            "post_t1_stop_hit", "post_t1_stop_time", "ambiguous_sequence",
            "realized_r", "realised_r", "verdict", "audit_status")
    for key in keys:
        if key not in r and key in sig:
            r[key] = sig[key]

    def audit_flag(value):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "y", "confirmed", "hit", "triggered")
        return bool(value)

    entry = audit_flag(r.get("entry_triggered"))
    ambiguous = audit_flag(r.get("ambiguous_sequence"))
    flags = {k: audit_flag(r.get(k + "_hit")) for k in ("t1", "t2", "sl")}
    times = {k: str(r.get(k + "_hit_time") or "").strip() for k in flags}
    post_stop = audit_flag(r.get("post_t1_stop_hit"))
    post_stop_time = str(r.get("post_t1_stop_time") or "").strip()
    chronology_problem = False
    inferred_t1_from_t2 = bool(flags["t2"] and not flags["t1"])
    if inferred_t1_from_t2:
        flags["t1"] = True

    def parse_event_time(value):
        if not value:
            return None
        candidates = [value]
        day = str(r.get("signal_date") or sig.get("signal_date") or "").strip()
        if day and len(value) <= 12 and "T" not in value and " " not in value:
            candidates.insert(0, day + " " + value)
        for candidate in candidates:
            try:
                dt = parse_iso_timestamp(candidate)
                if dt is not None:
                    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
            except Exception:
                pass
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%H:%M:%S", "%H:%M"):
                try:
                    dt = datetime.strptime(candidate, fmt)
                    if fmt.startswith("%H"):
                        if not day:
                            continue
                        dt = datetime.strptime(day + " " + candidate, "%Y-%m-%d " + fmt)
                    return dt.replace(tzinfo=IST)
                except Exception:
                    continue
        return None

    parsed = {k: parse_event_time(times[k]) if flags[k] else None for k in flags}
    parsed_post_stop = parse_event_time(post_stop_time) if post_stop else None
    active = [k for k, hit in flags.items() if hit and not (k == "t1" and inferred_t1_from_t2)]
    if len(active) > 1:
        if any(parsed[k] is None for k in active):
            chronology_problem = True
        else:
            # T1 and T2 may legitimately be crossed in the same candle: the
            # frozen price geometry establishes T1-before-T2. A target and SL
            # sharing a candle timestamp remain ambiguous because OHLC cannot
            # establish which side of the range traded first.
            if "t2" in active and "t1" in active and parsed["t2"] < parsed["t1"]:
                chronology_problem = True
            for target_key in ("t1", "t2"):
                if target_key in active and "sl" in active and parsed[target_key] == parsed["sl"]:
                    chronology_problem = True

    post_stop_valid = False
    if post_stop:
        # A policy stop is valid only after an observed T1 or T2 event.
        reference_time = parsed["t1"] or parsed["t2"]
        if not (flags["t1"] or flags["t2"]) or reference_time is None or parsed_post_stop is None:
            chronology_problem = True
        elif parsed_post_stop <= reference_time:
            chronology_problem = True
        else:
            post_stop_valid = True
        if flags["sl"]:
            chronology_problem = True
    ambiguous = ambiguous or chronology_problem

    if ambiguous:
        per_target = {k: "AMBIGUOUS" for k in ("t1", "t2", "sl")}
        post_stop_label = "AMBIGUOUS"
        outcome = "AMBIGUOUS_CHRONOLOGY"
    elif not entry:
        per_target = {k: "NOT_TRIGGERED" for k in ("t1", "t2", "sl")}
        post_stop_label = "NOT_TRIGGERED"
        outcome = "NO_ENTRY"
    else:
        per_target = {k: ("HIT" if flags[k] else "NOT_HIT") for k in flags}
        if inferred_t1_from_t2:
            per_target["t1"] = "INFERRED_BY_T2"
        post_stop_label = "HIT_AFTER_T1" if post_stop_valid else "NOT_HIT"
        if post_stop_valid:
            outcome = "SL_AFTER_T1"
        elif flags["sl"]:
            inferred_t1_before_sl = (inferred_t1_from_t2 and parsed["t2"] and parsed["sl"]
                                     and parsed["t2"] < parsed["sl"])
            explicit_t1_before_sl = (flags["t1"] and parsed["t1"] and parsed["sl"]
                                     and parsed["t1"] < parsed["sl"])
            outcome = "SL_AFTER_T1" if (inferred_t1_before_sl or explicit_t1_before_sl) else "SL_HIT"
        elif flags["t2"]:
            outcome = "T2_HIT"
        elif flags["t1"]:
            outcome = "T1_HIT"
        else:
            rr = safe_float(r.get("realized_r", r.get("realised_r", sig.get("realized_r", sig.get("realised_r")))), None)
            outcome = ("SESSION_END_POSITIVE" if rr is not None and rr > 0 else
                       "SESSION_END_NONPOSITIVE" if rr is not None else "UNRESOLVED")

    finalized = lifecycle_finalized(sig) if "is_finalized" in sig else True
    return {
        "entry_label": "ENTERED" if entry else "NO_ENTRY",
        "t1_label": per_target["t1"], "t2_label": per_target["t2"], "sl_label": per_target["sl"],
        "post_t1_stop_label": post_stop_label,
        "post_t1_stop_hit": post_stop, "post_t1_stop_time": post_stop_time,
        "t1_inferred_from_t2": inferred_t1_from_t2,
        "t1_hit_time": times["t1"], "t2_hit_time": times["t2"], "sl_hit_time": times["sl"],
        "lifecycle_outcome_label": outcome,
        "label_status": "AUDITED_AMBIGUOUS" if ambiguous else ("AUDITED_FINAL" if finalized else "PENDING_AUDIT"),
        "chronology_valid": not ambiguous,
    }

def grade_response_attach_outcome(signal, report):
    """Attach final audited outcome to all validation snapshots for the signal."""
    import csv as _csv
    sig = signal if isinstance(signal, dict) else {}
    rep = report if isinstance(report, dict) else {}
    sid = str(sig.get("signal_id") or sig.get("id") or "").strip()
    if not sid:
        return {"updated": 0}
    lifecycle_labels = _audit_lifecycle_labels(rep, sig)
    label = lifecycle_labels["lifecycle_outcome_label"]
    path = Path(GRADE_RESPONSE_DATASET_FILE)
    if not path.exists():
        return {"updated": 0}
    with _GRADE_RESPONSE_LOCK:
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(_csv.DictReader(fh))
        count = 0
        for row in rows:
            if str(row.get("signal_id") or "") != sid:
                continue
            row.update({
                "entry_triggered": int(lifecycle_labels["entry_label"] == "ENTERED"),
                "t1_hit": int(lifecycle_labels["t1_label"] in ("HIT", "INFERRED_BY_T2")),
                "t2_hit": int(lifecycle_labels["t2_label"] == "HIT"),
                "sl_hit": int(lifecycle_labels["sl_label"] == "HIT"),
                "post_t1_stop_hit": int(lifecycle_labels["post_t1_stop_hit"]),
                "post_t1_stop_label": lifecycle_labels["post_t1_stop_label"],
                "ambiguous_sequence": int(not lifecycle_labels["chronology_valid"]),
                "outcome_label": label,
                "t1_label": lifecycle_labels["t1_label"],
                "t2_label": lifecycle_labels["t2_label"],
                "sl_label": lifecycle_labels["sl_label"],
                "realized_r": rep.get("realized_r", rep.get("realised_r", "")),
                "label_status": lifecycle_labels["label_status"]
            })
            count += 1
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            writer = _csv.DictWriter(fh, fieldnames=GRADE_RESPONSE_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows([{k: x.get(k, "") for k in GRADE_RESPONSE_COLUMNS} for x in rows])
        os.replace(tmp, path)
    return {"updated": count, "outcome_label": label}
_SIGNAL_AUDIT_REGISTRY_LOCK = threading.RLock()
SIGNAL_AUDIT_REGISTRY_COLUMNS = (
    "signal_id", "symbol", "direction", "signal_date", "signal_time",
    "created_at", "audited_at", "finalized_at", "audit_status", "verdict",
    "entry_triggered", "entry_trigger_time", "t1_hit", "t1_hit_time",
    "t2_hit", "t2_hit_time", "sl_hit", "sl_hit_time",
    "t1_label", "t2_label", "sl_label", "post_t1_stop_hit", "post_t1_stop_time", "post_t1_stop_label",
    "t1_inferred_from_t2", "lifecycle_outcome_label", "chronology_valid",
    "ambiguous_sequence", "realized_r", "audit_data_source",
    "execution_training_status", "feature_snapshot_json", "feature_snapshot_status", "recorded_at",
)

def ml_upsert_signal_audit_record(csv_path, signal, final_report=None, evidence_rows=None):
    """Idempotently persist one finalized signal audit, regardless of trade outcome.

    This is an audit/intelligence ledger, not a model-training label table.
    Outcome and lifecycle fields are deliberately not fed into predictive features.
    """
    import csv as _csv
    signal = signal if isinstance(signal, dict) else {}
    report = dict(final_report) if isinstance(final_report, dict) and final_report else (
        dict(signal.get("final_report")) if isinstance(signal.get("final_report"), dict) else {}
    )
    for key in ("entry_triggered", "entry_trigger_time", "t1_hit", "t1_hit_time",
                "t2_hit", "t2_hit_time", "sl_hit", "sl_hit_time",
                "ambiguous_sequence", "realized_r", "realised_r", "verdict", "audit_status"):
        if key not in report and key in signal:
            report[key] = signal[key]
    sid = str(signal.get("signal_id") or signal.get("id") or "").strip()
    if not sid:
        return {"saved": False, "reason": "Missing canonical signal_id"}
    if not lifecycle_finalized(signal) or not signal.get("audited_at"):
        return {"saved": False, "reason": "Signal is not finalized with an audit timestamp"}
    status = str(report.get("audit_status") or signal.get("audit_state") or "FINALIZED").upper()
    lifecycle_labels = _audit_lifecycle_labels(report, signal)
    ambiguous = not lifecycle_labels["chronology_valid"]
    entry = lifecycle_labels["entry_label"] == "ENTERED"
    decisive = any(lifecycle_labels[k] in ("HIT", "INFERRED_BY_T2") for k in ("t1_label", "t2_label", "sl_label"))
    if ambiguous or not lifecycle_labels["chronology_valid"]:
        train_status = "EXCLUDED_AMBIGUOUS_CHRONOLOGY"
    elif not entry:
        train_status = "EXCLUDED_NO_EXECUTED_ENTRY"
    elif not decisive:
        train_status = "EXCLUDED_UNRESOLVED_SESSION"
    elif str(signal.get("direction") or "").upper() != "LONG":
        train_status = "EXCLUDED_LONG_ONLY_POLICY"
    else:
        # The supervised learner still independently verifies a filled paper order.
        train_status = "REQUIRES_VERIFIED_PAPER_FILL"
    # Capture the latest strictly pre-signal candle feature vector. Never use
    # post-signal / post-entry candles as model inputs for this audit record.
    feature_snapshot = {}
    feature_snapshot_status = "UNAVAILABLE_NO_PRE_SIGNAL_EVIDENCE"
    try:
        signal_dt = datetime.strptime(
            str(signal.get("signal_date") or "") + " " + str(signal.get("signal_time") or ""),
            "%Y-%m-%d %H:%M").replace(tzinfo=IST)
        causal_rows = []
        for raw in evidence_rows or []:
            try:
                raw_dt = parse_iso_timestamp(raw.get("timestamp") or raw.get("dt") or "")
                # Upstox timestamps mark candle start; only a fully closed 5m bar
                # at or before the signal timestamp is admissible as pre-signal evidence.
                if raw_dt + timedelta(minutes=5) <= signal_dt:
                    causal_rows.append(raw)
            except Exception:
                continue
        snapshots = ml_build_candle_feature_rows(signal, causal_rows)
        if snapshots:
            last_snapshot = snapshots[-1]
            feature_snapshot = {k: last_snapshot.get(k) for k in ML_FEATURE_COLUMNS}
            feature_snapshot_status = (
                "PRE_SIGNAL_FEATURES_READY" if any(v is not None for v in feature_snapshot.values())
                else "PRE_SIGNAL_FEATURES_INCOMPLETE")
    except Exception:
        feature_snapshot_status = "UNAVAILABLE_INVALID_SIGNAL_TIME_OR_EVIDENCE"
    row = {
        "signal_id": sid,
        "symbol": str(signal.get("stock") or ""),
        "direction": str(signal.get("direction") or "").upper(),
        "signal_date": str(signal.get("signal_date") or ""),
        "signal_time": str(signal.get("signal_time") or ""),
        "created_at": str(signal.get("created_at") or ""),
        "audited_at": str(signal.get("audited_at") or report.get("audited_at") or ""),
        "finalized_at": str(signal.get("finalized_at") or ""),
        "audit_status": status,
        "verdict": str(report.get("verdict") or signal.get("final_outcome") or ""),
        "entry_triggered": int(entry),
        "entry_trigger_time": str(report.get("entry_trigger_time") or ""),
        "t1_hit": int(lifecycle_labels["t1_label"] in ("HIT", "INFERRED_BY_T2")),
        "t1_hit_time": str(report.get("t1_hit_time") or ""),
        "t2_hit": int(lifecycle_labels["t2_label"] == "HIT"),
        "t2_hit_time": str(report.get("t2_hit_time") or ""),
        "sl_hit": int(lifecycle_labels["sl_label"] == "HIT"),
        "sl_hit_time": str(report.get("sl_hit_time") or ""),
        "t1_label": lifecycle_labels["t1_label"],
        "t2_label": lifecycle_labels["t2_label"],
        "sl_label": lifecycle_labels["sl_label"],
        "post_t1_stop_hit": int(lifecycle_labels["post_t1_stop_hit"]),
        "post_t1_stop_time": lifecycle_labels["post_t1_stop_time"],
        "post_t1_stop_label": lifecycle_labels["post_t1_stop_label"],
        "t1_inferred_from_t2": int(lifecycle_labels["t1_inferred_from_t2"]),
        "lifecycle_outcome_label": lifecycle_labels["lifecycle_outcome_label"],
        "chronology_valid": int(lifecycle_labels["chronology_valid"]),
        "ambiguous_sequence": int(ambiguous or not lifecycle_labels["chronology_valid"]),
        "realized_r": report.get("realized_r", report.get("realised_r", "")),
        "audit_data_source": str(signal.get("audit_data_source") or ""),
        "execution_training_status": train_status,
        "feature_snapshot_json": json.dumps(feature_snapshot, sort_keys=True, separators=(",", ":")),
        "feature_snapshot_status": feature_snapshot_status,
        "recorded_at": now_text(),
    }
    path = Path(csv_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _SIGNAL_AUDIT_REGISTRY_LOCK:
        existing = []
        if path.exists() and path.stat().st_size:
            with path.open("r", newline="", encoding="utf-8-sig") as fh:
                reader = _csv.DictReader(fh)
                existing = list(reader)
        replaced = False
        for old in existing:
            if str(old.get("signal_id") or "").strip() == sid:
                old.update({k: str(v) if v is not None else "" for k, v in row.items()})
                replaced = True
                break
        if not replaced:
            existing.append({k: str(v) if v is not None else "" for k, v in row.items()})
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            writer = _csv.DictWriter(fh, fieldnames=SIGNAL_AUDIT_REGISTRY_COLUMNS, extrasaction="ignore")
            writer.writeheader()
            for item in existing:
                writer.writerow({k: item.get(k, "") for k in SIGNAL_AUDIT_REGISTRY_COLUMNS})
        os.replace(tmp, path)
    return {"saved": True, "inserted": not replaced, "updated": replaced,
            "signal_id": sid, "audit_status": status, "execution_training_status": train_status,
            "records": len(existing)}

def ml_signal_audit_summary(csv_path=SIGNAL_AUDIT_DATASET_FILE):
    """Summarize finalized audit coverage separately from supervised ML eligibility."""
    import csv as _csv
    path = Path(csv_path)
    if not path.exists():
        return {"ok": True, "records": 0, "statuses": {}, "execution_training_status": {},
                "reason": "Audit registry has not been created yet"}
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(_csv.DictReader(fh))
    except Exception as exc:
        return {"ok": False, "records": 0, "reason": "Audit registry read failed: " + str(exc)}
    unique = {str(r.get("signal_id") or ""): r for r in rows if str(r.get("signal_id") or "").strip()}
    statuses, training = {}, {}
    target_counts = {"T1": {}, "T2": {}, "SL": {}, "POST_T1_STOP": {}}
    for r in unique.values():
        a = str(r.get("audit_status") or "UNKNOWN")
        t = str(r.get("execution_training_status") or "UNKNOWN")
        statuses[a] = statuses.get(a, 0) + 1
        training[t] = training.get(t, 0) + 1
        for key, column in (("T1", "t1_label"), ("T2", "t2_label"), ("SL", "sl_label"), ("POST_T1_STOP", "post_t1_stop_label")):
            value = str(r.get(column) or "NOT_RECORDED")
            target_counts[key][value] = target_counts[key].get(value, 0) + 1
    return {"ok": True, "records": len(unique), "statuses": statuses,
            "execution_training_status": training, "target_label_counts": target_counts,
            "reason": "One idempotent registry record per finalized signal"}

def ml_resolve_dataset_path(user_path=""):
    """Resolve the training CSV across app-private and common Android shared folders."""
    filename = "signal_doctor_ml_candle_training.csv"
    raw = str(user_path or "").strip().strip('"').strip("'")
    candidates = []
    if raw:
        candidates.append(Path(raw).expanduser())
    candidates.extend([
        BASE_DIR / filename,
        Path("/storage/emulated/0/Download") / filename,
        Path("/storage/emulated/0/Documents") / filename,
        Path("/storage/emulated/0") / filename,
        Path("/sdcard/Download") / filename,
        Path("/sdcard/Documents") / filename,
        Path.home() / "storage" / "shared" / "Download" / filename,
    ])
    seen = set()
    for candidate in candidates:
        try:
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate.resolve()
        except (OSError, RuntimeError):
            continue
    return None

def ml_candle_behaviour(row, direction="LONG"):
    """Direction-normalized evidence score; heuristic only, never a win probability."""
    d = str(direction or "LONG").upper()
    if d not in ("LONG", "SHORT"):
        d = "LONG"
    def val(k):
        return _num((row or {}).get(k))
    body = val("body_pct")
    close_pos = val("close_position_pct")
    momentum = val("momentum_pct")
    accel = val("momentum_acceleration_pct")
    vol = val("volume_ratio20")
    ema9 = val("ema9_slope_pct")
    ema20 = val("ema20_slope_pct")
    upper = val("upper_wick_pct")
    lower = val("lower_wick_pct")
    aligned_close = close_pos if d == "LONG" else (100.0-close_pos if close_pos is not None else None)
    adverse_wick = upper if d == "LONG" else lower
    aligned_mom = momentum if d == "LONG" else (-momentum if momentum is not None else None)
    aligned_accel = accel if d == "LONG" else (-accel if accel is not None else None)
    aligned_ema9 = ema9 if d == "LONG" else (-ema9 if ema9 is not None else None)
    aligned_ema20 = ema20 if d == "LONG" else (-ema20 if ema20 is not None else None)
    parts, weights = [], []
    if body is not None:
        parts.append(min(1.0, max(0.0, body/65.0)) * 20.0 * (1 if aligned_close is None or aligned_close >= 50 else -1)); weights.append(20)
    if aligned_close is not None:
        parts.append(((aligned_close-50.0)/50.0)*20.0); weights.append(20)
    if adverse_wick is not None:
        parts.append((1.0-min(1.0,max(0.0,adverse_wick/60.0)))*10.0); weights.append(10)
    if aligned_mom is not None:
        parts.append(max(-1.0,min(1.0,aligned_mom/0.5))*15.0); weights.append(15)
    if aligned_accel is not None:
        parts.append(max(-1.0,min(1.0,aligned_accel/0.2))*10.0); weights.append(10)
    if vol is not None:
        parts.append(max(-1.0,min(1.0,(vol-1.0)/1.5))*10.0); weights.append(10)
    if aligned_ema9 is not None:
        parts.append(max(-1.0,min(1.0,aligned_ema9/0.3))*7.5); weights.append(7.5)
    if aligned_ema20 is not None:
        parts.append(max(-1.0,min(1.0,aligned_ema20/0.3))*7.5); weights.append(7.5)
    coverage = sum(weights)
    if not coverage:
        return {"score": None, "coverage_pct": 0, "behaviour": "INSUFFICIENT_EVIDENCE", "direction": d, "is_probability": False}
    # Re-center the weighted evidence so missing features do not act as bearish evidence.
    score = max(0.0, min(100.0, 50.0 + (sum(parts)/coverage)*50.0))
    if coverage < 35:
        label = "INSUFFICIENT_EVIDENCE"
    elif score >= 70:
        label = "DIRECTIONAL_CONTINUATION_EVIDENCE"
    elif score >= 57:
        label = "SUPPORTIVE_EVIDENCE"
    elif score <= 30:
        label = "ADVERSE_DIRECTIONAL_EVIDENCE"
    elif score <= 43:
        label = "WEAKENING_EVIDENCE"
    else:
        label = "MIXED_OR_NEUTRAL_EVIDENCE"
    return {"score": round(score, 1), "coverage_pct": round(coverage, 1), "behaviour": label, "direction": d, "is_probability": False, "note": "Evidence ranking only; not a prediction or trade instruction"}

def ml_predict_outcome(features, model_path=None):
    """Return a research-only model class, never a trade instruction or calibrated probability."""
    path = Path(model_path or ML_MODEL_FILE)
    if not path.exists():
        return {"available": False, "predicted_class": None, "reason": "NO_TRAINED_MODEL"}
    try:
        import pickle
        import numpy as np
        with path.open("rb") as fh:
            payload = pickle.load(fh)
        columns = payload.get("features", [])
        model = payload.get("model")
        if not model or tuple(columns) != tuple(ML_FEATURE_COLUMNS):
            return {"available": False, "predicted_class": None, "reason": "MODEL_SCHEMA_MISMATCH"}
        vector = [_num((features or {}).get(k)) for k in columns]
        if not any(v is not None for v in vector):
            return {"available": False, "predicted_class": None, "reason": "NO_FEATURE_EVIDENCE"}
        x = np.asarray([[np.nan if v is None else float(v) for v in vector]], dtype=float)
        label = str(model.predict(x)[0])
        return {"available": True, "predicted_class": label, "reason": "RESEARCH_ONLY_NOT_A_TRADE_DECISION", "trained_at": payload.get("trained_at"), "test_balanced_accuracy": payload.get("test_balanced_accuracy")}
    except Exception as exc:
        return {"available": False, "predicted_class": None, "reason": "MODEL_INFERENCE_FAILED: " + str(exc)}


def ml_build_candle_feature_rows(signal, evidence_rows):
    """Build causal, per-candle features using only the candle and earlier candles."""
    import math
    rows = []
    closes, volumes, trs = [], [], []
    ema9 = ema20 = ema50 = None
    prev_close = None
    alpha9, alpha20, alpha50 = 2/10, 2/21, 2/51
    previous_momentum = None
    for raw in sorted(evidence_rows or [], key=lambda x: str(x.get("timestamp", ""))):
        try:
            o,h,l,c = (float(raw[k]) for k in ("open","high","low","close"))
            v = max(0.0, float(raw.get("volume") or 0))
            if min(o,h,l,c) <= 0 or h < max(o,l,c) or l > min(o,c):
                continue
        except Exception:
            continue
        rng=max(h-l, 1e-12); body=abs(c-o)/rng*100
        upper=max(0.0,h-max(o,c))/rng*100
        lower=max(0.0,min(o,c)-l)/rng*100
        close_pos=(c-l)/rng*100
        momentum=((c-prev_close)/prev_close*100) if prev_close else None
        accel=(momentum-previous_momentum) if momentum is not None and previous_momentum is not None else None
        ema9=c if ema9 is None else alpha9*c+(1-alpha9)*ema9
        ema20=c if ema20 is None else alpha20*c+(1-alpha20)*ema20
        ema50=c if ema50 is None else alpha50*c+(1-alpha50)*ema50
        volume_sma=(sum(volumes[-20:])/len(volumes[-20:])) if volumes else None
        vol_ratio=(v/volume_sma) if volume_sma and volume_sma>0 else None
        tr=max(h-l, abs(h-prev_close), abs(l-prev_close)) if prev_close is not None else h-l
        trs.append(tr)
        atr=(sum(trs[-14:])/len(trs[-14:])) if trs else None
        def pct_delta(a,b): return ((a-b)/b*100) if b not in (None,0) else None
        rows.append({
            "dataset_version":"1.0", "timeframe":"5M_TRACKED", "signal_id":str(signal.get("signal_id") or signal.get("id") or ""),
            "symbol":str(signal.get("stock") or ""), "direction":str(signal.get("direction") or "LONG").upper(),
            "signal_date":str(signal.get("signal_date") or ""), "signal_time":str(signal.get("signal_time") or ""),
            "timestamp":str(raw.get("timestamp") or raw.get("dt") or ""),
            "open":o,"high":h,"low":l,"close":c,"volume":v,
            "body_pct":body,"upper_wick_pct":upper,"lower_wick_pct":lower,"close_position_pct":close_pos,
            "momentum_pct":momentum,"momentum_acceleration_pct":accel,"volume_ratio20":vol_ratio,
            "ema9_slope_pct":pct_delta(ema9, rows[-1].get("ema9") if rows else None),
            "ema20_slope_pct":pct_delta(ema20, rows[-1].get("ema20") if rows else None),
            "close_vs_ema9_pct":pct_delta(c,ema9),"close_vs_ema20_pct":pct_delta(c,ema20),
            "consecutive_bullish":(int(rows[-1].get("consecutive_bullish",0))+1 if c>o and rows else (1 if c>o else 0)),
            "consecutive_bearish":(int(rows[-1].get("consecutive_bearish",0))+1 if c<o and rows else (1 if c<o else 0)),
            "atr14_pct":(atr/c*100) if atr is not None and c else None,
            "grade_score": grade_score_value(
                (signal.get("technical_quality") or {}).get("grade")
                if isinstance(signal.get("technical_quality"), dict)
                else signal.get("quality_grade") or signal.get("grade")),
            "grade_data_completeness": safe_float(
                (signal.get("technical_quality") or {}).get("data_quality")
                if isinstance(signal.get("technical_quality"), dict)
                else signal.get("data_completeness"), None),
            "grade_gate_passed": int(bool(
                (signal.get("technical_quality") or {}).get("gates_passed")
                if isinstance(signal.get("technical_quality"), dict)
                else signal.get("quality_gates_passed"))),
            "ema9":ema9,"ema20":ema20,"ema50":ema50,
            "entry":signal.get("entry"),"stop_loss":signal.get("sl"),"target1":signal.get("t1"),"target2":signal.get("t2"),
            "entry_triggered_asof":int(bool(raw.get("entry_triggered"))),
            "t1_hit_asof":int(bool(raw.get("t1_hit"))),"t2_hit_asof":int(bool(raw.get("t2_hit"))),
            "sl_hit_asof":int(bool(raw.get("sl_hit"))),"ambiguous_asof":int(bool(raw.get("ambiguous"))),
            "fill_price_asof":raw.get("fill_price"),"evidence_quality":raw.get("evidence_quality","COMPLETE"),
            "final_outcome_label":"","label_status":"PENDING_AUDIT","finalized_at":""
        })
        closes.append(c); volumes.append(v)
        previous_momentum=momentum; prev_close=c
    return rows


def ml_upsert_audited_signal(csv_path, signal, evidence_rows, final_report):
    """Persist causal pre-signal features with independently audited T1/T2/SL labels.

    The all-signal registry records every finalized signal. This supervised execution
    dataset remains restricted to verified LONG paper fills and unambiguous outcomes.
    """
    import csv as _csv
    report = final_report if isinstance(final_report, dict) else {}
    signal = signal if isinstance(signal, dict) else {}
    if str(signal.get("direction", "")).upper() != "LONG":
        return {"added": 0, "eligible": False, "reason": "LONG-only execution learner excludes SHORT samples; all-signal audit remains recorded"}
    if not lifecycle_finalized(signal) or not signal.get("audited_at"):
        return {"added": 0, "eligible": False, "reason": "Only finalized, timestamped execution audits may enter outcome training"}
    labels = _audit_lifecycle_labels(report, signal)
    if labels["label_status"] != "AUDITED_FINAL" or not labels["chronology_valid"]:
        return {"added": 0, "eligible": False, "reason": "Ambiguous or contradictory event chronology excluded from supervised training; labels retained in audit registry"}
    if not report.get("entry_triggered"):
        return {"added": 0, "eligible": False, "reason": "No executed entry; target labels recorded as NOT_TRIGGERED in all-signal audit registry"}
    label = labels["lifecycle_outcome_label"]
    if label == "UNRESOLVED":
        return {"added": 0, "eligible": False, "reason": "Finalized audit has no decisive target/stop or realized-R outcome"}
    try:
        backend_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as _db:
            _paper = _db.execute(
                "SELECT 1 FROM wallet_orders WHERE signal_id=? AND status='FILLED' AND side='BUY' LIMIT 1",
                (str(signal.get("signal_id") or signal.get("id") or ""),)).fetchone()
        if not _paper:
            return {"added": 0, "eligible": False, "reason": "No verified LONG paper fill exists; target labels are audited separately, execution training remains excluded"}
    except Exception as _exc:
        return {"added": 0, "eligible": False, "reason": "Paper execution verification failed closed: " + str(_exc)}

    generated = ml_build_candle_feature_rows(signal, evidence_rows)
    if not generated:
        return {"added": 0, "eligible": False, "reason": "No valid causal candle feature rows available"}
    path = Path(csv_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing, fieldnames = [], []
    if path.exists() and path.stat().st_size:
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            reader = _csv.DictReader(fh)
            fieldnames = list(reader.fieldnames or [])
            existing = list(reader)
    extra_columns = ["t1_label", "t2_label", "sl_label", "lifecycle_outcome_label",
                     "entry_label", "t1_hit_time", "t2_hit_time", "sl_hit_time", "post_t1_stop_hit",
                     "post_t1_stop_time", "post_t1_stop_label", "t1_inferred_from_t2", "chronology_valid"]
    if not fieldnames:
        fieldnames = list(generated[0].keys())
    for key in list(generated[0].keys()) + extra_columns:
        if key not in fieldnames:
            fieldnames.append(key)
    sid = str(signal.get("signal_id") or signal.get("id") or "")
    now = str(signal.get("audited_at") or now_text())
    target_values = {
        "final_outcome_label": label,
        "label_status": "AUDITED_FINAL",
        "finalized_at": now,
        "entry_label": labels["entry_label"],
        "t1_label": labels["t1_label"], "t2_label": labels["t2_label"], "sl_label": labels["sl_label"],
        "lifecycle_outcome_label": label,
        "t1_hit_time": labels["t1_hit_time"], "t2_hit_time": labels["t2_hit_time"],
        "sl_hit_time": labels["sl_hit_time"],
        "post_t1_stop_hit": int(labels["post_t1_stop_hit"]),
        "post_t1_stop_time": labels["post_t1_stop_time"],
        "post_t1_stop_label": labels["post_t1_stop_label"],
        "t1_inferred_from_t2": int(labels["t1_inferred_from_t2"]), "chronology_valid": 1,
    }
    matching = [r for r in existing if str(r.get("signal_id") or "") == sid]
    if matching:
        for row in existing:
            if str(row.get("signal_id") or "") == sid:
                row.update(target_values)
        added = 0
    else:
        for row in generated:
            row.update(target_values)
        existing.extend(generated)
        added = len(generated)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = _csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in existing:
            writer.writerow({k: row.get(k, "") for k in fieldnames})
    os.replace(tmp, path)
    return {"added": added, "eligible": True, "label": label,
            "t1_label": labels["t1_label"], "t2_label": labels["t2_label"], "sl_label": labels["sl_label"],
            "signal_id": sid, "rows": len(generated)}


def ml_audit_dataset(csv_path):
    """Audit dataset and label sufficiency without training on incomplete outcomes."""
    import csv as _csv
    path = Path(csv_path)
    if not path.exists():
        return {"ok": False, "reason": "Dataset not found: " + str(path)}
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(_csv.DictReader(fh))
    except Exception as exc:
        return {"ok": False, "reason": "CSV read failed: " + str(exc)}
    signals = {}
    labels_by_signal = {}
    pending = audited = 0
    for row in rows:
        sid = str(row.get("signal_id") or "").strip()
        if sid:
            signals.setdefault(sid, row)
        status = str(row.get("label_status") or "").upper()
        label = str(row.get("final_outcome_label") or "").strip().upper()
        if status == "AUDITED_FINAL" and label:
            audited += 1
            if sid:
                labels_by_signal.setdefault(sid, set()).add(label)
        else:
            pending += 1
    clean_labels = {sid: next(iter(labels)) for sid, labels in labels_by_signal.items() if len(labels) == 1}
    inconsistent = [sid for sid, labels in labels_by_signal.items() if len(labels) != 1]
    class_counts = {}
    for label in clean_labels.values():
        class_counts[label] = class_counts.get(label, 0) + 1
    directions = {}
    target_label_counts = {"T1": {}, "T2": {}, "SL": {}, "POST_T1_STOP": {}}
    for row in signals.values():
        d = str(row.get("direction") or "UNKNOWN").upper(); directions[d] = directions.get(d, 0) + 1
        for key, column in (("T1", "t1_label"), ("T2", "t2_label"), ("SL", "sl_label"),
                            ("POST_T1_STOP", "post_t1_stop_label")):
            value = str(row.get(column) or "NOT_RECORDED").upper()
            target_label_counts[key][value] = target_label_counts[key].get(value, 0) + 1
    eligible = len(clean_labels) >= 20 and len(class_counts) >= 2 and min(class_counts.values() or [0]) >= 5 and not inconsistent
    return {"ok": True, "rows": len(rows), "signals": len(signals), "audited_rows": audited, "pending_rows": pending, "audited_signals": len(clean_labels), "class_counts": class_counts, "directions": directions, "target_label_counts": target_label_counts, "inconsistent_signal_labels": len(inconsistent), "train_eligible": eligible, "reason": "Sufficient audited independent signals and classes" if eligible else "Training blocked: need >=20 audited signals, >=2 outcome classes, >=5 signals per class, and consistent labels per signal"}

def ml_train_dataset(csv_path, model_path=None):
    """Group-split by signal_id; no lifecycle/outcome fields enter model features."""
    audit = ml_audit_dataset(csv_path)
    if not audit.get("ok"):
        return audit
    if not audit.get("train_eligible"):
        return {**audit, "trained": False, "reason": audit.get("reason")}
    try:
        import csv as _csv, pickle
        import numpy as np
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.impute import SimpleImputer
        from sklearn.pipeline import Pipeline
        from sklearn.metrics import balanced_accuracy_score
        with Path(csv_path).open("r", newline="", encoding="utf-8-sig") as fh:
            rows = list(_csv.DictReader(fh))
        X, y, groups, group_dates = [], [], [], {}
        labels_by_signal = {}
        for r in rows:
            sid = str(r.get("signal_id") or "").strip()
            label = str(r.get("final_outcome_label") or "").strip().upper()
            if str(r.get("label_status") or "").upper() != "AUDITED_FINAL" or not sid or not label:
                continue
            labels_by_signal.setdefault(sid, set()).add(label)
            date_text = str(r.get("signal_date") or r.get("finalized_at") or "")
            if date_text:
                group_dates[sid] = min(group_dates.get(sid, date_text), date_text)
        valid = {sid: next(iter(v)) for sid, v in labels_by_signal.items() if len(v) == 1}
        for r in rows:
            sid = str(r.get("signal_id") or "").strip()
            if sid not in valid or str(r.get("label_status") or "").upper() != "AUDITED_FINAL":
                continue
            vals = []
            for k in ML_FEATURE_COLUMNS:
                n = _num(r.get(k)); vals.append(float(n) if n is not None else np.nan)
            X.append(vals); y.append(valid[sid]); groups.append(sid)
        X, y, groups = np.asarray(X, dtype=float), np.asarray(y), np.asarray(groups)
        # Chronological holdout at signal level: every candle from one signal stays
        # on one side of the boundary. No random row split and no signal leakage.
        ordered_groups = sorted(set(groups), key=lambda sid: (group_dates.get(sid, "9999"), sid))
        cut = max(1, min(len(ordered_groups)-1, int(len(ordered_groups) * 0.75)))
        train_groups, test_groups = set(ordered_groups[:cut]), set(ordered_groups[cut:])
        train_idx = np.asarray([i for i, sid in enumerate(groups) if sid in train_groups], dtype=int)
        test_idx = np.asarray([i for i, sid in enumerate(groups) if sid in test_groups], dtype=int)
        if len(set(y[train_idx])) < 2 or len(set(y[test_idx])) < 2:
            return {**audit, "trained": False, "reason": "Chronological holdout does not contain every outcome class in both train and test periods; collect more dated audited signals"}
        model = Pipeline([("imputer", SimpleImputer(strategy="median", add_indicator=True)), ("classifier", RandomForestClassifier(n_estimators=300, min_samples_leaf=3, class_weight="balanced_subsample", random_state=42, n_jobs=-1))])
        model.fit(X[train_idx], y[train_idx])
        score = float(balanced_accuracy_score(y[test_idx], model.predict(X[test_idx])))
        out = Path(model_path or ML_MODEL_FILE)
        tmp = out.with_suffix(out.suffix + ".tmp")
        with tmp.open("wb") as fh:
            pickle.dump({"model": model, "features": list(ML_FEATURE_COLUMNS), "trained_at": now_text(), "group_split": True, "chronological_holdout": True, "test_balanced_accuracy": score, "training_signals": sorted(set(groups[train_idx]))}, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, out)
        return {**audit, "trained": True, "model_path": str(out), "test_balanced_accuracy": round(score, 4), "training_signal_count": len(set(groups[train_idx])), "test_signal_count": len(set(groups[test_idx]))}
    except ImportError as exc:
        return {**audit, "trained": False, "reason": "scikit-learn/numpy unavailable: " + str(exc)}
    except Exception as exc:
        return {**audit, "trained": False, "reason": "Training failed safely: " + str(exc)}


def paper_trade_feedback_to_ml(signal_snapshot, trade_report, account_id="default"):
    """Idempotently connect a closed virtual-wallet trade to both audited ML datasets.

    Only an existing FILLED paper BUY, a completed wallet exit, and an unambiguous
    target/stop result are eligible. Missing candle evidence is recorded as a safe
    skip; it is never fabricated from the exit price.
    """
    signal = dict(signal_snapshot or {})
    report = dict(trade_report or {})
    sid = str(signal.get("signal_id") or signal.get("id") or "").strip()
    if not sid:
        return {"saved": False, "reason": "MISSING_SIGNAL_ID"}
    if str(signal.get("direction", "")).upper() != "LONG":
        return {"saved": False, "reason": "LONG_ONLY_POLICY"}
    if not report.get("entry_triggered") or report.get("ambiguous_sequence"):
        return {"saved": False, "reason": "ENTRY_OR_SEQUENCE_NOT_VERIFIED"}
    label = ("T2_HIT" if report.get("t2_hit") else "T1_HIT" if report.get("t1_hit")
             else "SL_HIT" if report.get("sl_hit") else "")
    if not label:
        return {"saved": False, "reason": "NO_DECISIVE_OUTCOME"}
    audited_at = str(report.get("audited_at") or now_text())
    signal.update({"signal_id": sid, "id": sid, "is_finalized": True,
                   "status": "CLOSED", "audit_state": "FINALIZED",
                   "completed_at": signal.get("completed_at") or audited_at,
                   "audited_at": audited_at,
                   "entry_triggered_at": signal.get("entry_triggered_at") or report.get("entry_trigger_time") or audited_at})
    # 5-minute causal evidence is the primary feature source for the existing ML model.
    try:
        evidence_map = _load_json_map(CANDLE_TRACK_FILE)
        evidence_rows = evidence_map.get(sid, []) if isinstance(evidence_map, dict) else []
    except Exception as exc:
        evidence_rows = []
        backend_record_error("PAPER_ML_5M_EVIDENCE_READ", exc)
    # 1-minute evidence is used only by the existing 3/5/10 sequence feature builder.
    try:
        one_map = _load_json_map(CANDLE_1M_TRACK_FILE)
        one_rows = one_map.get(sid, []) if isinstance(one_map, dict) else []
    except Exception as exc:
        one_rows = []
        backend_record_error("PAPER_ML_1M_EVIDENCE_READ", exc)

    report.setdefault("entry_trigger_time", signal.get("entry_triggered_at"))
    report.setdefault("realized_r", report.get("realised_r"))
    ml_result = ml_upsert_audited_signal(ML_DATASET_FILE, signal, evidence_rows, report)
    # Primary lifecycle model: T1-before-SL probability only.
    # Generic candle classifier and 3/5/10 sequence models remain available as
    # manually invoked research tools; they do not retrain on every lifecycle close.
    winp_train_result = None
    if ml_result.get("eligible") and int(ml_result.get("added", 0) or 0) > 0:
        winp_train_result = winp_train_dataset(ML_DATASET_FILE)

    # Preserve the 1-minute sequence dataset for research and later offline review.
    # Automatic multi-model training is intentionally disabled in the live lifecycle.
    sequence_result = sequence_upsert_audited_signal(
        SEQUENCE_DATASET_FILE, signal, one_rows, report)
    sequence_train_result = {"trained": False, "reason": "RESEARCH_ONLY_MANUAL_TRAINING"}

    # Canonical outcome ledger is the durable join point for reports and later reviews.
    lifecycle_learning_upsert(signal, stage="PAPER_TRADE_FINAL_AUDIT", report=report,
        features={"supervised_ml_eligible": bool(ml_result.get("eligible")),
                  "supervised_ml_status": ("ELIGIBLE_LABELLED_SAMPLE" if ml_result.get("eligible")
                      else "NOT_ELIGIBLE: " + str(ml_result.get("reason", "gate")))})
    backend_upsert_audited_outcome(sid, label, report.get("realized_r"), {
        "source": "AUTO_PAPER_WALLET", "signal_id": sid, "outcome_label": label,
        "audited_at": audited_at, "realized_r": report.get("realized_r"),
        "evidence_5m_rows": len(evidence_rows or []),
        "evidence_1m_rows": len(one_rows or []),
        "ml_dataset": ml_result, "sequence_dataset": sequence_result,
    })
    event_payload = {"outcome_label": label, "ml_eligible": bool(ml_result.get("eligible")),
                     "ml_rows_added": ml_result.get("added", 0),
                     "sequence_eligible": bool(sequence_result.get("eligible")),
                     "sequence_rows_added": sequence_result.get("added", 0)}
    canonical_event_append(signal, "PAPER_ML_FEEDBACK_PROCESSED", event_payload,
                           event_time=audited_at, state="PAPER_ML_FEEDBACK_PROCESSED")
    return {"saved": bool(ml_result.get("eligible") or sequence_result.get("eligible")),
            "signal_id": sid, "label": label,
            "ml_dataset": ml_result, "ml_training": ml_train_result,
            "win_probability_training": winp_train_result,
            "sequence_dataset": sequence_result, "sequence_training": sequence_train_result,
            "evidence_5m_rows": len(evidence_rows or []),
            "evidence_1m_rows": len(one_rows or [])}


# ============================================================
# V5.4.19 — WIN PROBABILITY ENGINE (T1 BEFORE SL)
# Independent prediction layer; never mutates signal grade or lifecycle.
# ============================================================
WINP_MODEL_FILE = BASE_DIR / "signal_doctor_win_probability.pkl"
WINP_LABEL_POSITIVE = {"T1_HIT", "T2_HIT", "SL_AFTER_T1"}  # T1 was reached before any later SL
WINP_LABEL_NEGATIVE = {"SL_HIT"}
WINP_MIN_SIGNALS = 40
WINP_MIN_PER_CLASS = 10


def winp_collect_signal_samples(csv_path):
    """One pre-entry snapshot per independently audited signal; exclude ambiguous/no-entry.

    Only the earliest causal row before entry/target/SL is eligible. Outcome and lifecycle
    columns are labels/filters only and are never passed to the estimator.
    """
    import csv as _csv
    path = Path(csv_path)
    if not path.is_file():
        return {"ok": False, "reason": "Training CSV not found: " + str(path), "samples": []}
    by_signal = {}
    try:
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            for row in _csv.DictReader(fh):
                sid = str(row.get("signal_id") or "").strip()
                label = str(row.get("final_outcome_label") or "").strip().upper()
                status = str(row.get("label_status") or "").strip().upper()
                if not sid or status != "AUDITED_FINAL" or label not in (WINP_LABEL_POSITIVE | WINP_LABEL_NEGATIVE):
                    continue
                if str(row.get("ambiguous_asof") or "0").strip().lower() in ("1", "true", "yes"):
                    continue
                # A signal-level positive/negative label is accepted only when the CSV
                # explicitly records a pre-entry snapshot. Missing lifecycle evidence is
                # not silently interpreted as "not entered".
                if "entry_triggered_asof" not in row or str(row.get("entry_triggered_asof") or "").strip().lower() not in ("0", "false", "no"):
                    continue
                if any(str(row.get(k) or "0").strip().lower() in ("1", "true", "yes")
                       for k in ("t1_hit_asof", "t2_hit_asof", "sl_hit_asof")):
                    continue
                date_value = str(row.get("signal_date") or row.get("timestamp") or "").strip()
                if not date_value:
                    continue  # chronology is mandatory for a leakage-safe holdout
                current = by_signal.setdefault(sid, {"label": 1 if label in WINP_LABEL_POSITIVE else 0,
                                                     "date": date_value,
                                                     "rows": []})
                if current["label"] != (1 if label in WINP_LABEL_POSITIVE else 0):
                    current["conflict"] = True
                current["rows"].append(row)
    except Exception as exc:
        return {"ok": False, "reason": "CSV read failed: " + str(exc), "samples": []}

    samples = []
    for sid, item in by_signal.items():
        if item.get("conflict"):
            continue
        eligible = sorted(item["rows"], key=lambda r: str(r.get("timestamp") or ""))
        if not eligible:
            continue
        # Earliest available pre-entry snapshot avoids choosing a later, outcome-informed bar.
        row = eligible[0]
        values = {k: _num(row.get(k)) for k in ML_FEATURE_COLUMNS}
        if not any(v is not None for v in values.values()):
            continue
        samples.append({"signal_id": sid, "date": item["date"], "label": int(item["label"]), "features": values})
    samples.sort(key=lambda x: (x["date"], x["signal_id"]))
    counts = {"T1_BEFORE_SL": sum(x["label"] == 1 for x in samples),
              "SL_BEFORE_T1": sum(x["label"] == 0 for x in samples)}
    return {"ok": True, "samples": samples, "sample_count": len(samples), "class_counts": counts,
            "excluded_or_unusable_signals": max(0, len(by_signal) - len(samples))}


def winp_audit_dataset(csv_path):
    data = winp_collect_signal_samples(csv_path)
    if not data.get("ok"):
        return data
    counts = data.get("class_counts", {})
    eligible = (data.get("sample_count", 0) >= WINP_MIN_SIGNALS and
                min(counts.get("T1_BEFORE_SL", 0), counts.get("SL_BEFORE_T1", 0)) >= WINP_MIN_PER_CLASS)
    data["train_eligible"] = bool(eligible)
    data["reason"] = ("Eligible: independent audited pre-entry snapshots with both outcomes" if eligible else
        f"Training blocked: need at least {WINP_MIN_SIGNALS} unique audited pre-entry signals and "
        f"{WINP_MIN_PER_CLASS} examples in each class; current={data.get('sample_count', 0)}, classes={counts}")
    return data


def win_probability_predict(features, model_path=None):
    """Hybrid calibrated ML + empirical prior. None probability until a valid model exists."""
    path = Path(model_path or WINP_MODEL_FILE)
    if not path.is_file():
        return {"available": False, "probability_pct": None, "status": "NOT_TRAINED",
                "reason": "Win Probability Engine has no trained model; audit and train audited history first.",
                "outcome_definition": "T1_BEFORE_SL"}
    try:
        import pickle
        import numpy as np
        with path.open("rb") as fh:
            payload = pickle.load(fh)
        if tuple(payload.get("features", ())) != tuple(ML_FEATURE_COLUMNS) or payload.get("outcome") != "T1_BEFORE_SL":
            return {"available": False, "probability_pct": None, "status": "MODEL_SCHEMA_MISMATCH",
                    "reason": "Saved probability model schema/outcome does not match this engine."}
        vals = [_num((features or {}).get(k)) for k in ML_FEATURE_COLUMNS]
        coverage = sum(v is not None for v in vals) / float(len(ML_FEATURE_COLUMNS))
        if coverage < 0.50:
            return {"available": False, "probability_pct": None, "status": "INSUFFICIENT_FEATURES",
                    "feature_coverage_pct": round(coverage * 100, 1),
                    "reason": "Less than 50% of causal model features are available."}
        x = np.asarray([[np.nan if v is None else float(v) for v in vals]], dtype=float)
        model = payload["model"]
        classes = list(model.classes_)
        if 1 not in classes:
            return {"available": False, "probability_pct": None, "status": "MODEL_CLASS_MISSING",
                    "reason": "Positive T1-before-SL class missing from trained model."}
        ml_p = float(model.predict_proba(x)[0][classes.index(1)])
        prior = float(payload.get("training_prior", 0.5))
        n = max(0, int(payload.get("training_signal_count", 0)))
        # Bayesian-style shrinkage: the empirical prior has more influence with small samples;
        # the calibrated ML estimate gains weight as independent training history grows.
        ml_weight = min(0.85, max(0.20, n / float(n + 40)))
        blended = ml_weight * ml_p + (1.0 - ml_weight) * prior
        return {"available": True, "probability_pct": round(max(0.0, min(1.0, blended)) * 100, 1),
                "ml_probability_pct": round(ml_p * 100, 1), "historical_prior_pct": round(prior * 100, 1),
                "ml_weight_pct": round(ml_weight * 100, 1), "feature_coverage_pct": round(coverage * 100, 1),
                "status": "HYBRID_CALIBRATED_ESTIMATE", "outcome_definition": "T1_BEFORE_SL",
                "training_signal_count": n, "trained_at": payload.get("trained_at"),
                "test_brier_score": payload.get("test_brier_score"),
                "baseline_brier_score": payload.get("baseline_brier_score"),
                "test_balanced_accuracy": payload.get("test_balanced_accuracy"),
                "reason": "Calibrated ML estimate shrunk toward the training-period T1-before-SL base rate."}
    except Exception as exc:
        return {"available": False, "probability_pct": None, "status": "INFERENCE_FAILED",
                "reason": "Probability inference failed safely: " + str(exc)}


# V5.4.45 — ML-FIRST PRE-ENTRY VALIDATION POLICY
# The trained T1-before-SL model is the predictive authority; deterministic
# integrity/risk checks remain non-negotiable safety constraints.
ML_VALIDATION_REJECT_BELOW_PCT = 45.0
ML_VALIDATION_REVIEW_BELOW_PCT = 60.0

def ml_validation_gate(win_probability, data_fresh=True):
    """Return an ML-based pre-entry verdict without weakening hard safety gates."""
    wp = win_probability if isinstance(win_probability, dict) else {}
    if data_fresh is not True:
        return {"status": "BLOCKED_DATA_INTEGRITY", "eligible": False,
                "probability_pct": wp.get("probability_pct"),
                "reason": "Freshness is stale or unverified; ML cannot override data-integrity protection."}
    if not wp.get("available"):
        return {"status": str(wp.get("status") or "ML_MODEL_UNAVAILABLE"), "eligible": False,
                "probability_pct": None,
                "reason": "ML validation unavailable: " + str(wp.get("reason") or "Train and validate the T1-before-SL model first.")}
    probability = _num(wp.get("probability_pct"))
    if probability is None or not 0 <= probability <= 100:
        return {"status": "INVALID_ML_OUTPUT", "eligible": False, "probability_pct": None,
                "reason": "ML probability is missing or outside the valid 0–100 range."}
    brier = _num(wp.get("test_brier_score"))
    baseline = _num(wp.get("baseline_brier_score"))
    if brier is None or baseline is None:
        return {"status": "MODEL_VALIDATION_METRICS_MISSING", "eligible": False,
                "probability_pct": probability,
                "reason": "ML model has no auditable chronological holdout Brier metrics; retrain before using it for validation."}
    if brier >= baseline:
        return {"status": "MODEL_NOT_BEATING_BASELINE", "eligible": False,
                "probability_pct": probability,
                "reason": f"Model calibration failed validation: test Brier {brier:.4f} is not better than baseline {baseline:.4f}."}
    if probability < ML_VALIDATION_REJECT_BELOW_PCT:
        return {"status": "ML_REJECT", "eligible": False, "probability_pct": probability,
                "reason": f"Predicted T1-before-SL probability {probability:.1f}% is below the {ML_VALIDATION_REJECT_BELOW_PCT:.0f}% rejection threshold."}
    if probability < ML_VALIDATION_REVIEW_BELOW_PCT:
        return {"status": "ML_REVIEW", "eligible": False, "probability_pct": probability,
                "reason": f"Predicted T1-before-SL probability {probability:.1f}% is in the review band; {ML_VALIDATION_REVIEW_BELOW_PCT:.0f}% is required for ML approval."}
    return {"status": "ML_PASS", "eligible": True, "probability_pct": probability,
            "reason": f"ML validation passed with {probability:.1f}% estimated probability of T1 before SL."}


def winp_train_dataset(csv_path, model_path=None):
    """Train calibrated binary model with signal-level chronological holdout."""
    audit = winp_audit_dataset(csv_path)
    if not audit.get("ok") or not audit.get("train_eligible"):
        return {**audit, "trained": False}
    try:
        import pickle
        import numpy as np
        from sklearn.ensemble import RandomForestClassifier
        from sklearn.impute import SimpleImputer
        from sklearn.pipeline import Pipeline
        from sklearn.calibration import CalibratedClassifierCV
        from sklearn.metrics import balanced_accuracy_score, brier_score_loss
        samples = audit["samples"]
        X = np.asarray([[np.nan if x["features"].get(k) is None else float(x["features"][k])
                         for k in ML_FEATURE_COLUMNS] for x in samples], dtype=float)
        y = np.asarray([x["label"] for x in samples], dtype=int)
        cut = max(1, min(len(samples)-1, int(len(samples) * 0.75)))
        X_train, X_test, y_train, y_test = X[:cut], X[cut:], y[:cut], y[cut:]
        if len(set(y_train)) < 2 or len(set(y_test)) < 2:
            return {**audit, "trained": False,
                    "reason": "Chronological 75/25 split lacks both classes in train or holdout; gather more dated audited signals."}
        test_counts = {int(k): int(v) for k, v in zip(*np.unique(y_test, return_counts=True))}
        if min(test_counts.get(0, 0), test_counts.get(1, 0)) < 3:
            return {**audit, "trained": False,
                    "reason": "Chronological holdout needs at least three independent signals per outcome class; previous active model preserved."}
        train_counts = {int(k): int(v) for k, v in zip(*np.unique(y_train, return_counts=True))}
        if min(train_counts.get(0, 0), train_counts.get(1, 0)) < 6:
            return {**audit, "trained": False, "reason": "Training period needs at least six samples per outcome class for calibration."}
        base = Pipeline([("imputer", SimpleImputer(strategy="median", add_indicator=True)),
                         ("classifier", RandomForestClassifier(n_estimators=350, min_samples_leaf=3,
                          max_features="sqrt", class_weight="balanced_subsample", random_state=42, n_jobs=-1))])
        # Sigmoid calibration is fitted only on the historical training segment.
        model = CalibratedClassifierCV(estimator=base, method="sigmoid", cv=3)
        model.fit(X_train, y_train)
        probs = model.predict_proba(X_test)[:, list(model.classes_).index(1)]
        preds = (probs >= 0.5).astype(int)
        prior = float(np.mean(y_train))
        brier = float(brier_score_loss(y_test, probs))
        baseline_brier = float(brier_score_loss(y_test, np.full(len(y_test), prior)))
        balanced = float(balanced_accuracy_score(y_test, preds))
        if not (brier < baseline_brier):
            return {**audit, "trained": False, "candidate_rejected": True,
                    "test_brier_score": round(brier, 6),
                    "baseline_brier_score": round(baseline_brier, 6),
                    "test_balanced_accuracy": round(balanced, 6),
                    "reason": "Candidate rejected: chronological holdout Brier did not beat baseline; previous active model preserved."}
        out = Path(model_path or WINP_MODEL_FILE)
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = {"model": model, "features": list(ML_FEATURE_COLUMNS), "outcome": "T1_BEFORE_SL",
                   "trained_at": now_text(), "training_prior": prior,
                   "training_signal_count": int(len(y_train)), "test_signal_count": int(len(y_test)),
                   "test_brier_score": brier, "baseline_brier_score": baseline_brier,
                   "test_balanced_accuracy": balanced, "chronological_holdout": True,
                   "training_signal_ids": [x["signal_id"] for x in samples[:cut]],
                   "test_signal_ids": [x["signal_id"] for x in samples[cut:]],
                   "label_rule": "T1_HIT, T2_HIT or SL_AFTER_T1 = positive (T1 before SL); SL_HIT before T1 = negative; ambiguous/no-entry/unresolved excluded"}
        tmp = out.with_suffix(out.suffix + ".tmp")
        with tmp.open("wb") as fh:
            pickle.dump(payload, fh, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, out)
        return {**audit, "trained": True, "model_path": str(out),
                "training_signal_count": int(len(y_train)), "test_signal_count": int(len(y_test)),
                "test_brier_score": round(brier, 4), "baseline_brier_score": round(baseline_brier, 4),
                "test_balanced_accuracy": round(balanced, 4), "training_prior_pct": round(prior*100, 1),
                "model_promoted": True}
    except ImportError as exc:
        return {**audit, "trained": False, "reason": "numpy/scikit-learn unavailable: " + str(exc)}
    except Exception as exc:
        return {**audit, "trained": False, "reason": "Win probability training failed safely: " + str(exc)}


SEQUENCE_FEATURE_KEYS = (
    "buyer_pressure","seller_pressure","avg_body_ratio","avg_upper_wick","avg_lower_wick",
    "net_return_pct","directional_efficiency","last_volume_ratio","range_compression_ratio",
    "bull_count","bear_count","trade_side_sign")
SEQUENCE_MODEL_FILES = {"3":SEQUENCE_MODEL_DIR/"model_3.pkl","5":SEQUENCE_MODEL_DIR/"model_5.pkl",
                       "10":SEQUENCE_MODEL_DIR/"model_10.pkl","unified":SEQUENCE_MODEL_DIR/"model_unified.pkl"}

def _sequence_features_at_signal(signal, one_min_rows):
    """Take only completed 1m bars available at signal timestamp (causal snapshot)."""
    try: cutoff=parse_signal_datetime(signal)
    except Exception: cutoff=None
    eligible=[]
    for row in one_min_rows or []:
        try:
            dt=parse_iso_timestamp(row.get("timestamp") or row.get("dt") or "")
            # Upstox 1m candle timestamps denote interval start; only include bars
            # whose full one-minute interval ended no later than the signal time.
            if cutoff is not None and dt+timedelta(minutes=1)>cutoff: continue
            eligible.append(dict(row))
        except Exception: continue
    eligible.sort(key=lambda x:str(x.get("timestamp") or x.get("dt") or ""))
    side=str(signal.get("direction") or "").upper()
    side_sign=1.0 if side=="LONG" else -1.0 if side=="SHORT" else 0.0
    result={n:_sequence_window_features(eligible,n) for n in (3,5,10)}
    for item in result.values():
        if item.get("available"):
            item.setdefault("features",{})["trade_side_sign"]=side_sign
    return result

def _sequence_outcome_label(report):
    """Use the same chronology-safe final outcome labels as the primary audit."""
    labels = _audit_lifecycle_labels(report if isinstance(report, dict) else {}, {})
    if not labels.get("chronology_valid") or labels.get("lifecycle_outcome_label") in ("NO_ENTRY", "UNRESOLVED", "AMBIGUOUS_CHRONOLOGY"):
        return None
    return labels.get("lifecycle_outcome_label")


def _sequence_reject(signal, reason):
    """Persist why an audited signal could not become an ML sample."""
    try:
        import csv as _csv
        path=Path(SEQUENCE_REJECTIONS_FILE); path.parent.mkdir(parents=True,exist_ok=True)
        row={"signal_id":str((signal or {}).get("signal_id") or (signal or {}).get("id") or ""),
             "symbol":str((signal or {}).get("stock") or ""),
             "signal_date":str((signal or {}).get("signal_date") or ""),
             "rejected_at":now_text(),"reason":str(reason)}
        with _STORAGE_LOCK:
            exists=path.exists() and path.stat().st_size>0
            with path.open("a",newline="",encoding="utf-8") as fh:
                writer=_csv.DictWriter(fh,fieldnames=list(row))
                if not exists: writer.writeheader()
                writer.writerow(row)
    except Exception as exc:
        backend_record_error("SEQUENCE_REJECTION_LOG",exc)
    return {"eligible":False,"added":0,"reason":str(reason)}


def sequence_dataset_diagnostics(csv_path=SEQUENCE_DATASET_FILE):
    """Explain dataset eligibility, class balance, duplicate IDs and recent sample rejections."""
    import csv as _csv
    path=Path(csv_path); rows=[]; read_error=""
    if path.exists():
        try:
            with path.open("r",newline="",encoding="utf-8-sig") as fh: rows=list(_csv.DictReader(fh))
        except Exception as exc: read_error=str(exc)
    by_id={}; pending=0; invalid_features=0; missing_ids=0
    for row in rows:
        sid=str(row.get("signal_id") or "").strip()
        if not sid: missing_ids+=1; continue
        if str(row.get("label_status") or "").upper()!="AUDITED_FINAL" or not str(row.get("outcome_label") or "").strip():
            pending+=1; continue
        by_id.setdefault(sid,[]).append(row)
    labels={}; duplicate_ids=[]
    for sid, group in by_id.items():
        distinct={str(x.get("outcome_label") or "").strip().upper() for x in group}
        if len(distinct)!=1:
            duplicate_ids.append(sid); continue
        labels[sid]=next(iter(distinct))
        if not any(str(x.get(f"s{n}_{k}") or "").strip() for x in group for n in (3,5,10) for k in SEQUENCE_FEATURE_KEYS):
            invalid_features+=1
    class_counts={}
    for label in labels.values(): class_counts[label]=class_counts.get(label,0)+1
    rejection_counts={}
    if SEQUENCE_REJECTIONS_FILE.exists():
        try:
            with SEQUENCE_REJECTIONS_FILE.open("r",newline="",encoding="utf-8-sig") as fh:
                for row in _csv.DictReader(fh):
                    why=str(row.get("reason") or "Unknown")
                    rejection_counts[why]=rejection_counts.get(why,0)+1
        except Exception: pass
    eligible=len(labels)>=30 and len(class_counts)>=2 and min(class_counts.values() or [0])>=5 and not duplicate_ids and invalid_features==0
    return {"ok":not bool(read_error),"path":str(path),"raw_rows":len(rows),"audited_signals":len(labels),
        "pending_rows":pending,"missing_signal_ids":missing_ids,"conflicting_signal_ids":len(duplicate_ids),
        "feature_empty_signals":invalid_features,"class_counts":class_counts,"rejection_counts":rejection_counts,
        "train_eligible":eligible,"reason":("Ready for chronological validation" if eligible else
        "Need >=30 unique audited signals, >=2 outcome classes, >=5 per class, consistent labels and usable features") if not read_error else read_error}


def sequence_upsert_audited_signal(csv_path, signal, one_min_rows, final_report):
    """One leakage-safe 3/5/10 snapshot per signal, labelled only after final audit."""
    import csv as _csv
    label=_sequence_outcome_label(final_report)
    if not label: return _sequence_reject(signal,"No decisive audited outcome or chronology ambiguous")
    features=_sequence_features_at_signal(signal,one_min_rows)
    if not all(features[str(n)].get("available") for n in (3,5,10)):
        return _sequence_reject(signal,"Insufficient completed 1-minute candles before signal timestamp")
    sid=str(signal.get("signal_id") or signal.get("id") or "")
    if not sid: return _sequence_reject(signal,"Missing immutable signal ID")
    fill=safe_float(final_report.get("fill_price"),safe_float(signal.get("entry"),None))
    sl=safe_float(signal.get("sl"),None); risk=abs(fill-sl) if fill is not None and sl is not None else None
    mfe_points=safe_float(final_report.get("mfe"),None); mae_points=safe_float(final_report.get("mae"),None)
    # Prefer 1-minute excursions after the audited entry timestamp; retain the
    # validator's 5m excursion only as a fallback when finer evidence is absent.
    if fill is not None and risk and risk>0:
        try:
            entry_dt=parse_iso_timestamp(final_report.get("entry_trigger_time") or "")
            entry_dt=entry_dt.replace(tzinfo=IST) if entry_dt.tzinfo is None else entry_dt.astimezone(IST)
            after=[]
            for bar in one_min_rows or []:
                dt=parse_iso_timestamp(bar.get("timestamp") or bar.get("dt") or "")
                dt=dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
                if dt>=entry_dt: after.append(bar)
            highs=[safe_float(x.get("high"),None) for x in after]; lows=[safe_float(x.get("low"),None) for x in after]
            highs=[x for x in highs if x is not None]; lows=[x for x in lows if x is not None]
            if highs and lows:
                if str(signal.get("direction")).upper()=="LONG":
                    mfe_points=max(highs)-fill; mae_points=fill-min(lows)
                else:
                    mfe_points=fill-min(lows); mae_points=max(highs)-fill
        except Exception:
            pass
    realised=safe_float(final_report.get("realized_r",final_report.get("realised_r")),None)
    row={"signal_id":sid,"symbol":str(signal.get("stock") or ""),"signal_date":str(signal.get("signal_date") or ""),
         "signal_time":str(signal.get("signal_time") or ""),"outcome_label":label,"label_status":"AUDITED_FINAL",
         "mfe_r":round(mfe_points/risk,5) if mfe_points is not None and risk and risk>0 else "",
         "mae_r":round(mae_points/risk,5) if mae_points is not None and risk and risk>0 else "",
         "realized_r":realised if realised is not None else "",
         "feature_version":"SEQ_1M_V1","label_version":"ADAPTIVE_V1"}
    for n in (3,5,10):
        item=features[str(n)]
        for k in SEQUENCE_FEATURE_KEYS: row[f"s{n}_{k}"]=item.get("features",{}).get(k)
    fields=list(row.keys()); path=Path(csv_path); path.parent.mkdir(parents=True,exist_ok=True)
    existing=[]
    if path.exists():
        with path.open("r",newline="",encoding="utf-8-sig") as fh: existing=list(_csv.DictReader(fh))
    if any(str(x.get("signal_id"))==sid for x in existing):
        return {"eligible":True,"added":0,"reason":"Signal already present; immutable sample not overwritten"}
    existing.append(row)
    tmp=path.with_suffix(path.suffix+".tmp")
    with tmp.open("w",newline="",encoding="utf-8") as fh:
        writer=_csv.DictWriter(fh,fieldnames=fields,extrasaction="ignore"); writer.writeheader(); writer.writerows(existing)
    os.replace(tmp,path)
    return {"eligible":True,"added":1,"label":label,"signal_id":sid}

def train_hybrid_sequence_models(csv_path=SEQUENCE_DATASET_FILE):
    """Train separate 3/5/10 classifiers and a unified classifier with chronological signal split."""
    import csv as _csv, pickle
    try:
        import numpy as np
        from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
        from sklearn.impute import SimpleImputer
        from sklearn.pipeline import Pipeline
        from sklearn.metrics import balanced_accuracy_score, mean_absolute_error
    except ImportError as exc: return {"trained":False,"reason":"scikit-learn/numpy unavailable: "+str(exc)}
    path=Path(csv_path)
    if not path.exists(): return {"trained":False,"reason":"Sequence outcome CSV does not exist yet"}
    with path.open("r",newline="",encoding="utf-8-sig") as fh: rows=list(_csv.DictReader(fh))
    rows=[r for r in rows if str(r.get("label_status") or "").upper()=="AUDITED_FINAL" and r.get("outcome_label")]
    grouped={}
    for r in rows:
        sid=str(r.get("signal_id") or "").strip()
        if sid: grouped.setdefault(sid,[]).append(r)
    conflicts={sid for sid,group in grouped.items() if len({str(x.get("outcome_label") or "").upper() for x in group})!=1}
    unique={sid:group[0] for sid,group in grouped.items() if sid not in conflicts}
    ordered=sorted(unique.values(),key=lambda r:(str(r.get("signal_date") or "9999"),str(r.get("signal_time") or ""),str(r.get("signal_id") or "")))
    labels={str(r.get("signal_id")):str(r.get("outcome_label")).upper() for r in ordered}
    class_counts={}
    for label in labels.values(): class_counts[label]=class_counts.get(label,0)+1
    if len(ordered)<30 or len(class_counts)<2 or min(class_counts.values() or [0])<5 or conflicts:
        return {"trained":False,"samples":len(ordered),"class_counts":class_counts,"conflicting_signals":len(conflicts),
            "reason":"Training gate: need >=30 unique audited signals, >=2 outcome classes, >=5 per class and consistent labels"}
    # Require usable feature coverage for each horizon before attempting fit.
    for n in (3,5,10):
        cols=[f"s{n}_{k}" for k in SEQUENCE_FEATURE_KEYS]
        usable=sum(any(str(r.get(c) or "").strip() for c in cols) for r in ordered)
        if usable < 30:
            return {"trained":False,"samples":len(ordered),"class_counts":class_counts,
                "reason":f"Training blocked: {usable} signals have no usable {n}-candle feature vector"}
    cut=max(1,min(len(ordered)-1,int(len(ordered)*0.75)))
    train_rows,test_rows=ordered[:cut],ordered[cut:]
    if len({r["outcome_label"] for r in train_rows})<2 or len({r["outcome_label"] for r in test_rows})<2:
        return {"trained":False,"samples":len(ordered),"reason":"Chronological train/test periods do not both contain at least two classes"}
    specs={str(n):[f"s{n}_{k}" for k in SEQUENCE_FEATURE_KEYS] for n in (3,5,10)}
    specs["unified"]=specs["3"]+specs["5"]+specs["10"]
    results={}; SEQUENCE_MODEL_DIR.mkdir(parents=True,exist_ok=True)
    for name,cols in specs.items():
        def matrix(rs):
            return np.asarray([[float(r[c]) if r.get(c) not in (None,"") else np.nan for c in cols] for r in rs],dtype=float)
        Xtr,Xte=matrix(train_rows),matrix(test_rows); ytr=np.asarray([r["outcome_label"] for r in train_rows]); yte=np.asarray([r["outcome_label"] for r in test_rows])
        model=Pipeline([("imputer",SimpleImputer(strategy="median",add_indicator=True)),
            ("classifier",RandomForestClassifier(n_estimators=300,min_samples_leaf=2,class_weight="balanced_subsample",random_state=42,n_jobs=-1))])
        model.fit(Xtr,ytr); score=float(balanced_accuracy_score(yte,model.predict(Xte)))
        regressors={}; regression_mae={}
        for target in ("mfe_r","mae_r","realized_r"):
            labelled=[r for r in ordered if r.get(target) not in (None,"")]
            if len(labelled)<30: continue
            reg_cut=max(1,min(len(labelled)-1,int(len(labelled)*0.75)))
            reg_train,reg_test=labelled[:reg_cut],labelled[reg_cut:]
            if len(reg_train)<10 or len(reg_test)<5: continue
            RXtr=matrix(reg_train); RXte=matrix(reg_test)
            rytr=np.asarray([float(r[target]) for r in reg_train]); ryte=np.asarray([float(r[target]) for r in reg_test])
            reg=Pipeline([("imputer",SimpleImputer(strategy="median",add_indicator=True)),
                ("regressor",RandomForestRegressor(n_estimators=250,min_samples_leaf=2,random_state=43,n_jobs=-1))])
            reg.fit(RXtr,rytr); regressors[target]=reg
            regression_mae[target]=round(float(mean_absolute_error(ryte,reg.predict(RXte))),4)
        out=SEQUENCE_MODEL_FILES[name]; tmp=out.with_suffix(out.suffix+".tmp")
        with tmp.open("wb") as fh: pickle.dump({"model":model,"regressors":regressors,"regression_mae":regression_mae,
            "features":cols,"model_name":name,"trained_at":now_text(),"feature_version":"SEQ_1M_V1",
            "label_version":"ADAPTIVE_V1","chronological_holdout":True,"training_signals":len(train_rows),
            "test_signals":len(test_rows),"test_balanced_accuracy":score},fh,pickle.HIGHEST_PROTOCOL)
        os.replace(tmp,out); results[name]={"balanced_accuracy":round(score,4),"regression_mae":regression_mae}
    return {"trained":True,"samples":len(ordered),"training_signals":len(train_rows),"test_signals":len(test_rows),"class_counts":class_counts,"balanced_accuracy":results}

def predict_hybrid_sequence_models(sequence_report):
    """Research-only inference; unavailable models are reported, never fabricated."""
    import pickle
    try: import numpy as np
    except ImportError: return {"available":False,"reason":"NUMPY_UNAVAILABLE"}
    outputs={}
    for name in ("3","5","10","unified"):
        path=SEQUENCE_MODEL_FILES[name]
        if not path.exists(): outputs[name]={"available":False,"reason":"MODEL_NOT_TRAINED"}; continue
        try:
            with path.open("rb") as fh: payload=pickle.load(fh)
            cols=payload.get("features",[])
            if name=="unified": feats={f"s{n}_{k}":sequence_report.get("engines",{}).get(str(n),{}).get("features",{}).get(k) for n in (3,5,10) for k in SEQUENCE_FEATURE_KEYS}
            else: feats={f"s{name}_{k}":sequence_report.get("engines",{}).get(name,{}).get("features",{}).get(k) for k in SEQUENCE_FEATURE_KEYS}
            if not all(feats.get(c) is not None for c in cols): outputs[name]={"available":False,"reason":"FEATURES_INCOMPLETE"}; continue
            x=np.asarray([[float(feats[c]) for c in cols]],dtype=float); model=payload["model"]
            predictions={}
            for target,regressor in (payload.get("regressors") or {}).items():
                try: predictions["expected_"+target]=round(float(regressor.predict(x)[0]),3)
                except Exception: predictions["expected_"+target]=None
            outputs[name]={"available":True,"predicted_class":str(model.predict(x)[0]),**predictions,
                "model_accuracy":payload.get("test_balanced_accuracy"),"regression_mae":payload.get("regression_mae",{}),
                "trained_at":payload.get("trained_at"),"role":"RESEARCH_ONLY_NOT_A_TRADE_DECISION"}
        except Exception as exc: outputs[name]={"available":False,"reason":"INFERENCE_ERROR: "+str(exc)}
    return outputs

def classify_full_session_pattern(rows):
    """Classify the latest trading session's full intraday price-action structure.

    Uses only available OHLCV bars from the latest session date. Scores are
    structural evidence rankings, never probabilities or trade instructions.
    """
    valid=[]
    for raw in (rows or []):
        if not isinstance(raw, dict):
            continue
        try:
            o,h,l,c=(float(raw[k]) for k in ("open","high","low","close"))
            if min(o,h,l,c)<=0 or h<max(o,l,c) or l>min(o,c):
                continue
            ts=str(raw.get("timestamp") or raw.get("datetime") or raw.get("dt") or "")
            valid.append({"open":o,"high":h,"low":l,"close":c,"volume":safe_float(raw.get("volume"),0.0) or 0.0,"timestamp":ts})
        except Exception:
            continue
    if len(valid)<12:
        return {"available":False,"pattern":"INSUFFICIENT_SESSION_DATA","reason":"Need at least 12 valid session candles.","count":len(valid)}
    valid.sort(key=lambda x:x["timestamp"])
    # Do not mix sessions: retain only the date represented by the latest bar.
    latest_date=valid[-1]["timestamp"][:10]
    session=[x for x in valid if x["timestamp"][:10]==latest_date] if latest_date else valid
    if len(session)<12:
        return {"available":False,"pattern":"INSUFFICIENT_SESSION_DATA","reason":"Need at least 12 candles for the latest session.","count":len(session)}
    n=len(session)
    first=session[0]["open"]
    last=session[-1]["close"]
    session_high=max(x["high"] for x in session)
    session_low=min(x["low"] for x in session)
    total_range=max(session_high-session_low,1e-9)
    net_pct=(last-first)/first*100.0 if first else 0.0
    close_location=(last-session_low)/total_range
    # Compare early-session extreme with the later trough, then measure recovery.
    early_end=max(3,int(n*0.35))
    early=session[:early_end]
    early_high=max(x["high"] for x in early)
    early_low=min(x["low"] for x in early)
    later=session[early_end:]
    trough_row=min(later,key=lambda x:x["low"]) if later else min(session,key=lambda x:x["low"])
    trough=trough_row["low"]
    peak_row=max(early,key=lambda x:x["high"])
    peak=peak_row["high"]
    selloff=max(0.0,peak-trough)
    recovery=max(0.0,last-trough)
    recovery_ratio=min(2.0,recovery/selloff) if selloff>0 else 0.0
    drawdown_pct=(selloff/peak*100.0) if peak else 0.0
    # Compare the last quarter's close displacement and ranges for a late expansion.
    tail=session[max(0,int(n*0.75)):]
    tail_high=max(x["high"] for x in tail)
    tail_low=min(x["low"] for x in tail)
    tail_range=tail_high-tail_low
    avg_range=sum(x["high"]-x["low"] for x in session)/n
    if drawdown_pct>=0.35 and recovery_ratio>=0.55 and close_location>=0.45:
        pattern="BEARISH_IMPULSE → BASE → BULLISH_RECOVERY"
        phases="Opening high / selloff → base formation → higher-low recovery"
        bias="BULLISH_RECOVERY_ATTEMPT"
    elif drawdown_pct>=0.75 and 0.30<=recovery_ratio<0.55:
        pattern="WIDE-RANGE SELL-OFF → PARTIAL RECOVERY"
        phases="Early-session peak → deep intraday sell-off → partial recovery; full reversal not confirmed"
        bias="NEUTRAL_RECOVERY_ATTEMPT"
    elif drawdown_pct>=0.35 and recovery_ratio<0.30:
        pattern="BEARISH_IMPULSE → WEAK BASE / CONSOLIDATION"
        phases="Opening rejection → strong selloff → limited recovery / sideways base"
        bias="BEARISH"
    elif net_pct>=0.35 and close_location>=0.70:
        pattern="BULLISH INTRADAY TREND / LATE STRENGTH"
        phases="Higher price acceptance → upward continuation → strong session close"
        bias="BULLISH"
    elif net_pct<=-0.35 and close_location<=0.30:
        pattern="BEARISH INTRADAY TREND / WEAK CLOSE"
        phases="Lower price acceptance → downward continuation → weak session close"
        bias="BEARISH"
    elif total_range/max(first,1e-9)*100.0 < 1.0 and abs(net_pct)<0.25:
        pattern="NARROW INTRADAY RANGE"
        phases="Contained session range → two-sided rotation → no directional resolution"
        bias="NEUTRAL"
    else:
        pattern="MIXED WIDE-RANGE INTRADAY ROTATION"
        phases="Alternating buyer/seller control → wide session range → no clean full-session trend"
        bias="MIXED"
    # Classify the latest quarter separately; this must not overwrite the full-session pattern.
    tail_count=max(3, len(tail))
    tail_net_pct=((tail[-1]["close"]-tail[0]["open"])/max(tail[0]["open"],1e-9))*100.0 if tail else 0.0
    tail_avg_range=(sum(x["high"]-x["low"] for x in tail)/max(1,len(tail))) if tail else 0.0
    if tail and tail_range<=max(avg_range*tail_count*0.65,total_range*0.18):
        live_state="LATE-SESSION COMPRESSION"
    elif tail_net_pct>=0.20 and close_location>=0.55:
        live_state="LATE BULLISH RECOVERY"
    elif tail_net_pct<=-0.20 and close_location<=0.45:
        live_state="LATE BEARISH PRESSURE"
    else:
        live_state="LATE TWO-SIDED ROTATION"
    late_range_pct=(tail_range/total_range*100.0) if total_range else 0.0
    # Evidence score measures how clearly the measured structure supports its label.
    strength=min(100.0, 35.0 + min(35.0,drawdown_pct*35.0) + min(20.0,abs(net_pct)*12.0) + min(10.0,abs(close_location-0.5)*20.0))
    return {"available":True,"session_date":latest_date,"count":n,"pattern":pattern,"phases":phases,
        "bias":bias,"evidence_score":round(strength,1),"open":round(first,2),"high":round(session_high,2),
        "low":round(session_low,2),"close":round(last,2),"net_return_pct":round(net_pct,3),
        "early_peak":round(peak,2),"post_peak_trough":round(trough,2),
        "selloff_pct":round(drawdown_pct,3),"recovery_ratio":round(recovery_ratio,2),
        "close_location_pct":round(close_location*100,1),"live_state":live_state,
        "late_range_pct":round(late_range_pct,1),"late_net_pct":round(tail_net_pct,3),
        "chart_rows":session,
        "role":"FULL_SESSION_STRUCTURAL_CLASSIFICATION_NOT_A_TRADE_SIGNAL"}


def track_candle_intelligence(signal, rows):
    """Descriptive candle behaviour plus nearest prior breakout/resistance/support zones."""
    rows = [x for x in (rows or []) if all(safe_float(x.get(k), None) is not None
             for k in ("open", "high", "low", "close"))]
    rows.sort(key=lambda x: str(x.get("timestamp") or x.get("dt") or ""))
    if len(rows) < 3:
        return {"state":"INSUFFICIENT_EVIDENCE", "note":"At least 3 completed candles are required.",
                "breakout":None, "resistance":None, "support":None,
                "breakout_distance_pct":None, "resistance_distance_pct":None,
                "volume_state":"UNKNOWN"}
    side = str((signal or {}).get("direction", "UNKNOWN")).upper()
    directional_known = side in ("LONG", "SHORT")
    recent = rows[-min(30, len(rows)):]
    last = rows[-1]
    last3 = rows[-3:]
    close = safe_float(last.get("close"), 0.0)

    # Use completed candles before the latest 3 to avoid defining the level from the
    # same candle being tested. For LONG, resistance is the nearest prior swing high
    # above current close; for SHORT, support is the nearest prior swing low below it.
    prior = recent[:-3] if len(recent) > 3 else recent[:-1]
    prior_highs = [safe_float(x.get("high"), None) for x in prior]
    prior_lows = [safe_float(x.get("low"), None) for x in prior]
    prior_highs = [v for v in prior_highs if v is not None]
    prior_lows = [v for v in prior_lows if v is not None]
    breakout = max(prior_highs) if prior_highs else None

    # Simple 3-bar pivot detection across available history.
    swing_highs, swing_lows = [], []
    for i in range(1, len(recent)-1):
        h0 = safe_float(recent[i-1].get("high"), None)
        h1 = safe_float(recent[i].get("high"), None)
        h2 = safe_float(recent[i+1].get("high"), None)
        l0 = safe_float(recent[i-1].get("low"), None)
        l1 = safe_float(recent[i].get("low"), None)
        l2 = safe_float(recent[i+1].get("low"), None)
        if None not in (h0,h1,h2) and h1 >= h0 and h1 >= h2:
            swing_highs.append(h1)
        if None not in (l0,l1,l2) and l1 <= l0 and l1 <= l2:
            swing_lows.append(l1)

    above = sorted(set(v for v in (swing_highs + prior_highs) if v > close))
    below = sorted(set(v for v in (swing_lows + prior_lows) if v < close), reverse=True)
    resistance = above[0] if above else None
    support = below[0] if below else (min(prior_lows) if prior_lows else None)

    # If price has already cleared the prior range, report that breakout as achieved
    # and show the next overhead resistance separately.
    breakout_state = ("ABOVE PRIOR RANGE" if breakout is not None and close > breakout else
                      "BELOW PRIOR RANGE" if breakout is not None and close < breakout else
                      "AT PRIOR RANGE" if breakout is not None else "UNAVAILABLE")
    breakout_distance = ((close-breakout)/breakout*100.0) if breakout else None
    resistance_distance = ((resistance-close)/close*100.0) if resistance and close else None
    support_distance = ((close-support)/close*100.0) if support and close else None

    volumes = [safe_float(x.get("volume"), None) for x in rows[-21:]]
    valid_vol = [v for v in volumes if v is not None and v > 0]
    avg_vol = (sum(valid_vol[:-1]) / len(valid_vol[:-1])) if len(valid_vol) > 1 else None
    last_vol = safe_float(last.get("volume"), None)
    vol_ratio = (last_vol / avg_vol) if avg_vol and last_vol is not None else None
    bull = sum(1 for x in last3 if safe_float(x.get("close"),0) > safe_float(x.get("open"),0))
    bear = sum(1 for x in last3 if safe_float(x.get("close"),0) < safe_float(x.get("open"),0))
    bodies, ranges, upper_wicks, lower_wicks = [], [], [], []
    for x in last3:
        o,h,l,c = [safe_float(x.get(k),0.0) for k in ("open","high","low","close")]
        bodies.append(abs(c-o)); ranges.append(max(0.0,h-l))
        upper_wicks.append(max(0.0,h-max(o,c)))
        lower_wicks.append(max(0.0,min(o,c)-l))
    total_range = sum(ranges)
    body_ratio = sum(bodies)/total_range if total_range>0 else 0.0
    upper_ratio = sum(upper_wicks)/total_range if total_range>0 else 0.0
    lower_ratio = sum(lower_wicks)/total_range if total_range>0 else 0.0
    closes = [safe_float(x.get("close"),0.0) for x in last3]
    avg_range = sum(ranges)/len(ranges) if ranges else 0.0
    aligned_move = (closes[-1]-closes[0]) * (1 if side=="LONG" else -1) if directional_known else 0.0
    weakening = directional_known and aligned_move < -avg_range*0.25 and (bear >= 2 if side=="LONG" else bull >= 2)
    continuing = directional_known and aligned_move > avg_range*0.25 and (bull >= 2 if side=="LONG" else bear >= 2)
    state = ("MOMENTUM_DECAY" if weakening else "DIRECTIONAL_CONTINUATION" if continuing else "PULLBACK_OR_CONSOLIDATION") if directional_known else "CANDLE_STRUCTURE_ONLY"
    if upper_ratio >= 0.35 and side == "LONG":
        state += " | UPPER_WICK_REJECTION"
    elif lower_ratio >= 0.35 and side == "SHORT":
        state += " | LOWER_WICK_REJECTION"
    elif body_ratio < 0.25:
        state += " | LOW_BODY_INDECISION"
    if vol_ratio is None: volume_state = "UNAVAILABLE"
    elif vol_ratio >= 1.5: volume_state = "EXPANDING (%.2fx)" % vol_ratio
    elif vol_ratio < 0.7: volume_state = "CONTRACTING (%.2fx)" % vol_ratio
    else: volume_state = "NORMAL (%.2fx)" % vol_ratio
    return {
        "state":state, "breakout":breakout, "breakout_state":breakout_state,
        "breakout_distance_pct":round(breakout_distance,3) if breakout_distance is not None else None,
        "resistance":resistance, "resistance_distance_pct":round(resistance_distance,3) if resistance_distance is not None else None,
        "support":support, "support_distance_pct":round(support_distance,3) if support_distance is not None else None,
        "close":close, "volume_state":volume_state, "volume_ratio":round(vol_ratio,2) if vol_ratio is not None else None,
        "bull_candles":bull, "bear_candles":bear,
        "body_ratio_pct":round(body_ratio*100,1), "upper_wick_ratio_pct":round(upper_ratio*100,1),
        "lower_wick_ratio_pct":round(lower_ratio*100,1),
        "last_timestamp":str(last.get("timestamp") or last.get("dt") or "UNKNOWN"),
        "note":"Breakout is prior-range structure; resistance/support are recent swing estimates, not guaranteed levels."
    }



# ============================================================
# PROFIT INTELLIGENCE — integrated, isolated NSE zone research engine
# Independent model/data; never mutates the Signal Doctor signal lifecycle.
# ============================================================
PROFIT_ZONE_DB = "upstox_nse_5m.sqlite3"
PROFIT_ZONE_MODEL = "profit_zone_model.json"
PROFIT_ZONE_DATASET = "profit_zone_training.csv"
PROFIT_ZONE_MAX_BARS_PER_SYMBOL = 300000
PROFIT_ZONE_MAX_TRAIN_ROWS = 150000
PROFIT_ZONE_MIN_TRAIN_ROWS = 100
PROFIT_ZONE_MIN_CLASS_ROWS = 10

def _pz_sigmoid(z):
    z = max(-30.0, min(30.0, float(z)))
    return 1.0 / (1.0 + math.exp(-z))

def _pz_features(bars, pivot_i, direction):
    """Causal features available at pivot confirmation; bars are chronological tuples."""
    if pivot_i < 7 or pivot_i >= len(bars):
        return None
    recent = bars[max(0, pivot_i - 20):pivot_i + 1]
    if len(recent) < 8:
        return None
    b = recent[-1]
    closes = [x[4] for x in recent]
    ranges = [max(0.0, x[2] - x[3]) for x in recent]
    atr = sum(ranges[-14:]) / min(14, len(ranges))
    if atr <= 0 or b[4] <= 0:
        return None
    vols = [max(0.0, x[5]) for x in recent[-20:]]
    # Exclude the confirmation candle from its own relative-volume baseline.
    baseline = sum(vols[:-1]) / max(1, len(vols) - 1)
    rvol = (vols[-1] / baseline) if baseline > 0 else 1.0
    momentum = (closes[-1] - closes[0]) / atr
    direction_momentum = momentum if direction == "LONG" else -momentum
    return [
        min(8.0, max(0.0, rvol)),
        min(12.0, max(-12.0, direction_momentum)),
        min(8.0, max(0.0, atr / b[4] * 100.0)),
        min(8.0, max(-8.0, (b[4] - b[3]) / atr)),
        min(8.0, max(-8.0, (b[2] - b[4]) / atr)),
        1.0 if direction == "LONG" else 0.0,
    ]

def _pz_fit_binary(rows, model_path, target_name):
    """Small dependency-free logistic model with chronological holdout."""
    if len(rows) < PROFIT_ZONE_MIN_TRAIN_ROWS:
        return {"status": "INSUFFICIENT_DATA", "samples": len(rows), "target": target_name}
    labels = [int(y) for _, y in rows]
    positives = sum(labels)
    negatives = len(labels) - positives
    if min(positives, negatives) < PROFIT_ZONE_MIN_CLASS_ROWS:
        return {"status": "CLASS_IMBALANCE", "samples": len(rows),
                "positive_samples": positives, "negative_samples": negatives,
                "target": target_name}
    cut = min(len(rows) - 1, max(1, int(len(rows) * 0.8)))
    train, test = rows[:cut], rows[cut:]
    n = len(train[0][0])
    mean = [sum(r[0][j] for r in train) / len(train) for j in range(n)]
    scale = [max(1e-6, (sum((r[0][j] - mean[j]) ** 2 for r in train) / len(train)) ** 0.5)
             for j in range(n)]
    weights = [0.0] * (n + 1)
    # Full-batch gradient descent with L2 regularization.
    for _ in range(900):
        grad = [0.0] * (n + 1)
        for x, y in train:
            xn = [(x[j] - mean[j]) / scale[j] for j in range(n)]
            err = _pz_sigmoid(weights[0] + sum(weights[j + 1] * xn[j] for j in range(n))) - y
            grad[0] += err
            for j in range(n):
                grad[j + 1] += err * xn[j]
        rate = 0.06 / len(train)
        for j in range(n + 1):
            weights[j] -= rate * (grad[j] + (0.02 * weights[j] if j else 0.0))
    probs = []
    for x, y in test:
        xn = [(x[j] - mean[j]) / scale[j] for j in range(n)]
        probs.append((_pz_sigmoid(weights[0] + sum(weights[j + 1] * xn[j] for j in range(n))), int(y)))
    correct = sum(int((p >= 0.5) == bool(y)) for p, y in probs)
    brier = sum((p - y) ** 2 for p, y in probs) / max(1, len(probs))
    tp = sum(1 for p, y in probs if p >= .5 and y == 1)
    tn = sum(1 for p, y in probs if p < .5 and y == 0)
    pcount = sum(y for _, y in probs)
    ncount = len(probs) - pcount
    balanced = ((tp / pcount if pcount else 0.0) + (tn / ncount if ncount else 0.0)) / 2.0
    model = {
        "version": 2, "target": target_name, "weights": weights, "mean": mean, "scale": scale,
        "samples": len(rows), "positive_samples": positives, "negative_samples": negatives,
        "train_samples": len(train), "test_samples": len(test),
        "test_accuracy": round(correct / max(1, len(test)), 4),
        "test_balanced_accuracy": round(balanced, 4), "test_brier": round(brier, 5),
        "trained_at": now_ist().isoformat(timespec="seconds"),
        "warning": "Historical holdout metrics; probability calibration and live performance are not guaranteed."
    }
    tmp = Path(str(model_path) + ".tmp")
    tmp.write_text(json.dumps(model, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(model_path))
    return {"status": "TRAINED", **model}

def _pz_predict(model, x):
    """Return a probability only for a complete, finite, dimension-compatible model."""
    if not model or not isinstance(model, dict) or model.get("status", "TRAINED") != "TRAINED":
        return None
    w, mean, scale = model.get("weights"), model.get("mean"), model.get("scale")
    try:
        if not isinstance(w, list) or not isinstance(mean, list) or not isinstance(scale, list):
            return None
        if len(x) != len(mean) or len(scale) != len(x) or len(w) != len(x) + 1:
            return None
        vals = [float(v) for v in list(x) + w + mean + scale]
        if not all(math.isfinite(v) for v in vals):
            return None
        xn = [(float(x[j]) - float(mean[j])) / max(1e-6, abs(float(scale[j]))) for j in range(len(x))]
        return _pz_sigmoid(float(w[0]) + sum(float(w[j + 1]) * xn[j] for j in range(len(x))))
    except (TypeError, ValueError, OverflowError, IndexError):
        return None

def _pz_load_saved_model(path):
    """Load one standalone target model, rejecting partial or malformed files."""
    try:
        obj = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(obj, dict) or obj.get("status") != "TRAINED":
            return None
        if not isinstance(obj.get("weights"), list) or not isinstance(obj.get("mean"), list) or not isinstance(obj.get("scale"), list):
            return None
        return obj
    except Exception:
        return None

def _pz_candle_age_hours(timestamp):
    """Parse stored candle timestamps safely; unknown timestamps are treated as stale."""
    try:
        dt = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return max(0.0, (now_ist() - dt.astimezone(IST)).total_seconds() / 3600.0)
    except Exception:
        return None

def _pz_pivot(bars, i, direction):
    """Strict pivot test; equal-price plateaus do not create duplicate pivots."""
    if i < 2 or i + 2 >= len(bars):
        return False
    if direction == "LONG":
        return bars[i][3] < min(bars[j][3] for j in (i-2, i-1, i+1, i+2))
    return bars[i][2] > max(bars[j][2] for j in (i-2, i-1, i+1, i+2))

def _pz_outcome(bars, confirm_i, entry, sl, t1, t2, direction, horizon=48):
    """Labels only trades whose entry trigger is first reached after confirmation."""
    end = min(len(bars), confirm_i + 1 + horizon)
    entry_i = None
    for j in range(confirm_i + 1, end):
        bar = bars[j]
        hit_entry = bar[2] >= entry if direction == "LONG" else bar[3] <= entry
        if not hit_entry:
            continue
        entry_i = j
        hit_sl = bar[3] <= sl if direction == "LONG" else bar[2] >= sl
        hit_t1 = bar[2] >= t1 if direction == "LONG" else bar[3] <= t1
        hit_t2 = bar[2] >= t2 if direction == "LONG" else bar[3] <= t2
        if hit_sl and (hit_t1 or hit_t2):
            return 0, 0
        if hit_sl:
            return 0, 0
        if hit_t2:
            return 1, 1
        if hit_t1:
            for later in bars[j + 1:end]:
                sl2 = later[3] <= sl if direction == "LONG" else later[2] >= sl
                t2hit = later[2] >= t2 if direction == "LONG" else later[3] <= t2
                if sl2 and t2hit:
                    return 1, 0
                if sl2:
                    return 1, 0
                if t2hit:
                    return 1, 1
            return 1, 0
        # Entry occurred but neither stop nor target was touched in this candle.
        break
    if entry_i is None:
        return None, None
    for later in bars[entry_i + 1:end]:
        slhit = later[3] <= sl if direction == "LONG" else later[2] >= sl
        t1hit = later[2] >= t1 if direction == "LONG" else later[3] <= t1
        t2hit = later[2] >= t2 if direction == "LONG" else later[3] <= t2
        if slhit and (t1hit or t2hit):
            return 0, 0
        if slhit:
            return 0, 0
        if t2hit:
            return 1, 1
        if t1hit:
            idx = entry_i + 1 + next(k for k, item in enumerate(bars[entry_i + 1:end]) if item is later)
            for after_t1 in bars[idx + 1:end]:
                sl2 = after_t1[3] <= sl if direction == "LONG" else after_t1[2] >= sl
                t2hit2 = after_t1[2] >= t2 if direction == "LONG" else after_t1[3] <= t2
                if sl2 and t2hit2: return 1, 0
                if sl2: return 1, 0
                if t2hit2: return 1, 1
            return 1, 0
    return None, None

def _pz_net_economics(entry, sl, t1, t2):
    """Estimate LONG net outcomes after adverse fills, all-in fees and spread proxy.

    Spread is an estimate because historical OHLCV candles do not contain bid/ask quotes.
    Results must therefore be displayed as estimated, never as guaranteed executable P&L.
    """
    entry = float(entry); sl = float(sl); t1 = float(t1); t2 = float(t2)
    if min(entry, sl, t1, t2) <= 0 or not (sl < entry < t1 < t2):
        return {"cost_eligible": False, "cost_rejection_reason": "INVALID_LONG_LEVELS"}
    slip = PAPER_SLIPPAGE_BPS / 10000.0
    fee = PAPER_FEE_RATE
    spread = PZ_ESTIMATED_SPREAD_BPS_PER_SIDE / 10000.0
    # Buy entry is adverse-up; sell exits are adverse-down.
    buy_fill = entry * (1.0 + slip + spread)
    stop_fill = sl * (1.0 - slip - spread)
    t1_fill = t1 * (1.0 - slip - spread)
    t2_fill = t2 * (1.0 - slip - spread)
    entry_cost = buy_fill * fee
    def net_exit(exit_fill):
        return exit_fill * (1.0 - fee) - buy_fill - entry_cost
    net_t1 = net_exit(t1_fill)
    net_t2 = net_exit(t2_fill)
    net_stop = max(0.0, buy_fill + entry_cost - stop_fill * (1.0 - fee))
    net_t1_pct = (net_t1 / buy_fill) * 100.0
    net_t2_pct = (net_t2 / buy_fill) * 100.0
    net_rr = (net_t1 / net_stop) if net_stop > 0 else 0.0
    eligible = net_t1 > 0 and net_t1_rr_ok(net_rr) and net_t1_pct >= PZ_MIN_NET_T1_RETURN_PCT
    return {
        "estimated_round_trip_cost_pct": round((2 * (PAPER_SLIPPAGE_BPS + PZ_ESTIMATED_SPREAD_BPS_PER_SIDE) / 100.0 + 2 * PAPER_FEE_RATE * 100), 4),
        "net_t1_per_share": round(net_t1, 4), "net_t2_per_share": round(net_t2, 4),
        "net_stop_risk_per_share": round(net_stop, 4), "net_t1_return_pct": round(net_t1_pct, 4),
        "net_t2_return_pct": round(net_t2_pct, 4), "net_t1_rr": round(net_rr, 4),
        "cost_model": "ESTIMATED_SLIPPAGE_FEES_SPREAD_PROXY",
        "cost_eligible": bool(eligible),
        "cost_rejection_reason": "" if eligible else "NET_T1_AFTER_COSTS_BELOW_MINIMUM"
    }


def net_t1_rr_ok(value):
    return float(value) >= PZ_MIN_NET_T1_RR



# ============================================================
# V5.4.48 — STOCK BEHAVIOUR DNA + SESSION INFLUENCE
# Context scores are descriptive/rule-based. They are NOT probabilities.
# All calculations use candles available at scan time only.
# ============================================================
PZ_BEHAVIOUR_VERSION = "1.1"
PZ_SESSION_WINDOWS = ((555, 675, "MORNING"), (675, 795, "MIDDAY"), (795, 930, "AFTERNOON"))  # NSE regular session ends 15:30 IST

def _pz_dt(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=IST)
    except Exception:
        return None

def _pz_session_id(dt):
    minute = dt.hour * 60 + dt.minute
    for idx, (start, end, name) in enumerate(PZ_SESSION_WINDOWS):
        if start <= minute < end:
            return idx, name
    return None, "OUTSIDE_NSE_SESSION"

def _pz_session_stats(session_bars, atr_ref):
    if len(session_bars) < 6:
        return None
    o = float(session_bars[0][1]); h = max(float(x[2]) for x in session_bars)
    lo = min(float(x[3]) for x in session_bars); c = float(session_bars[-1][4])
    rng = max(0.0, h - lo)
    path = sum(abs(float(session_bars[i][4]) - float(session_bars[i-1][4]))
               for i in range(1, len(session_bars)))
    efficiency = abs(c-o) / path if path > 0 else 0.0
    close_loc = (c-lo)/rng if rng > 0 else 0.5
    ret_pct = ((c/o)-1.0)*100.0 if o > 0 else 0.0
    rv = math.sqrt(sum(((float(session_bars[i][4])/max(float(session_bars[i-1][4]),1e-9))-1.0)**2
                       for i in range(1,len(session_bars))))*100.0
    avg_vol = sum(max(0.0,float(x[5])) for x in session_bars)/len(session_bars)
    range_atr = rng/max(atr_ref,1e-9)
    if ret_pct >= 0.15 and efficiency >= 0.35:
        regime = "DIRECTIONAL_UP"
    elif ret_pct <= -0.15 and efficiency >= 0.35:
        regime = "DIRECTIONAL_DOWN"
    elif abs(ret_pct) <= 0.15 and efficiency < 0.25:
        regime = "RANGE_CHOP"
    elif efficiency < 0.25:
        regime = "WHIPSAW"
    else:
        regime = "MIXED"
    return {"open":o,"high":h,"low":lo,"close":c,"return_pct":ret_pct,
            "range_atr":range_atr,"efficiency":efficiency,"close_location":close_loc,
            "realized_vol_pct":rv,"average_volume":avg_vol,"regime":regime,
            "bars":len(session_bars)}

def _pz_stock_behaviour_dna(bars, atr):
    """Causal stock/session profile for zone context; never emits a win probability."""
    if len(bars) < 30:
        return {"available":False,"reason":"INSUFFICIENT_CANDLES","behaviour_score":50.0}
    parsed = [(_pz_dt(x[0]), x) for x in bars]
    parsed = [(dt,x) for dt,x in parsed if dt is not None]
    # Ignore out-of-session/vendor after-hours rows; only NSE regular-session candles
    # can define session behaviour or a previous-session transition.
    parsed = [(dt,x) for dt,x in parsed if _pz_session_id(dt)[0] is not None]
    if len(parsed) < 30:
        return {"available":False,"reason":"INSUFFICIENT_IN_SESSION_CANDLES","behaviour_score":50.0}
    last_dt, last = parsed[-1]
    session_idx, session_name = _pz_session_id(last_dt)
    today = last_dt.date()
    start_min, end_min, _ = PZ_SESSION_WINDOWS[session_idx]
    current = [x for dt,x in parsed if dt.date()==today and start_min <= dt.hour*60+dt.minute < end_min]
    # Previous completed session: earlier window same day; for morning, prior trading day's last session.
    prev = []
    prev_name = "UNAVAILABLE"
    if session_idx > 0:
        ps, pe, pn = PZ_SESSION_WINDOWS[session_idx-1]
        prev = [x for dt,x in parsed if dt.date()==today and ps <= dt.hour*60+dt.minute < pe]
        prev_name = pn
    else:
        prior_days = sorted({dt.date() for dt,_ in parsed if dt.date() < today})
        if prior_days:
            pd0 = prior_days[-1]
            ps, pe, pn = PZ_SESSION_WINDOWS[-1]
            prev = [x for dt,x in parsed if dt.date()==pd0 and ps <= dt.hour*60+dt.minute < pe]
            prev_name = "PRIOR_DAY_"+pn
    prev_stats = _pz_session_stats(prev, atr) if prev else None
    curr_stats = _pz_session_stats(current, atr) if current else None
    if curr_stats is None:
        return {"available":False,"reason":"CURRENT_SESSION_INSUFFICIENT_CANDLES",
                "session":session_name,"previous_session":prev_name,"behaviour_score":50.0}
    # Current behaviour is the primary evidence; previous-session direction is context only.
    score = 50.0
    cr = curr_stats["return_pct"]
    ce = curr_stats["efficiency"]
    cl = curr_stats["close_location"]
    if cr > 0 and ce >= .30: score += 12.0
    elif cr < 0 and ce >= .30: score -= 5.0
    if cl >= .70: score += 10.0
    elif cl <= .30: score -= 8.0
    if curr_stats["range_atr"] >= 1.5: score += 3.0
    if prev_stats:
        pr = prev_stats["return_pct"]
        same_sign = (pr > 0 and cr > 0) or (pr < 0 and cr < 0)
        opposite_sign = (pr > 0 and cr < 0) or (pr < 0 and cr > 0)
        if same_sign and ce >= .25: score += 8.0
        elif opposite_sign and cr > 0 and cl >= .60 and ce >= .30: score += 7.0
        elif opposite_sign and cr < 0 and cl <= .40 and ce >= .30: score -= 4.0
        # Volatility contraction/expansion is reported, not treated as a directional prediction.
        vol_ratio = curr_stats["realized_vol_pct"] / max(prev_stats["realized_vol_pct"], 1e-6)
        transition = "CONTINUATION" if same_sign else "DIRECTION_CHANGE" if opposite_sign else "NEUTRAL"
    else:
        vol_ratio = None
        transition = "NO_PREVIOUS_SESSION"
    score = max(0.0,min(100.0,score))
    return {"available":True,"version":PZ_BEHAVIOUR_VERSION,"session":session_name,
            "previous_session":prev_name,"previous":prev_stats,"current":curr_stats,
            "transition":transition,"volatility_ratio_vs_previous":round(vol_ratio,3) if vol_ratio is not None else None,
            "behaviour_score":round(score,1),
            "score_type":"RULE_BASED_CONTEXT_NOT_PROBABILITY",
            "warning":"Previous-session influence is contextual; no causal effect is assumed."}

def _pz_zone_structure_quality(recent, pivot_i, center, atr, age):
    """Measure zone freshness and observed reactions since confirmed pivot."""
    post = recent[pivot_i+2:]
    touch_indices = []
    reactions = 0
    for j, bar in enumerate(post):
        lo, hi, close = float(bar[3]), float(bar[2]), float(bar[4])
        if lo <= center + .15*atr and hi >= center - .15*atr:
            if not touch_indices or j - touch_indices[-1] > 2:
                touch_indices.append(j)
            if close >= center + .20*atr:
                reactions += 1
    touches = len(touch_indices)
    freshness = max(0.0, 100.0 - age/300.0*35.0)
    touch_score = 20.0 if touches == 0 else 28.0 if touches <= 2 else 18.0 if touches <= 4 else 5.0
    reaction_score = min(25.0, reactions*6.0)
    score = max(0.0,min(100.0,0.55*freshness + touch_score + reaction_score))
    return {"score":round(score,1),"touches":touches,"reactions":reactions,
            "freshness_score":round(freshness,1)}

def _pz_execution_quality(last_price, entry, atr, triggered):
    distance = abs(float(last_price)-float(entry))/max(float(atr),1e-9)
    if triggered:
        score = max(10.0, 65.0 - distance*18.0)
        state = "TRIGGERED_CHECK_EXTENSION" if distance > .50 else "TRIGGERED"
    else:
        score = max(0.0, 100.0 - distance*28.0)
        state = "NEAR_ENTRY" if distance <= .35 else "WAIT_FOR_ENTRY"
    return {"score":round(min(100.0,score),1),"distance_to_entry_atr":round(distance,3),
            "state":state}


def _pz_zone_candidates(bars, symbol, models):
    if len(bars) < 80:
        return []
    recent = bars[-800:]
    pivots = [(i, "LONG") for i in range(2, len(recent) - 2)
              if _pz_pivot(recent, i, "LONG")]
    if not pivots:
        return []
    last = recent[-1]
    ranges = [max(0.0, x[2] - x[3]) for x in recent[-14:]]
    atr = sum(ranges) / len(ranges)
    if atr <= 0:
        return []
    behaviour = _pz_stock_behaviour_dna(recent, atr)
    out = []
    for i, direction in pivots[-12:]:
        age = len(recent) - 1 - i
        if age < 3 or age > 300:
            continue
        pivot = recent[i]
        center = float(pivot[3])
        width = max(0.12 * atr, center * 0.0005)
        entry = center + width
        sl = center - atr
        t1 = entry + 1.5 * atr
        t2 = entry + 2.5 * atr
        invalidated = float(last[4]) <= sl or float(last[4]) >= t1
        triggered = float(last[4]) >= entry
        x = _pz_features(recent, i + 2, direction)
        if x is None or invalidated:
            continue
        p1 = _pz_predict(models.get("t1"), x)
        p2 = _pz_predict(models.get("t2"), x)
        distance = abs(float(last[4]) - center) / atr
        freshness = max(0.0, 1.0 - age / 300.0)
        structure = _pz_zone_structure_quality(recent, i, center, atr, age)
        execution = _pz_execution_quality(float(last[4]), entry, atr, triggered)
        behaviour_score = safe_float(behaviour.get("behaviour_score"), 50.0)
        # Scores are independent evidence dimensions. None is a win probability.
        structural_score = structure["score"]
        execution_score = execution["score"]
        zone_quality = round(0.40*structural_score + 0.30*behaviour_score + 0.30*execution_score, 1)
        # Keep historical ML estimate separate from context ranking.
        ml_rank_component = (p1*35.0 + (p2 or 0.0)*10.0) if p1 is not None else 0.0
        rank = ml_rank_component + structural_score*0.25 + behaviour_score*0.20 + execution_score*0.20 + freshness*10.0
        economics = _pz_net_economics(entry, sl, t1, t2)
        if not economics.get("cost_eligible"):
            continue
        out.append({
            "symbol":symbol,"direction":direction,
            "zone_low":round(center-width,2),"zone_high":round(center+width,2),
            "entry":round(entry,2),"sl":round(sl,2),"t1":round(t1,2),"t2":round(t2,2),
            "p_t1":p1,"p_t2":p2,"age_bars":age,"atr":round(atr,4),
            "rank":round(rank,2),"price":round(float(last[4]),2),
            "model_features":[float(v) for v in x],
            "selection_indicator_snapshot": pz_indicator_snapshot([
                {"timestamp": b[0], "open": b[1], "high": b[2], "low": b[3], "close": b[4], "volume": b[5]}
                for b in recent
            ]),
            # Keep a compact causal indicator seed so EMA/RSI/RVOL can continue
            # from the actual scan-time history after the signal enters the watchlist.
            "indicator_seed_candles": [
                {"timestamp": b[0], "open": float(b[1]), "high": float(b[2]),
                 "low": float(b[3]), "close": float(b[4]), "volume": float(b[5])}
                for b in recent[-120:]
            ],
            "distance_atr":round(distance,2),"invalidated":False,"triggered":bool(triggered),
            "bars_available":len(bars),"history_start":bars[0][0],"last_candle":bars[-1][0],
            "candle_age_hours":_pz_candle_age_hours(bars[-1][0]),
            "data_freshness":("UNKNOWN" if _pz_candle_age_hours(bars[-1][0]) is None else
                              "FRESH" if _pz_candle_age_hours(bars[-1][0])<=24.0 else "STALE"),
            "status":"MODEL" if p1 is not None and p2 is not None else
                     "PARTIAL MODEL" if p1 is not None or p2 is not None else "UNTRAINED",
            "behaviour_dna":behaviour,
            "structural_quality":structural_score,
            "behavioural_quality":round(behaviour_score,1),
            "execution_quality":execution_score,
            "zone_quality_score":zone_quality,
            # Ranking band only; this is not a trade grade or win probability.
            "zone_quality_label":(
                "A+" if zone_quality >= 95 else "A" if zone_quality >= 90 else
                "B+" if zone_quality >= 85 else "B" if zone_quality >= 80 else
                "C+" if zone_quality >= 70 else "C" if zone_quality >= 60 else
                "D" if zone_quality >= 50 else "F"
            ),
            "zone_execution_state":execution["state"],
            "rank_components": {"ml_t1": round(p1*35.0,2) if p1 is not None else 0.0,
                                "ml_t2": round((p2 or 0.0)*10.0,2),
                                "structure": round(structural_score*0.25,2),
                                "behaviour": round(behaviour_score*0.20,2),
                                "execution": round(execution_score*0.20,2),
                                "freshness": round(freshness*10.0,2)},
            "zone_structure_evidence":structure,
            "score_semantics":"STRUCTURAL_BEHAVIOURAL_EXECUTION_SCORES_ARE_NOT_PROBABILITIES",
            **economics
        })
    return out


def _pz_daily_market_leader(symbol, live_1m, historical_bars=None):
    """Rank today's market performance independently of Profit Zone eligibility.

    Uses only observed completed/current-session 1m bars and a prior close when
    available. The score is a discovery ranking, never a win probability.
    """
    rows = []
    seen = set()
    for c in live_1m or []:
        try:
            dt = c.get("dt")
            if not isinstance(dt, datetime):
                dt = parse_iso_timestamp(c.get("timestamp") or "")
            dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
            o, h, lo, cl, vol = (float(c[k]) for k in ("open", "high", "low", "close", "volume"))
            if (dt.date() != now_ist().date() or dt in seen or
                not all(math.isfinite(v) for v in (o,h,lo,cl,vol)) or
                min(o,h,lo,cl) <= 0 or vol < 0 or h < max(o,cl,lo) or lo > min(o,cl)):
                continue
            seen.add(dt)
            rows.append({"dt":dt,"open":o,"high":h,"low":lo,"close":cl,"volume":vol})
        except Exception:
            continue
    rows.sort(key=lambda x:x["dt"])
    if len(rows) < 3:
        return None

    first, last = rows[0], rows[-1]
    previous_close = None
    for bar in reversed(historical_bars or []):
        try:
            stamp = parse_iso_timestamp(bar[0])
            if stamp.date() < now_ist().date():
                previous_close = float(bar[4])
                break
        except Exception:
            continue
    day_open = first["open"]
    cmp = last["close"]
    day_high = max(x["high"] for x in rows)
    day_low = min(x["low"] for x in rows)
    day_change = ((cmp / previous_close) - 1.0) * 100.0 if previous_close and previous_close > 0 else None
    intraday_change = ((cmp / day_open) - 1.0) * 100.0 if day_open > 0 else None
    high_distance = ((day_high - cmp) / day_high) * 100.0 if day_high > 0 else None

    def move_over(n):
        if len(rows) <= n:
            return None
        base = rows[-(n+1)]["close"]
        return ((cmp / base) - 1.0) * 100.0 if base > 0 else None

    momentum_15m = move_over(15)
    momentum_30m = move_over(30)
    # Completed 5m volume expansion; do not compare partial buckets.
    five = aggregate_1m_candles(
        [{"timestamp":x["dt"].isoformat(),"dt":x["dt"],"open":x["open"],
          "high":x["high"],"low":x["low"],"close":x["close"],"volume":x["volume"]}
         for x in rows], 5)
    rvol = None
    if len(five) >= 5:
        baseline = [float(x.get("volume",0) or 0) for x in five[-21:-1]]
        if baseline and sum(baseline) > 0:
            rvol = float(five[-1]["volume"]) / (sum(baseline)/len(baseline))

    # Rank components are capped to prevent one extreme metric dominating.
    gain_basis = day_change if day_change is not None else intraday_change
    gain_score = max(0.0, min(30.0, (gain_basis or 0.0) * 5.0))
    momentum_score = max(0.0, min(25.0, (momentum_15m or 0.0) * 8.0))
    acceleration_score = max(0.0, min(10.0, ((momentum_15m or 0.0) -
                                               (momentum_30m or 0.0) / 2.0) * 5.0))
    volume_score = max(0.0, min(20.0, ((rvol or 0.0) - 1.0) * 10.0))
    high_score = max(0.0, min(15.0, (1.0 - max(0.0, high_distance or 100.0)/5.0) * 15.0))
    score = round(gain_score + momentum_score + acceleration_score +
                  volume_score + high_score, 1)
    return {
        "symbol":str(symbol), "price":round(cmp,2),
        "day_change_pct":round(day_change,2) if day_change is not None else None,
        "intraday_change_pct":round(intraday_change,2) if intraday_change is not None else None,
        "momentum_15m_pct":round(momentum_15m,2) if momentum_15m is not None else None,
        "momentum_30m_pct":round(momentum_30m,2) if momentum_30m is not None else None,
        "rvol":round(rvol,2) if rvol is not None else None,
        "day_high":round(day_high,2), "day_low":round(day_low,2),
        "distance_from_day_high_pct":round(high_distance,2) if high_distance is not None else None,
        "day_volume":int(sum(x["volume"] for x in rows)),
        "leader_score":score, "score_semantics":"DAILY_MARKET_PERFORMANCE_RANKING_NOT_WIN_PROBABILITY",
        "bars_1m":len(rows), "asof":last["dt"].isoformat(),
        "data_quality":"PRIOR_CLOSE_AVAILABLE" if previous_close is not None else "INTRADAY_ONLY_NO_PRIOR_CLOSE",
    }


class ProfitZoneEngine:
    def __init__(self, user_dir):
        self.root = Path(user_dir) / "historical_market_data"
        self.db_path = self.root / PROFIT_ZONE_DB
        self.model_path = self.root / PROFIT_ZONE_MODEL
        self.dataset_path = self.root / PROFIT_ZONE_DATASET

    def _load_bars(self, db, key, limit=PROFIT_ZONE_MAX_BARS_PER_SYMBOL):
        rows = db.execute("""SELECT timestamp,open,high,low,close,volume
            FROM candles WHERE instrument_key=? ORDER BY timestamp DESC LIMIT ?""",
            (key, int(limit))).fetchall()
        rows.reverse()
        clean = []
        prev = None
        for r in rows:
            try:
                ts, o, h, lo, c, v = r
                vals = [float(o), float(h), float(lo), float(c), float(v)]
                if not all(math.isfinite(x) for x in vals): continue
                o, h, lo, c, v = vals
                if min(o, h, lo, c) <= 0 or v < 0 or h < max(o, lo, c) or lo > min(o, h, c): continue
                if prev is not None and str(ts) <= str(prev): continue
                clean.append((str(ts), o, h, lo, c, v)); prev = ts
            except Exception:
                continue
        return clean

    def _training_rows(self, db):
        symbols = db.execute("SELECT instrument_key,trading_symbol FROM instruments ORDER BY trading_symbol").fetchall()
        rows = []
        for key, symbol in symbols:
            bars = self._load_bars(db, key)
            if len(bars) < 100: continue
            # Only use fully confirmed pivots. Features end at the confirmation candle;
            # outcome bars begin strictly after confirmation, preventing look-ahead leakage.
            for i in range(30, len(bars) - 52):
                for direction in ("LONG",):
                    if not _pz_pivot(bars, i, direction): continue
                    confirm_i = i + 2
                    x = _pz_features(bars, confirm_i, direction)
                    if x is None: continue
                    prior = bars[max(0, i - 13):i + 1]
                    atr = sum(max(0.0, z[2] - z[3]) for z in prior) / len(prior)
                    if atr <= 0: continue
                    pivot = bars[i]
                    center = pivot[3] if direction == "LONG" else pivot[2]
                    width = max(0.12 * atr, center * 0.0005)
                    if direction == "LONG":
                        entry, sl = center + width, center - atr
                        t1, t2 = entry + 1.5 * atr, entry + 2.5 * atr
                        # Exclude examples whose entry trigger was already touched
                        # before the model's causal decision point.
                        if bars[confirm_i][2] >= entry: continue
                    else:
                        entry, sl = center - width, center + atr
                        t1, t2 = entry - 1.5 * atr, entry - 2.5 * atr
                        if bars[confirm_i][3] <= entry: continue
                    y1, y2 = _pz_outcome(bars, confirm_i, entry, sl, t1, t2, direction, horizon=48)
                    if y1 is None: continue
                    rows.append((bars[confirm_i][0], str(symbol), x, int(y1), int(y2 or 0)))
            # Keep memory and training cost bounded on low-resource Android devices.
            if len(rows) >= PROFIT_ZONE_MAX_TRAIN_ROWS * 2:
                break
        rows.sort(key=lambda r: (r[0], r[1]))
        if len(rows) > PROFIT_ZONE_MAX_TRAIN_ROWS:
            stride = max(1, len(rows) // PROFIT_ZONE_MAX_TRAIN_ROWS)
            rows = rows[::stride][:PROFIT_ZONE_MAX_TRAIN_ROWS]
        return rows

    def _audited_feedback_rows(self):
        """Return only verified, executed, audited zone outcomes for supervised feedback."""
        feedback = []
        try:
            pz_closed_loop_init()
            with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
                rows = db.execute("""SELECT symbol,outcome_label,signal_created_at,audited_at,payload_json
                    FROM profit_zone_outcomes WHERE evidence_status='VERIFIED_EXECUTED_AUDITED'
                    ORDER BY COALESCE(signal_created_at,audited_at),signal_id""").fetchall()
            for symbol,label,created,audited,payload_text in rows:
                try:
                    payload = json.loads(payload_text or "{}")
                    x = payload.get("model_features")
                    if not isinstance(x,list) or len(x) != 6:
                        continue
                    x = [float(v) for v in x]
                    if not all(math.isfinite(v) for v in x):
                        continue
                    y1 = 1 if label in ("T1_HIT","T2_HIT") else 0 if label == "SL_HIT" else None
                    y2 = 1 if label == "T2_HIT" else 0 if label in ("T1_HIT","SL_HIT") else None
                    if y1 is None or y2 is None:
                        continue
                    feedback.append((str(created or audited or ""),str(symbol),x,int(y1),int(y2)))
                except Exception:
                    continue
        except Exception as exc:
            backend_record_error("PZ_FEEDBACK_READ", exc)
        return feedback

    def train(self):
        if not self.db_path.exists():
            raise RuntimeError("Historical 5-minute database not found. Download NSE 5-minute history first.")
        with db_session(str(self.db_path), timeout=60) as db:
            db.execute("PRAGMA query_only=ON")
            rows = self._training_rows(db)
        historical_count = len(rows)
        audited_feedback = self._audited_feedback_rows()
        rows.extend(audited_feedback)
        rows.sort(key=lambda r: (r[0], r[1]))
        t1_rows = [(r[2], r[3]) for r in rows]
        t2_rows = [(r[2], r[4]) for r in rows]
        self.root.mkdir(parents=True, exist_ok=True)
        champion = self._load_models()
        t1_tmp = self.root / "profit_zone_t1_challenger.json"
        t2_tmp = self.root / "profit_zone_t2_challenger.json"
        t1_candidate = _pz_fit_binary(t1_rows, t1_tmp, "T1_BEFORE_SL")
        t2_candidate = _pz_fit_binary(t2_rows, t2_tmp, "T2_BEFORE_SL")
        def promote(candidate, incumbent, target_path):
            if candidate.get("status") != "TRAINED":
                return incumbent, candidate.get("status", "NOT_TRAINED"), False
            old_bal = safe_float((incumbent or {}).get("test_balanced_accuracy"), None)
            old_brier = safe_float((incumbent or {}).get("test_brier"), None)
            new_bal = safe_float(candidate.get("test_balanced_accuracy"), None)
            new_brier = safe_float(candidate.get("test_brier"), None)
            # First valid model may be installed. Later challengers must improve
            # balanced accuracy and must not worsen Brier score on chronological holdout.
            accepted = incumbent is None or (
                new_bal is not None and old_bal is not None and new_bal > old_bal + 1e-6
                and new_brier is not None and old_brier is not None and new_brier <= old_brier + 1e-6)
            if accepted:
                os.replace(str(t1_tmp if target_path.name == "profit_zone_t1_model.json" else t2_tmp), str(target_path))
                return candidate, "PROMOTED", True
            try:
                Path(t1_tmp if target_path.name == "profit_zone_t1_model.json" else t2_tmp).unlink(missing_ok=True)
            except Exception:
                pass
            return incumbent, "CHALLENGER_NOT_BETTER", False
        t1, t1_gate, t1_promoted = promote(t1_candidate, champion.get("t1"), self.root / "profit_zone_t1_model.json")
        t2, t2_gate, t2_promoted = promote(t2_candidate, champion.get("t2"), self.root / "profit_zone_t2_model.json")
        combined = {
            "version": 3, "trained_at": now_ist().isoformat(timespec="seconds"),
            "t1": t1 if t1 and t1.get("status") == "TRAINED" else None,
            "t2": t2 if t2 and t2.get("status") == "TRAINED" else None,
            "samples": len(rows), "historical_samples": historical_count,
            "audited_feedback_samples": len(audited_feedback),
            "t1_status": t1_gate, "t2_status": t2_gate,
            "promotion_gate": "CHRONOLOGICAL_HOLDOUT_BALANCED_ACCURACY_IMPROVES_AND_BRIER_NOT_WORSE",
            "t1_promoted": t1_promoted, "t2_promoted": t2_promoted
        }
        tmp = Path(str(self.model_path) + ".tmp")
        tmp.write_text(json.dumps(combined, indent=2), encoding="utf-8")
        os.replace(str(tmp), str(self.model_path))
        with open(self.dataset_path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["confirmation_timestamp", "symbol", "rvol", "directional_momentum_atr",
                        "atr_pct", "close_location_low_atr", "close_location_high_atr",
                        "is_long", "t1_before_sl", "t2_before_sl"])
            for ts, sym, x, y1, y2 in rows:
                w.writerow([ts, sym, *x, y1, y2])
        return {"status": "PROMOTED" if t1_promoted or t2_promoted else "CHALLENGER_NOT_BETTER",
                "samples": len(rows), "historical_samples": historical_count,
                "audited_feedback_samples": len(audited_feedback),
                "t1": {**(t1 or {}), "promotion_gate": t1_gate, "promoted": t1_promoted},
                "t2": {**(t2 or {}), "promotion_gate": t2_gate, "promoted": t2_promoted}}

    def _load_models(self):
        models = {"t1": None, "t2": None}
        manifest_loaded = False
        if self.model_path.exists():
            try:
                saved = json.loads(self.model_path.read_text(encoding="utf-8"))
                if isinstance(saved, dict) and int(saved.get("version", 0)) >= 2:
                    models["t1"], models["t2"] = saved.get("t1"), saved.get("t2")
                    manifest_loaded = True
            except Exception:
                pass
        if not manifest_loaded:
            models["t1"] = _pz_load_saved_model(self.root / "profit_zone_t1_model.json")
            models["t2"] = _pz_load_saved_model(self.root / "profit_zone_t2_model.json")
        for target in ("t1", "t2"):
            if _pz_predict(models[target], [0.0] * 6) is None:
                models[target] = None
        return models

    def _nifty500_symbols(self):
        """Load and validate the current official NIFTY 500 constituent list."""
        fresh = NIFTY500_CACHE_FILE.exists()
        if fresh:
            try:
                fresh = (_time.time() - NIFTY500_CACHE_FILE.stat().st_mtime) < 7 * 86400
            except OSError:
                fresh = False
        if not fresh:
            last_error = None
            payload = None
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
                       "Accept": "text/csv,application/csv,*/*"}
            for url in (NIFTY500_CONSTITUENTS_URL, NIFTY500_FALLBACK_URL):
                try:
                    response = http_get(url, headers=headers, timeout=REQUEST_TIMEOUT)
                    response.raise_for_status()
                    candidate = response.content
                    parsed = list(csv.DictReader(candidate.decode("utf-8-sig", errors="replace").splitlines()))
                    if not parsed:
                        raise RuntimeError("Official NIFTY 500 constituent CSV is empty.")
                    col = next((k for k in parsed[0] if str(k).strip().lower() in ("symbol", "trading symbol")), None)
                    if not col:
                        raise RuntimeError("Official NIFTY 500 CSV has no Symbol column.")
                    symbols = {str(row.get(col, "")).strip().upper() for row in parsed
                               if str(row.get(col, "")).strip()}
                    symbols = {s for s in symbols if not s.startswith("DUMMY")}
                    if not 490 <= len(symbols) <= 510:
                        raise RuntimeError(f"Official NIFTY 500 file returned {len(symbols)} valid symbols; refusing incomplete universe.")
                    payload = candidate
                    break
                except Exception as exc:
                    last_error = exc
            if payload is not None:
                tmp = Path(str(NIFTY500_CACHE_FILE) + ".tmp")
                tmp.write_bytes(payload)
                os.replace(str(tmp), str(NIFTY500_CACHE_FILE))
            elif not NIFTY500_CACHE_FILE.exists():
                raise RuntimeError("Unable to refresh official NIFTY 500 constituents: " + friendly_error(last_error))
        parsed = list(csv.DictReader(NIFTY500_CACHE_FILE.read_text(
            encoding="utf-8-sig", errors="replace").splitlines()))
        if not parsed:
            raise RuntimeError("NIFTY 500 constituent cache is unreadable.")
        col = next((k for k in parsed[0] if str(k).strip().lower() in ("symbol", "trading symbol")), None)
        if not col:
            raise RuntimeError("NIFTY 500 constituent cache has no Symbol column.")
        symbols = sorted({str(row.get(col, "")).strip().upper() for row in parsed
                          if str(row.get(col, "")).strip()
                          and not str(row.get(col, "")).strip().upper().startswith("DUMMY")})
        if not 490 <= len(symbols) <= 510:
            raise RuntimeError(f"NIFTY 500 cache contains {len(symbols)} valid symbols; expected approximately 500.")
        return symbols

    def scan_live_nifty500(self, client, progress_callback=None):
        """Scan the official NIFTY 500 using historical ML warm-up and fresh Upstox completed 5m candles."""
        models=self._load_models()
        self.last_market_leaders = []
        self.last_market_leader_stats = {"observed": 0, "ranked": 0, "insufficient_live_bars": 0}
        db_available = self.db_path.exists()
        symbols=self._nifty500_symbols()
        instrument_map=client._load_map()
        available=[sym for sym in symbols if sym in instrument_map]
        if len(available) < 450:
            raise RuntimeError(f"Only {len(available)}/{len(symbols)} NIFTY 500 constituents resolve in Upstox instrument master; at least 450 are required. Refresh instruments.")
        # Iterate the full official universe, not only resolvable symbols. This keeps
        # the denominator honest and makes missing instrument-master rows visible.
        results=[]; errors=[]; processed=0
        db_context = db_session(str(self.db_path), timeout=60) if db_available else db_session(":memory:", timeout=60)
        with db_context as db:
            if db_available:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
            for index, symbol in enumerate(symbols, 1):
                scan_stage = "INSTRUMENT_RESOLUTION"
                if symbol not in instrument_map:
                    errors.append((symbol, "INSTRUMENT_RESOLUTION | LookupError: symbol missing from Upstox instrument master | at _load_map"))
                    if progress_callback and (index==1 or index%5==0 or index==len(symbols)):
                        try: progress_callback(index, len(symbols), symbol, len(results), len(errors))
                        except Exception: pass
                    continue
                try:
                    details=client.resolve_instrument_details(symbol)
                    key=details["instrument_key"]
                    scan_stage = "HISTORICAL_WARMUP"
                    historical=self._load_bars(db, key, 1200) if db_available else []
                    # Historical warm-up is required for Profit Zones, but not for
                    # today's independent market-leader discovery.
                    scan_stage = "LIVE_5M_FETCH"
                    live=client.fetch_5min_candles(key)
                    live_rows=[]
                    for c in live:
                        if c.get("is_complete") is False:
                            continue
                        ts=c.get("timestamp") or c["dt"].isoformat()
                        live_rows.append((str(ts), float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]), float(c["volume"])))
                    # Store validated completed live candles for future historical retraining.
                    if live_rows:
                        db.executemany("""INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(instrument_key,timestamp) DO UPDATE SET
                            trading_symbol=excluded.trading_symbol,name=excluded.name,
                            open=excluded.open,high=excluded.high,low=excluded.low,
                            close=excluded.close,volume=excluded.volume,open_interest=excluded.open_interest""",
                            [(key, row[0], symbol, details.get("name", ""), row[1], row[2], row[3], row[4], row[5], 0.0)
                             for row in live_rows])
                    merged={r[0]:r for r in historical}
                    for r in live_rows: merged[r[0]]=r
                    bars=sorted(merged.values(), key=lambda r:r[0])[-1200:]
                    leader = _pz_daily_market_leader(symbol, one_minute if (one_minute := (getattr(client, "last_1m_candles", []) or [])) else [], historical)
                    if leader:
                        results_leader = leader
                        results_leader["universe"] = "NIFTY500"
                        results_leader["market_leader_type"] = (
                            "TOP_GAINER" if (leader.get("day_change_pct") or leader.get("intraday_change_pct") or 0) > 0
                            else "TOP_LOSER" if (leader.get("day_change_pct") or leader.get("intraday_change_pct") or 0) < 0
                            else "ACTIVE"
                        )
                        self.last_market_leaders.append(results_leader)
                        self.last_market_leader_stats["observed"] += 1
                    else:
                        self.last_market_leader_stats["insufficient_live_bars"] += 1
                    zones = _pz_zone_candidates(bars, symbol, models) if len(bars) >= 80 else []
                    scan_stage = "ZONE_CANDIDATE_CALCULATION"
                    model_version = hashlib.sha256(self.model_path.read_bytes()).hexdigest()[:16] if self.model_path.exists() else "UNTRAINED"
                    age=_pz_candle_age_hours(bars[-1][0])
                    if age is None or age > 0.25:
                        raise RuntimeError("latest completed 5m candle is not fresh (older than 15 minutes)")
                    one_minute=getattr(client, "last_1m_candles", []) or []
                    # A fresh 5m candle alone does not prove that the displayed CMP is live.
                    # Require a valid, recent 1m price candle before tagging a zone LIVE.
                    if not one_minute:
                        raise RuntimeError("live 1-minute price feed is empty; refusing to label zone price LIVE")
                    price_candle = one_minute[-1]
                    live_price = safe_float(price_candle.get("close"), None)
                    if live_price is None or not math.isfinite(live_price) or live_price <= 0:
                        raise RuntimeError("latest 1-minute price candle has an invalid close")
                    price_dt = price_candle.get("dt")
                    if not isinstance(price_dt, datetime):
                        price_dt = parse_iso_timestamp(price_candle.get("timestamp") or "")
                    if price_dt.tzinfo is None:
                        price_dt = price_dt.replace(tzinfo=IST)
                    price_age_seconds = (now_ist() - price_dt.astimezone(IST)).total_seconds()
                    if price_age_seconds < -120 or price_age_seconds > 300:
                        raise RuntimeError(
                            f"latest 1-minute price candle is stale or future-dated ({price_age_seconds:.0f}s); refusing LIVE zone status"
                        )
                    for z in zones:
                        if str(z.get("direction", "")).upper() != "LONG":
                            continue
                        z["model_version"] = model_version
                        z["tick_size"] = details.get("tick_size", 0.0)
                        z["price"]=round(live_price,2)
                        z["triggered"]=bool(live_price >= z["entry"] if z["direction"]=="LONG" else live_price <= z["entry"])
                        z["data_freshness"]="LIVE"; z["candle_age_hours"]=round(age,3)
                        z["prediction_source"]="UPSTOX_LIVE_5M_FEATURES_1M_PRICE"; z["universe"]="NIFTY500"
                        z["last_candle"]=bars[-1][0]
                        z["price_timestamp"]=(price_candle.get("timestamp") or bars[-1][0])
                        record_profit_zone_evidence(z)
                    results.extend([z for z in zones if str(z.get("direction", "")).upper() == "LONG"]); processed+=1
                except Exception as exc:
                    # Keep the human-readable message and exact exception class/stage.
                    # The final traceback frame identifies the source line without flooding the UI.
                    tb = traceback.extract_tb(exc.__traceback__)
                    frame = tb[-1] if tb else None
                    location = (f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" if frame else "unknown")
                    detail = (f"{scan_stage} | {type(exc).__name__}: {friendly_error(exc)} | at {location}")
                    errors.append((symbol, detail))
                if progress_callback and (index==1 or index%5==0 or index==len(symbols)):
                    try: progress_callback(index, len(symbols), symbol, len(results), len(errors))
                    except Exception: pass
        results = pz_dedupe_zones(results)
        for z in results:
            record_profit_zone_evidence(z)
        results.sort(key=lambda z:z["rank"], reverse=True)
        self.last_market_leaders.sort(
            key=lambda x: ((x.get("day_change_pct") if x.get("day_change_pct") is not None else
                            x.get("intraday_change_pct") or -999.0), x.get("leader_score",0)),
            reverse=True)
        # Defensive display-level de-duplication: at most one daily leader per symbol.
        unique_leaders = {}
        for leader_row in self.last_market_leaders:
            sym = str(leader_row.get("symbol") or "").upper().strip()
            if not sym:
                continue
            prior = unique_leaders.get(sym)
            if prior is None or safe_float(leader_row.get("leader_score"), -1) > safe_float(prior.get("leader_score"), -1):
                unique_leaders[sym] = leader_row
        self.last_market_leaders = sorted(
            unique_leaders.values(),
            key=lambda x: ((x.get("day_change_pct") if x.get("day_change_pct") is not None else
                            x.get("intraday_change_pct") or -999.0), x.get("leader_score",0)),
            reverse=True)[:100]
        self.last_market_leader_stats["ranked"] = len(self.last_market_leaders)
        return results, processed, len(symbols), errors, bool(models["t1"] or models["t2"])

    @staticmethod
    def _next_weekday(date_value):
        day = date_value + timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        return day

    def scan_overnight(self, client, progress_callback=None, asof_date=None, target_date=None, limit=100):
        """Build next-session candidates from Upstox V3 5-minute history only.

        No local historical candle database is read or used as a fallback.
        Local model artifacts may still be loaded for inference; candle inputs
        for this scan are fetched directly from Upstox for every NIFTY 500 name.
        """
        if client is None or not getattr(client, "token", "").strip():
            raise RuntimeError("A valid Upstox access token is required. Overnight scan will not use local candle data.")
        models = self._load_models()
        backend_init()
        symbols = self._nifty500_symbols()
        instrument_map = client._load_map()
        available = [sym for sym in symbols if sym in instrument_map]
        if len(available) < 450:
            raise RuntimeError(f"Only {len(available)}/{len(symbols)} official NIFTY 500 symbols resolve in Upstox instrument master; at least 450 are required.")
        if asof_date:
            cutoff_date = datetime.strptime(str(asof_date), "%Y-%m-%d").date()
        else:
            cutoff_date = now_ist().date()
        # Upstox V3 limits 1–15 minute history to one month per request.
        # 29 calendar days before the inclusive cutoff stays inside that limit.
        from_date = cutoff_date - timedelta(days=29)
        target_day = (datetime.strptime(str(target_date), "%Y-%m-%d").date() if target_date
                      else self._next_weekday(cutoff_date))
        if target_day <= cutoff_date:
            raise ValueError("Target session must be after the overnight scan date.")
        results, errors = [], []
        total = len(symbols)
        for index, symbol in enumerate(symbols, 1):
            try:
                if symbol not in instrument_map:
                    raise LookupError("Symbol missing from the current Upstox NSE instrument master.")
                details = client.resolve_instrument_details(symbol)
                key = details["instrument_key"]
                rows = client.fetch_historical_5min_range(key, from_date.isoformat(), cutoff_date.isoformat())
                # Hard cutoff: do not allow any candle after the requested as-of date.
                rows = [r for r in rows if parse_iso_timestamp(r[0]).date() <= cutoff_date]
                if len(rows) < 80:
                    raise ValueError(f"Only {len(rows)} valid Upstox 5-minute candles in the one-month API window; at least 80 are required.")
                zones = _pz_zone_candidates(rows, symbol, models)
                for z in zones:
                    z["scan_mode"] = "OVERNIGHT_UPSTOX_V3_DIRECT"
                    z["overnight_asof_date"] = cutoff_date.isoformat()
                    z["target_session_date"] = target_day.isoformat()
                    z["data_source"] = "UPSTOX_V3_HISTORICAL_CANDLE_API"
                    z["data_interval"] = "5m"
                    z["data_window_from"] = from_date.isoformat()
                    z["data_window_to"] = cutoff_date.isoformat()
                    z["data_candles_count"] = len(rows)
                    z["data_freshness_at_scan"] = "DIRECT_UPSTOX_V3_HISTORICAL_ASOF_CUTOFF"
                    z["future_data_used"] = False
                    z["local_candle_database_used"] = False
                    z["selection_reason"] = ("Ranked from confirmed LONG Profit Zone candidates using completed 5-minute candles fetched directly from Upstox V3; "
                                              "no local candle database was used. Candidate ranking is not a guaranteed next-session performer forecast.")
                    results.append(z)
            except Exception as exc:
                errors.append((str(symbol), friendly_error(exc)))
            if progress_callback and (index == 1 or index % 5 == 0 or index == total):
                try:
                    progress_callback(index, total, str(symbol), len(results), len(errors))
                except Exception:
                    pass
        results = pz_dedupe_zones(results)
        results.sort(key=lambda z: safe_float(z.get("rank"), -1), reverse=True)
        results = results[:max(1, min(int(limit), 300))]
        stamp = now_ist().isoformat(timespec="seconds")
        with db_session(str(BACKEND_DB_FILE), timeout=30) as db:
            db.execute("DELETE FROM overnight_candidates WHERE target_date=?", (target_day.isoformat(),))
            for z in results:
                db.execute("""INSERT INTO overnight_candidates(target_date,asof_date,symbol,rank,payload_json,created_at)
                    VALUES(?,?,?,?,?,?)""", (target_day.isoformat(), cutoff_date.isoformat(), str(z["symbol"]).upper(),
                    safe_float(z.get("rank"), 0), json.dumps(z, default=str, separators=(",", ":")), stamp))
        return results, len(available), cutoff_date.isoformat(), target_day.isoformat(), errors

    def scan(self, progress_callback=None):
        if not self.db_path.exists():
            raise RuntimeError("Historical 5-minute database not found. Download NSE 5-minute history first.")
        models = self._load_models()
        results = []
        with db_session(str(self.db_path), timeout=60) as db:
            db.execute("PRAGMA query_only=ON")
            instruments = db.execute("""SELECT i.instrument_key,i.trading_symbol,COUNT(c.timestamp),MAX(c.timestamp)
                FROM instruments i JOIN candles c ON c.instrument_key=i.instrument_key
                GROUP BY i.instrument_key,i.trading_symbol ORDER BY i.trading_symbol""").fetchall()
            total = len(instruments)
            for index, (key, symbol, count, last) in enumerate(instruments, 1):
                bars = self._load_bars(db, key, 1200)
                results.extend(_pz_zone_candidates(bars, symbol, models))
                if progress_callback and (index == 1 or index % 10 == 0 or index == total):
                    try:
                        progress_callback(index, total, str(symbol), len(results))
                    except Exception:
                        pass
        results = pz_dedupe_zones(results)
        for z in results:
            record_profit_zone_evidence(z)
        results.sort(key=lambda x: x["rank"], reverse=True)
        return results, len(instruments), bool(models["t1"] or models["t2"])




# ============================================================
def overnight_compare_live(target_date, live_zones, live_leaders):
    """Compare saved overnight candidates with next-session live discoveries."""
    backend_init()
    target=str(target_date)
    zone_symbols={str(z.get("symbol") or "").upper().strip() for z in (live_zones or []) if z.get("symbol")}
    leader_symbols={str(z.get("symbol") or "").upper().strip() for z in (live_leaders or []) if z.get("symbol")}
    with db_session(str(BACKEND_DB_FILE),timeout=20) as db:
        rows=db.execute("SELECT symbol,rank,payload_json FROM overnight_candidates WHERE target_date=? ORDER BY rank DESC",(target,)).fetchall()
        if not rows:
            return {"available":False,"target_date":target,"total":0,"matches":[],"leader_only":[],"missed":[]}
        matches=[]; leader_only=[]; missed=[]
        for symbol,rank,payload in rows:
            item=json.loads(payload) if payload else {}
            item["morning_live_zone_match"]=symbol in zone_symbols
            item["morning_live_leader_match"]=symbol in leader_symbols
            if symbol in zone_symbols: matches.append(item)
            elif symbol in leader_symbols: leader_only.append(item)
            else: missed.append(item)
            db.execute("UPDATE overnight_candidates SET live_zone_match=?,live_leader_match=?,matched_at=? WHERE target_date=? AND symbol=?",
                       (int(symbol in zone_symbols),int(symbol in leader_symbols),now_ist().isoformat(timespec="seconds"),target,symbol))
        return {"available":True,"target_date":target,"total":len(rows),"matches":matches,"leader_only":leader_only,"missed":missed}


# V5.4.36 — AUTOMATIC PROFIT ZONE → SIGNAL → PAPER PIPELINE
# ============================================================
PZ_AUTO_PIPELINE_VERSION = "1.4"  # V5.4.48 session and live-price integrity
PZ_AUTO_MAX_SIGNALS_PER_CYCLE = 12


def pz_snap_to_tick(levels, tick_size):
    """Round price levels to the nearest exchange tick (unchanged if tick unknown)."""
    tick = safe_float(tick_size, 0.0)
    if tick <= 0:
        return dict(levels)
    return {k: round(round(v / tick) * tick, 4) for k, v in levels.items()}


def pz_selection_explainability(zone):
    """Explain why a live profit zone ranked/qualified; preserve measured evidence only."""
    if not isinstance(zone, dict):
        return {"status": "UNAVAILABLE", "reasons": ["Zone evidence unavailable"]}
    structure = safe_float(zone.get("structural_quality"), None)
    behaviour = safe_float(zone.get("behavioural_quality"), None)
    execution = safe_float(zone.get("execution_quality"), None)
    rank = safe_float(zone.get("rank"), None)
    p1, p2 = safe_float(zone.get("p_t1"), None), safe_float(zone.get("p_t2"), None)
    age = safe_float(zone.get("age_bars"), None)
    freshness = zone.get("data_freshness", "UNKNOWN")
    reasons = []
    if structure is not None: reasons.append(f"Structural zone quality: {structure:.1f}/100")
    if behaviour is not None: reasons.append(f"Stock behaviour DNA score: {behaviour:.1f}/100")
    if execution is not None: reasons.append(f"Entry execution quality: {execution:.1f}/100")
    if p1 is not None: reasons.append(f"Historical ML T1 estimate: {p1*100.0:.1f}% (model estimate, not guarantee)")
    if p2 is not None: reasons.append(f"Historical ML T2 estimate: {p2*100.0:.1f}% (model estimate, not guarantee)")
    if age is not None: reasons.append(f"Pivot/zone age: {int(age)} bars; freshness contribution decreases with age")
    reasons.append(f"Market data freshness at selection: {freshness}")
    reasons.append("Selected because it ranked highest among eligible, fresh LONG zones for this stock/cycle; same-stock duplicates were suppressed.")
    reasons.append("Eligibility gates: live/fresh completed candle, valid non-invalidated zone, positive net economics, and valid tick-aligned SL < Entry < T1 < T2.")
    return {"status": "RECORDED", "rank": rank, "zone_quality_score": safe_float(zone.get("zone_quality_score"), None),
            "structural_quality": structure, "behavioural_quality": behaviour, "execution_quality": execution,
            "p_t1_model_estimate": p1, "p_t2_model_estimate": p2, "age_bars": age,
            "data_freshness": freshness, "score_semantics": zone.get("score_semantics"), "reasons": reasons}


def pz_lifecycle_explainability(signal, rows):
    """Explain entry, candle-by-candle LONG condition continuity and outcome evidence."""
    rows = list(rows or [])
    entry_i = next((i for i, r in enumerate(rows) if r.get("entry_triggered")), None)
    if entry_i is None:
        return {"status": "WAITING_FOR_ENTRY", "entry_reason": "No completed-candle entry trigger has been confirmed yet.",
                "continuity": "NOT_STARTED", "indicator_continuity": [],
                "outcome_reason": "No outcome confirmed."}
    entry = safe_float(signal.get("entry"), None)
    t1, t2, sl = (safe_float(signal.get(k), None) for k in ("t1", "t2", "sl"))
    post = rows[entry_i:]
    highs = [safe_float(r.get("high"), None) for r in post]
    lows = [safe_float(r.get("low"), None) for r in post]
    closes = [safe_float(r.get("close"), None) for r in post]
    highs = [x for x in highs if x is not None]; lows = [x for x in lows if x is not None]
    closes = [x for x in closes if x is not None]
    max_high, min_low = (max(highs) if highs else None), (min(lows) if lows else None)
    favourable = ((max_high-entry)/entry*100.0) if entry and max_high is not None else None
    adverse = (max(0.0, (entry-min_low)/entry*100.0)) if entry and min_low is not None else None
    entry_candle = rows[entry_i]
    continuation_closes = sum(1 for x in closes if entry is not None and x >= entry)
    continuation = (f"{continuation_closes}/{len(closes)} post-entry candle closes remained at/above entry; "
                    f"observed MFE {favourable:.2f}% and MAE {adverse:.2f}%." if closes and favourable is not None and adverse is not None
                    else "Insufficient post-entry candle data to assess price continuation.")
    # Exact original zone lifecycle guard: candidate was invalidated when a close
    # fell to/below SL or reached/ exceeded T1 before/while tracking. Keep separate
    # from contextual EMA/RSI/VWAP/RVOL checks, which were not selection hard gates.
    indicator_rows = []
    for row in post:
        snap = row.get("indicator_snapshot") or {}
        checks = row.get("indicator_condition_checks") or {}
        indicator_rows.append({"timestamp": row.get("timestamp"), "snapshot": snap,
                               "checks": checks,
                               "zone_validity": ("UNAVAILABLE" if safe_float(row.get("close"), None) is None or sl is None or t1 is None
                                                 else "VALID" if sl < float(row.get("close")) < t1 else "INVALIDATED_OR_TARGET_REACHED")})
    latest_checks = indicator_rows[-1].get("checks", {}) if indicator_rows else {}
    counts = {}
    for key in ("EMA9_ABOVE_EMA20", "CLOSE_ABOVE_REPLAY_WINDOW_VWAP", "RSI_BULLISH_MOMENTUM_50_TO_70", "RVOL20_AT_LEAST_1", "POSITIVE_3BAR_MOMENTUM"):
        vals = [x.get("checks", {}).get(key) for x in indicator_rows]
        counts[key] = {"maintained": sum(v == "MAINTAINED" for v in vals),
                       "broken": sum(v == "BROKEN" for v in vals),
                       "unavailable": sum(v == "UNAVAILABLE" for v in vals),
                       "latest": latest_checks.get(key, "UNAVAILABLE")}
    verdict = str(rows[-1].get("verdict") or "")
    hit_row = next((r for r in rows if r.get("t2_hit") or r.get("t1_hit") or r.get("sl_hit")), None)
    outcome = "No decisive T1/T2/SL event confirmed in completed candles."
    if hit_row:
        stamp = hit_row.get("timestamp", "time unavailable")
        if hit_row.get("t2_hit"):
            outcome = f"T2 hit: observed candle high {safe_float(hit_row.get('high'),0):.2f} reached/exceeded frozen T2 {t2:.2f}; close {safe_float(hit_row.get('close'),0):.2f}. Evidence time: {stamp}."
        elif hit_row.get("t1_hit"):
            outcome = f"T1 hit: observed candle high {safe_float(hit_row.get('high'),0):.2f} reached/exceeded frozen T1 {t1:.2f}; close {safe_float(hit_row.get('close'),0):.2f}. Evidence time: {stamp}."
        elif hit_row.get("sl_hit"):
            outcome = f"SL hit: observed candle low {safe_float(hit_row.get('low'),0):.2f} reached/fell below frozen SL {sl:.2f}; close {safe_float(hit_row.get('close'),0):.2f}. Evidence time: {stamp}."
        if hit_row.get("ambiguous"):
            outcome += " Multiple lifecycle levels may have been touched in the same candle; intrabar order is ambiguous."
    # Concise factual latest indicator summary for the report panel.
    latest_snapshot = indicator_rows[-1].get("snapshot", {}) if indicator_rows else {}
    selection_snapshot = signal.get("profit_zone_selection_indicator_snapshot") or {}
    selection_checks = pz_indicator_condition_status(selection_snapshot)
    baseline_to_latest = {}
    for key in ("EMA9_ABOVE_EMA20", "CLOSE_ABOVE_REPLAY_WINDOW_VWAP", "RSI_BULLISH_MOMENTUM_50_TO_70", "RVOL20_AT_LEAST_1", "POSITIVE_3BAR_MOMENTUM"):
        before, after = selection_checks.get(key, "UNAVAILABLE"), latest_checks.get(key, "UNAVAILABLE")
        baseline_to_latest[key] = ("MAINTAINED" if before == "MAINTAINED" and after == "MAINTAINED" else
                                   "LOST_AFTER_ENTRY" if before == "MAINTAINED" and after == "BROKEN" else
                                   "IMPROVED_AFTER_ENTRY" if before == "BROKEN" and after == "MAINTAINED" else
                                   "UNAVAILABLE" if "UNAVAILABLE" in (before, after) else "NOT_PRESENT_AT_SELECTION")
    indicator_summary = []
    for key, label in (("EMA9_ABOVE_EMA20", "EMA9 > EMA20"),
                       ("CLOSE_ABOVE_REPLAY_WINDOW_VWAP", "Close > replay-window VWAP"),
                       ("RSI_BULLISH_MOMENTUM_50_TO_70", "RSI14 50–70"),
                       ("RVOL20_AT_LEAST_1", "RVOL20 >= 1.0"),
                       ("POSITIVE_3BAR_MOMENTUM", "3-bar momentum positive")):
        indicator_summary.append(f"{label}: {latest_checks.get(key, 'UNAVAILABLE')}")
    return {"status": "RECORDED", "entry_reason": f"Entry triggered when completed 5-minute candle crossed frozen LONG entry {entry:.2f}; trigger candle O/H/L/C={safe_float(entry_candle.get('open'),0):.2f}/{safe_float(entry_candle.get('high'),0):.2f}/{safe_float(entry_candle.get('low'),0):.2f}/{safe_float(entry_candle.get('close'),0):.2f}.",
            "continuity": continuation, "post_entry_candles": len(closes), "mfe_pct": favourable, "mae_pct": adverse,
            "indicator_continuity": indicator_rows, "indicator_condition_counts": counts,
            "selection_indicator_snapshot": selection_snapshot, "selection_indicator_checks": selection_checks,
            "baseline_to_latest_indicator_status": baseline_to_latest,
            "latest_indicator_snapshot": latest_snapshot, "latest_indicator_summary": indicator_summary,
            "continuity_scope_warning": "EMA/RSI/RVOL/momentum continue from the stored scan-time 120-candle seed plus post-signal candles. VWAP is reset to the current calendar/session date using available same-day seed and replay candles. EMA/RSI/VWAP/RVOL checks are contextual monitoring metrics, not original Profit Zone hard-selection gates.",
            "outcome_reason": outcome, "validator_verdict": verdict,
            "evidence_source": "COMPLETED_5M_CANDLE_REPLAY"}


def pz_signal_from_zone(zone):
    """Create a stable, immutable LONG signal from a qualified live zone."""
    if not isinstance(zone, dict) or str(zone.get("direction", "")).upper() != "LONG":
        return None
    zid = str(zone.get("zone_id") or pz_stable_zone_id(zone) or "")
    symbol = str(zone.get("symbol") or "").upper().strip()
    levels = {k: safe_float(zone.get(src), None) for k, src in
              (("entry", "entry"), ("sl", "sl"), ("t1", "t1"), ("t2", "t2"))}
    if not zid or not symbol or any(v is None or v <= 0 for v in levels.values()):
        return None
    # Zone maths yields 2-decimal prices; validation requires exchange-tick prices.
    levels = pz_snap_to_tick(levels, zone.get("tick_size"))
    if not (levels["sl"] < levels["entry"] < levels["t1"] < levels["t2"]):
        return None
    sid = "PZ-" + hashlib.sha256((zid + "|AUTO_SIGNAL_V1").encode("utf-8")).hexdigest()[:24].upper()
    now = now_ist()
    signal = {
        "id": sid, "signal_id": sid, "zone_id": zid,
        "zone_model_version": str(zone.get("model_version") or "UNVERSIONED"),
        "stock": symbol, "symbol": symbol, "direction": "LONG",
        "signal_date": now.strftime("%Y-%m-%d"),
        "signal_time": (now + timedelta(seconds=59)).strftime("%H:%M"),
        "created_at": now.isoformat(timespec="seconds"),
        "signal_created_at": now.isoformat(timespec="seconds"),
        "entry": levels["entry"], "sl": levels["sl"],
        "t1": levels["t1"], "t2": levels["t2"],
        "frozen_levels": dict(levels),
        "profit_zone_alignment": True,
        "profit_zone_source": "NIFTY500_LIVE_PROFIT_ZONE",
        "profit_zone_rank": safe_float(zone.get("rank"), None),
        "profit_zone_p_t1": safe_float(zone.get("p_t1"), None),
        "profit_zone_p_t2": safe_float(zone.get("p_t2"), None),
        "zone_model_features": list(zone.get("model_features") or []),
        "profit_zone_selection_indicator_snapshot": dict(zone.get("selection_indicator_snapshot") or {}),
        "zone_indicator_seed_candles": list(zone.get("indicator_seed_candles") or []),
        "profit_zone_selection_reason": pz_selection_explainability(zone),
        "profit_zone_rank_components": dict(zone.get("rank_components") or {}),
        "market_data_asof": zone.get("last_candle"),
        "market_data_fresh": zone.get("data_freshness") == "LIVE",
        "model_version": zone.get("model_version"),
        "status": "ACTIVE", "auto_generated": True,
        "auto_pipeline_version": PZ_AUTO_PIPELINE_VERSION,
        "execution_state": "NOT_TRIGGERED",
    }
    lifecycle_defaults(signal)
    return signal



class SignalDoctorApp(App):
    def __init__(self, **kw):
        super().__init__(**kw)
        # Before sign-in, point every data reader at an isolated empty namespace.
        # This prevents even pre-built tabs from reading the old shared local files.
        activate_user_storage("UNAUTHENTICATED_LOCKED_NAMESPACE")
        self.signals = []  # loaded only after the real Firebase UID is activated
        self.auto_event = None
        self.busy = False
        self.network_buttons = []
        self.latest_report_text = ""
        self.activity_text = ""
        self.latest_summary_text = ""
        self.lock = threading.RLock()
        self.settings = load_settings()
        self.settings["firebase_api_key"] = FIREBASE_WEB_API_KEY.strip() or self.settings.get("firebase_api_key", "")
        self.settings["firebase_project_id"] = FIREBASE_PROJECT_ID.strip() or self.settings.get("firebase_project_id", "")
        self.firebase = FirebaseCloud(self.settings.get("firebase_api_key", ""), self.settings.get("firebase_project_id", ""))
        self._auth_restore_started = False
        self.auto_pause_date = ""
        self._clear_armed = 0.0
        self.form_date = ""
        self.fields = {}
        self.direction_value = "LONG"
        self.input_mode = "MANUAL"
        self.pending_signal = None
        self.stock_suggestion_buttons = []
        self.import_input = None
        self.import_panel = None
        self.preview_label = None
        self._last_structured_report = None
        self._last_report_signal_key = None
        self.tiles = {"levels": {}, "seq": {}, "exc": {}, "model": {}}
        self.candle_evidence = {}
        self._last_validated_signal = {}
        self.wallet_refresh_event = None
        self.wallet_status_label = None
        self.wallet_summary_label = None
        self.wallet_positions_label = None
        self.wallet_adaptive_label = None
        self.watchlist_symbol_input = None
        self.watchlist_tracking_label = None
        self.watchlist_tracking_event = None
        self.watchlist_replay_event = None
        self.watchlist_tracking_busy = False
        self._watchlist_ltp_cache = {}
        self._watchlist_tracking_last_poll = None
        self._watchlist_tracking_last_error = ""
        self._watchlist_tracking_last_success = 0
        self._watchlist_candle_cache = {}
        self.hist_dl_stop = threading.Event()
        self.hist_dl_thread = None
        self.hist_dl_status_label = None
        self.hist_dl_start_input = None
        self.hist_dl_end_input = None
        self.hist_pit_membership_input = None
        self.hist_dl_running = False
        self.profit_zone_running = False
        self.profit_zone_status = None
        self.profit_zone_output = None
        self.profit_zone_scroll = None
        self.profit_zone_last_good_report = ""
        self.profit_zone_last_good_results = []
        self.profit_zone_last_good_at = None
        self.profit_zone_training_summary = ""
        self.profit_zone_live_event = None
        self.profit_zone_live_running = False
        self.profit_zone_live_stop = threading.Event()
        self.profit_zone_live_last_run = None
        # Android partial wake lock keeps CPU/network work alive while the UI is backgrounded.
        # It is held only for the duration of an explicitly started overnight scan.
        self._overnight_wakelock = None
        self._overnight_wakelock_lock = threading.RLock()
        self._overnight_scan_started_at = None
        # Independent paper-position monitor: does not depend on opening Wallet/Watchlist.
        self.paper_monitor_event = None
        self.paper_monitor_busy = False

    def button(self, text, cb, accent, network=False, small=False):
        b = PolishedButton(text=text, accent=accent)
        if small:
            b.font_size, b.height = "10sp", dp(40)
        b.bind(on_release=lambda *_: cb())
        if network:
            self.network_buttons.append(b)
        return b

    def scroll(self, content):
        # Native damped physics + a lower gesture threshold makes finger scrolling
        # start promptly and settle naturally on Android touch screens.
        s = ScrollView(do_scroll_x=False, bar_width=dp(3), effect_cls=DampedScrollEffect,
                       scroll_type=["bars", "content"], scroll_timeout=120,
                       scroll_distance=dp(11), smooth_scroll_end=10)
        s.add_widget(content)
        return s

    def content(self):
        c = BoxLayout(orientation="vertical", spacing=dp(10),
                      padding=[dp(8), dp(8), dp(8), dp(12)], size_hint_y=None)
        c.bind(minimum_height=c.setter("height"))
        return c

    def tile_card(self, title, color, specs, store, cls=Tile, extra=None):
        th = cls.HEIGHT
        rows = (len(specs) + 1) // 2
        grid_h = rows * th + (rows - 1) * 5
        extra_h = 24 if extra is not None else 0
        children = 3 if extra is not None else 2
        card = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(8), size_hint_y=None,
                            height=dp(16 + 26 + grid_h + extra_h + 5 * (children - 1)))
        card.add_widget(section_header(title, color))
        grid = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(grid_h))
        for key, label, accent in specs:
            t = cls(label, accent)
            store[key] = t
            grid.add_widget(t)
        grow_to_content(grid, grid.height)
        card.add_widget(grid)
        if extra is not None:
            card.add_widget(extra)
        return card

    def fit_panel(self, panel, minimum=0):
        """Let vertical cards grow to their children's measured height."""
        panel.size_hint_y = None
        panel.bind(minimum_height=lambda widget, value: setattr(
            widget, "height", max(dp(minimum), value)))
        Clock.schedule_once(lambda _dt, w=panel: setattr(
            w, "height", max(dp(minimum), w.minimum_height)), 0)
        return panel

    def text_input(self, **kw):
        base = dict(multiline=False, background_normal="", background_active="",
                    background_color=rgba(THEME["input"]), foreground_color=rgba(THEME["text"]),
                    hint_text_color=rgba("#475569"), cursor_color=rgba(THEME["green"]),
                    font_size="14sp", padding=[dp(10), dp(10), dp(8), dp(8)])
        base.update(kw)
        return TextInput(**base)

    def build(self):
        try:
            backend_init()
        except Exception as exc:
            backend_record_error("STARTUP", exc)
        self.title = APP_TITLE
        Window.clearcolor = rgba(THEME["bg"])
        Window.softinput_mode = "below_target"  # keep focused field above the keyboard

        self.root_sm = ScreenManager(transition=FadeTransition(duration=0.10))
        auth_screen = Screen(name="auth")
        auth_screen.add_widget(self.build_login_screen())
        self.root_sm.add_widget(auth_screen)

        app_screen = Screen(name="app")
        shell = BoxLayout(orientation="vertical", spacing=dp(4), padding=[dp(5), dp(5), dp(5), dp(4)])
        shell.add_widget(self.build_header())
        # Keep inner tab changes immediate: ScreenManager transitions temporarily
        # swallow touches while animating, which feels like missed taps on Android.
        self.sm = ScreenManager(transition=NoTransition())
        for screen in (self.build_dashboard(), self.build_main(), self.build_report(), self.build_v8_report(), self.build_scanner(), self.build_setup_history(), self.build_candle_tracker(), self.build_active_watchlist(), self.build_ml_intelligence(), self.build_wallet(), self.build_more(), self.build_admin(), self.build_profit_intelligence()):
            self.sm.add_widget(screen)
        self.sm.current = "dashboard"  # Dashboard is intentionally limited to Active Watchlist.
        shell.add_widget(self.sm)
        Clock.schedule_once(lambda *_: self._reset_current_screen_scroll(), 0.18)

        # Institutional single-row navigation. Advanced workspaces remain in MORE.
        nav = RoundedPanel(orientation="vertical", spacing=dp(1), padding=[dp(3), dp(4)],
                           size_hint_y=None, height=dp(58), bg="#080808", border="#262626", radius=10)
        nav_grid = GridLayout(cols=4, rows=1, spacing=dp(4), size_hint_y=None, height=dp(48))
        primary_routes = (
            ("DASHBOARD", "dashboard"),
            ("ZONES", "profit_intelligence"),
            ("WATCH", "active_watchlist"),
            ("MORE", "more"),
        )
        self.primary_nav_buttons = {}
        for label, name in primary_routes:
            button = self.button(label, lambda n=name: self.show(n), "#101010", small=True)
            self.primary_nav_buttons[name] = button
            button.size_hint_x = 1
            button.height = dp(42)
            button.font_size = "8.5sp"
            button.pad_x = dp(2)
            nav_grid.add_widget(button)
        nav.add_widget(nav_grid)
        shell.add_widget(nav)
        self._set_primary_nav_active("dashboard")

        # Owner-only navigation lives inside MORE, not in the permanent bottom bar.
        self.admin_nav_button = self.button("ADMIN", lambda: self.show("admin"), "#4C1D95", small=True)
        self.admin_nav_button.disabled = True
        self.admin_nav_button.opacity = 0
        self.admin_nav_button.size_hint_x = 1
        self.admin_nav_button.height = dp(34)
        self.admin_nav_button.font_size = "10sp"
        if hasattr(self, "more_quick_grid"):
            self.more_quick_grid.add_widget(self.admin_nav_button)
        app_screen.add_widget(shell); self.root_sm.add_widget(app_screen)
        self.root_sm.current = "auth"
        Clock.schedule_once(lambda *_: self._restore_auth_session(), 0.25)
        return self.root_sm

    def build_login_screen(self):
        root = BoxLayout(orientation="vertical", padding=dp(18), spacing=dp(12))
        root.add_widget(Widget(size_hint_y=0.25))
        panel = RoundedPanel(orientation="vertical", spacing=dp(10), padding=dp(16), size_hint_y=None, height=dp(360), bg="#101010", border="#263244")
        panel.add_widget(section_header("SIGNAL DOCTOR PRO", THEME["green"]))
        panel.add_widget(LeftLabel(text="[color=#94A3B8]Secure Firebase sign-in required to open the application[/color]", size_hint_y=None, height=dp(42)))
        self.login_email_input = self.text_input(hint_text="Email address", size_hint_y=None, height=dp(46), font_size="14sp")
        self.login_password_input = self.text_input(hint_text="Password", password=True, size_hint_y=None, height=dp(46), font_size="14sp")
        panel.add_widget(self.login_email_input); panel.add_widget(self.login_password_input)
        panel.add_widget(self.button("LOGIN", self.login_screen_submit, "#064E3B"))
        panel.add_widget(self.button("CREATE ACCOUNT", self.login_screen_signup, "#064E3B"))
        panel.add_widget(self.button("RESET PASSWORD", self.login_screen_reset, "#334155", small=True))
        self.login_status = LeftLabel(text="[color=#FBBF24]Checking saved sign-in…[/color]", size_hint_y=None, height=dp(54))
        panel.add_widget(self.login_status); root.add_widget(panel); root.add_widget(Widget(size_hint_y=0.25))
        return root

    def _auth_status(self, message, color="#FBBF24"):
        safe = escape_markup(str(message))
        if hasattr(self, "login_status"): self.login_status.text = f"[color={color}]{safe}[/color]"
        if hasattr(self, "firebase_status"): self.firebase_status.text = f"[color={color}]{safe}[/color]"

    def _reset_account_ui(self):
        """Remove prior-account values from widgets and in-memory report surfaces."""
        self._last_validated_signal = {}
        for field in getattr(self, "fields", {}).values():
            try: field.text = ""
            except Exception: pass
        for group in getattr(self, "tiles", {}).values():
            for tile in group.values():
                try: tile.update("—")
                except Exception: pass
        if hasattr(self, "preview_label"):
            self.preview_label.text = "[color=#64748B][size=11sp]Preview signal parameters before validation.[/size][/color]"
        if hasattr(self, "banner"):
            self.banner.update("READY FOR ACCOUNT DATA", "READY", "#111B2D", "#262626", THEME["blue_dark"])
        if hasattr(self, "verdict_label"):
            self.verdict_label.text = "[b][color=#10B981][size=16sp]WAITING FOR VALIDATION[/size][/color][/b]"
        if hasattr(self, "verdict_status"):
            self.verdict_status.text = "[color=#94A3B8][size=10sp]No validated signal yet.[/size][/color]"
        if hasattr(self, "output"):
            self.output.text = ""
        if hasattr(self, "report_candle_timeline"):
            self.report_candle_timeline.text = ""
        if hasattr(self, "amb_label"):
            self.amb_label.text = "[color=#94A3B8]No ambiguous sequence[/color]"
        if hasattr(self, "scanner_v8_clear"):
            try: self.scanner_v8_clear()
            except Exception as exc: write_crash_log("ACCOUNT UI RESET", exc)

    def _auth_success(self, _result=None):
        if not self.firebase.is_authenticated:
            self._auth_status("Firebase did not return a valid authenticated session.", "#F87171"); return
        if hasattr(self, "login_password_input"): self.login_password_input.text = ""
        if hasattr(self, "firebase_password_input"): self.firebase_password_input.text = ""
        try:
            activate_user_storage(self.firebase.uid)

            # Initialize and verify the authenticated user's SQLite database.
            backend_init()
            db_health = backend_health()
            if not db_health.get("ok"):
                raise RuntimeError(
                    "User SQLite database initialization failed: "
                    + str(db_health.get("reason", db_health.get("integrity")))
                )

            self.settings = load_settings()
            self.settings["firebase_api_key"] = self.firebase.api_key
            self.settings["firebase_project_id"] = self.firebase.project_id
            self.signals = Storage.load_signals()

            # Sync existing authenticated user's signal store into SQLite.
            backend_upsert_signals(self.signals)

            expected = len({
                str(x.get("signal_id") or x.get("id") or "").strip()
                for x in self.signals if isinstance(x, dict)
                if str(x.get("signal_id") or x.get("id") or "").strip()
            })

            health = backend_health()
            actual = health.get("counts", {}).get("signal_records", -1)

            if not health.get("ok") or actual < expected:
                raise RuntimeError(
                    f"SQLite sync failed: expected={expected}, stored={actual}, "
                    f"reason={health.get('reason', health.get('integrity'))}"
                )

            self.candle_evidence = _load_candle_evidence()
            self.pending_signal = None
            self.latest_report_text = ""
            self.latest_summary_text = ""
            self._last_structured_report = None
            self._last_report_signal_key = None
            self._reset_account_ui()
        except Exception as exc:
            self._auth_status("Account storage could not be opened: " + str(exc), "#F87171")
            self.root_sm.current = "auth"
            return
        self.root_sm.current = "app"
        if self.firebase.session_persistence_error:
            self._auth_status(
                "Login successful, but secure session saving is unavailable in this build. "
                "You may need to login again after restarting. Secure session persistence is unavailable in this build.",
                "#FBBF24"
            )
        else:
            self._auth_status(
                "Login successful. Secure session saved. Welcome "
                + (self.firebase.email or "user") + ".", "#00D68F"
            )
        Clock.schedule_once(lambda *_: self.load_token(silent=True), 0.2)
        Clock.schedule_once(lambda *_: self._ensure_symbols_async(), 1.0)
        # Start tracking on successful sign-in regardless of which tab is open.
        # First poll is delayed until the saved Upstox token has been restored.
        Clock.schedule_once(lambda *_: self.start_watchlist_tracking(), 1.5)
        threading.Thread(target=self._admin_role_check, daemon=True).start()

    def _restore_auth_session(self):
        if self._auth_restore_started: return
        self._auth_restore_started = True
        self._auth_status("Restoring secure session…", "#FBBF24")
        def worker():
            try:
                restored = self.firebase.restore_session()
                if restored: Clock.schedule_once(lambda *_: self._auth_success(), 0)
                else: Clock.schedule_once(lambda *_: self._auth_status("Please login to continue.", "#929292"), 0)
            except Exception as exc:
                Clock.schedule_once(lambda *_: self._auth_status("Sign-in required: " + str(exc), "#F87171"), 0)
        threading.Thread(target=worker, daemon=True).start()

    def login_screen_submit(self):
        self._firebase_save_config()
        email, password = self.login_email_input.text.strip(), self.login_password_input.text
        if not email or not password: self._auth_status("Enter email and password.", "#F87171"); return
        self._firebase_async("Login", lambda: self.firebase.login(email,password), self._auth_success)

    def login_screen_signup(self):
        self._firebase_save_config()
        email, password = self.login_email_input.text.strip(), self.login_password_input.text
        if not email or len(password) < 6: self._auth_status("Enter email and a password with at least 6 characters.", "#F87171"); return
        self._firebase_async("Account creation", lambda: self.firebase.signup(email,password), self._auth_success)

    def login_screen_reset(self):
        self._firebase_save_config()
        email = self.login_email_input.text.strip()
        if not email: self._auth_status("Enter your account email first.", "#F87171"); return
        self._firebase_async("Password reset email", lambda: self.firebase.reset_password(email))

    def _reset_current_screen_scroll(self):
        try:
            if not getattr(self, "sm", None):
                return
            target = self.sm.get_screen(self.sm.current)
            for child in target.children:
                if isinstance(child, ScrollView):
                    child.scroll_y = 1
        except Exception as exc:
            write_crash_log("INITIAL SCROLL RESET", exc)

    def _set_primary_nav_active(self, name):
        for route_name, nav_button in getattr(self, "primary_nav_buttons", {}).items():
            selected = route_name == name
            nav_button.background_color = rgba("#064E3B" if selected else "#101010")
            nav_button.color = rgba("#00D68F" if selected else "#929292")

    def show(self, name):
        if not getattr(self, "firebase", None) or not self.firebase.is_authenticated:
            if hasattr(self, "root_sm"): self.root_sm.current = "auth"
            return
        previous = self.sm.current
        self.sm.current = name
        if name == "dashboard":
            try:
                self.refresh_dashboard_watchlist_summary()
                self.refresh_dashboard_date_signals()
                if getattr(self, "dashboard_watchlist_refresh_event", None) is None:
                    self.dashboard_watchlist_refresh_event = Clock.schedule_interval(
                        lambda *_: self.refresh_dashboard_watchlist_summary()
                        if self.sm.current == "dashboard" else None, 15)
            except Exception as exc:
                write_crash_log("DASHBOARD OPEN REFRESH", exc)
        elif getattr(self, "dashboard_watchlist_refresh_event", None) is not None:
            self.dashboard_watchlist_refresh_event.cancel()
            self.dashboard_watchlist_refresh_event = None
        try:
            self._set_primary_nav_active(name)
        except Exception as exc:
            write_crash_log("NAV ACTIVE STATE", exc)
        if name == "wallet":
            try:
                self.wallet_render()
                Clock.schedule_once(lambda *_: self.wallet_refresh(), 0.15)
                if self.wallet_refresh_event is None:
                    self.wallet_refresh_event = Clock.schedule_interval(
                        lambda *_: self.wallet_refresh() if self.sm.current == "wallet" else None, 15)
            except Exception as exc:
                write_crash_log("WALLET OPEN", exc)
        elif self.wallet_refresh_event is not None:
            self.wallet_refresh_event.cancel()
            self.wallet_refresh_event = None
        # Every tab opens at its top; prevent a restored scroll offset from hiding
        # the first report heading beneath the fixed application header.
        try:
            target = self.sm.get_screen(name)
            for child in target.children:
                if isinstance(child, ScrollView):
                    # One guarded reset after layout. The old second delayed reset
                    # could fire after the user had already started scrolling.
                    Clock.schedule_once(
                        lambda _dt, view=child, route=name:
                            setattr(view, "scroll_y", 1) if self.sm.current == route else None,
                        0.12)
        except Exception as exc:
            write_crash_log("TAB SCROLL RESET", exc)
        # Auto-populate the card report when entering Track from another tab.
        # capture_candle_evidence() may call show("candle_tracker") itself;
        # the previous/current guard prevents a refresh loop.
        if name == "candle_tracker" and previous != "candle_tracker":
            try:
                Clock.schedule_once(lambda _dt: self.capture_candle_evidence(), 0.05)
            except Exception as exc:
                write_crash_log("TRACK AUTO REFRESH", exc)
        if name in ("dashboard", "report"):
            Clock.schedule_once(lambda _dt: self.refresh_dashboard_watchlist_summary(), 0.08)
            Clock.schedule_once(lambda _dt: self.start_watchlist_historical_replay(), 0.15)
            Clock.schedule_once(lambda _dt: self.refresh_header_active_count(), 0.20)
        if name == "active_watchlist":
            Clock.schedule_once(lambda _dt: self.refresh_active_watchlist(), 0)
            Clock.schedule_once(lambda _dt: self.render_watchlist_symbols(), 0.05)
            self.start_watchlist_tracking()

    def build_header(self):
        h = RoundedPanel(orientation="horizontal", spacing=dp(10), padding=[dp(12), dp(7)],
                         size_hint_y=None, height=dp(62), bg="#080808", border="#262626", radius=10)
        box = BoxLayout(orientation="vertical", spacing=dp(1))
        box.add_widget(LeftLabel(
            text="[b][size=17sp]SIGNAL DOCTOR [color=#10B981]PRO[/color][/size][/b]",
            size_hint_y=None, height=dp(27)))
        runtime_version = str(SDP_BUILD_VERSION).split("-", 1)[0]
        box.add_widget(LeftLabel(
            text=f"[color=#929292][size=9sp]INSTITUTIONAL TERMINAL  ·  V{runtime_version}  ·  FULL LIFECYCLE SYNC[/size][/color]",
            size_hint_y=None, height=dp(18)))
        h.add_widget(box)
        self.header_badge = StatusBadge(size_hint_x=None, width=dp(100))
        self.header_badge.update("SYNCING", THEME["blue_dark"])
        h.add_widget(self.header_badge)
        return h

    def build_main(self):
        screen = Screen(name="main")
        root = BoxLayout(orientation="vertical", spacing=dp(6))
        c = self.content()

        form = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(8),
                            size_hint_y=None, height=dp(16 + 26 + 38 + 6 + 3 * 46 + 2 * 5 + 46 + 6 + 46 + 6 + 38))
        form.add_widget(section_header("SIGNAL CONFIGURATION", THEME["green"]))

        modes = GridLayout(cols=3, spacing=dp(4), size_hint_y=None, height=dp(38))
        modes.add_widget(self.button("MANUAL", lambda: self.set_input_mode("MANUAL"), "#064E3B", small=True))
        modes.add_widget(self.button("PASTE", lambda: self.set_input_mode("PASTE"), "#064E3B", small=True))
        modes.add_widget(self.button("SCANNER", lambda: self.set_input_mode("SCANNER"), "#4C1D95", small=True))
        form.add_widget(modes)

        self.import_panel = BoxLayout(orientation="vertical", spacing=dp(4), size_hint_y=None, height=0)
        self.import_input = TextInput(multiline=True, hint_text="Stock: INFY\nDirection: LONG\nDate: 2026-11-16\nTime: 10:15\nEntry: 1500\nSL: 1490\nT1: 1520\nT2: 1540",
                                      size_hint_y=None, height=dp(95), background_normal="",
                                      background_active="", background_color=rgba(THEME["input"]),
                                      foreground_color=rgba(THEME["text"]), hint_text_color=rgba("#475569"),
                                      cursor_color=rgba(THEME["green"]), font_size="12sp")
        self.import_panel.add_widget(self.import_input)
        import_actions = GridLayout(cols=2, spacing=dp(4), size_hint_y=None, height=dp(36))
        import_actions.add_widget(self.button("PASTE CLIPBOARD", self.paste_to_import, "#064E3B", small=True))
        import_actions.add_widget(self.button("PARSE PREVIEW", self.preview_import, "#064E3B", small=True))
        self.import_panel.add_widget(import_actions)
        self.import_hint = LeftLabel(text="[color=#64748B][size=10sp]Paste labelled signal text.[/size][/color]",
                                     size_hint_y=None, height=dp(20))
        self.import_panel.add_widget(self.import_hint)
        form.add_widget(self.import_panel)

        stock_row = BoxLayout(orientation="horizontal", spacing=dp(5), size_hint_y=None, height=dp(44))
        stock_row.add_widget(LeftLabel(text="[color=#94A3B8][size=11sp]SYMBOL[/size][/color]", size_hint_x=None, width=dp(70)))
        self.fields["stock"] = self.text_input(hint_text="e.g. INFY", write_tab=False)
        self.fields["stock"].bind(text=self.update_stock_suggestions)
        stock_row.add_widget(self.fields["stock"])
        form.add_widget(stock_row)
        # Fixed-height suggestion strip: typing must not resize/reflow the signal form.
        self.stock_suggestion_box = BoxLayout(orientation="horizontal", spacing=dp(4), size_hint_y=None, height=dp(34))
        form.add_widget(self.stock_suggestion_box)

        direction_row = BoxLayout(orientation="horizontal", spacing=dp(5), size_hint_y=None, height=dp(38))
        direction_row.add_widget(LeftLabel(text="[color=#94A3B8][size=11sp]SIDE[/size][/color]", size_hint_x=None, width=dp(70)))
        self.long_button = self.button("LONG / BUY", lambda: self.set_direction("LONG"), "#064E3B", small=True)
        self.short_button = self.button("SHORT / SELL", lambda: self.set_direction("SHORT"), "#7F1D1D", small=True)
        direction_row.add_widget(self.long_button)
        direction_row.add_widget(self.short_button)
        form.add_widget(direction_row)

        grid = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(3 * 52 + 2 * 5))
        order = [
            ("entry", "ENTRY", "e.g. 1296.40"),
            ("sl", "STOP LOSS", "e.g. 1295.40"),
            ("t1", "TARGET 1", "e.g. 1298.40"),
            ("t2", "TARGET 2", "Optional"),
            ("signal_date", "DATE", "YYYY-MM-DD"),
            ("signal_time", "TIME", "HH:MM"),
        ]
        self.fields["signal_date"] = self.text_input(hint_text="YYYY-MM-DD", write_tab=False)
        self.fields["signal_time"] = self.text_input(hint_text="HH:MM", write_tab=False)
        for key, label, hint in order:
            cell = BoxLayout(orientation="vertical", spacing=dp(1), size_hint_y=None, height=dp(52))
            cell.add_widget(LeftLabel(text=f"[color=#94A3B8][size=10sp]{label}[/size][/color]", size_hint_y=None, height=dp(14)))
            filt = "float" if key in ("entry", "sl", "t1", "t2") else None
            ti = self.fields.get(key) or self.text_input(hint_text=hint, input_filter=filt,
                                                         input_type="number" if filt else "text", write_tab=False)
            self.fields[key] = ti
            cell.add_widget(ti)
            grid.add_widget(cell)
        form.add_widget(grid)
        self.direction_hint = LeftLabel(text="[color=#64748B][size=10sp]Direction controls geometric rules.[/size][/color]",
                                        size_hint_y=None, height=dp(20))
        form.add_widget(self.direction_hint)
        c.add_widget(form)
        form.bind(minimum_height=form.setter("height"))

        self.preview_label = LeftLabel(text="[color=#64748B][size=11sp]Preview signal parameters before validation.[/size][/color]",
                                       size_hint_y=None, height=dp(50), valign="top")
        c.add_widget(self.preview_label)

        self.banner = Banner()
        c.add_widget(self.banner)
        verdict = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(8),
                               size_hint_y=None, height=dp(100), bg="#101010", border="#262626")
        verdict.add_widget(section_header("LATEST VERDICT", THEME["orange"]))
        self.verdict_label = LeftLabel(text="[b][color=#10B981][size=16sp]WAITING FOR VALIDATION[/size][/color][/b]",
                                       size_hint_y=None, height=dp(30))
        self.verdict_status = LeftLabel(text="[color=#94A3B8][size=10sp]No validated signal yet.[/size][/color]",
                                        size_hint_y=None, height=dp(20))
        verdict.add_widget(self.verdict_label)
        verdict.add_widget(self.verdict_status)
        c.add_widget(verdict)

        act = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(8), size_hint_y=None,
                           bg="#101010", border="#262626")
        act.bind(minimum_height=act.setter("height"))
        act.add_widget(section_header("ACTIVITY LOG", THEME["blue"]))
        # V3.1: auto-height so long reports / intelligence text are never clipped.
        self.output = AutoHeightLabel(min_height=64, text="", font_size="11sp")
        act.add_widget(self.output)
        c.add_widget(act)

        root.add_widget(self.scroll(c))
        bar = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(46))
        bar.add_widget(self.button("PREVIEW SIGNAL", self.preview_current, "#064E3B"))
        bar.add_widget(self.button("CONFIRM & VALIDATE", self.confirm_and_validate, "#064E3B", network=True))
        root.add_widget(bar)
        screen.add_widget(root)
        self.set_direction("LONG")
        self.set_input_mode("MANUAL")
        self.fields["signal_date"].text = now_ist().strftime("%Y-%m-%d")
        return screen

    def build_dashboard(self):
        """Compact landing dashboard: Active Watchlist only; analytics live in Signals."""
        screen = Screen(name="dashboard")
        c = self.content()
        watch_card = RoundedPanel(
            orientation="vertical", spacing=dp(9), padding=dp(10),
            size_hint_y=None, bg="#101010", border="#064E3B")
        watch_card.bind(minimum_height=watch_card.setter("height"))
        watch_card.add_widget(section_header("ACTIVE WATCHLIST", THEME["green"]))
        watch_card.add_widget(LeftLabel(
            text="[color=#94A3B8]ENTRY / ENTRY CONFIRMED / T1 / T2 / SL · LIVE LIFECYCLE[/color]",
            size_hint_y=None, height=dp(24)))
        self.dashboard_watchlist_summary = LeftLabel(
            text="[color=#94A3B8]Loading active Watchlist lifecycle…[/color]",
            size_hint_y=None, height=dp(58), valign="top")
        watch_card.add_widget(self.dashboard_watchlist_summary)
        self.dashboard_watchlist_list = BoxLayout(
            orientation="vertical", spacing=dp(7), size_hint_y=None)
        self.dashboard_watchlist_list.bind(
            minimum_height=self.dashboard_watchlist_list.setter("height"))
        watch_card.add_widget(self.dashboard_watchlist_list)
        actions = GridLayout(cols=2, spacing=dp(6), size_hint_y=None, height=dp(44))
        actions.add_widget(self.button(
            "OPEN FULL WATCHLIST", lambda: self.show("active_watchlist"), "#064E3B", small=True))
        actions.add_widget(self.button(
            "REFRESH MILESTONES", self.refresh_dashboard_watchlist_summary, "#334155", small=True))
        watch_card.add_widget(actions)
        c.add_widget(watch_card)

        # Premarket assessment results are persisted in the existing overnight_candidates table.
        premarket_card = RoundedPanel(
            orientation="vertical", spacing=dp(7), padding=dp(10),
            size_hint_y=None, bg="#101010", border="#0F766E")
        premarket_card.bind(minimum_height=premarket_card.setter("height"))
        premarket_card.add_widget(section_header("PREMARKET ASSESSMENT · UPSTOX V3", THEME["green"]))
        self.dashboard_premarket_summary = LeftLabel(
            text="[color=#94A3B8]No premarket assessment saved for today.[/color]",
            size_hint_y=None, height=dp(40), valign="top")
        premarket_card.add_widget(self.dashboard_premarket_summary)
        self.dashboard_premarket_list = BoxLayout(
            orientation="vertical", spacing=dp(5), size_hint_y=None)
        self.dashboard_premarket_list.bind(
            minimum_height=self.dashboard_premarket_list.setter("height"))
        premarket_card.add_widget(self.dashboard_premarket_list)
        premarket_actions = GridLayout(cols=2, spacing=dp(6), size_hint_y=None, height=dp(42))
        premarket_actions.add_widget(self.button(
            "REFRESH RESULTS", self.refresh_dashboard_premarket_assessment, "#334155", small=True))
        premarket_actions.add_widget(self.button(
            "OPEN SCAN ZONES", lambda: self.show("profit_intelligence"), "#0F766E", small=True))
        premarket_card.add_widget(premarket_actions)
        c.add_widget(premarket_card)
        Clock.schedule_once(lambda *_: self.refresh_dashboard_premarket_assessment(), 0)

        # Date-wise signal history (signals + append-only journal outcomes).
        history_card = RoundedPanel(
            orientation="vertical", spacing=dp(7), padding=dp(10),
            size_hint_y=None, bg="#101010", border="#1D4ED8")
        history_card.bind(minimum_height=history_card.setter("height"))
        history_card.add_widget(section_header("DATE-WISE SIGNAL HISTORY", THEME["blue"]))
        history_card.add_widget(LeftLabel(
            text="[color=#94A3B8]Select a trading date to review every signal and its recorded lifecycle.[/color]",
            size_hint_y=None, height=dp(34)))
        date_row = BoxLayout(orientation="horizontal", spacing=dp(6), size_hint_y=None, height=dp(42))
        self.dashboard_history_date = TextInput(
            text=now_ist().strftime("%Y-%m-%d"), hint_text="YYYY-MM-DD",
            multiline=False, size_hint_x=0.62, font_size="14sp",
            background_color=rgba("#172033"), foreground_color=rgba("#FFFFFF"),
            cursor_color=rgba("#10B981"), padding=[dp(8), dp(9)])
        date_row.add_widget(self.dashboard_history_date)
        date_row.add_widget(self.button(
            "LOAD DATE", self.refresh_dashboard_date_signals, "#1D4ED8", small=True))
        history_card.add_widget(date_row)
        self.dashboard_date_summary = LeftLabel(
            text="[color=#94A3B8]Choose a date and tap LOAD DATE.[/color]",
            size_hint_y=None, height=dp(44), valign="top")
        history_card.add_widget(self.dashboard_date_summary)
        self.dashboard_date_signal_list = BoxLayout(
            orientation="vertical", spacing=dp(6), size_hint_y=None)
        self.dashboard_date_signal_list.bind(
            minimum_height=self.dashboard_date_signal_list.setter("height"))
        history_card.add_widget(self.dashboard_date_signal_list)
        c.add_widget(history_card)
        screen.add_widget(self.scroll(c))
        return screen

    def refresh_dashboard_premarket_assessment(self):
        """Render today's saved premarket candidates without changing signal lifecycle state."""
        summary = getattr(self, "dashboard_premarket_summary", None)
        listing = getattr(self, "dashboard_premarket_list", None)
        if summary is None or listing is None:
            return
        listing.clear_widgets()
        try:
            backend_init()
            target = now_ist().date().isoformat()
            with db_session(str(BACKEND_DB_FILE), timeout=20) as db:
                rows = db.execute(
                    "SELECT asof_date,symbol,rank,payload_json FROM overnight_candidates "
                    "WHERE target_date=? ORDER BY rank DESC LIMIT 20", (target,)).fetchall()
            if not rows:
                summary.text = ("[color=#94A3B8]No saved candidates for " + target +
                                ". Open Scan Zones and run PREMARKET ASSESSMENT SCAN.[/color]")
                return
            summary.text = (f"[color=#10B981]Target session: {target}[/color]\n"
                            f"[color=#94A3B8]Upstox V3 previous-session assessment · {len(rows)} top results[/color]")
            for rank, row in enumerate(rows, 1):
                try:
                    z = json.loads(row[3] or "{}")
                except Exception:
                    z = {}
                direction = str(z.get("direction") or "LONG").upper()
                quality = z.get("zone_quality_label", "—")
                zone_low = safe_float(z.get("zone_low"), None)
                zone_high = safe_float(z.get("zone_high"), None)
                entry = safe_float(z.get("entry"), None)
                sl = safe_float(z.get("sl"), None)
                text_line = (f"[b]{rank}. {escape_markup(str(row[1]))} · {escape_markup(direction)} · "
                             f"Rank {safe_float(row[2], 0):.1f} · {escape_markup(str(quality))}[/b]\n"
                             f"Zone ₹{zone_low:.2f}–₹{zone_high:.2f} · Entry ₹{entry:.2f} · SL ₹{sl:.2f}"
                             if None not in (zone_low, zone_high, entry, sl) else
                             f"[b]{rank}. {escape_markup(str(row[1]))} · {escape_markup(direction)} · Rank {safe_float(row[2], 0):.1f}[/b]")
                listing.add_widget(LeftLabel(text=text_line, size_hint_y=None, height=dp(44), valign="middle"))
        except Exception as exc:
            summary.text = "[color=#F87171]Premarket results unavailable: " + escape_markup(friendly_error(exc)) + "[/color]"

    def build_report(self):
        screen = Screen(name="report")
        c = self.content()

        info = self.fit_panel(RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(8),
                            size_hint_y=None, bg="#101010", border="#262626"), 96)
        info.add_widget(section_header("LIVE ANALYTICS REPORT", THEME["orange"]))
        self.info_stock = LeftLabel(text="[color=#94A3B8]Stock: —[/color]", size_hint_y=None, height=dp(18))
        self.info_time = LeftLabel(text="[color=#94A3B8]Signal Time: —[/color]", size_hint_y=None, height=dp(18))
        self.info_checked = LeftLabel(text="[color=#94A3B8]Checked At: —[/color]", size_hint_y=None, height=dp(18))
        for w in (self.info_stock, self.info_time, self.info_checked):
            info.add_widget(w)
        c.add_widget(info)
        grade_card = self.fit_panel(RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(9),
                                  size_hint_y=None, bg="#101010", border="#064E3B"), 122)
        grade_card.add_widget(section_header("SIGNAL QUALITY GRADE · EVIDENCE SCORE", THEME["blue"]))
        self.report_grade_value = AutoHeightLabel(min_height=40, text="[color=#FBBF24]WAITING FOR VALIDATION[/color]", font_size="17sp")
        self.report_grade_detail = AutoHeightLabel(min_height=34, text="Grade and data completeness appear after candle validation.", font_size="11sp")
        grade_card.add_widget(self.report_grade_value); grade_card.add_widget(self.report_grade_detail)
        c.add_widget(grade_card)
        # V5.4.20: make the T1-before-SL forecast visible on the normal REPORT tab.
        winp_card = self.fit_panel(RoundedPanel(orientation="vertical", spacing=dp(7), padding=dp(9),
                                 size_hint_y=None, bg="#101010", border="#14532D"), 132)
        winp_card.add_widget(section_header("T1 WIN PROBABILITY • T1 BEFORE SL", THEME["green"]))
        self.report_win_probability_value = AutoHeightLabel(
            min_height=40, text="[color=#FBBF24]WAITING FOR VALIDATED SIGNAL[/color]", font_size="15sp")
        self.report_win_probability_detail = AutoHeightLabel(
            min_height=48,
            text="Probability appears after signal validation when the trained model and required features are available.",
            font_size="11sp")
        winp_card.add_widget(self.report_win_probability_value)
        winp_card.add_widget(self.report_win_probability_detail)
        c.add_widget(winp_card)
        chart_card = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(6),
                                 size_hint_y=None, height=dp(290), bg="#101010", border="#263244")
        chart_card.add_widget(section_header("5-MIN CANDLESTICK • OHLC + VOLUME", THEME["blue"]))
        self.signal_chart = SignalCandlestickChart(size_hint_y=None, height=dp(290))
        chart_card.add_widget(self.signal_chart)
        c.add_widget(chart_card)
        timeline_card = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(8), size_hint_y=None,
                                     bg="#101010", border="#262626")
        timeline_card.bind(minimum_height=timeline_card.setter("height"))
        timeline_card.add_widget(section_header("DETAILED CANDLE EVIDENCE LOG", THEME["purple"]))
        self.report_candle_timeline = TextInput(
            text="Validate signal to populate candle-by-candle evidence.",
            readonly=True, multiline=True, font_size="11sp",
            foreground_color=rgba("#E5E7EB"), background_color=rgba("#0B0E14"),
            cursor_color=rgba("#0B0E14"), selection_color=rgba("#334155"),
            padding=[dp(8), dp(8), dp(8), dp(8)],
            size_hint_y=None, height=dp(260))
        timeline_card.add_widget(self.report_candle_timeline)
        c.add_widget(timeline_card)

        G, R, B, O, P = (THEME[k] for k in ("green", "red", "blue", "orange", "purple"))
        c.add_widget(self.tile_card("LEVELS", G, [
            ("entry", "Entry", G), ("fill", "Fill Price", G), ("cmp", "CMP / Last Close", B),
            ("sl", "Stop Loss", R), ("t1", "Target 1", G), ("t2", "Target 2", G),
            ("move", "Last-Close Move vs Entry", B), ("rr", "R:R (T1 / T2)", B),
            ("risk", "Risk / Share", R), ("qty", "Qty (No Costs)", O)], self.tiles["levels"]))
        self.amb_label = LeftLabel(text="[color=#94A3B8][size=10sp]Ambiguous Sequence: —[/size][/color]",
                                   size_hint_y=None, height=dp(20))
        c.add_widget(self.tile_card("SEQUENCE TRACKER", B, [
            ("entry", "Entry Triggered", B), ("t1", "Target 1 Hit", B),
            ("t2", "Target 2 Hit", B), ("sl", "Stop Loss Hit", B)],
            self.tiles["seq"], cls=ResultTile, extra=self.amb_label))
        c.add_widget(self.tile_card("TRADE EXCURSION", P, [
            ("mfe", "Max Favourable", G), ("mae", "Max Adverse", R),
            ("max", "Max Price Seen", G), ("min", "Min Price Seen", R)], self.tiles["exc"]))
        c.add_widget(self.tile_card("TRADE STATE — EVIDENCE, NOT PROBABILITY", B, [
            ("score", "Live Trade Strength", B), ("t1", "Target 1 Status", G),
            ("t2", "Target 2 Status / Estimate", O), ("sl", "Stop Status", R)], self.tiles["model"]))
        screen.add_widget(self.scroll(c))
        return screen


    def build_candle_tracker(self):
        screen = Screen(name="candle_tracker")
        c = self.content()
        info = RoundedPanel(orientation="vertical", spacing=dp(3), padding=dp(8),
                            size_hint_y=None, height=dp(100), bg="#101010", border="#262626")
        info.add_widget(section_header("LIVE TRACKING REPORT", THEME["orange"]))
        self.track_stock = LeftLabel(text="[color=#94A3B8]Stock: —[/color]", size_hint_y=None, height=dp(20))
        self.track_time = LeftLabel(text="[color=#94A3B8]Signal Time: —[/color]", size_hint_y=None, height=dp(20))
        self.track_checked = LeftLabel(text="[color=#94A3B8]Evidence: waiting for capture[/color]", size_hint_y=None, height=dp(20))
        for w in (self.track_stock, self.track_time, self.track_checked): info.add_widget(w)
        c.add_widget(info)
        chart_card = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(6),
                                  size_hint_y=None, height=dp(300), bg="#101010", border="#263244")
        chart_card.add_widget(section_header("5-MIN CANDLESTICK • OHLC + VOLUME", THEME["blue"]))
        self.track_chart = SignalCandlestickChart(size_hint_y=None, height=dp(270))
        chart_card.add_widget(self.track_chart)
        c.add_widget(chart_card)
        actions = GridLayout(cols=2, spacing=dp(6), size_hint_y=None, height=dp(46))
        actions.add_widget(self.button("REFRESH / CAPTURE", self.capture_candle_evidence, "#064E3B"))
        actions.add_widget(self.button("OPEN FULL REPORT", self.show_report, "#4C1D95"))
        c.add_widget(actions)
        G, R, B, O, P = (THEME[k] for k in ("green", "red", "blue", "orange", "purple"))
        self.track_tiles = {"levels": {}, "sequence": {}, "behaviour": {}, "excursion": {}}
        self.track_state_label = LeftLabel(text="[color=#94A3B8]Tracking state: waiting for candle evidence[/color]",
                                           size_hint_y=None, height=dp(24))
        c.add_widget(self.track_state_label)
        c.add_widget(self.tile_card("BREAKOUT & RESISTANCE LEVELS", B, [
            ("breakout", "Nearest Breakout", B), ("resistance", "Nearest Resistance", R),
            ("support", "Nearest Support", G), ("last_close", "Last Completed Close", B),
            ("breakout_gap", "Breakout Distance", O), ("resistance_gap", "Resistance Distance", R)
        ], self.track_tiles["levels"]))
        self.candle_state_label = LeftLabel(text="[color=#94A3B8]Candle behaviour: waiting for evidence[/color]",
                                            size_hint_y=None, height=dp(24))
        c.add_widget(self.candle_state_label)
        c.add_widget(self.tile_card("CANDLE & VOLUME BEHAVIOUR", P, [
            ("volume", "Volume Behaviour", O), ("bull_bear", "Last 3 Candles", B),
            ("body", "Body / Range", G), ("upper_wick", "Upper Wick", R),
            ("lower_wick", "Lower Wick", O), ("breakout_state", "Breakout Status", B)
        ], self.track_tiles["behaviour"]))
        # V5.4.14: Sequence Tracker and Trade Excursion cards removed from TRACK UI.
        # Lifecycle and excursion calculations remain available to Report/Audit logic.
        self.track_note = LeftLabel(text="[color=#94A3B8][size=10sp]Structural estimates, not guaranteed levels.[/size][/color]",
                                    size_hint_y=None, height=dp(38))
        c.add_widget(self.track_note)
        # V5.4.11+ Candle Behaviour Intelligence: independent 3/5/10 sequence windows.
        self.track_sequence_label = LeftLabel(text="[color=#94A3B8]3/5/10 sequence analysis: waiting for completed 1-minute candles[/color]", size_hint_y=None, height=dp(26))
        c.add_widget(self.track_sequence_label)
        seq_card = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(8), size_hint_y=None,
            bg="#101010", border="#262626")
        seq_card.bind(minimum_height=seq_card.setter("height"))
        seq_card.add_widget(section_header("3 / 5 / 10 CANDLE SEQUENCE INTELLIGENCE", P))
        seq_source_note = LeftLabel(text="[color=#94A3B8][size=9sp]Fixed-scale evidence bars • scores are NOT win probabilities[/size][/color]",
                                    size_hint_y=None, height=dp(17))
        seq_card.add_widget(seq_source_note)
        self.track_sequence_cards = {}
        for horizon in ("3", "5", "10"):
            horizon_card = SequenceHorizonCard(horizon)
            self.track_sequence_cards[horizon] = horizon_card
            seq_card.add_widget(horizon_card)
        self.track_sequence_fusion_label = LeftLabel(
            text="[b]HYBRID FUSION:[/b] waiting for sequence evidence",
            size_hint_y=None, height=dp(38), valign="middle")
        seq_card.add_widget(self.track_sequence_fusion_label)
        self.track_sequence_output = AutoHeightLabel(text="ML model outputs will appear here when audited trained models are available.",
            min_height=dp(72), font_size="11sp", color=rgba("#CBD5E1"),
            size_hint_x=1, valign="top")
        seq_card.add_widget(self.track_sequence_output)
        seq_actions = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(42))
        seq_actions.add_widget(self.button("EXPORT SEQUENCE CSV", self.export_sequence_dataset_ui, "#064E3B"))
        seq_actions.add_widget(self.button("TRAIN HYBRID ML", self.train_sequence_models_ui, "#065F46"))
        seq_card.add_widget(seq_actions)
        c.add_widget(seq_card)
        # V5.4.17: Compact full-session pattern card with distinct late-session state.
        self.track_full_session_card = FullSessionPatternCard()
        c.add_widget(self.track_full_session_card)
        self.track_outcome_label = LeftLabel(text="[color=#94A3B8]Adaptive outcome: awaiting entry / audit[/color]", size_hint_y=None, height=dp(24))
        c.add_widget(self.track_outcome_label)
        timeline_card = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(8),
                                     size_hint_y=None, bg="#101010", border="#262626")
        timeline_card.bind(minimum_height=timeline_card.setter("height"))
        timeline_card.add_widget(section_header("UNIFIED 5-MIN CANDLE LIFECYCLE", THEME["purple"]))
        self.track_raw_evidence_button=self.button("VIEW RAW CANDLE EVIDENCE", self.toggle_track_raw_evidence, "#334155", small=True)
        timeline_card.add_widget(self.track_raw_evidence_button)
        self.track_timeline_expanded=False
        self.candle_tracker_output = TextInput(
            text="No saved candle timeline yet.", readonly=True, multiline=True, font_size="11sp",
            foreground_color=rgba("#E5E7EB"), background_color=rgba("#0B0E14"),
            cursor_color=rgba("#0B0E14"), selection_color=rgba("#334155"),
            padding=[dp(8),dp(8),dp(8),dp(8)], size_hint_y=None, height=0, opacity=0, disabled=True)
        timeline_card.add_widget(self.candle_tracker_output)
        c.add_widget(timeline_card)
        screen.add_widget(self.scroll(c))
        return screen

    def capture_candle_evidence(self):
        """Resolve one coherent signal+candle snapshot and populate Track cards."""
        report = dict(self._last_structured_report or {})
        signal = dict(self._last_validated_signal or {})
        candles = list(report.get("_chart_candles") or report.get("chart_candles") or report.get("candles") or [])
        sid = str(signal.get("signal_id") or signal.get("id") or "")

        def stamp(rows):
            if not rows:
                return ""
            return str(rows[-1].get("timestamp") or rows[-1].get("datetime") or rows[-1].get("dt") or "")

        def norm_rows(rows):
            out = []
            for raw in (rows or []):
                if not isinstance(raw, dict):
                    continue
                x = dict(raw)
                aliases = {"open":("open","o"), "high":("high","h"), "low":("low","l"),
                           "close":("close","c"), "volume":("volume","vol","v")}
                for target, names in aliases.items():
                    if x.get(target) is None:
                        for name in names:
                            if x.get(name) is not None:
                                x[target] = x.get(name)
                                break
                if all(safe_float(x.get(k), None) is not None for k in ("open","high","low","close")):
                    x["open"],x["high"],x["low"],x["close"] = [safe_float(x.get(k),0.0) for k in ("open","high","low","close")]
                    x["volume"] = safe_float(x.get("volume"),0.0) or 0.0
                    out.append(x)
            out.sort(key=lambda z: str(z.get("timestamp") or z.get("datetime") or z.get("dt") or ""))
            return out

        candles = norm_rows(candles)
        # 1-minute master candles power the sequence engine; 5-minute bars remain
        # authoritative for the existing lifecycle validator and its terminal flags.
        candles_1m = norm_rows(report.get("_chart_candles_1m") or report.get("chart_candles_1m") or [])
        signal_by_id = {
            str(x.get("signal_id") or x.get("id") or ""): x
            for x in (self.signals or []) if isinstance(x, dict)
        }

        # Exact current signal match first; otherwise select the most recent saved
        # timeline and match by immutable ID. Do not silently attach another trade's flags.
        saved = self.candle_evidence if isinstance(self.candle_evidence, dict) else {}
        saved_1m = _load_json_map(CANDLE_1M_TRACK_FILE)
        if not candles_1m and sid:
            candles_1m = norm_rows(saved_1m.get(sid, []))
        saved_candidates = []
        for saved_sid, saved_rows in saved.items():
            rows = norm_rows(saved_rows)
            if rows:
                saved_candidates.append((stamp(rows), str(saved_sid), rows))
        saved_candidates.sort(key=lambda z: z[0])

        if not candles:
            exact = next((x for x in saved_candidates if sid and x[1] == sid), None)
            chosen = exact or (saved_candidates[-1] if saved_candidates else None)
            if chosen:
                _, saved_sid, candles = chosen
                sid = saved_sid
                if saved_sid in signal_by_id:
                    signal = dict(signal_by_id[saved_sid])
                elif not signal:
                    # Keep candle-only analysis available; lifecycle remains explicitly unknown.
                    signal = {"signal_id": saved_sid, "stock": "Saved timeline", "direction": "UNKNOWN"}

        if not signal and sid and sid in signal_by_id:
            signal = dict(signal_by_id[sid])

        # If report provides a signal ID, recover its stored signal even when the
        # candle list came from the report and the transient signal object was lost.
        report_sid = str(report.get("signal_id") or report.get("id") or "")
        if not signal and report_sid in signal_by_id:
            signal = dict(signal_by_id[report_sid])
            sid = report_sid

        # Persist a normalized copy of newly available bars under the matched signal ID.
        if signal and candles:
            sid = str(signal.get("signal_id") or signal.get("id") or sid)
            try:
                rows = build_candle_lifecycle(signal, candles) if signal.get("direction") in ("LONG","SHORT") else []
                if rows and sid:
                    merged = {str(x.get("timestamp") or x.get("dt")):x for x in saved.get(sid,[]) if isinstance(x,dict)}
                    for x in rows:
                        merged[str(x.get("timestamp") or x.get("dt"))] = x
                    self.candle_evidence[sid] = [merged[k] for k in sorted(merged)]
                    _save_candle_evidence(self.candle_evidence)
            except Exception as exc:
                write_crash_log("TRACKER LIFECYCLE REPLAY", exc)

        # Refresh the detailed evidence log from all persisted timelines.
        lines = ["5-MIN CANDLE UNIFIED EVIDENCE", "Stored signal timelines: %d" % len(saved), ""]
        for saved_sid, saved_rows in sorted(saved.items(), key=lambda kv: str((kv[1][-1].get("timestamp") or kv[1][-1].get("dt") or "") if kv[1] else ""), reverse=True):
            if not saved_rows:
                continue
            sig = signal_by_id.get(str(saved_sid), {})
            lines += ["SIGNAL: %s | %s | %s %s | %s" % (
                saved_sid, sig.get("stock","?"), sig.get("direction","?"), sig.get("signal_time","?"), sig.get("signal_date","?")),
                "CANDLES: %d" % len(saved_rows),
                "TIME | O | H | L | C | VOL | ENTRY | T1 | T2 | SL | AMBIG"]
            for x in saved_rows[-30:]:
                lines.append("%s | %.2f | %.2f | %.2f | %.2f | %.0f | %s | %s | %s | %s | %s" % (
                    x.get("timestamp") or x.get("dt") or "", safe_float(x.get("open"),0), safe_float(x.get("high"),0),
                    safe_float(x.get("low"),0), safe_float(x.get("close"),0), safe_float(x.get("volume"),0),
                    "Y" if x.get("entry_triggered") else "N", "Y" if x.get("t1_hit") else "N",
                    "Y" if x.get("t2_hit") else "N", "Y" if x.get("sl_hit") else "N",
                    "Y" if x.get("ambiguous") else "N"))
            lines.append("")

        try:
            if candles:
                direction_known = str(signal.get("direction","UNKNOWN")).upper() in ("LONG","SHORT")
                self.track_stock.text = "[color=#94A3B8]Stock: [/color][b]%s[/b] | [b]%s[/b]" % (
                    escape_markup(signal.get("stock","Saved timeline")), escape_markup(signal.get("direction","UNKNOWN")))
                self.track_time.text = "[color=#94A3B8]Signal Time: %s %s[/color]" % (
                    escape_markup(signal.get("signal_date","—")), escape_markup(signal.get("signal_time","—")))
                self.track_checked.text = "[color=#94A3B8]Completed candles: %d | Last: %s[/color]" % (
                    len(candles), escape_markup(stamp(candles)))
                if hasattr(self.track_chart, "update_chart"):
                    self.track_chart.update_chart(candles, signal, report)
                # Sequence windows use 1-minute completed bars, never the 5-minute display bars.
                seq_source = candles_1m if candles_1m else []
                seq = build_candle_behaviour_intelligence(seq_source, signal.get("direction", "UNKNOWN"))
                ml_seq = predict_hybrid_sequence_models(seq)
                seq_lines = ["SOURCE: UPSTOX 1-MINUTE MASTER OHLCV" if seq_source else "SOURCE: 1-MINUTE EVIDENCE NOT AVAILABLE",
                    "Each horizon is an evidence score, NOT a win probability."]
                for horizon in ("3","5","10"):
                    item = seq.get("engines",{}).get(horizon,{})
                    if item.get("available"):
                        seq_lines.append("%s-CANDLE | %s | score %s/100 | buyers %s%% / sellers %s%% | net %s%% | volume %sx | efficiency %s" % (
                            horizon,item.get("behaviour"),item.get("score"),item.get("buyer_pressure"),item.get("seller_pressure"),
                            item.get("net_return_pct"),item.get("last_volume_ratio","—"),item.get("directional_efficiency")))
                    else:
                        seq_lines.append("%s-CANDLE | %s" % (horizon,item.get("reason","INSUFFICIENT_EVIDENCE")))
                uni=seq.get("unified",{})
                seq_lines += ["", "HYBRID FUSION STATE: %s" % uni.get("state","INSUFFICIENT_EVIDENCE"),
                    "Evidence score: %s | horizon spread: %s | available horizons: %s" % (uni.get("average_evidence_score","—"),uni.get("score_spread","—"),uni.get("available_horizons",0)),
                    "ML MODEL OUTPUTS (AUDITED TRAINED MODELS ONLY):"]
                for model_name in ("3","5","10","unified"):
                    mo=ml_seq.get(model_name,{})
                    if mo.get("available"):
                        seq_lines.append("ML-%s: %s | exp MFE %sR | exp MAE %sR | exp realised %sR" % (
                            model_name.upper(),mo.get("predicted_class"),mo.get("expected_mfe_r","—"),
                            mo.get("expected_mae_r","—"),mo.get("expected_realized_r","—")))
                    else:
                        seq_lines.append("ML-%s: %s" % (model_name.upper(),mo.get("reason","NOT_AVAILABLE")))
                # Visual 3/5/10 evidence cards; values retain fixed, interpretable scales.
                for horizon in ("3", "5", "10"):
                    card = getattr(self, "track_sequence_cards", {}).get(horizon)
                    if card:
                        card.set_item(seq.get("engines", {}).get(horizon, {}))
                uni = seq.get("unified", {})
                self.track_sequence_fusion_label.text=(
                    "[b]HYBRID FUSION:[/b] %s  |  Evidence %.1f/100  |  Spread %.1f  |  Horizons %s/3" % (
                        escape_markup(str(uni.get("state", "INSUFFICIENT_EVIDENCE"))),
                        safe_float(uni.get("average_evidence_score"), 0),
                        safe_float(uni.get("score_spread"), 0),
                        int(safe_float(uni.get("available_horizons"), 0))))
                # Keep verbose ML status in a compact detail area below the bars.
                ml_lines = ["ML MODEL OUTPUTS — AUDITED TRAINED MODELS ONLY"]
                for model_name in ("3", "5", "10", "unified"):
                    mo = ml_seq.get(model_name, {})
                    if mo.get("available"):
                        ml_lines.append("ML-%s: %s | MFE %sR | MAE %sR | Expected R %sR" % (
                            model_name.upper(), mo.get("predicted_class", "—"), mo.get("expected_mfe_r", "—"),
                            mo.get("expected_mae_r", "—"), mo.get("expected_realized_r", "—")))
                    else:
                        ml_lines.append("ML-%s: %s" % (model_name.upper(), mo.get("reason", "NOT_AVAILABLE")))
                self.track_sequence_output.text="\n".join(ml_lines)
                self.track_sequence_label.text="[color=#94A3B8]SEQUENCE SOURCE: [/color][b]%s[/b] | [color=#94A3B8]1M bars: %s[/color]" % (
                    "UPSTOX 1-MIN" if seq_source else "UNAVAILABLE", len(seq_source))
                full_session = classify_full_session_pattern(seq_source)
                self.track_full_session_card.set_item(full_session)
                outcome=_adaptive_outcome_snapshot(signal, saved.get(sid,[]) if sid else [], report, candles_1m or None)
                self.track_outcome_label.text="[color=#94A3B8]ADAPTIVE OUTCOME: [/color][b]%s[/b] | MFE %sR | MAE %sR | Realised %sR" % (
                    escape_markup(str(outcome.get("state","UNKNOWN"))), outcome.get("mfe_r","—"),outcome.get("mae_r","—"),outcome.get("realised_r","PENDING"))
                bi = track_candle_intelligence(signal, candles)
                fmt_level = lambda v: "—" if v is None else ("%.2f" % v)
                pct = lambda v: "—" if v is None else ("%.3f%%" % v)
                for key, value, color in [
                    ("breakout", fmt_level(bi.get("breakout")), THEME["blue"]),
                    ("resistance", fmt_level(bi.get("resistance")), THEME["red"]),
                    ("support", fmt_level(bi.get("support")), THEME["green"]),
                    ("last_close", fmt_level(bi.get("close")), THEME["blue"]),
                    ("breakout_gap", pct(bi.get("breakout_distance_pct")), THEME["orange"]),
                    ("resistance_gap", pct(bi.get("resistance_distance_pct")), THEME["red"]),
                ]:
                    self.track_tiles["levels"][key].update(value, color)
                for key, value, color in [
                    ("volume", str(bi.get("volume_state","UNKNOWN")), THEME["orange"]),
                    ("bull_bear", "BULL %s / BEAR %s" % (bi.get("bull_candles","—"), bi.get("bear_candles","—")), THEME["blue"]),
                    ("body", str(bi.get("body_ratio_pct","—")) + "%", THEME["green"]),
                    ("upper_wick", str(bi.get("upper_wick_ratio_pct","—")) + "%", THEME["red"]),
                    ("lower_wick", str(bi.get("lower_wick_ratio_pct","—")) + "%", THEME["orange"]),
                    ("breakout_state", str(bi.get("breakout_state","UNKNOWN")), THEME["blue"]),
                ]:
                    self.track_tiles["behaviour"][key].update(value, color)

                # Lifecycle remains available to the report/audit pipeline. The
                # Sequence Tracker and Trade Excursion UI cards were intentionally
                # removed in V5.4.14, so do not update their deleted tile widgets here.
                lifecycle_rows = saved.get(sid, []) if sid else []
                latest_lifecycle = lifecycle_rows[-1] if lifecycle_rows else {}
                flags_available = bool(signal.get("direction") in ("LONG","SHORT") and (report or lifecycle_rows))
                lifecycle = ("POST-T1 MANAGEMENT" if report.get("t1_hit") or latest_lifecycle.get("t1_hit") else
                             "POST-ENTRY TRACKING" if report.get("entry_triggered") or latest_lifecycle.get("entry_triggered") else
                             "CANDLE MONITORING — LIFECYCLE UNKNOWN" if not flags_available else "WAITING FOR ENTRY")
                self.track_state_label.text = "[color=#94A3B8]TRADE LIFECYCLE: [/color][b]%s[/b]  |  [color=#94A3B8]Last evidence: %s[/color]" % (
                    escape_markup(lifecycle), escape_markup(stamp(candles)))
                self.candle_state_label.text = "[color=#94A3B8]CANDLE BEHAVIOUR: [/color][b]%s[/b]" % escape_markup(str(bi.get("state","UNKNOWN")))
                self.track_note.text = "[color=#94A3B8][size=10sp]%s[/size][/color]" % escape_markup(str(bi.get("note","Structural estimates, not guaranteed levels.")))
                # Excursion values continue to be calculated by the outcome/report
                # pipeline; no removed TRACK tile is referenced by this renderer.
            else:
                self.track_state_label.text = "[color=#FBBF24]No usable candle evidence found. Check saved timeline and active signal IDs.[/color]"
                self.candle_state_label.text = "[color=#94A3B8]CANDLE BEHAVIOUR: INSUFFICIENT EVIDENCE[/color]"
                for card in getattr(self, "track_sequence_cards", {}).values():
                    card.set_item({"available": False, "reason": "NO 1-MINUTE EVIDENCE"})
                self.track_sequence_fusion_label.text = "[b]HYBRID FUSION:[/b] insufficient evidence"
                self.track_sequence_output.text = "ML models remain unavailable until audited training samples are ready."
                self.track_outcome_label.text = "[color=#94A3B8]ADAPTIVE OUTCOME: EVIDENCE NOT AVAILABLE[/color]"
        except Exception as track_exc:
            write_crash_log("TRACK INTELLIGENCE RENDER", track_exc)
            self.track_state_label.text = "[color=#EF4444]TRACK DATA ERROR — see crash log[/color]"

        rendered = "\n".join(lines) if lines else "No saved candle evidence."
        try:
            self.candle_tracker_output.text = rendered
            width_px = max(1, self.candle_tracker_output.width - dp(24))
            approx_chars_per_line = max(18, int(width_px / dp(7)))
            wrapped_lines = sum(max(1, (len(line) + approx_chars_per_line - 1) // approx_chars_per_line)
                                for line in rendered.splitlines())
            self._track_raw_evidence_height = max(dp(250), dp(wrapped_lines * 18 + 24))
            if getattr(self, "track_timeline_expanded", False):
                self.candle_tracker_output.height = self._track_raw_evidence_height
            else:
                self.candle_tracker_output.height = 0
        except Exception as exc:
            write_crash_log("TRACKER RENDER", exc)
        self.show("candle_tracker")

    def toggle_track_raw_evidence(self):
        """Expand/collapse verbose raw candle timeline without removing audit evidence."""
        self.track_timeline_expanded = not getattr(self, "track_timeline_expanded", False)
        if self.track_timeline_expanded:
            self.candle_tracker_output.disabled = False
            self.candle_tracker_output.opacity = 1
            self.candle_tracker_output.height = getattr(self, "_track_raw_evidence_height", dp(300))
            self.track_raw_evidence_button.text = "HIDE RAW CANDLE EVIDENCE"
        else:
            self.candle_tracker_output.height = 0
            self.candle_tracker_output.opacity = 0
            self.candle_tracker_output.disabled = True
            self.track_raw_evidence_button.text = "VIEW RAW CANDLE EVIDENCE"

    def export_sequence_dataset_ui(self):
        try:
            path=Path(SEQUENCE_DATASET_FILE)
            if not path.exists():
                path.parent.mkdir(parents=True,exist_ok=True)
                import csv as _csv
                cols=["signal_id","symbol","signal_date","signal_time","outcome_label","label_status","mfe_r","mae_r","realized_r","feature_version","label_version"] + [f"s{n}_{k}" for n in (3,5,10) for k in SEQUENCE_FEATURE_KEYS]
                with path.open("w",newline="",encoding="utf-8") as fh: _csv.DictWriter(fh,fieldnames=cols).writeheader()
            where=export_file("signal_doctor_sequence_outcomes.csv",path.read_bytes())
            self.set_output("SEQUENCE OUTCOME CSV EXPORTED\n"+str(where)+"\nAudited final samples are appended after EOD reconciliation.")
        except Exception as exc:
            write_crash_log("SEQUENCE DATASET EXPORT",exc); self.set_output("Sequence CSV export failed: "+friendly_error(exc))

    def train_sequence_models_ui(self):
        self.set_output("Checking audited dataset, class balance, feature coverage and local backend integrity…")
        def worker():
            try:
                diag=sequence_dataset_diagnostics(SEQUENCE_DATASET_FILE)
                health=backend_health()
                result=train_hybrid_sequence_models(SEQUENCE_DATASET_FILE) if diag.get("train_eligible") else {"trained":False,"samples":diag.get("audited_signals",0),"reason":diag.get("reason")}
                lines=["HYBRID SEQUENCE ML — BACKEND DIAGNOSTICS",
                    f"Dataset rows: {diag.get('raw_rows',0)} | Unique audited signals: {diag.get('audited_signals',0)}",
                    "Outcome classes: "+(str(diag.get("class_counts") or "NONE")),
                    f"Pending rows: {diag.get('pending_rows',0)} | Conflicts: {diag.get('conflicting_signal_ids',0)} | Empty features: {diag.get('feature_empty_signals',0)}",
                    "Recent rejection reasons: "+(str(diag.get("rejection_counts") or "None recorded")),
                    "Local DB: "+("OK" if health.get("ok") else "ERROR")+" | "+str(health.get("counts",{})),""]
                if result.get("trained"):
                    lines += ["MODEL TRAINING COMPLETE",f"Samples: {result.get('samples')} | Train: {result.get('training_signals')} | Test: {result.get('test_signals')}",
                        "Class counts: "+str(result.get("class_counts")),"Balanced accuracy: "+str(result.get("balanced_accuracy")),
                        "Research-only models; not automatic trade instructions."]
                else:
                    lines += ["MODEL NOT PROMOTED",str(result.get("reason")),"No model was promoted; existing model files were left unchanged."]
                msg="\n".join(lines)
                Clock.schedule_once(lambda *_: self.set_output(msg),0)
            except Exception as exc:
                write_crash_log("SEQUENCE ML TRAIN",exc)
                Clock.schedule_once(lambda *_: self.set_output("Hybrid ML diagnostics failed safely: "+friendly_error(exc)),0)
        self.run_background(worker,silent=True)

    def build_setup_history(self):
        screen = Screen(name="setup_history")
        c = self.content()
        panel = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(8), size_hint_y=None,
                           bg="#101010", border="#262626")
        panel.bind(minimum_height=panel.setter("height"))
        panel.add_widget(section_header("HISTORICAL SETUP PERFORMANCE", THEME["purple"]))
        intro = AutoHeightLabel(min_height=56, text="Counts historical occurrences and outcomes from the trade journal. Current grouping is SYMBOL + DIRECTION proxy, not exact setup matching.", font_size="11sp")
        panel.add_widget(intro)
        panel.add_widget(self.button("REFRESH HISTORICAL STATS", self.refresh_setup_history, "#4C1D95", network=False))
        self.setup_history_output = AutoHeightLabel(min_height=180, text="Tap REFRESH to analyse journal history.", font_size="11sp")
        panel.add_widget(self.setup_history_output)
        c.add_widget(panel)
        screen.add_widget(self.scroll(c))
        return screen

    def refresh_setup_history(self):
        data = setup_history_analytics(JOURNAL_FILE)
        lines = ["HISTORICAL SETUP PERFORMANCE", "Grouping: SYMBOL + DIRECTION (proxy; not exact setup fingerprint)", ""]
        if not data.get("groups"):
            lines.append(data.get("note", "No historical journal records."))
        for g in data.get("groups", []):
            lines += [f"{g['symbol']} • {g['direction']}",
                      f"Occurrences: {g['count']} | Resolved: {g['resolved']} | Wins: {g['wins']} | Losses: {g['losses']} | Breakeven: {g['scratch']}",
                      f"Win rate: {g['win_pct'] if g['win_pct'] is not None else '—'}% | Loss rate: {g['loss_pct'] if g['loss_pct'] is not None else '—'}% | Expectancy: {g['expectancy_r'] if g['expectancy_r'] is not None else '—'} R",
                      f"T1 hit: {g['t1']} ({g['t1_pct']}%) | T2 hit: {g['t2']} ({g['t2_pct']}%) | SL hit: {g['sl']} ({g['sl_pct']}%)",
                      f"Partial T1: {g.get('partial_t1', 0)} | Invalidated before entry: {g.get('invalidated', 0)}",
                      f"Never triggered: {g.get('no_entry', 0)} | Unresolved at close: {g.get('unresolved_close', 0)}",
                      f"Pending audit: {g['open']} | Ambiguous: {g['ambiguous']}", "—" * 28]
        lines += [data.get("note", ""), "Percentages are journal-derived. No predictive probability is claimed."]
        self.setup_history_output.text = "\n".join(lines)

    def build_ml_intelligence(self):
        screen = Screen(name="ml_intelligence")
        c = self.content()
        panel = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(8), size_hint_y=None, bg="#101010", border="#262626")
        panel.bind(minimum_height=panel.setter("height"))
        panel.add_widget(section_header("ML VALIDATION & WIN PROBABILITY — V5.4.45", THEME["purple"]))
        panel.add_widget(AutoHeightLabel(min_height=54, text="ML learns only from audited outcomes. Pending signals, interim T1/T2/SL flags and future lifecycle fields are excluded from predictive inputs.", font_size="11sp"))
        detected_csv = ml_resolve_dataset_path()
        default_csv = str(detected_csv or (BASE_DIR / "signal_doctor_ml_candle_training.csv"))
        self.ml_dataset_path_input = self.text_input(text=default_csv, size_hint_y=None, height=dp(44), font_size="11sp")
        panel.add_widget(self.ml_dataset_path_input)
        panel.add_widget(self.button("BROWSE CSV FILE", self.ml_browse_dataset_ui, "#334155", small=True))
        panel.add_widget(self.button("AUDIT TRAINING DATASET", self.ml_audit_dataset_ui, "#064E3B"))
        panel.add_widget(self.button("CHECK ALL-SIGNAL AUDIT FEEDBACK", self.ml_audit_feedback_integrity_ui, "#075985"))
        panel.add_widget(self.button("TRAIN ML MODEL (SAFE GATES)", self.ml_train_dataset_ui, "#064E3B"))
        panel.add_widget(section_header("T1 WIN PROBABILITY ENGINE", THEME["green"]))
        panel.add_widget(AutoHeightLabel(min_height=48, text="Hybrid calibrated ML + historical T1-before-SL base rate. Requires audited, independent pre-entry snapshots; ambiguous, no-entry and unresolved signals are excluded.", font_size="11sp"))
        panel.add_widget(self.button("AUDIT WIN PROBABILITY DATA", self.winp_audit_dataset_ui, "#064E3B"))
        panel.add_widget(self.button("TRAIN WIN PROBABILITY ENGINE", self.winp_train_dataset_ui, "#065F46"))
        self.ml_status_output = AutoHeightLabel(min_height=220, text="No dataset audit run yet. Copy the candle training CSV into the app data folder or enter its path above.", font_size="11sp")
        panel.add_widget(self.ml_status_output)
        c.add_widget(panel)
        screen.add_widget(self.scroll(c))
        return screen

    def ml_browse_dataset_ui(self):
        """Let the user select the CSV from Android shared storage when permitted."""
        start = "/storage/emulated/0"
        try:
            if not Path(start).is_dir():
                start = str(BASE_DIR)
        except Exception:
            start = str(BASE_DIR)
        chooser = FileChooserListView(path=start, filters=["*.csv"], multiselect=False)
        layout = BoxLayout(orientation="vertical", spacing=dp(6), padding=dp(6))
        layout.add_widget(chooser)
        actions = BoxLayout(size_hint_y=None, height=dp(44), spacing=dp(6))
        popup = Popup(title="Select candle training CSV", content=layout, size_hint=(0.95, 0.90))
        def choose(*_):
            if chooser.selection:
                self.ml_dataset_path_input.text = chooser.selection[0]
                popup.dismiss()
        actions.add_widget(self.button("CANCEL", popup.dismiss, "#475569", small=True))
        actions.add_widget(self.button("SELECT CSV", choose, "#064E3B", small=True))
        layout.add_widget(actions)
        popup.open()

    def ml_audit_feedback_integrity_ui(self):
        """Show whether finalized signal audits are actually reaching the ML feedback registry."""
        try:
            # Backfill finalized signals already stored before this version.
            synced = 0
            failed = 0
            for signal in list(getattr(self, "signals", []) or []):
                if not isinstance(signal, dict) or not lifecycle_finalized(signal):
                    continue
                result = ml_upsert_signal_audit_record(
                    SIGNAL_AUDIT_DATASET_FILE, signal, signal.get("final_report", {}),
                    getattr(self, "candle_evidence", {}).get(str(signal.get("signal_id") or signal.get("id") or ""), []))
                synced += int(bool(result.get("saved")))
                failed += int(not bool(result.get("saved")))
            registry = ml_signal_audit_summary(SIGNAL_AUDIT_DATASET_FILE)
            supervised = ml_audit_dataset(ML_DATASET_FILE)
            lines = [
                "ALL-SIGNAL AUDIT → ML FEEDBACK INTEGRITY",
                f"Finalized signals synced this check: {synced + failed}",
                f"Registry records (unique signal IDs): {registry.get('records', 0)}",
                f"Backfill/sync successful: {synced} | failed: {failed}",
                "",
                "AUDIT STATUS COUNTS:",
            ]
            statuses = registry.get("statuses", {})
            lines.extend([f"  {k}: {v}" for k, v in sorted(statuses.items())] or ["  No finalized audit records yet."])
            lines += ["", "INDEPENDENT TARGET LABEL AUDIT COUNTS:"]
            target_counts = registry.get("target_label_counts", {})
            for target in ("T1", "T2", "SL"):
                lines.append(f"  {target}: " + str(target_counts.get(target, {})))
            lines += ["", "SUPERVISED EXECUTION ML GATE COUNTS:"]
            train_states = registry.get("execution_training_status", {})
            lines.extend([f"  {k}: {v}" for k, v in sorted(train_states.items())] or ["  No records yet."])
            if supervised.get("ok"):
                lines += [
                    "",
                    f"Execution dataset: {supervised.get('signals', 0)} unique signals | "
                    f"{supervised.get('audited_signals', 0)} labeled audited signals | "
                    f"{supervised.get('rows', 0)} candle rows",
                    "Execution ML training gate: " + ("READY" if supervised.get("train_eligible") else "BLOCKED / COLLECTING"),
                    supervised.get("reason", ""),
                ]
            else:
                lines += ["", "Execution dataset: " + supervised.get("reason", "not available")]
            lines += [
                "",
                "IMPORTANT: Registry coverage includes every finalized audit. "
                "Only verified paper-filled, decisive, non-ambiguous LONG outcomes can enter the existing supervised execution learner.",
                "Registry CSV: " + str(SIGNAL_AUDIT_DATASET_FILE),
            ]
            self.ml_status_output.text = "\n".join(lines)
        except Exception as exc:
            write_crash_log("ML AUDIT FEEDBACK INTEGRITY UI", exc)
            self.ml_status_output.text = "AUDIT FEEDBACK INTEGRITY CHECK FAILED: " + friendly_error(exc)

    def ml_audit_dataset_ui(self):
        entered = (self.ml_dataset_path_input.text or "").strip()
        resolved = ml_resolve_dataset_path(entered)
        if resolved is None:
            self.ml_status_output.text = ("ML DATASET AUDIT\nCSV not found. Copy signal_doctor_ml_candle_training.csv into "
                + str(BASE_DIR) + " or /storage/emulated/0/Download, or use BROWSE CSV FILE.\n"
                + "Check Android storage permission if the file chooser cannot open shared storage.")
            return
        path = str(resolved)
        self.ml_dataset_path_input.text = path
        result = ml_audit_dataset(path)
        if not result.get("ok"):
            self.ml_status_output.text = "ML DATASET AUDIT\n" + result.get("reason", "Dataset audit failed")
            return
        lines = ["ML DATASET AUDIT", f"Rows: {result['rows']} | Signals: {result['signals']}",
                 f"Audited rows: {result['audited_rows']} | Pending rows: {result['pending_rows']}",
                 f"Audited independent signals: {result['audited_signals']}",
                 "Outcome classes: " + (str(result['class_counts']) if result['class_counts'] else "NONE"),
                 "T1/T2/SL independent labels: " + str(result.get('target_label_counts', {})),
                 "Directions: " + str(result['directions']),
                 f"Inconsistent signal labels: {result['inconsistent_signal_labels']}",
                 "TRAINING: " + ("ELIGIBLE" if result['train_eligible'] else "BLOCKED"), result['reason'],
                 "Predictive features: " + ", ".join(ML_FEATURE_COLUMNS),
                 "Excluded leakage fields: " + ", ".join(sorted(ML_FORBIDDEN_FEATURES))]
        self.ml_status_output.text = "\n".join(lines)

    def ml_train_dataset_ui(self):
        entered = (self.ml_dataset_path_input.text or "").strip()
        resolved = ml_resolve_dataset_path(entered)
        if resolved is None:
            self.ml_status_output.text = ("ML TRAINING RESULT\nStatus: NOT TRAINED\nCSV not found. "
                "Copy the training CSV into the app data folder or /storage/emulated/0/Download, "
                "or select it using BROWSE CSV FILE.")
            return
        path = str(resolved)
        self.ml_dataset_path_input.text = path
        result = ml_train_dataset(path)
        lines = ["ML TRAINING RESULT", "Status: " + ("TRAINED" if result.get("trained") else "NOT TRAINED"),
                 result.get("reason", ""), f"Audited signals: {result.get('audited_signals', 0)}",
                 "Outcome classes: " + str(result.get("class_counts", {}))]
        if result.get("trained"):
            lines += [f"Group test balanced accuracy: {result.get('test_balanced_accuracy')}",
                      f"Training signals: {result.get('training_signal_count')} | Test signals: {result.get('test_signal_count')}",
                      "Model: " + result.get("model_path", "")]
        lines.append("No automatic trade execution is connected to ML output.")
        self.ml_status_output.text = "\n".join(x for x in lines if x is not None)

    def winp_audit_dataset_ui(self):
        entered = (self.ml_dataset_path_input.text or "").strip()
        resolved = ml_resolve_dataset_path(entered)
        if resolved is None:
            self.ml_status_output.text = "WIN PROBABILITY DATA AUDIT\nTraining CSV not found. Select the existing candle training CSV first."
            return
        result = winp_audit_dataset(str(resolved))
        lines = ["WIN PROBABILITY DATA AUDIT", f"Unique pre-entry audited signals: {result.get('sample_count', 0)}",
                 "Classes: " + str(result.get("class_counts", {})),
                 f"Excluded / unusable signals: {result.get('excluded_or_unusable_signals', 0)}",
                 "TRAINING: " + ("ELIGIBLE" if result.get("train_eligible") else "BLOCKED"),
                 result.get("reason", "Audit unavailable"),
                 "Target: T1 reached before SL; T2 is also positive because T1 is crossed first.",
                 "SL_AFTER_T1 is positive for T1-before-SL; SL_HIT before T1 is negative.",
                 "Independent T1/T2/SL event labels are stored in the audit registry and ML CSV.",
                 "No-entry, ambiguous, unresolved and post-entry snapshots are excluded."]
        self.ml_status_output.text = "\n".join(lines)

    def winp_train_dataset_ui(self):
        entered = (self.ml_dataset_path_input.text or "").strip()
        resolved = ml_resolve_dataset_path(entered)
        if resolved is None:
            self.ml_status_output.text = "WIN PROBABILITY TRAINING\nTraining CSV not found. Select the audited candle training CSV first."
            return
        self.ml_status_output.text = "WIN PROBABILITY TRAINING\nTraining and chronological holdout evaluation…"
        def worker():
            result = winp_train_dataset(str(resolved))
            lines = ["WIN PROBABILITY ENGINE — TRAINING RESULT",
                     "Status: " + ("TRAINED" if result.get("trained") else "NOT TRAINED"),
                     result.get("reason", ""),
                     f"Eligible independent signals: {result.get('sample_count', 0)}",
                     "Class counts: " + str(result.get("class_counts", {}))]
            if result.get("trained"):
                lines += [f"Training signals: {result.get('training_signal_count')} | Chronological test signals: {result.get('test_signal_count')}",
                          f"Test Brier score: {result.get('test_brier_score')} | Base-rate Brier: {result.get('baseline_brier_score')}",
                          f"Test balanced accuracy: {result.get('test_balanced_accuracy')}",
                          f"Historical training prior: {result.get('training_prior_pct')}%",
                          "Model: " + str(result.get("model_path", "")),
                          "Model promoted only after successful chronological holdout evaluation."]
            else:
                lines.append("Existing model file was not overwritten.")
            lines.append("Forecast definition: probability that T1 is reached before SL, from a pre-entry snapshot. Research estimate only; not an execution instruction.")
            msg = "\n".join(str(x) for x in lines if x is not None)
            Clock.schedule_once(lambda *_: setattr(self.ml_status_output, "text", msg), 0)
        self.run_background(worker, silent=True)

    def build_wallet(self):
        screen=Screen(name="wallet")
        c=self.content()
        c.add_widget(section_header("VIRTUAL WALLET · AUTO PAPER EXECUTION", THEME["green"]))
        c.add_widget(LeftLabel(text="[color=#94A3B8]₹1,00,000 resettable virtual capital · live Upstox LTP · no real orders[/color]",size_hint_y=None,height=dp(34)))
        self.wallet_summary_label=LeftLabel(text="Loading wallet…",size_hint_y=None,height=dp(112))
        c.add_widget(self.wallet_summary_label)

        # Dedicated wallet-level Upstox token controls: visible before live-price refresh.
        wallet_token_panel = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(9),
            size_hint_y=None, height=dp(16 + 26 + 42 + 36 + 40 + 48 + 6*5),
            bg="#101B2B", border="#1D4ED8")
        wallet_token_panel.add_widget(section_header("UPSTOX ACCESS TOKEN · WALLET LIVE FEED", "#60A5FA"))
        self.wallet_upstox_token_input = TextInput(
            hint_text="Paste fresh Upstox daily access token", password=True, multiline=False,
            size_hint_y=None, height=dp(42), background_color=(0.07,0.09,0.13,1),
            foreground_color=(1,1,1,1), hint_text_color=(0.55,0.60,0.68,1),
            cursor_color=(1,1,1,1))
        wallet_token_panel.add_widget(self.wallet_upstox_token_input)
        wallet_token_panel.add_widget(self.button(
            "PASTE FROM CLIPBOARD", self.paste_wallet_upstox_token, "#334155", small=True))
        wallet_token_actions = BoxLayout(orientation="horizontal", spacing=dp(6),
            size_hint_y=None, height=dp(40))
        wallet_token_actions.add_widget(self.button(
            "SAVE ENCRYPTED TOKEN", self.save_wallet_upstox_access_token, "#064E3B", small=True))
        wallet_token_actions.add_widget(self.button(
            "VALIDATE TOKEN", self.validate_upstox_access_token, "#064E3B", network=True, small=True))
        wallet_token_panel.add_widget(wallet_token_actions)
        self.wallet_upstox_token_status_label = LeftLabel(
            text="[color=#94A3B8]Paste your Upstox access token here. It is stored encrypted and never shown after saving.[/color]",
            size_hint_y=None, height=dp(48))
        wallet_token_panel.add_widget(self.wallet_upstox_token_status_label)
        c.add_widget(wallet_token_panel)

        manual_actions=GridLayout(cols=2,spacing=dp(6),size_hint_y=None,height=dp(44))
        manual_actions.add_widget(self.button("+ MANUAL PAPER TRADE",self.wallet_manual_trade_popup,"#0F766E"))
        manual_actions.add_widget(self.button("MANUAL EXIT",self.wallet_manual_exit_popup,"#9A3412"))
        c.add_widget(manual_actions)
        actions=GridLayout(cols=2,spacing=dp(6),size_hint_y=None,height=dp(92))
        actions.add_widget(self.button("REFRESH LIVE PRICES",self.wallet_refresh,"#064E3B",network=True))
        actions.add_widget(self.button("RESET ₹1,00,000",self.wallet_reset_confirm,"#7F1D1D"))
        c.add_widget(actions)
        self.wallet_status_label=LeftLabel(text="[color=#94A3B8]Auto-entry engine waits for an eligible active signal to reach its entry price.[/color]",size_hint_y=None,height=dp(58))
        c.add_widget(self.wallet_status_label)
        c.add_widget(section_header("OPEN PAPER POSITIONS",THEME["blue"]))
        self.wallet_positions_label=LeftLabel(text="No open positions",size_hint_y=None,height=dp(120))
        c.add_widget(self.wallet_positions_label)
        c.add_widget(section_header("RECENT PAPER EXECUTION AUDIT", THEME["blue"]))
        self.wallet_activity_label=LeftLabel(text="No paper execution activity yet.",size_hint_y=None,height=dp(150))
        c.add_widget(self.wallet_activity_label)
        c.add_widget(section_header("ADAPTIVE INTELLIGENCE · AUDITED ZONES",THEME["purple"]))
        self.wallet_adaptive_label=LeftLabel(text="Collecting audited outcomes…",size_hint_y=None,height=dp(180))
        c.add_widget(self.wallet_adaptive_label)
        c.add_widget(LeftLabel(text="[color=#64748B][size=10sp]Sizing: 1% wallet risk per position. T1 books 50% (if quantity >=2); remaining quantity exits at T2/SL. Manual trades support 1x–10x virtual leverage and configurable 0–200 bps adverse slippage per side; fees are 0.03% per side. Auto trades retain the existing 5 bps slippage model. SL wins ambiguous same-tick touches. Foreground wallet polling only; Android may suspend it. Adaptive summaries do not rewrite signal lifecycle or probability outputs.[/size][/color]",size_hint_y=None,height=dp(80)))
        screen.add_widget(self.scroll(c))
        return screen

    def wallet_render(self):
        try:
            snap=wallet_ensure(str(self.firebase.uid))
            self.wallet_summary_label.text=(f"[b][color=#10B981]CASH  ₹{snap['cash_balance']:,.2f}[/color][/b]\n"
                f"Equity  ₹{snap['equity']:,.2f}\nRealized P&L  ₹{snap['realized_pnl']:,.2f}\n"
                f"Unrealized P&L  ₹{snap['unrealized_pnl']:,.2f}\nInitial capital  ₹{snap['initial_capital']:,.2f} · Resets {snap['reset_count']}")
            if snap["positions"]:
                lines=[]
                for p in snap["positions"]:
                    lines.append(f"{p['symbol']} {p['side']} x{p['quantity']} | Entry ₹{p['entry_price']:.2f} | LTP ₹{p['last_price']:.2f} | P&L ₹{p['unrealized_pnl']:.2f}")
                self.wallet_positions_label.text="\n".join(lines)
            else: self.wallet_positions_label.text="No open paper positions."
            activity=wallet_recent_activity(str(self.firebase.uid),10)
            if activity:
                self.wallet_activity_label.text="\n".join(
                    f"{x['event_type']} · {str(x.get('note') or x.get('signal_id') or '')[:100]} · Balance ₹{float(x.get('balance_after') or 0):,.2f}"
                    for x in activity)
            else:
                self.wallet_activity_label.text="No paper execution activity yet."
            adapt=adaptive_evidence_summary()
            if adapt["zones"]:
                self.wallet_adaptive_label.text="Audited signals: %d\n"%adapt["audited_signal_count"]+"\n".join(
                    f"{z['zone']} · n={z['samples']} · win={z['win_rate_pct']}% · avg R={z['average_r']} · {z['recommendation']}" for z in adapt["zones"][:8])
            else: self.wallet_adaptive_label.text="No audited outcomes available yet. Adaptive zone analysis activates as independent outcomes are audited."
        except Exception as exc:
            self.wallet_status_label.text="Wallet unavailable: "+friendly_error(exc)

    def wallet_manual_trade_popup(self):
        body=BoxLayout(orientation="vertical",spacing=dp(6),padding=dp(10))
        symbol=self.text_input(hint_text="NSE symbol (e.g. RELIANCE)",size_hint_y=None,height=dp(40))
        side=Spinner(text="LONG",values=("LONG","SHORT"),size_hint_y=None,height=dp(40))
        qty=self.text_input(hint_text="Quantity",input_filter="int",size_hint_y=None,height=dp(40))
        entry=self.text_input(hint_text="Reference entry price ₹",input_filter="float",size_hint_y=None,height=dp(40))
        leverage=Spinner(text="1x",values=("1x","2x","3x","4x","5x","10x"),size_hint_y=None,height=dp(40))
        slip=self.text_input(hint_text="Slippage per side (bps), default 5",text=str(PAPER_SLIPPAGE_BPS),input_filter="float",size_hint_y=None,height=dp(40))
        sl=self.text_input(hint_text="Stop loss ₹ (optional)",input_filter="float",size_hint_y=None,height=dp(40))
        t1=self.text_input(hint_text="Target 1 ₹ (optional)",input_filter="float",size_hint_y=None,height=dp(40))
        t2=self.text_input(hint_text="Target 2 ₹ (optional)",input_filter="float",size_hint_y=None,height=dp(40))
        for w in (symbol,side,qty,entry,leverage,slip,sl,t1,t2): body.add_widget(w)
        status=LeftLabel(text="Leverage changes required margin, notional exposure and P&L. Slippage is charged adversely on entry and exit.",size_hint_y=None,height=dp(48))
        body.add_widget(status)
        buttons=BoxLayout(size_hint_y=None,height=dp(44),spacing=dp(6))
        popup=Popup(title="MANUAL PAPER ORDER · LEVERAGED",content=body,size_hint=(.94,.96),auto_dismiss=False)
        def submit():
            try:
                result=wallet_manual_open(symbol.text,side.text,qty.text,entry.text,sl.text,t1.text,t2.text,
                                          str(self.firebase.uid),leverage.text.rstrip("x"),slip.text)
                if result.get("executed"):
                    popup.dismiss(); self.wallet_render()
                    self.wallet_status_label.text=(f"[color=#10B981]Manual {result['side']} {result['symbol']} x{result['quantity']} · "
                        f"{result['leverage']}x · notional ₹{result['notional']:,.2f} · margin ₹{result['margin_locked']:,.2f} · "
                        f"fill ₹{result['fill_price']:.2f} · slippage {result['slippage_bps']:g} bps.[/color]")
                else: status.text="[color=#FCA5A5]"+escape_markup(str(result.get("reason","Order rejected")))+"[/color]"
            except Exception as exc: status.text="[color=#FCA5A5]"+escape_markup(friendly_error(exc))+"[/color]"
        buttons.add_widget(self.button("PLACE PAPER ORDER",submit,"#047857",small=True))
        buttons.add_widget(self.button("CANCEL",popup.dismiss,"#475569",small=True))
        body.add_widget(buttons); popup.open()

    def wallet_manual_exit_popup(self):
        body=BoxLayout(orientation="vertical",spacing=dp(7),padding=dp(10))
        symbol=self.text_input(hint_text="Open manual position symbol",size_hint_y=None,height=dp(42))
        exit_price=self.text_input(hint_text="Exit price ₹",input_filter="float",size_hint_y=None,height=dp(42))
        status=LeftLabel(text="Closes the matching open MANUAL position only.",size_hint_y=None,height=dp(48))
        body.add_widget(symbol); body.add_widget(exit_price); body.add_widget(status)
        buttons=BoxLayout(size_hint_y=None,height=dp(44),spacing=dp(6))
        popup=Popup(title="MANUAL PAPER EXIT",content=body,size_hint=(.9,.42),auto_dismiss=False)
        def submit():
            try:
                backend_init()
                with db_session(str(BACKEND_DB_FILE),timeout=15) as db:
                    db.row_factory=sqlite3.Row
                    rows=db.execute("SELECT signal_id,payload_json FROM wallet_positions WHERE symbol=? AND status='OPEN' ORDER BY opened_at DESC",(symbol.text.strip().upper(),)).fetchall()
                match=next((r for r in rows if json.loads(r["payload_json"] or "{}").get("manual")),None)
                if not match:
                    status.text="[color=#FCA5A5]No open manual position found for this symbol.[/color]"; return
                result=wallet_manual_close(match["signal_id"],exit_price.text,str(self.firebase.uid))
                if result.get("closed"):
                    popup.dismiss(); self.wallet_render()
                    self.wallet_status_label.text=f"[color=#10B981]Manual exit completed. Realized P&L ₹{result['realized_pnl']:,.2f}.[/color]"
                else: status.text="[color=#FCA5A5]"+escape_markup(str(result.get("reason")))+"[/color]"
            except Exception as exc: status.text="[color=#FCA5A5]"+escape_markup(friendly_error(exc))+"[/color]"
        buttons.add_widget(self.button("CLOSE POSITION",submit,"#9A3412",small=True))
        buttons.add_widget(self.button("CANCEL",popup.dismiss,"#475569",small=True))
        body.add_widget(buttons); popup.open()

    def wallet_reset_confirm(self):
        # Two-step confirmation avoids accidental deletion of the current paper session.
        if getattr(self,"_wallet_reset_armed",False):
            self._wallet_reset_armed=False
            try:
                wallet_ensure(str(self.firebase.uid)); wallet_reset(str(self.firebase.uid)); self.wallet_render()
                self.wallet_status_label.text="[color=#10B981]Wallet reset to ₹1,00,000. Historical ledger retained.[/color]"
            except Exception as exc: self.wallet_status_label.text="Reset failed: "+friendly_error(exc)
        else:
            self._wallet_reset_armed=True
            self.wallet_status_label.text="[color=#FBBF24]Tap RESET ₹1,00,000 once more to confirm. Open positions will be closed as RESET_CLOSED; ledger retained.[/color]"

    def wallet_refresh(self):
        if not getattr(self,"firebase",None) or not self.firebase.is_authenticated:
            return
        def worker():
            try:
                token = self.get_upstox_token()
                if not token:
                    raise RuntimeError("No saved Upstox access token. Open MORE → UPSTOX ACCESS TOKEN, paste a fresh token, save and validate it.")
                client = UpstoxClient(token)
                attempted = executed = updated = 0
                errors, price_cache = [], {}
                for sig in list(self.signals or []):
                    if not isinstance(sig, dict):
                        continue
                    symbol = str(sig.get("stock") or sig.get("symbol") or "").upper().strip()
                    if not symbol:
                        continue
                    try:
                        if symbol not in price_cache:
                            details = client.resolve_instrument_details(symbol)
                            price_cache[symbol] = client.fetch_ltp(details["instrument_key"])
                        ltp = price_cache[symbol]
                        if ltp is None:
                            continue
                        attempted += 1
                        if not bool(self.settings.get("upstox_shadow_mode", False)):
                            ex = wallet_auto_execute_signal(sig, ltp, str(self.firebase.uid))
                            if ex.get("executed"):
                                executed += 1
                        # Shadow mode still updates marks for already-open virtual positions;
                        # it never creates a new position.
                        mark = wallet_mark_price(sig.get("signal_id") or sig.get("id"), ltp, str(self.firebase.uid))
                        if mark.get("updated"):
                            updated += 1
                    except Exception as exc:
                        detail = str(exc)
                        errors.append(f"{symbol}: {detail[:180]}")
                        if "HTTP 401" in detail or "401" in detail:
                            break  # one invalid token explains every symbol failure
                if errors and any("401" in e for e in errors):
                    msg = "UPSTOX AUTHENTICATION FAILED · HTTP 401. Open MORE → UPSTOX ACCESS TOKEN, paste a fresh daily token, SAVE, VALIDATE, then refresh. No real orders were placed."
                else:
                    msg = f"Live symbols checked: {attempted} · new auto fills: {executed} · positions marked: {updated}"
                    if errors:
                        msg += "\nFeed issues: " + "; ".join(errors[:3])
                Clock.schedule_once(lambda *_: setattr(self.wallet_status_label, "text", escape_markup(msg)), 0)
                Clock.schedule_once(lambda *_: self.wallet_render(), 0)
            except Exception as exc:
                msg = "Live-price refresh failed: " + friendly_error(exc)
                Clock.schedule_once(lambda *_: setattr(self.wallet_status_label, "text", escape_markup(msg)), 0)
                Clock.schedule_once(lambda *_: self.wallet_render(), 0)
        self.run_background(worker, silent=True)

    def build_more(self):
        screen = Screen(name="more")
        c = self.content()

        # One compact shortcut group replaces the crowded permanent navigation bar.
        # These routes are existing screens; no trading or lifecycle logic is changed.
        quick_panel = RoundedPanel(
            orientation="vertical", spacing=dp(5), padding=dp(8),
            size_hint_y=None, height=dp(16 + 24 + 3 * 34 + 2 * 5),
            bg="#101010", border="#263244"
        )
        quick_panel.add_widget(section_header("WORKSPACES", THEME["blue"]))
        self.more_quick_grid = GridLayout(
            cols=2, spacing=dp(5), size_hint_y=None, height=dp(3 * 34 + 2 * 5)
        )
        for label, route in (
            ("SIGNALS", "report"),
            ("INTELLIGENCE", "scanner"),
            ("SETUPS", "setup_history"),
            ("WATCHLIST", "active_watchlist"),
            ("WIN PROBABILITY", "ml_intelligence"),
        ):
            shortcut = self.button(
                label, lambda n=route: self.show(n), "#172235", small=True
            )
            shortcut.size_hint_x = 1
            shortcut.height = dp(34)
            shortcut.font_size = "10sp"
            self.more_quick_grid.add_widget(shortcut)
        grow_to_content(self.more_quick_grid, self.more_quick_grid.height)
        quick_panel.add_widget(self.more_quick_grid)
        c.add_widget(quick_panel)

        # Upstox credentials are app-global and intentionally have no user-facing token card.
        # Configure the shared encrypted vault using Configure_Shared_Upstox_Token.py.


        # Firebase authentication is handled by the dedicated startup login screen.
        # Keep compatibility aliases for existing handlers without rendering duplicate controls.
        self.firebase_email_input = self.login_email_input
        self.firebase_password_input = self.login_password_input
        self.firebase_status = LeftLabel(
            text="[color=#94A3B8]Firebase authentication is managed from the secure sign-in screen.[/color]",
            size_hint_y=None, height=dp(1)
        )


        # Upstox access-token recovery. Tokens are encrypted at rest; never display them.
        token_panel = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(9),
                                   size_hint_y=None, height=dp(16 + 26 + 42 + 36 + 40 + 48 + 6*5),
                                   bg="#101B2B", border="#1D4ED8")
        token_panel.add_widget(section_header("UPSTOX ACCESS TOKEN · AUTHENTICATION", "#60A5FA"))
        self.upstox_token_input = TextInput(hint_text="Paste fresh Upstox daily access token", password=True,
            multiline=False, size_hint_y=None, height=dp(42),
            background_color=(0.07,0.09,0.13,1), foreground_color=(1,1,1,1),
            hint_text_color=(0.55,0.60,0.68,1), cursor_color=(1,1,1,1))
        token_panel.add_widget(self.upstox_token_input)
        token_panel.add_widget(self.button(
            "PASTE FROM CLIPBOARD", self.paste_more_upstox_token, "#334155", small=True))
        token_actions = BoxLayout(orientation="horizontal", spacing=dp(6), size_hint_y=None, height=dp(40))
        token_actions.add_widget(self.button("SAVE ENCRYPTED TOKEN", self.save_upstox_access_token, "#064E3B", small=True))
        token_actions.add_widget(self.button("VALIDATE TOKEN", self.validate_upstox_access_token, "#064E3B", network=True, small=True))
        token_panel.add_widget(token_actions)
        self.upstox_token_status_label = LeftLabel(
            text="[color=#94A3B8]Token is encrypted locally. Upstox access tokens commonly expire daily; replace it when API returns HTTP 401.[/color]",
            size_hint_y=None, height=dp(48))
        token_panel.add_widget(self.upstox_token_status_label)
        c.add_widget(token_panel)


        manage = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(8),
                              size_hint_y=None, height=dp(16 + 26 + 2 * 42 + 2 * 5))
        manage.add_widget(section_header("SIGNALS & RISK", THEME["blue"]))
        row1 = BoxLayout(orientation="horizontal", spacing=dp(5), size_hint_y=None, height=dp(42))
        row1.add_widget(LeftLabel(text="[color=#94A3B8][size=11sp]Signal #[/size][/color]",
                                  size_hint_x=None, width=dp(55)))
        self.idx_input = self.text_input(hint_text="1", input_filter="int",
                                         size_hint_x=None, width=dp(50))
        row1.add_widget(self.idx_input)
        row1.add_widget(self.button("LOAD", self.load_signal_to_form, "#064E3B", small=True))
        row1.add_widget(self.button("REMOVE", self.remove_signal, "#7F1D1D", small=True))
        manage.add_widget(row1)
        row2 = BoxLayout(orientation="horizontal", spacing=dp(5), size_hint_y=None, height=dp(42))
        row2.add_widget(LeftLabel(text="[color=#94A3B8][size=11sp]Risk Rs[/size][/color]",
                                  size_hint_x=None, width=dp(55)))
        risk = self.settings.get("risk_per_trade", 0.0)
        self.risk_input = self.text_input(hint_text="1000", input_filter="float",
                                          text=(f"{risk:g}" if risk else ""),
                                          size_hint_x=None, width=dp(85))
        row2.add_widget(self.risk_input)
        row2.add_widget(self.button("SAVE RISK", self.save_risk, "#064E3B", small=True))
        manage.add_widget(row2)
        c.add_widget(manage)

        # Upstox V3 historical candle downloader (NSE cash equities, 5-minute).
        hist_panel = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(9),
                                  size_hint_y=None, height=dp(390),
                                  bg="#101B2B", border="#0E7490")
        hist_panel.add_widget(section_header("UPSTOX V3 · NSE HISTORICAL DATA", "#22D3EE"))
        hist_panel.add_widget(LeftLabel(
            text="[color=#94A3B8]Legacy: current NSE cash equities · 5m. New PIT research downloader below uses historical NIFTY 500 membership and 1m/5m/15m bars.[/color]",
            size_hint_y=None, height=dp(42)))
        dates_row = BoxLayout(orientation="horizontal", spacing=dp(6), size_hint_y=None, height=dp(42))
        self.hist_dl_start_input = TextInput(text="2022-01-01", hint_text="Start YYYY-MM-DD",
            multiline=False, size_hint_x=1, background_color=(0.07,0.09,0.13,1),
            foreground_color=(1,1,1,1), hint_text_color=(0.55,0.60,0.68,1))
        default_hist_end = (now_ist().date() - timedelta(days=1)).isoformat()
        self.hist_dl_end_input = TextInput(text=default_hist_end, hint_text="End YYYY-MM-DD",
            multiline=False, size_hint_x=1, background_color=(0.07,0.09,0.13,1),
            foreground_color=(1,1,1,1), hint_text_color=(0.55,0.60,0.68,1))
        dates_row.add_widget(self.hist_dl_start_input)
        dates_row.add_widget(self.hist_dl_end_input)
        hist_panel.add_widget(dates_row)
        hist_actions = BoxLayout(orientation="horizontal", spacing=dp(6), size_hint_y=None, height=dp(42))
        hist_actions.add_widget(self.button("START / RESUME DOWNLOAD", self.start_historical_download, "#075985", network=True, small=True))
        hist_actions.add_widget(self.button("STOP", self.stop_historical_download, "#7F1D1D", small=True))
        hist_panel.add_widget(hist_actions)
        self.hist_dl_status_label = LeftLabel(
            text="[color=#94A3B8]Ready. Upstox V3 minute data availability begins January 2022; requests are split into one-month windows.[/color]",
            size_hint_y=None, height=dp(54))
        hist_panel.add_widget(self.hist_dl_status_label)
        hist_panel.add_widget(section_header("POINT-IN-TIME NIFTY 500 · MULTI-TIMEFRAME", "#A78BFA"))
        self.hist_pit_membership_input = TextInput(
            text=str(Path(USER_DATA_DIR or BASE_DIR) / "nifty500_membership_history.csv"),
            hint_text="CSV: symbol,effective_from,effective_to[,instrument_key]",
            multiline=False, size_hint_y=None, height=dp(38), font_size="11sp",
            background_color=(0.07,0.09,0.13,1), foreground_color=(1,1,1,1),
            hint_text_color=(0.55,0.60,0.68,1))
        hist_panel.add_widget(self.hist_pit_membership_input)
        pit_actions = BoxLayout(orientation="horizontal", spacing=dp(6), size_hint_y=None, height=dp(40))
        pit_actions.add_widget(self.button("SELECT MEMBERSHIP CSV", self.browse_pit_membership_csv, "#4C1D95", small=True))
        pit_actions.add_widget(self.button("DOWNLOAD PIT 1m/5m/15m", self.start_pit_mtf_download, "#5B21B6", network=True, small=True))
        hist_panel.add_widget(pit_actions)
        hist_panel.add_widget(LeftLabel(
            text="[color=#C4B5FD]Requires a verified historical membership CSV with effective dates. Current constituents are NEVER substituted for past members. Unresolvable/delisted instrument keys are recorded as gaps.[/color]",
            size_hint_y=None, height=dp(42)))
        c.add_widget(hist_panel)

        ml_panel = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(9),
                                size_hint_y=None, height=dp(18 + 26 + 58 + 8*2),
                                bg="#101010", border="#1D4ED8")
        ml_panel.add_widget(section_header("LOCAL ML VALIDATION · NO GENERATIVE AI", THEME["blue"]))
        ml_panel.add_widget(LeftLabel(
            text="[color=#94A3B8]Predictive validation uses locally trained scikit-learn models and audited trade outcomes. No OpenAI, ChatGPT, Holly AI or local LLM runtime is used in the decision pipeline.[/color]",
            size_hint_y=None, height=dp(58)))
        ml_panel.add_widget(self.button("OPEN ML TRAINING & AUDIT", lambda: self.show("ml_intelligence"), "#075985", small=True))
        c.add_widget(ml_panel)

        menu = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(8),
                            size_hint_y=None, height=dp(16 + 26 + 8 * 44 + 7 * 5 + 5))
        menu.add_widget(section_header("TERMINAL ACTIONS", THEME["purple"]))
        g = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(8 * 44 + 7 * 5))
        g.add_widget(self.button("REFRESH ALL", self.refresh_all, "#064E3B", network=True))
        g.add_widget(self.button("VIEW SIGNALS", self.view_signals, "#064E3B"))
        g.add_widget(self.button("AUTO START", self.auto_start, "#064E3B"))
        g.add_widget(self.button("AUTO STOP", self.auto_stop, "#7F1D1D"))
        g.add_widget(self.button("EXPORT JOURNAL", self.export_journal, "#4C1D95"))
        g.add_widget(self.button("COPY JOURNAL", self.copy_journal, "#4C1D95"))
        g.add_widget(self.button("COPY REPORT", self.copy_report, "#262626"))
        g.add_widget(self.button("CLEAR FORM", self.clear_form, "#262626"))
        g.add_widget(self.button("CLEAR SIGNALS", self.clear_signals, "#7F1D1D"))
        self.policy_button = self.button(
            f"STOP: {self.settings['post_t1_policy']}", self.cycle_policy, "#4C1D95", small=True)
        g.add_widget(self.policy_button)
        g.add_widget(self.button("COPY SUMMARY", self.copy_summary, "#262626"))
        g.add_widget(self.button("SHOW REPORT", self.show_report, "#262626"))
        g.add_widget(self.button("V3.0 INTELLIGENCE", self.show_intelligence, "#4C1D95"))
        g.add_widget(self.button("JOURNAL ANALYTICS", self.show_journal_analytics, "#4C1D95"))
        g.add_widget(self.button("ML TRAINING & DATASET", lambda: self.show("ml_intelligence"), "#4C1D95", small=True))
        grow_to_content(g, g.height)
        menu.add_widget(g)
        c.add_widget(menu)
        screen.add_widget(self.scroll(c))
        return screen

    def read_system_clipboard_text(self):
        """Read Android clipboard through the native ClipboardManager, with Kivy fallback."""
        # Native Android API is more reliable on some SDL2/Kivy Android builds.
        try:
            from jnius import autoclass
            PythonActivity = autoclass("org.kivy.android.PythonActivity")
            Context = autoclass("android.content.Context")
            activity = PythonActivity.mActivity
            manager = activity.getSystemService(Context.CLIPBOARD_SERVICE)
            if manager is not None and manager.hasPrimaryClip():
                clip = manager.getPrimaryClip()
                if clip is not None and clip.getItemCount() > 0:
                    item = clip.getItemAt(0)
                    text_value = item.coerceToText(activity)
                    if text_value is not None:
                        result = str(text_value.toString()).strip()
                        if result:
                            return result
        except Exception:
            pass
        # Fallback to Kivy's configured clipboard provider.
        try:
            result = str(Clipboard.paste() or "").strip()
            if result:
                return result
        except Exception:
            pass
        return ""

    def paste_wallet_upstox_token(self):
        """Paste token text explicitly from Android/system clipboard into Wallet field."""
        try:
            value = self.read_system_clipboard_text().strip()
            if not value:
                self.wallet_upstox_token_status_label.text = (
                    "[color=#FBBF24]Clipboard is empty. Copy your Upstox token first, then tap PASTE FROM CLIPBOARD.[/color]")
                return
            self.wallet_upstox_token_input.text = value
            self.wallet_upstox_token_status_label.text = (
                "[color=#10B981]Token pasted into the field. Tap SAVE ENCRYPTED TOKEN.[/color]")
        except Exception as exc:
            self.wallet_upstox_token_status_label.text = (
                "[color=#F87171]Clipboard paste failed: " + escape_markup(friendly_error(exc)) + "[/color]")

    def paste_more_upstox_token(self):
        """Paste token text explicitly from Android/system clipboard into MORE field."""
        try:
            value = self.read_system_clipboard_text().strip()
            if not value:
                self.upstox_token_status_label.text = (
                    "[color=#FBBF24]Clipboard is empty. Copy your Upstox token first, then tap PASTE FROM CLIPBOARD.[/color]")
                return
            self.upstox_token_input.text = value
            self.upstox_token_status_label.text = (
                "[color=#10B981]Token pasted into the field. Tap SAVE ENCRYPTED TOKEN.[/color]")
        except Exception as exc:
            self.upstox_token_status_label.text = (
                "[color=#F87171]Clipboard paste failed: " + escape_markup(friendly_error(exc)) + "[/color]")

    def save_wallet_upstox_access_token(self):
        """Save the token entered directly on the wallet screen."""
        try:
            token = "".join(str(getattr(self, "wallet_upstox_token_input", None).text or "").split())
            if len(token) < 20:
                raise ValueError("Paste the complete Upstox access token.")
            Storage.save_token(token)
            self.wallet_upstox_token_input.text = ""
            message = "[color=#FBBF24]Token saved encrypted. Tap VALIDATE TOKEN, then REFRESH LIVE PRICES.[/color]"
            self.wallet_upstox_token_status_label.text = message
            if getattr(self, "upstox_token_status_label", None):
                self.upstox_token_status_label.text = message
        except Exception as exc:
            message = "[color=#F87171]Token save failed: " + escape_markup(friendly_error(exc)) + "[/color]"
            self.wallet_upstox_token_status_label.text = message

    def save_upstox_access_token(self):
        """Encrypt and store the newly pasted Upstox token without logging or displaying it."""
        try:
            token = "".join(str(getattr(self, "upstox_token_input", None).text or "").split())
            if len(token) < 20:
                raise ValueError("Paste the complete Upstox access token.")
            Storage.save_token(token)
            self.upstox_token_input.text = ""
            self.upstox_token_status_label.text = (
                "[color=#FBBF24]Token saved in encrypted storage. Tap VALIDATE TOKEN before using live prices.[/color]")
        except Exception as exc:
            self.upstox_token_status_label.text = "[color=#F87171]Token save failed: " + escape_markup(friendly_error(exc)) + "[/color]"

    def validate_upstox_access_token(self):
        """Validate the stored token against the authenticated Upstox profile endpoint."""
        def worker():
            try:
                token = Storage.load_token()
                if not token:
                    raise RuntimeError("No saved token. Paste and save a fresh token first.")
                response = requests.get("https://api.upstox.com/v2/user/profile",
                    headers={"Accept":"application/json", "Api-Version":"2",
                             "Authorization":"Bearer " + token}, timeout=REQUEST_TIMEOUT)
                if response.status_code == 401:
                    raise RuntimeError("HTTP 401: token is expired, revoked, or invalid. Generate a fresh token and save it.")
                if response.status_code == 403:
                    raise RuntimeError("HTTP 403: account/API permission denied. Check the Upstox developer app configuration.")
                response.raise_for_status()
                payload = response.json() if response.content else {}
                if not isinstance(payload, dict) or payload.get("status") != "success":
                    raise RuntimeError("Upstox did not confirm the profile. Check the token and retry.")
                user = (payload.get("data") or {}).get("user_name") or "account"
                message = "[color=#10B981]TOKEN VALID · Upstox profile authenticated (" + escape_markup(str(user)) + "). Live-price refresh can be retried.[/color]"
            except Exception as exc:
                message = "[color=#F87171]TOKEN CHECK FAILED · " + escape_markup(friendly_error(exc)) + "[/color]"
            def update_token_status(*_):
                if getattr(self, "upstox_token_status_label", None):
                    self.upstox_token_status_label.text = message
                if getattr(self, "wallet_upstox_token_status_label", None):
                    self.wallet_upstox_token_status_label.text = message
            Clock.schedule_once(update_token_status, 0)
        self.run_background(worker, silent=True)

    # ---------------- Point-in-time NIFTY 500 multi-timeframe research downloader ----------------
    @staticmethod
    def _pit_load_membership(path, start, end):
        """Read explicit point-in-time membership intervals; never infer past membership.

        Required CSV columns: symbol,effective_from,effective_to.
        Optional: instrument_key,name,source. Dates are inclusive YYYY-MM-DD.
        A blank effective_to means still a member through the requested end date.
        """
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError("Historical membership CSV not found. Import a verified point-in-time NIFTY 500 membership file first.")
        with path.open("r", newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            fields = {str(x or "").strip().lower() for x in (reader.fieldnames or [])}
            required = {"symbol", "effective_from", "effective_to"}
            if not required.issubset(fields):
                raise ValueError("Membership CSV must contain symbol,effective_from,effective_to columns.")
            rows=[]
            for line, raw in enumerate(reader, 2):
                raw={str(k or "").strip().lower():v for k,v in raw.items()}
                symbol=str(raw.get("symbol") or "").strip().upper()
                if not symbol: continue
                try:
                    lo=datetime.strptime(str(raw.get("effective_from") or "").strip(), "%Y-%m-%d").date()
                    hi_text=str(raw.get("effective_to") or "").strip()
                    hi=datetime.strptime(hi_text, "%Y-%m-%d").date() if hi_text else end
                except Exception as exc:
                    raise ValueError(f"Invalid membership dates on CSV row {line}: {exc}")
                if hi < lo: raise ValueError(f"effective_to precedes effective_from on CSV row {line} ({symbol}).")
                lo,hi=max(lo,start),min(hi,end)
                if lo <= hi:
                    rows.append({"symbol":symbol,"from_date":lo,"to_date":hi,
                        "instrument_key":str(raw.get("instrument_key") or "").strip(),
                        "name":str(raw.get("name") or symbol).strip(),
                        "source":str(raw.get("source") or "").strip()})
        if not rows: raise ValueError("Membership CSV contains no constituents overlapping the selected date range.")
        if any(not r["source"] for r in rows):
            raise ValueError("Every membership interval must include a non-empty source column identifying the official archive or evidence file.")
        # Validate approximate index breadth at every monthly boundary. This catches
        # accidental current-only lists and incomplete event-history imports.
        check_dates=[]
        cursor=start
        while cursor<=end:
            check_dates.append(cursor)
            cursor=(cursor.replace(day=28)+timedelta(days=4)).replace(day=1)
        for check_day in check_dates:
            active={r["symbol"] for r in rows if r["from_date"]<=check_day<=r["to_date"]}
            if not 490<=len(active)<=510:
                raise ValueError(f"Historical membership coverage failed on {check_day}: {len(active)} active symbols; expected approximately 500. Refusing survivorship-biased or incomplete history.")
        # Overlapping intervals for a symbol are rejected: they usually indicate bad effective dates.
        by={}
        for r in rows: by.setdefault(r["symbol"],[]).append(r)
        for sym, group in by.items():
            group.sort(key=lambda x:x["from_date"])
            for a,b in zip(group,group[1:]):
                if b["from_date"] <= a["to_date"]:
                    raise ValueError(f"Overlapping membership intervals for {sym}: {a['from_date']}..{a['to_date']} and {b['from_date']}..{b['to_date']}.")
        return rows

    def browse_pit_membership_csv(self):
        start="/storage/emulated/0"
        try:
            if not Path(start).is_dir(): start=str(USER_DATA_DIR or BASE_DIR)
        except Exception: start=str(USER_DATA_DIR or BASE_DIR)
        chooser=FileChooserListView(path=start,filters=["*.csv"],multiselect=False)
        layout=BoxLayout(orientation="vertical",spacing=dp(6),padding=dp(6))
        popup=Popup(title="Select historical NIFTY 500 membership CSV",content=layout,size_hint=(0.96,0.90))
        actions=BoxLayout(size_hint_y=None,height=dp(44),spacing=dp(6))
        def choose(*_):
            if chooser.selection:
                self.hist_pit_membership_input.text=chooser.selection[0]
                popup.dismiss()
        actions.add_widget(self.button("CANCEL",popup.dismiss,"#475569",small=True))
        actions.add_widget(self.button("SELECT CSV",choose,"#4C1D95",small=True))
        layout.add_widget(chooser); layout.add_widget(actions); popup.open()

    def start_pit_mtf_download(self):
        if self.hist_dl_running:
            self._hist_dl_status("A historical download is already running. Stop it before starting another.","#FBBF24"); return
        try:
            token=self.get_upstox_token()
            start=datetime.strptime(self.hist_dl_start_input.text.strip(),"%Y-%m-%d").date()
            end=datetime.strptime(self.hist_dl_end_input.text.strip(),"%Y-%m-%d").date()
            if end < start: raise ValueError("End date must be on or after start date.")
            if start < datetime(2022,1,1).date(): raise ValueError("Upstox V3 minute history begins January 2022.")
            if end >= now_ist().date(): raise ValueError("Choose yesterday or an earlier date.")
            if USER_DATA_DIR is None: raise RuntimeError("User storage is not initialized. Sign in again.")
            membership_path=(self.hist_pit_membership_input.text or "").strip()
            rows=self._pit_load_membership(membership_path,start,end)
            if not membership_path: raise ValueError("Select a historical membership CSV.")
        except Exception as exc:
            self._hist_dl_status("PIT download cannot start: "+friendly_error(exc),"#F87171"); return
        self.hist_dl_stop.clear(); self.hist_dl_running=True
        self._hist_dl_status(f"Validated {len(rows)} historical membership intervals. Starting 1m/5m/15m download…","#C4B5FD")
        self.hist_dl_thread=threading.Thread(target=self._pit_mtf_download_worker,
            args=(token,start,end,membership_path),daemon=True)
        self.hist_dl_thread.start()

    def _pit_mtf_download_worker(self, token, start, end, membership_path):
        db=None
        try:
            out_dir=Path(USER_DATA_DIR)/"historical_market_data"; out_dir.mkdir(parents=True,exist_ok=True)
            db_path=out_dir/"upstox_nifty500_pit_mtf.sqlite3"
            db=sqlite3.connect(str(db_path),timeout=45)
            db.execute("PRAGMA journal_mode=WAL"); db.execute("PRAGMA synchronous=NORMAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS membership_intervals(
                    symbol TEXT NOT NULL,effective_from TEXT NOT NULL,effective_to TEXT NOT NULL,
                    instrument_key TEXT,company_name TEXT,source TEXT,imported_at TEXT NOT NULL,
                    PRIMARY KEY(symbol,effective_from,effective_to));
                CREATE TABLE IF NOT EXISTS research_instruments(
                    instrument_key TEXT PRIMARY KEY,symbol TEXT NOT NULL,name TEXT,instrument_type TEXT,
                    isin TEXT,source TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS candles_mtf(
                    instrument_key TEXT NOT NULL,symbol TEXT NOT NULL,timeframe_min INTEGER NOT NULL,
                    timestamp TEXT NOT NULL,open REAL NOT NULL,high REAL NOT NULL,low REAL NOT NULL,
                    close REAL NOT NULL,volume REAL NOT NULL,open_interest REAL NOT NULL DEFAULT 0,
                    source TEXT NOT NULL DEFAULT 'UPSTOX_V3',
                    PRIMARY KEY(instrument_key,timeframe_min,timestamp));
                CREATE INDEX IF NOT EXISTS idx_pit_mtf_symbol_ts ON candles_mtf(symbol,timeframe_min,timestamp);
                CREATE TABLE IF NOT EXISTS pit_download_jobs(
                    instrument_key TEXT NOT NULL,symbol TEXT NOT NULL,timeframe_min INTEGER NOT NULL,
                    from_date TEXT NOT NULL,to_date TEXT NOT NULL,status TEXT NOT NULL,
                    candle_count INTEGER NOT NULL DEFAULT 0,last_error TEXT,updated_at TEXT NOT NULL,
                    PRIMARY KEY(instrument_key,timeframe_min,from_date,to_date));
                CREATE TABLE IF NOT EXISTS pit_unresolved_members(
                    symbol TEXT NOT NULL,effective_from TEXT NOT NULL,effective_to TEXT NOT NULL,
                    reason TEXT NOT NULL,recorded_at TEXT NOT NULL,
                    PRIMARY KEY(symbol,effective_from,effective_to));
            """); db.commit()
            intervals=self._pit_load_membership(membership_path,start,end)
            imported_at=now_ist().isoformat(timespec="seconds")
            db.executemany("INSERT OR REPLACE INTO membership_intervals VALUES(?,?,?,?,?,?,?)",
                [(r["symbol"],r["from_date"].isoformat(),r["to_date"].isoformat(),r["instrument_key"] or None,r["name"],r["source"],imported_at) for r in intervals])
            db.commit()
            client=UpstoxClient(token); instrument_map=client._load_map()
            meta=UpstoxClient._instrument_meta
            # Resolve by explicitly supplied historical key first, then current NSE_EQ map.
            resolved=[]; unresolved=[]
            for r in intervals:
                key=r["instrument_key"] or instrument_map.get(r["symbol"])
                if not key:
                    unresolved.append((r["symbol"],r["from_date"].isoformat(),r["to_date"].isoformat(),
                        "NO_INSTRUMENT_KEY: not present in current Upstox master; supply historical instrument_key or licensed delisted-instrument mapping"))
                    continue
                resolved.append((r,key))
                details=meta.get(r["symbol"],{})
                db.execute("INSERT OR REPLACE INTO research_instruments VALUES(?,?,?,?,?,?)",
                    (key,r["symbol"],r["name"],"EQ",None,"MEMBERSHIP_CSV_OR_CURRENT_UPSTOX_MASTER"))
            if unresolved:
                db.executemany("INSERT OR REPLACE INTO pit_unresolved_members VALUES(?,?,?,?,?)",
                    [(*x,now_ist().isoformat(timespec="seconds")) for x in unresolved]); db.commit()
            # De-duplicate same symbol/key/timeframe windows when membership rows are adjacent.
            windows=[]
            for r,key in resolved:
                for lo,hi in self._hist_month_windows(r["from_date"],r["to_date"]):
                    windows.append((r,key,lo,hi))
            total=len(windows)*3; done=skipped=failed=received=processed=0; last_call=0.0
            session=requests.Session(); session.headers.update({"Accept":"application/json","Api-Version":"2","Authorization":f"Bearer {token}"})
            for r,key,lo,hi in windows:
                if self.hist_dl_stop.is_set(): break
                for tf in (1,5,15):
                    if self.hist_dl_stop.is_set(): break
                    # V3 minutes 1-15 is limited to one month; month-windowing is deliberate.
                    row=db.execute("SELECT status FROM pit_download_jobs WHERE instrument_key=? AND timeframe_min=? AND from_date=? AND to_date=?",
                        (key,tf,lo.isoformat(),hi.isoformat())).fetchone()
                    if row and row[0]=="done": skipped+=1; processed+=1; continue
                    url=("https://api.upstox.com/v3/historical-candle/"+quote(key,safe="")+
                         f"/minutes/{tf}/{hi.isoformat()}/{lo.isoformat()}")
                    try:
                        payload=None
                        for attempt in range(7):
                            wait=1.05-(_time.time()-last_call)
                            if wait>0: _time.sleep(wait)
                            response=session.get(url,timeout=(20,75)); last_call=_time.time()
                            if response.status_code==401: raise RuntimeError("Upstox HTTP 401: token expired or unauthorized.")
                            if response.status_code==429 or response.status_code>=500:
                                if attempt==6: response.raise_for_status()
                                ra=response.headers.get("Retry-After","")
                                _time.sleep(float(ra) if ra.isdigit() else min(120,2**(attempt+1))); continue
                            response.raise_for_status(); payload=response.json(); break
                        if not isinstance(payload,dict) or payload.get("status")!="success": raise RuntimeError("Upstox API did not return status=success")
                        raw=(payload.get("data") or {}).get("candles")
                        if not isinstance(raw,list): raise RuntimeError("Missing data.candles list")
                        rows=[]; seen=set(); invalid=0
                        for item in raw:
                            try:
                                stamp,o,h,low,close,vol,oi=self._hist_valid_candle(item)
                                day=datetime.fromisoformat(stamp).date()
                                if day<lo or day>hi or stamp in seen: continue
                                seen.add(stamp); rows.append((key,r["symbol"],tf,stamp,o,h,low,close,vol,oi,"UPSTOX_V3"))
                            except Exception: invalid+=1
                        db.executemany("""INSERT INTO candles_mtf VALUES(?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(instrument_key,timeframe_min,timestamp) DO UPDATE SET
                            open=excluded.open,high=excluded.high,low=excluded.low,close=excluded.close,
                            volume=excluded.volume,open_interest=excluded.open_interest""",rows)
                        now=now_ist().isoformat(timespec="seconds")
                        db.execute("""INSERT INTO pit_download_jobs VALUES(?,?,?,?,?,'done',?,NULL,?)
                            ON CONFLICT(instrument_key,timeframe_min,from_date,to_date) DO UPDATE SET
                            status='done',candle_count=excluded.candle_count,last_error=NULL,updated_at=excluded.updated_at""",
                            (key,r["symbol"],tf,lo.isoformat(),hi.isoformat(),len(rows),now))
                        db.commit(); done+=1; received+=len(rows)
                        if invalid: logging.warning("PIT MTF discarded %d malformed %dm candles for %s",invalid,tf,r["symbol"])
                    except Exception as exc:
                        failed+=1; now=now_ist().isoformat(timespec="seconds")
                        db.execute("""INSERT INTO pit_download_jobs VALUES(?,?,?,?,?,'failed',0,?,?)
                            ON CONFLICT(instrument_key,timeframe_min,from_date,to_date) DO UPDATE SET
                            status='failed',last_error=excluded.last_error,updated_at=excluded.updated_at""",
                            (key,r["symbol"],tf,lo.isoformat(),hi.isoformat(),str(exc)[:1000],now)); db.commit()
                        if "401" in str(exc): raise
                    processed+=1
                    if processed%10==0 or processed==total:
                        self._hist_dl_status(f"PIT NIFTY 500 · {processed}/{total} jobs · {received:,} candles · {failed} failed · {len(unresolved)} unresolved membership intervals. Saved/resumable.","#C4B5FD")
            counts=db.execute("SELECT timeframe_min,COUNT(*) FROM candles_mtf GROUP BY timeframe_min ORDER BY timeframe_min").fetchall()
            unresolved_count=db.execute("SELECT COUNT(*) FROM pit_unresolved_members").fetchone()[0]
            if self.hist_dl_stop.is_set():
                msg=f"Stopped safely; resume anytime. New jobs {done}, skipped {skipped}, failed {failed}."
                color="#FBBF24"
            else:
                msg=f"PIT download finished. Jobs new={done}, resumed={skipped}, failed={failed}. Candles by timeframe={counts}. Unresolved historical members={unresolved_count}. DB: {db_path}"
                color="#00D68F" if failed==0 and unresolved_count==0 else "#FBBF24"
            self._hist_dl_status(msg,color)
        except Exception as exc:
            self._hist_dl_status("PIT download stopped: "+friendly_error(exc)+". Completed windows remain resumable.","#F87171")
        finally:
            if db is not None: db.close()
            self.hist_dl_running=False

    # ---------------- Upstox V3 historical 5-minute downloader ----------------
    def _hist_dl_status(self, message, color="#929292"):
        safe = escape_markup(str(message))
        if self.hist_dl_status_label is not None:
            Clock.schedule_once(lambda *_: setattr(
                self.hist_dl_status_label, "text", f"[color={color}]{safe}[/color]"), 0)

    def start_historical_download(self):
        if self.hist_dl_running:
            self._hist_dl_status("Downloader is already running.", "#FBBF24")
            return
        try:
            token = self.get_upstox_token()
            start = datetime.strptime(self.hist_dl_start_input.text.strip(), "%Y-%m-%d").date()
            end = datetime.strptime(self.hist_dl_end_input.text.strip(), "%Y-%m-%d").date()
            if end < start:
                raise ValueError("End date must be on or after start date.")
            if start < datetime(2022, 1, 1).date():
                raise ValueError("Upstox V3 5-minute history is available from January 2022; choose 2022-01-01 or later.")
            if end >= now_ist().date():
                raise ValueError("Choose yesterday or an earlier date to avoid incomplete current-day candles.")
            if USER_DATA_DIR is None:
                raise RuntimeError("User storage is not initialized. Sign in again.")
        except Exception as exc:
            self._hist_dl_status(f"Cannot start: {friendly_error(exc)}", "#F87171")
            return

        self.hist_dl_stop.clear()
        self.hist_dl_running = True
        self._hist_dl_status("Preparing current NSE cash-equity instrument list…", "#FBBF24")
        self.hist_dl_thread = threading.Thread(
            target=self._historical_download_worker,
            args=(token, start, end), daemon=True)
        self.hist_dl_thread.start()

    def stop_historical_download(self):
        if self.hist_dl_running:
            self.hist_dl_stop.set()
            self._hist_dl_status("Stop requested. Current request will finish; saved windows remain resumable.", "#FBBF24")
        else:
            self._hist_dl_status("No historical download is running.")

    @staticmethod
    def _hist_month_windows(start, end):
        cursor = datetime(start.year, start.month, 1).date()
        while cursor <= end:
            next_month = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
            yield max(start, cursor), min(end, next_month - timedelta(days=1))
            cursor = next_month

    @staticmethod
    def _hist_valid_candle(raw):
        if not isinstance(raw, (list, tuple)) or len(raw) < 6:
            raise ValueError("Candle has fewer than six fields")
        stamp = parse_iso_timestamp(raw[0])
        o, h, lo, close, vol = (float(raw[i]) for i in range(1, 6))
        oi = float(raw[6]) if len(raw) > 6 and raw[6] is not None else 0.0
        vals = (o, h, lo, close, vol, oi)
        if not all(math.isfinite(x) for x in vals):
            raise ValueError("Non-finite candle values")
        if min(o, h, lo, close) <= 0 or vol < 0 or oi < 0:
            raise ValueError("Invalid price, volume or open interest")
        if h < max(o, lo, close) or lo > min(o, h, close):
            raise ValueError("Invalid OHLC relationship")
        return stamp.isoformat(), o, h, lo, close, vol, oi

    def _historical_download_worker(self, token, start, end):
        db = None
        try:
            out_dir = Path(USER_DATA_DIR) / "historical_market_data"
            csv_dir = out_dir / "csv"
            csv_dir.mkdir(parents=True, exist_ok=True)
            db_path = out_dir / "upstox_nse_5m.sqlite3"
            db = sqlite3.connect(str(db_path), timeout=30)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS instruments (
                    instrument_key TEXT PRIMARY KEY, trading_symbol TEXT NOT NULL,
                    name TEXT, instrument_type TEXT, isin TEXT);
                CREATE TABLE IF NOT EXISTS candles (
                    instrument_key TEXT NOT NULL, timestamp TEXT NOT NULL,
                    trading_symbol TEXT NOT NULL, name TEXT,
                    open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
                    close REAL NOT NULL, volume REAL NOT NULL, open_interest REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY(instrument_key,timestamp));
                CREATE INDEX IF NOT EXISTS idx_hist_candles_symbol_ts ON candles(trading_symbol,timestamp);
                CREATE TABLE IF NOT EXISTS download_jobs (
                    instrument_key TEXT NOT NULL, window_key TEXT NOT NULL,
                    from_date TEXT NOT NULL, to_date TEXT NOT NULL, status TEXT NOT NULL,
                    candle_count INTEGER NOT NULL DEFAULT 0, last_error TEXT,
                    updated_at TEXT NOT NULL, PRIMARY KEY(instrument_key,window_key));
            """)
            db.commit()

            # Refresh instrument master using the same official Upstox NSE master
            # already used by the app, then include NSE cash-equity instrument types.
            client = UpstoxClient(token)
            client._load_map()
            with gzip.open(INSTRUMENTS_FILE, "rt", encoding="utf-8") as fh:
                master = json.load(fh)
            allowed_types = {"EQ", "BE", "BZ", "SM", "ST", "XT", "Z"}
            instruments, seen = [], set()
            for item in master:
                if not isinstance(item, dict):
                    continue
                if str(item.get("segment", "")).upper() != "NSE_EQ":
                    continue
                itype = str(item.get("instrument_type", "")).upper()
                key, symbol = item.get("instrument_key"), item.get("trading_symbol")
                if itype not in allowed_types or not key or not symbol or key in seen:
                    continue
                seen.add(key)
                instruments.append({"instrument_key": key, "trading_symbol": str(symbol),
                    "name": str(item.get("name") or item.get("short_name") or symbol),
                    "instrument_type": itype, "isin": str(item.get("isin") or "")})
            if not instruments:
                raise RuntimeError("No NSE_EQ cash-equity instruments found in Upstox instrument master.")
            instruments.sort(key=lambda x: x["trading_symbol"])
            db.executemany("""INSERT INTO instruments VALUES(?,?,?,?,?)
                ON CONFLICT(instrument_key) DO UPDATE SET trading_symbol=excluded.trading_symbol,
                name=excluded.name,instrument_type=excluded.instrument_type,isin=excluded.isin""",
                [(x["instrument_key"],x["trading_symbol"],x["name"],x["instrument_type"],x["isin"]) for x in instruments])
            db.commit()

            windows = list(self._hist_month_windows(start, end))
            total = len(instruments) * len(windows)
            done = skipped = failed = received = processed = 0
            session = requests.Session()
            session.headers.update({"Accept":"application/json", "Api-Version":"2", "Authorization":f"Bearer {token}"})
            last_call = 0.0
            for idx, inst in enumerate(instruments, 1):
                if self.hist_dl_stop.is_set():
                    break
                symbol = inst["trading_symbol"]
                for lo, hi in windows:
                    if self.hist_dl_stop.is_set():
                        break
                    wkey = f"{lo.isoformat()}__{hi.isoformat()}"
                    row = db.execute("SELECT status FROM download_jobs WHERE instrument_key=? AND window_key=?",
                                     (inst["instrument_key"], wkey)).fetchone()
                    if row and row[0] == "done":
                        skipped += 1
                        processed += 1
                        continue
                    url = ("https://api.upstox.com/v3/historical-candle/" +
                           quote(inst["instrument_key"], safe="") + "/minutes/5/" +
                           hi.isoformat() + "/" + lo.isoformat())
                    try:
                        payload = None
                        for attempt in range(6):
                            wait = 1.1 - (_time.time() - last_call)
                            if wait > 0:
                                _time.sleep(wait)
                            response = session.get(url, timeout=(15, 60))
                            last_call = _time.time()
                            if response.status_code == 401:
                                raise RuntimeError("Upstox token expired or unauthorized (HTTP 401). Refresh token and resume.")
                            if response.status_code == 429 or response.status_code >= 500:
                                if attempt == 5:
                                    response.raise_for_status()
                                retry_after = response.headers.get("Retry-After", "")
                                pause = float(retry_after) if retry_after.isdigit() else min(120, 2 ** (attempt + 1))
                                _time.sleep(pause)
                                continue
                            response.raise_for_status()
                            payload = response.json()
                            break
                        if payload is None or payload.get("status") != "success":
                            raise RuntimeError("Upstox API did not return status=success")
                        raw_candles = (payload.get("data") or {}).get("candles")
                        if not isinstance(raw_candles, list):
                            raise RuntimeError("Missing data.candles list")
                        rows, seen_ts = [], set()
                        invalid = 0
                        for raw in raw_candles:
                            try:
                                stamp, o, h, low, close, vol, oi = self._hist_valid_candle(raw)
                                if stamp in seen_ts:
                                    continue
                                seen_ts.add(stamp)
                                rows.append((inst["instrument_key"],stamp,symbol,inst["name"],o,h,low,close,vol,oi))
                            except Exception:
                                invalid += 1
                        db.executemany("""INSERT INTO candles VALUES(?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(instrument_key,timestamp) DO UPDATE SET
                            trading_symbol=excluded.trading_symbol,name=excluded.name,
                            open=excluded.open,high=excluded.high,low=excluded.low,
                            close=excluded.close,volume=excluded.volume,open_interest=excluded.open_interest""", rows)
                        now_text = now_ist().isoformat(timespec="seconds")
                        db.execute("""INSERT INTO download_jobs VALUES(?,?,?,?,?,?,NULL,?)
                            ON CONFLICT(instrument_key,window_key) DO UPDATE SET status='done',
                            candle_count=excluded.candle_count,last_error=NULL,updated_at=excluded.updated_at""",
                            (inst["instrument_key"],wkey,lo.isoformat(),hi.isoformat(),"done",len(rows),now_text))
                        db.commit()
                        done += 1
                        received += len(rows)
                        if invalid:
                            logging.warning("Historical downloader discarded %s invalid rows for %s", invalid, symbol)
                    except Exception as exc:
                        failed += 1
                        now_text = now_ist().isoformat(timespec="seconds")
                        db.execute("""INSERT INTO download_jobs VALUES(?,?,?,?,?,?,?,?)
                            ON CONFLICT(instrument_key,window_key) DO UPDATE SET status='failed',
                            last_error=excluded.last_error,updated_at=excluded.updated_at""",
                            (inst["instrument_key"],wkey,lo.isoformat(),hi.isoformat(),"failed",0,str(exc)[:1000],now_text))
                        db.commit()
                        if "401" in str(exc):
                            raise
                        logging.warning("Historical download %s %s..%s failed: %s", symbol, lo, hi, exc)
                    processed += 1
                    if processed % 10 == 0 or processed == total:
                        self._hist_dl_status(
                            f"Downloading {idx}/{len(instruments)} stocks · {processed}/{total} windows · "
                            f"{received:,} candles · failed windows {failed}. SQLite progress saved; CSV exports follow.",
                            "#22D3EE")
                # Export each instrument after all its requested windows have been attempted.
                csv_path = csv_dir / ("".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in symbol) + ".csv")
                tmp_path = csv_path.with_suffix(".csv.tmp")
                cur = db.execute("""SELECT timestamp,instrument_key,trading_symbol,name,open,high,low,close,volume,open_interest
                    FROM candles WHERE instrument_key=? ORDER BY timestamp""", (inst["instrument_key"],))
                with tmp_path.open("w", newline="", encoding="utf-8") as fh:
                    writer = csv.writer(fh)
                    writer.writerow(["timestamp","instrument_key","trading_symbol","name","open","high","low","close","volume","open_interest"])
                    while True:
                        batch = cur.fetchmany(5000)
                        if not batch: break
                        writer.writerows(batch)
                os.replace(tmp_path, csv_path)

            if self.hist_dl_stop.is_set():
                self._hist_dl_status(f"Stopped safely. Completed windows saved. Run START / RESUME again. {done} new windows, {skipped} skipped, {failed} failed.", "#FBBF24")
            elif failed:
                self._hist_dl_status(f"Finished with {failed} failed windows. Run START / RESUME to retry. {done} completed, {skipped} skipped, {received:,} candles. DB: {db_path}", "#FBBF24")
            else:
                self._hist_dl_status(f"Download complete. {len(instruments)} instruments · {done} windows downloaded · {skipped} resumed · {received:,} candles. CSV: {csv_dir} · SQLite: {db_path}", "#00D68F")
        except Exception as exc:
            self._hist_dl_status(f"Download stopped: {friendly_error(exc)}. Completed windows remain saved for resume.", "#F87171")
        finally:
            if db is not None:
                db.close()
            self.hist_dl_running = False


    def _active_watchlist_rows(self):
        """Rank up to 500 non-finalized signals by evidence-backed live R.

        Triggered positions use mark-to-market R from last validated CMP.
        Not-triggered setups remain visible but are placed after triggered positions;
        missing data is never converted into a zero/negative performance score.
        """
        rows = []
        ledger_by_id = lifecycle_learning_rows_by_signal_id()
        ledger_changed = False
        terminal_states = {"CANCELLED", "REJECTED", "EXPIRED", "ARCHIVED", "DELETED"}
        for signal in (self.signals or []):
            if isinstance(signal, dict):
                sid = str(signal.get("signal_id") or signal.get("id") or "").strip()
                ledger_row = ledger_by_id.get(sid)
                if ledger_row:
                    ledger_changed = lifecycle_apply_audited_ledger(signal, ledger_row) or ledger_changed
            if not isinstance(signal, dict) or lifecycle_finalized(signal):
                continue
            status = str(signal.get("status", "ACTIVE") or "ACTIVE").upper()
            setup_state = str(signal.get("setup_state", "") or "").upper()
            tracking_state = str(signal.get("tracking_state", "") or "").upper()
            session_state = str(signal.get("session_state", "") or "").upper()
            if (status in terminal_states or status == "AUDIT_PENDING" or
                    setup_state == "SETUP_INVALIDATED_BEFORE_ENTRY" or
                    tracking_state == "STOPPED_SESSION_END" or session_state == "CLOSED"):
                continue
            direction = str(signal.get("direction", "")).upper()
            entry = safe_float(signal.get("entry"), None)
            sl = safe_float(signal.get("sl"), None)
            # Prefer the independently refreshed Upstox LTP cache for the watchlist.
            # Keep the validated CMP as an explicitly labelled fallback only.
            live_quote = getattr(self, "_watchlist_ltp_cache", {}).get(
                str(signal.get("stock") or signal.get("symbol") or "").upper())
            live_ltp = None
            live_age = None
            live_source = ""
            live_market_timestamp = ""
            if isinstance(live_quote, dict):
                market_epoch = safe_float(live_quote.get("market_timestamp_epoch"), 0.0)
                live_age = _time.time() - market_epoch if market_epoch > 0 else None
                if live_age is not None and 0 <= live_age <= 150:
                    live_ltp = safe_float(live_quote.get("ltp"), None)
                    live_source = str(live_quote.get("source") or "")
                    live_market_timestamp = str(live_quote.get("market_timestamp") or "")
            cmpv = live_ltp if live_ltp is not None else safe_float(
                signal.get("watchlist_live_1m_close"), safe_float(signal.get("last_cmp"), None))
            if live_ltp is None:
                persisted_stamp = str(signal.get("watchlist_live_1m_candle_at") or "")
                try:
                    persisted_dt = parse_iso_timestamp(persisted_stamp) if persisted_stamp else None
                    persisted_age = (now_ist() - persisted_dt).total_seconds() if persisted_dt else None
                    if persisted_age is not None and 0 <= persisted_age <= 150:
                        live_age = persisted_age
                        live_market_timestamp = persisted_stamp
                        live_source = "UPSTOX_1M_CANDLE_CLOSE"
                        live_ltp = safe_float(signal.get("watchlist_live_1m_close"), None)
                        cmpv = live_ltp if live_ltp is not None else cmpv
                except Exception:
                    pass
            price_source = "LIVE 1M" if live_ltp is not None and live_source == "UPSTOX_1M_CANDLE_CLOSE" else "LAST CMP"
            risk = abs(entry - sl) if entry is not None and sl is not None else 0.0
            # One canonical lifecycle predicate: legacy flags and execution_state
            # must resolve identically on Dashboard and Watchlist.
            triggered = bool(
                str(signal.get("execution_state", "")).upper() == "TRIGGERED"
                or signal.get("watchlist_entry_triggered")
                or signal.get("entry_triggered")
            )
            fill = safe_float(signal.get("watchlist_entry_fill_price"), None)
            if fill is None:
                fill = safe_float(signal.get("fill_price"), None)
            # Mark-to-market uses the verified fill after entry; signal entry is
            # retained only for waiting setups and risk-plan display.
            basis = fill if triggered and fill is not None and fill > 0 else entry
            risk = abs(basis - sl) if basis is not None and sl is not None else 0.0
            perf_r = None
            if triggered and fill is not None and fill > 0 and risk > 0 and cmpv is not None:
                move = (cmpv - fill) if direction == "LONG" else (fill - cmpv)
                perf_r = move / risk
            rows.append({"signal": signal, "triggered": triggered, "perf_r": perf_r,
                         "rankable": perf_r is not None, "display_price": cmpv,
                         "price_source": price_source, "live_quote_age": live_age,
                         "fill_price": fill})
        # Persist recovered audited flags/timestamps for later screens and restarts.
        if ledger_changed:
            try:
                Storage.save_signals(self.signals)
            except Exception as exc:
                write_crash_log("AUDITED LIFECYCLE SYNC SAVE", exc)
        # Comparable, measured R first; pending-entry/unavailable evidence last.
        rows.sort(key=lambda x: (x["rankable"], x["perf_r"] if x["perf_r"] is not None else float("-inf")), reverse=True)
        return rows[:100]

    def build_active_watchlist(self):
        screen = Screen(name="active_watchlist")
        c = self.content()
        panel = self.fit_panel(RoundedPanel(orientation="vertical", spacing=dp(7), padding=dp(9),
                             size_hint_y=None, bg="#101010", border="#262626"), 190)
        panel.add_widget(section_header("ACTIVE SIGNAL PERFORMANCE WATCHLIST", THEME["green"]))
        self.active_watchlist_summary = LeftLabel(
            text="[color=#94A3B8]Up to 100 active signals • Entry/T1/T2/SL confirmed counts[/color]",
            size_hint_y=None, height=dp(104))
        self.active_watchlist_summary.valign = "top"
        panel.add_widget(self.active_watchlist_summary)
        panel.add_widget(self.button("REFRESH PERFORMANCE RANKING", self.refresh_active_watchlist, "#166534", small=True))
        c.add_widget(panel)
        track_panel = self.fit_panel(RoundedPanel(orientation="vertical", spacing=dp(7), padding=dp(9),
                                   size_hint_y=None, bg="#101010", border="#064E3B"), 190)
        track_panel.add_widget(section_header("STOCK TRACKER · ML DATA COLLECTION", THEME["blue"]))
        self.watchlist_symbol_input = TextInput(hint_text="Add NSE symbol e.g. RELIANCE", multiline=False,
                                                size_hint_y=None, height=dp(40),
                                                background_color=(0.07,0.09,0.13,1), foreground_color=(1,1,1,1),
                                                hint_text_color=(0.55,0.60,0.68,1))
        track_panel.add_widget(self.watchlist_symbol_input)
        track_panel.add_widget(self.button("ADD STOCK TO TRACKING", self.add_watchlist_symbol, "#064E3B", small=True))
        self.watchlist_tracking_label = LeftLabel(text="Tracking starts when Upstox credentials are available. Snapshots are labelled after signal audits.",
                                                  size_hint_y=None, height=dp(62), valign="top")
        track_panel.add_widget(self.watchlist_tracking_label)
        c.add_widget(track_panel)
        self.watchlist_symbols_list = BoxLayout(orientation="vertical", spacing=dp(4), size_hint_y=None)
        self.watchlist_symbols_list.bind(minimum_height=self.watchlist_symbols_list.setter("height"))
        c.add_widget(self.watchlist_symbols_list)
        self.active_watchlist_list = BoxLayout(orientation="vertical", spacing=dp(5),
                                               size_hint_y=None)
        self.active_watchlist_list.bind(minimum_height=self.active_watchlist_list.setter("height"))
        c.add_widget(self.active_watchlist_list)
        screen.add_widget(self.scroll(c))
        # Start the same live quote poller when the watchlist is opened, even
        # if the user has not added a custom tracking symbol.
        Clock.schedule_once(lambda *_: self.start_watchlist_tracking(), 0.5)
        return screen

    def add_watchlist_symbol(self):
        try:
            uid = str(self.firebase.uid)
            symbol = watchlist_add_symbol(uid, self.watchlist_symbol_input.text)
            self.watchlist_symbol_input.text = ""
            self.watchlist_tracking_label.text = f"[color=#10B981]{symbol} added. Live tracking will collect observations when market data is available.[/color]"
            self.render_watchlist_symbols()
            self.start_watchlist_tracking()
        except Exception as exc:
            self.watchlist_tracking_label.text = "[color=#F87171]" + escape_markup(friendly_error(exc)) + "[/color]"

    def render_watchlist_symbols(self):
        if not hasattr(self, "watchlist_symbols_list"): return
        self.watchlist_symbols_list.clear_widgets()
        uid = str(self.firebase.uid)
        for symbol in watchlist_get_symbols(uid):
            row = BoxLayout(orientation="horizontal", spacing=dp(6), size_hint_y=None, height=dp(34))
            row.add_widget(LeftLabel(text="[b]" + escape_markup(symbol) + "[/b]", size_hint_x=0.7))
            row.add_widget(self.button("REMOVE", lambda sym=symbol: self.remove_watchlist_symbol(sym), "#7F1D1D", small=True))
            self.watchlist_symbols_list.add_widget(row)
        stats = watchlist_observation_stats(uid)
        self.watchlist_tracking_label.text = (f"Tracking {stats['symbols']} custom stocks · {stats['observations']} observations · "
            f"{stats['labelled']} outcome-labelled ML rows. Poll interval: 60 sec during market hours.")

    def remove_watchlist_symbol(self, symbol):
        watchlist_remove_symbol(str(self.firebase.uid), symbol)
        self.render_watchlist_symbols()

    def start_watchlist_tracking(self):
        if self.watchlist_tracking_event is None:
            self.watchlist_tracking_event = Clock.schedule_interval(
                lambda *_: self.watchlist_tracking_tick(), 60)
        if getattr(self, "watchlist_replay_event", None) is None:
            self.watchlist_replay_event = Clock.schedule_interval(
                lambda *_: self.start_watchlist_historical_replay(), 300)
        # Live CMP polling is market-hours-only; historical 1m replay runs
        # independently every five minutes, including after market close/restart.
        Clock.schedule_once(lambda *_: self.watchlist_tracking_tick(), 0.2)
        Clock.schedule_once(lambda *_: self.start_watchlist_historical_replay(), 1.0)
        Clock.schedule_once(lambda *_: self.refresh_header_active_count(), 1.2)

    def refresh_header_active_count(self):
        badge = getattr(self, "header_badge", None)
        if badge is None:
            return
        try:
            active_count = len(self._active_watchlist_rows())
        except Exception:
            active_count = sum(
                1 for sig in (getattr(self, "signals", []) or [])
                if isinstance(sig, dict) and not lifecycle_finalized(sig)
                and str(sig.get("status", "ACTIVE") or "ACTIVE").upper()
                    not in {"CANCELLED", "REJECTED", "EXPIRED", "ARCHIVED", "DELETED", "AUDIT_PENDING"}
            )
        badge.update(f"{active_count} ACTIVE", THEME["blue_dark"])

    def watchlist_tracking_tick(self):
        if not getattr(self, "firebase", None) or not self.firebase.is_authenticated:
            self._watchlist_tracking_last_error = "SIGN-IN REQUIRED"
            return
        if self.watchlist_tracking_busy:
            return
        if not in_market_hours():
            self._watchlist_tracking_last_error = "MARKET CLOSED — LIVE LTP POLLING PAUSED"
            Clock.schedule_once(lambda *_: self.update_watchlist_tracking_status(
                watchlist_observation_stats(str(self.firebase.uid))), 0)
            return
        if not hasattr(self, "_watchlist_ltp_cache") or not isinstance(self._watchlist_ltp_cache, dict):
            self._watchlist_ltp_cache = {}
        uid = str(self.firebase.uid)
        custom = watchlist_get_symbols(uid)
        active = [x for x in (self.signals or []) if isinstance(x, dict) and not lifecycle_finalized(x)]
        active_symbols = [str(x.get("stock") or x.get("symbol") or "").upper().strip()
                          for x in active if str(x.get("stock") or x.get("symbol") or "").strip()]
        symbols = list(dict.fromkeys([str(x).upper().strip() for x in custom if str(x).strip()] + active_symbols))[:100]
        if not symbols:
            self._watchlist_tracking_last_error = "NO TRACKABLE SYMBOLS — ADD A STOCK OR CREATE A SIGNAL"
            Clock.schedule_once(lambda *_: self.update_watchlist_tracking_status(
                watchlist_observation_stats(uid)), 0)
            return
        try:
            token = self.get_upstox_token()
            if not token:
                raise RuntimeError("UPSTOX TOKEN MISSING — OPEN MORE / UPSTOX AND SAVE A VALID TOKEN")
        except Exception as exc:
            self._watchlist_tracking_last_error = str(exc)
            Clock.schedule_once(lambda *_: self.update_watchlist_tracking_status(
                watchlist_observation_stats(uid)), 0)
            return
        self.watchlist_tracking_busy = True
        self._watchlist_tracking_last_poll = now_ist().isoformat(timespec="seconds")
        def worker():
            succeeded = 0
            failed = 0
            errors = []
            try:
                client = UpstoxClient(token)
                for symbol in symbols:
                    try:
                        details = client.resolve_instrument_details(symbol)

                        # The 1-minute candle close is the primary watchlist CMP.
                        # Do not let a failed/stale LTP endpoint prevent the candle
                        # feed from updating the visible quote and lifecycle observer.
                        ml_features = {}
                        five_min = []
                        one_min = []
                        ltp = None
                        quote_source = ""
                        quote_market_dt = None
                        ltp_api_error = ""
                        candle_feed_error = ""
                        try:
                            one_min = client.fetch_1min_candles(details["instrument_key"])
                            # Upstox timestamps identify the START of each 1-minute
                            # candle. A candle is eligible for CMP only after its
                            # full minute has elapsed; its market event timestamp is
                            # therefore candle_start + 1 minute.
                            now_market = now_ist()
                            completed_1m = []
                            for candle in (one_min or []):
                                try:
                                    candle_dt = candle.get("dt")
                                    if not isinstance(candle_dt, datetime):
                                        candle_dt = parse_iso_timestamp(candle.get("timestamp", ""))
                                    candle_dt = (
                                        candle_dt.replace(tzinfo=IST) if candle_dt.tzinfo is None
                                        else candle_dt.astimezone(IST)
                                    )
                                    candle_close_dt = candle_dt + timedelta(minutes=1)
                                    candle_close = safe_float(candle.get("close"), None)
                                    if (candle_close is not None and candle_close > 0
                                            and candle_close_dt <= now_market):
                                        completed_1m.append((candle_close_dt, candle, candle_close))
                                except Exception:
                                    continue

                            if completed_1m:
                                quote_market_dt, latest_1m, candle_close = max(
                                    completed_1m, key=lambda item: item[0])
                                quote_age_seconds = (now_market - quote_market_dt).total_seconds()
                                # A completed bar older than 150 seconds is not
                                # considered a live quote. Do not relabel it as now.
                                if 0 <= quote_age_seconds <= 150:
                                    ltp = candle_close
                                    quote_source = "UPSTOX_1M_CANDLE_CLOSE"
                            five_min = aggregate_1m_candles(one_min, 5)
                        except Exception as candle_exc:
                            candle_feed_error = str(candle_exc)
                            write_crash_log("WATCHLIST 1M PRICE FEED " + symbol, candle_exc)

                        # Deliberately no LTP API substitution here: the requested
                        # tracker is candle-timestamp-driven. If no fresh completed
                        # 1m bar exists, show the last stored CMP as stale instead
                        # of presenting a different feed as a 1-minute update.

                        if ltp is None or not isinstance(quote_market_dt, datetime):
                            failed += 1
                            if len(errors) < 4:
                                errors.append(
                                    f"{symbol}: no fresh completed 1-minute candle"
                                    + (f" ({candle_feed_error})" if candle_feed_error else "")
                                )
                            continue

                        succeeded += 1
                        quote_received_at = _time.time()
                        quote_market_epoch = quote_market_dt.timestamp()
                        previous_quote = self._watchlist_ltp_cache.get(symbol, {})
                        previous_market_epoch = safe_float(
                            previous_quote.get("market_timestamp_epoch"), 0.0
                        ) if isinstance(previous_quote, dict) else 0.0
                        # Only advance the live cache when the market candle
                        # timestamp advances. Re-polling the same candle must
                        # not pretend that a new minute arrived.
                        if quote_market_epoch > previous_market_epoch or previous_market_epoch <= 0:
                            self._watchlist_ltp_cache[symbol] = {
                                "ltp": float(ltp),
                                "received_at": quote_received_at,
                                "market_timestamp_epoch": quote_market_epoch,
                                "market_timestamp": quote_market_dt.isoformat(timespec="seconds"),
                                "source": quote_source,
                                "instrument_key": details.get("instrument_key", "")
                            }

                        # Derive indicators from the same 1-minute feed when present.
                        try:
                            if not five_min and one_min:
                                five_min = aggregate_1m_candles(one_min, 5)
                            if five_min:
                                pseudo = {"stock": symbol, "direction": "LONG", "entry": ltp,
                                          "sl": ltp * 0.99, "t1": ltp * 1.01, "t2": ltp * 1.02}
                                feature_snapshot = features_from_5m_candles(pseudo, five_min)
                                ml_features = feature_snapshot.get("ml_features", {}) if isinstance(feature_snapshot, dict) else {}
                            self._watchlist_candle_cache[symbol] = (_time.time(), ml_features, five_min, one_min)
                        except Exception as feature_exc:
                            write_crash_log("WATCHLIST CANDLE FEATURES " + symbol, feature_exc)
                            cached = self._watchlist_candle_cache.get(symbol)
                            if cached and isinstance(cached[1], dict):
                                ml_features = cached[1]
                                five_min = cached[2] if len(cached) > 2 and isinstance(cached[2], list) else []
                                one_min = cached[3] if len(cached) > 3 and isinstance(cached[3], list) else []
                        linked = [x for x in active if str(x.get("stock") or x.get("symbol") or "").upper() == symbol]
                        if linked:
                            # Historical candles are fetched for EACH signal's own date.
                            # Current-session intraday candles alone cannot audit older signals.
                            replay_cache = {}
                            for sig in linked:
                                try:
                                    signal_day = parse_signal_datetime(sig).date()
                                    replay_key = (symbol, signal_day.isoformat())
                                    if replay_key not in replay_cache:
                                        if signal_day == now_ist().date():
                                            history_1m = list(one_min or [])
                                            if not history_1m:
                                                history_1m = client.fetch_1min_candles(details["instrument_key"])
                                        else:
                                            client.fetch_historical_1min_candles(
                                                details["instrument_key"], signal_day.isoformat())
                                            history_1m = list(getattr(client, "last_1m_candles", []) or [])
                                        replay_cache[replay_key] = history_1m
                                    signal_history = replay_cache[replay_key]
                                    replay_state = watchlist_apply_candle_history(sig, signal_history)
                                    sig["watchlist_replay_data_status"] = (
                                        "HISTORICAL_CANDLES_REPLAYED" if replay_state.get("updated")
                                        else "HISTORICAL_CANDLES_PENDING: " + str(replay_state.get("reason", "No evidence")))
                                except Exception as replay_exc:
                                    replay_state = {"updated": False, "reason": str(replay_exc)}
                                    sig["watchlist_replay_data_status"] = "HISTORICAL_DATA_ERROR: " + str(replay_exc)
                                    write_crash_log("WATCHLIST CANDLE REPLAY " + symbol, replay_exc)
                                live_state = watchlist_apply_live_ltp(
                                    sig, ltp, observed_at=quote_market_dt.isoformat(timespec="seconds"))
                                sig["watchlist_live_1m_close"] = float(ltp)
                                sig["watchlist_live_1m_candle_at"] = quote_market_dt.isoformat(timespec="seconds")
                                sig["watchlist_live_1m_received_at"] = now_ist().isoformat(timespec="seconds")
                                sig["watchlist_live_quote_source"] = "UPSTOX_1M_CANDLE_CLOSE"
                                if replay_state.get("updated") and replay_state.get("events"):
                                    live_state.setdefault("events", [])
                                    live_state["events"] = list(replay_state["events"]) + list(live_state.get("events", []))
                                if live_state.get("updated"):
                                    ml_features_for_signal = dict(ml_features or {})
                                    ml_features_for_signal.update({
                                        "watchlist_events_this_poll": live_state.get("events", []),
                                        "entry_triggered": live_state.get("entry_triggered"),
                                        "t1_hit": live_state.get("t1_hit"),
                                        "t2_hit": live_state.get("t2_hit"),
                                        "sl_hit": live_state.get("sl_hit"),
                                        "live_ltp_candidates": {
                                            "entry": live_state.get("entry_candidate", False),
                                            "t1": live_state.get("t1_candidate", False),
                                            "t2": live_state.get("t2_candidate", False),
                                            "sl": live_state.get("sl_candidate", False),
                                        },
                                        "tick_exact": False,
                                    })
                                else:
                                    ml_features_for_signal = ml_features
                                watchlist_record_observation(uid, symbol, ltp, sig, ml_features_for_signal)
                                sid = sig.get("signal_id") or sig.get("id")
                                if not bool(self.settings.get("upstox_shadow_mode", False)):
                                    wallet_auto_execute_signal(sig, ltp, uid)
                                wallet_mark_price(sid, ltp, uid)
                        else:
                            watchlist_record_observation(uid, symbol, ltp, None, ml_features)
                    except Exception as exc:
                        failed += 1
                        if len(errors) < 4:
                            errors.append(f"{symbol}: {str(exc)[:140]}")
                        write_crash_log("WATCHLIST TRACK " + symbol, exc)
                self._watchlist_tracking_last_success = succeeded
                self._watchlist_tracking_last_error = (
                    "; ".join(errors) if errors else
                    ("NO LIVE QUOTES RETURNED BY UPSTOX" if succeeded == 0 else "")
                )
                stats = watchlist_observation_stats(uid)
                Clock.schedule_once(lambda *_: Storage.save_signals(self.signals), 0)
                Clock.schedule_once(lambda *_: self.update_watchlist_tracking_status(stats), 0)
                # Live LTP cache is updated on the worker thread; redraw all
                # Dashboard watchlist cards on the Kivy UI thread after each poll.
                Clock.schedule_once(
                    lambda *_: self.refresh_dashboard_watchlist_summary()
                    if hasattr(self, "dashboard_watchlist_summary") else None, 0)
                Clock.schedule_once(
                    lambda *_: self.refresh_active_watchlist()
                    if getattr(self, "sm", None) and self.sm.current == "active_watchlist" else None, 0)
                Clock.schedule_once(lambda *_: self.wallet_render() if self.sm.current == "wallet" else None, 0)
            except Exception as exc:
                self._watchlist_tracking_last_error = str(exc)[:240]
                write_crash_log("WATCHLIST TRACK WORKER", exc)
                Clock.schedule_once(lambda *_: self.update_watchlist_tracking_status(
                    watchlist_observation_stats(uid)), 0)
            finally:
                self.watchlist_tracking_busy = False
        threading.Thread(target=worker, daemon=True).start()

    def update_watchlist_tracking_status(self, stats):
        if hasattr(self, "watchlist_tracking_label") and self.watchlist_tracking_label:
            learn = lifecycle_learning_stats()
            active_count = sum(1 for sig in (self.signals or [])
                               if isinstance(sig, dict) and not lifecycle_finalized(sig))
            if self._watchlist_tracking_last_error:
                poll_state = "[color=#F59E0B]TRACKING ISSUE: " + escape_markup(self._watchlist_tracking_last_error) + "[/color]"
            elif self._watchlist_tracking_last_success:
                poll_state = "[color=#10B981]LIVE POLL OK: " + str(self._watchlist_tracking_last_success) + " symbols[/color]"
            else:
                poll_state = "[color=#F59E0B]WAITING FOR FIRST SUCCESSFUL LIVE POLL[/color]"
            self.watchlist_tracking_label.text = (
                poll_state + f"\\nActive signal symbols: {active_count} · Custom symbols: {stats['symbols']} · "
                f"Last poll: {escape_markup(str(self._watchlist_tracking_last_poll or '—'))}\\n"
                f"{stats['observations']} market observations · {stats['labelled']} outcome-labelled observation rows\\n"
                f"[b]LEARNING LEDGER[/b] {learn['signals']} signals · {learn['observations']} snapshots · "
                f"{learn['labelled']} audited labels · {learn['pending']} pending · {learn['ambiguous']} ambiguous\\n"
                f"Entry {learn['entry']} · T1 {learn['t1']} · T2 {learn['t2']} · SL {learn['sl']}\\n"
                f"[color=#94A3B8]Only eligible, decisive audited samples enter supervised model training.[/color]")

    def start_watchlist_historical_replay(self):
        """Replay signal-date candles independently of live LTP and market-hour polling."""
        if getattr(self, "watchlist_replay_busy", False):
            return
        if not getattr(self, "firebase", None) or not self.firebase.is_authenticated:
            return
        active = [x for x in (self.signals or [])
                  if isinstance(x, dict) and not lifecycle_finalized(x)]
        now_epoch = _time.time()
        pending = []
        for item in active:
            status = str(item.get("watchlist_replay_data_status", ""))
            try:
                is_today = parse_signal_datetime(item).date() == now_ist().date()
            except Exception:
                is_today = False
            last_attempt = safe_float(item.get("watchlist_replay_last_attempt_epoch"), 0.0) or 0.0
            retryable_status = status.startswith((
                "REPLAY_PENDING", "HISTORICAL_DATA_ERROR", "WAITING_FOR_UPSTOX_TOKEN"))
            chronology_review = str(item.get("watchlist_chronology_status") or "").upper() == "REVIEW_REQUIRED"
            missing_evidence = not item.get("watchlist_replay_evidence_count")
            # First attempt runs immediately. Missing evidence, chronology review,
            # failed replay and today's new candles are retried at a five-minute
            # cadence; all retry paths share the same throttle.
            retry_needed = (
                (not item.get("watchlist_candle_replay_at") and last_attempt <= 0)
                or ((retryable_status or is_today or chronology_review or missing_evidence)
                    and now_epoch - last_attempt >= 300)
            )
            if retry_needed:
                item["watchlist_replay_last_attempt_epoch"] = now_epoch
                pending.append(item)
        if not pending:
            return
        try:
            token = self.get_upstox_token()
        except Exception as token_exc:
            token = None
            token_error = str(token_exc)
        else:
            token_error = ""
        if not token:
            for sig in pending:
                sig["watchlist_replay_data_status"] = (
                    "WAITING_FOR_UPSTOX_TOKEN" + (": " + token_error if token_error else ""))
            try:
                Storage.save_signals(self.signals)
            except Exception as save_exc:
                write_crash_log("WATCHLIST REPLAY TOKEN STATUS SAVE", save_exc)
            return
        self.watchlist_replay_busy = True

        def worker():
            cache = {}
            changed = False
            try:
                client = UpstoxClient(token)
                for sig in pending:
                    symbol = str(sig.get("stock") or sig.get("symbol") or "").upper().strip()
                    if not symbol:
                        continue
                    try:
                        signal_day = parse_signal_datetime(sig).date()
                        key = (symbol, signal_day.isoformat())
                        if key not in cache:
                            details = client.resolve_instrument_details(symbol)
                            if signal_day == now_ist().date():
                                candles_1m = client.fetch_1min_candles(details["instrument_key"])
                            else:
                                candles_1m = client.fetch_historical_1min_candles(
                                    details["instrument_key"], signal_day.isoformat())
                            cache[key] = list(candles_1m or [])
                        evidence = cache[key]
                        replay = watchlist_apply_candle_history(sig, evidence)
                        previous_status = str(sig.get("watchlist_replay_data_status") or "")
                        if replay.get("updated"):
                            if replay.get("ambiguous"):
                                sig["watchlist_replay_data_status"] = "REPLAY_COMPLETE_AMBIGUOUS"
                            elif replay.get("t2_hit") or replay.get("t1_hit") or replay.get("sl_hit"):
                                sig["watchlist_replay_data_status"] = "REPLAY_COMPLETE_OUTCOME_VERIFIED"
                            elif replay.get("entry_triggered"):
                                sig["watchlist_replay_data_status"] = "REPLAY_COMPLETE_ENTRY_ONLY"
                            else:
                                sig["watchlist_replay_data_status"] = "REPLAY_COMPLETE_NO_ENTRY"
                            sig["watchlist_replay_result_signal_id"] = replay.get("signal_id", "")
                            sig["watchlist_replay_post_entry_evidence_count"] = replay.get("post_entry_evidence_count", 0)
                            sig["watchlist_replay_result_verdict"] = replay.get("verdict", "")
                            sig["watchlist_replay_result_ambiguity_reason"] = replay.get("ambiguity_reason", "")
                            sig["watchlist_replay_source"] = "UPSTOX_V3_COMPLETED_1M_OHLC"
                            sig["watchlist_replay_candle_count"] = len(evidence)
                            sig["watchlist_replay_last_processed_at"] = now_ist().isoformat(timespec="seconds")
                            # Save successful replay state even when no new milestone
                            # was created during this pass.
                            changed = True
                        else:
                            sig["watchlist_replay_data_status"] = (
                                "REPLAY_PENDING: " + str(replay.get("reason", "No completed candles")))
                        if str(sig.get("watchlist_replay_data_status") or "") != previous_status:
                            changed = True
                    except Exception as exc:
                        sig["watchlist_replay_data_status"] = "HISTORICAL_DATA_ERROR: " + str(exc)
                        changed = True
                        write_crash_log("WATCHLIST HISTORICAL REPLAY " + symbol, exc)
                if changed or any(
                    sig.get("watchlist_t1_hit_at") or sig.get("watchlist_t2_hit_at") or sig.get("watchlist_sl_hit_at")
                    for sig in pending
                ):
                    Clock.schedule_once(lambda *_: Storage.save_signals(self.signals), 0)
                Clock.schedule_once(
                    lambda *_: self.refresh_dashboard_watchlist_summary()
                    if hasattr(self, "dashboard_watchlist_summary") else None, 0)
                Clock.schedule_once(
                    lambda *_: self.refresh_active_watchlist()
                    if getattr(self, "sm", None) and self.sm.current == "active_watchlist" else None, 0)
            finally:
                self.watchlist_replay_busy = False
                Clock.schedule_once(lambda *_: self.refresh_header_active_count(), 0)

        threading.Thread(target=worker, daemon=True).start()

    def refresh_dashboard_date_signals(self):
        """Show all signals for the selected signal-date, combining live store and journal."""
        listing = getattr(self, "dashboard_date_signal_list", None)
        summary = getattr(self, "dashboard_date_summary", None)
        date_input = getattr(self, "dashboard_history_date", None)
        if listing is None or summary is None or date_input is None:
            return
        selected_date = str(date_input.text or "").strip()
        try:
            datetime.strptime(selected_date, "%Y-%m-%d")
        except ValueError:
            summary.text = "[color=#F59E0B]Invalid date. Use YYYY-MM-DD.[/color]"
            listing.clear_widgets()
            return

        # Keep the latest descriptive signal from the active signal store, then
        # enrich it with the journal's strongest audited lifecycle outcome.
        records = {}
        for raw in (getattr(self, "signals", []) or []):
            if not isinstance(raw, dict):
                continue
            sig = dict(raw)
            try:
                day = parse_signal_datetime(sig).strftime("%Y-%m-%d")
            except Exception:
                day = str(sig.get("signal_date") or "")[:10]
            if day == selected_date:
                key = str(sig.get("signal_id") or (
                    str(sig.get("stock") or sig.get("symbol") or "") + "|" +
                    str(sig.get("signal_date") or "") + "|" + str(sig.get("signal_time") or "") +
                    "|" + str(sig.get("direction") or "")))
                records[key] = sig

        journal_count = 0
        if JOURNAL_FILE.exists():
            journal_rows, journal_error = _journal_signal_records(JOURNAL_FILE)
            if journal_error:
                summary.text = "[color=#F59E0B]Journal read warning: " + escape_markup(journal_error) + "[/color]"
            for row in journal_rows:
                day = str(row.get("signal_date") or "")[:10]
                if day != selected_date:
                    continue
                journal_count += 1
                key = str(row.get("signal_id") or (
                    str(row.get("stock") or row.get("symbol") or "") + "|" +
                    str(row.get("signal_date") or "") + "|" + str(row.get("signal_time") or "") +
                    "|" + str(row.get("direction") or "")))
                merged = dict(records.get(key, {}))
                # Journal rows are append-only audit snapshots and can contain
                # stale false flags. Never let those false values erase a
                # confirmed event already present in the canonical signal store.
                for flag in ("entry_triggered", "t1_hit", "t2_hit", "sl_hit"):
                    existing_true = (
                        _journal_truth(merged.get(flag))
                        or _journal_truth(merged.get("watchlist_" + flag))
                    )
                    incoming_true = _journal_truth(row.get(flag))
                    if existing_true or incoming_true:
                        merged[flag] = True
                    elif flag not in merged and flag in row:
                        merged[flag] = _journal_truth(row.get(flag))
                for k, v in row.items():
                    if k in ("entry_triggered", "t1_hit", "t2_hit", "sl_hit"):
                        continue
                    if v not in (None, ""):
                        merged[k] = v
                records[key] = merged

        # Enrich each date row from the durable lifecycle learning/audit ledger.
        # This is keyed by immutable signal_id; no symbol-only cross-signal merge.
        try:
            ledger_by_id = lifecycle_learning_rows_by_signal_id()
        except Exception as ledger_exc:
            ledger_by_id = {}
            write_crash_log("DATE HISTORY LIFECYCLE LEDGER READ", ledger_exc)
        for key, sig in list(records.items()):
            sid = str(sig.get("signal_id") or "").strip()
            ledger_row = ledger_by_id.get(sid) if sid else None
            if isinstance(ledger_row, dict):
                # Apply audited lifecycle events to the canonical in-memory signal
                # using the same guarded mapper as the rest of the application.
                lifecycle_apply_audited_ledger(sig, ledger_row)
                for source_key, target_key in (
                    ("entry_triggered", "watchlist_entry_triggered"),
                    ("entry_triggered_at", "entry_triggered_at"),
                    ("entry_fill_price", "watchlist_entry_fill_price"),
                    ("t1_hit", "watchlist_t1_hit"),
                    ("t1_hit_at", "watchlist_t1_hit_at"),
                    ("t2_hit", "watchlist_t2_hit"),
                    ("t2_hit_at", "watchlist_t2_hit_at"),
                    ("sl_hit", "watchlist_sl_hit"),
                    ("sl_hit_at", "watchlist_sl_hit_at"),
                ):
                    value = ledger_row.get(source_key)
                    if value not in (None, ""):
                        if source_key in ("entry_triggered", "t1_hit", "t2_hit", "sl_hit"):
                            sig[target_key] = (
                                _journal_truth(sig.get(target_key)) or _journal_truth(value))
                        elif sig.get(target_key) in (None, ""):
                            sig[target_key] = value

        rows = list(records.values())
        rows.sort(key=lambda x: (str(x.get("signal_time") or ""), str(x.get("stock") or x.get("symbol") or "")))
        listing.clear_widgets()
        total = len(rows)
        entry_count = t1_count = t2_count = sl_count = closed_count = 0

        def clock(*values):
            raw = next((v for v in values if v not in (None, "")), None)
            if not raw:
                return "—"
            try:
                return parse_iso_timestamp(raw).strftime("%H:%M:%S")
            except Exception:
                text = str(raw).strip()
                return text[-8:] if len(text) >= 8 else text

        for sig in rows:
            symbol = str(sig.get("stock") or sig.get("symbol") or "UNKNOWN")
            direction = str(sig.get("direction") or "LONG").upper()
            entry = safe_float(sig.get("watchlist_entry_fill_price"), None)
            if entry is None:
                entry = safe_float(sig.get("fill_price"), None)
            if entry is None:
                entry = safe_float(sig.get("entry"), None)
            # Canonical lifecycle flags are monotonic: once any trusted source
            # records a confirmed event, a stale journal "false" cannot undo it.
            t1_hit = (_journal_truth(sig.get("watchlist_t1_hit"))
                      or _journal_truth(sig.get("t1_hit")))
            t2_hit = (_journal_truth(sig.get("watchlist_t2_hit"))
                      or _journal_truth(sig.get("t2_hit")))
            sl_hit = (_journal_truth(sig.get("watchlist_sl_hit"))
                      or _journal_truth(sig.get("sl_hit")))
            entry_hit = (_journal_truth(sig.get("watchlist_entry_triggered"))
                         or _journal_truth(sig.get("entry_triggered"))
                         or _journal_truth(sig.get("entry_triggered_at"))
                         or _journal_truth(sig.get("entry_trigger_time")))
            entry_count += int(entry_hit)
            t1_count += int(t1_hit); t2_count += int(t2_hit); sl_count += int(sl_hit)
            state = str(sig.get("_outcome_state") or sig.get("status") or sig.get("lifecycle_status") or "PENDING").upper()
            if t2_hit: state = "T2 HIT"
            elif sl_hit: state = "SL HIT"
            elif t1_hit: state = "T1 HIT"
            elif entry_hit: state = "ENTRY CONFIRMED"
            elif state in ("", "NONE"): state = "PENDING"
            if state in ("RESOLVED", "T1 HIT", "T2 HIT", "SL HIT", "CLOSED", "WIN", "LOSS"):
                closed_count += 1
            pnl = safe_float(sig.get("profit_loss_per_share"), None)
            if pnl is None:
                pnl = safe_float(sig.get("pnl_per_share"), None)
            if pnl is None and sig.get("_outcome_r") not in (None, ""):
                risk = abs(safe_float(sig.get("entry"), 0.0) - safe_float(sig.get("sl"), 0.0))
                if risk > 0:
                    pnl = safe_float(sig.get("_outcome_r"), 0.0) * risk
            pnl_text = "—" if pnl is None else f"{pnl:+.2f}"
            card = RoundedPanel(
                orientation="vertical", spacing=dp(3), padding=dp(7),
                size_hint_y=None, bg="#111827", border="#263244")
            card.bind(minimum_height=card.setter("height"))
            card.add_widget(LeftLabel(
                text=f"[b][color=#E5E7EB]{escape_markup(symbol)}[/color][/b]  "
                     f"[color=#60A5FA]{escape_markup(direction)}[/color]  "
                     f"[color=#10B981]{escape_markup(state)}[/color]",
                size_hint_y=None, height=dp(22)))
            card.add_widget(LeftLabel(
                text=f"Signal {str(sig.get('signal_time') or '')[-8:] or '—'} · Entry {entry if entry is not None else '—'} · "
                     f"Entry time {clock(sig.get('watchlist_entry_triggered_at'), sig.get('entry_triggered_at'), sig.get('watchlist_entry_trigger_time'), sig.get('entry_trigger_time'))} · "
                     f"T1 {clock(sig.get('watchlist_t1_hit_at'), sig.get('t1_hit_at'), sig.get('watchlist_t1_hit_time'), sig.get('t1_hit_time'))} · "
                     f"T2 {clock(sig.get('watchlist_t2_hit_at'), sig.get('t2_hit_at'), sig.get('watchlist_t2_hit_time'), sig.get('t2_hit_time'))} · "
                     f"SL {clock(sig.get('watchlist_sl_hit_at'), sig.get('sl_hit_at'), sig.get('watchlist_sl_hit_time'), sig.get('sl_hit_time'))}",
                size_hint_y=None, height=dp(34), valign="top"))
            card.add_widget(LeftLabel(
                text=f"T1 {'HIT' if t1_hit else 'PENDING'} · T2 {'HIT' if t2_hit else 'PENDING'} · "
                     f"SL {'HIT' if sl_hit else 'PENDING'} · P/L per share: {pnl_text}",
                size_hint_y=None, height=dp(22)))
            listing.add_widget(card)

        summary.text = (
            f"[b]{selected_date}[/b] · {total} signals · Entry confirmed {entry_count} · "
            f"T1 {t1_count} · T2 {t2_count} · SL {sl_count} · Closed {closed_count}\n"
            f"[color=#94A3B8]Sources: signal store + audited journal ({journal_count} journal records).[/color]")
        if not rows:
            listing.add_widget(LeftLabel(
                text="[color=#94A3B8]No signals recorded for this date in the local signal store or journal.[/color]",
                size_hint_y=None, height=dp(52), valign="middle"))

    def refresh_dashboard_watchlist_summary(self):
        """Render every active lifecycle, including ENTRY WAITING and ENTRY CONFIRMED."""
        if not hasattr(self, "dashboard_watchlist_summary"):
            return
        try:
            self.start_watchlist_historical_replay()
            rows = self._active_watchlist_rows()
            self.refresh_header_active_count()
            triggered = [x for x in rows if x.get("triggered")]
            t1 = sum(1 for x in triggered if x["signal"].get("watchlist_t1_hit"))
            t2 = sum(1 for x in triggered if x["signal"].get("watchlist_t2_hit"))
            sl = sum(1 for x in triggered if x["signal"].get("watchlist_sl_hit"))
            ambiguous = sum(1 for x in triggered if
                            str(x["signal"].get("watchlist_chronology_status") or "").upper()
                            == "AMBIGUOUS_SEQUENCE")
            waiting = max(0, len(rows) - len(triggered))
            self.dashboard_watchlist_summary.text = (
                f"[b]{len(rows)}[/b] ACTIVE  ·  [color=#22C55E]{len(triggered)} ENTRY CONFIRMED[/color]  ·  "
                f"[color=#FBBF24]{waiting} WAITING ENTRY[/color]\n"
                f"[color=#22C55E]T1 HIT {t1}[/color]  ·  [color=#22C55E]T2 HIT {t2}[/color]  ·  "
                f"[color=#F59E0B]SL HIT {sl}[/color]  ·  [color=#FBBF24]AMBIGUOUS {ambiguous}[/color]")
            listing = getattr(self, "dashboard_watchlist_list", None)
            if listing is None:
                return
            listing.clear_widgets()

            def price(value):
                number = safe_float(value, None)
                return f"{number:.2f}" if number is not None else "—"

            shown = rows[:100]
            if not shown:
                listing.add_widget(LeftLabel(
                    text="[color=#94A3B8]No Active Watchlist signals. Run a scan from the Signals tab to generate validated signals.[/color]",
                    size_hint_y=None, height=dp(76), valign="middle"))
                return

            for rank, item in enumerate(shown, 1):
                sig = item["signal"]
                symbol = escape_markup(str(sig.get("stock") or sig.get("symbol") or "UNKNOWN"))
                direction = str(sig.get("direction") or "LONG").upper()
                direction = "SHORT" if direction in ("SHORT", "SELL") else "LONG"
                entry = safe_float(sig.get("entry"), None)  # immutable planned signal entry
                fill = safe_float(item.get("fill_price"), None)
                confirmed = bool(item.get("triggered"))
                entry_status = "[color=#22C55E]ENTRY CONFIRMED[/color]" if confirmed else "[color=#FBBF24]WAITING ENTRY[/color]"
                milestone = []
                replay_ambiguous = bool(sig.get("watchlist_replay_ambiguous"))
                for key, label in (("t1", "T1"), ("t2", "T2"), ("sl", "SL")):
                    hit = bool(sig.get(f"watchlist_{key}_hit"))
                    if hit:
                        milestone.append(f"[color=#22C55E]{label} HIT[/color]")
                    elif replay_ambiguous:
                        milestone.append(f"[color=#F59E0B]{label} REVIEW[/color]")
                    else:
                        milestone.append(f"[color=#94A3B8]{label} PENDING[/color]")
                def lifecycle_clock(*values):
                    value = next((v for v in values if v not in (None, "")), None)
                    if not value:
                        return "—"
                    try:
                        parsed = parse_iso_timestamp(value)
                        return parsed.strftime("%H:%M:%S")
                    except Exception:
                        raw = str(value).strip()
                        return raw[-8:] if len(raw) >= 8 else raw

                def per_share(value):
                    target = safe_float(value, None)
                    if not confirmed or fill is None or target is None:
                        return "N/A"
                    result = (target - fill) if direction == "LONG" else (fill - target)
                    return f"{result:+.2f}"

                live_cmp = safe_float(item.get("display_price"), None)
                quote_age = item.get("live_quote_age")
                quote_source = str(item.get("price_source") or "LAST CMP")
                live_quote = getattr(self, "_watchlist_ltp_cache", {}).get(
                    str(sig.get("stock") or sig.get("symbol") or "").upper(), {})
                candle_stamp = (
                    live_quote.get("market_timestamp") if isinstance(live_quote, dict) else
                    sig.get("watchlist_live_1m_candle_at")
                )
                if quote_source == "LIVE 1M" and quote_age is not None:
                    try:
                        candle_clock = parse_iso_timestamp(candle_stamp).strftime("%H:%M:%S")
                    except Exception:
                        candle_clock = "TIME N/A"
                    cmp_label = f"CMP {price(live_cmp)} · 1M CLOSE {candle_clock}"
                elif live_cmp is not None:
                    replay_status = str(sig.get("watchlist_replay_data_status") or "").upper()
                    replay_count = int(safe_float(sig.get("watchlist_replay_evidence_count"), 0) or 0)
                    replay_last = sig.get("watchlist_replay_last_candle_at")
                    if replay_status.startswith("REPLAY_COMPLETE_AMBIGUOUS"):
                        replay_label = "HISTORY AMBIGUOUS · REVIEW REQUIRED"
                    elif replay_status.startswith("REPLAY_COMPLETE_OUTCOME_VERIFIED"):
                        replay_label = f"OUTCOME VERIFIED · {replay_count} x 1M"
                    elif replay_status.startswith("REPLAY_COMPLETE_ENTRY_ONLY"):
                        replay_label = f"ENTRY VERIFIED · {replay_count} x 1M"
                    elif replay_status.startswith("REPLAY_COMPLETE_NO_ENTRY"):
                        replay_label = f"NO ENTRY · {replay_count} x 1M"
                    elif replay_status.startswith("REPLAY_COMPLETE"):
                        replay_label = f"HISTORY {replay_count} x 1M"
                        if replay_last:
                            try:
                                replay_label += " THROUGH " + parse_iso_timestamp(replay_last).strftime("%H:%M")
                            except Exception:
                                pass
                    elif replay_status.startswith("HISTORICAL_DATA_ERROR"):
                        replay_label = "HISTORY ERROR"
                    elif replay_status.startswith(("REPLAY_PENDING", "WAITING_FOR_UPSTOX_TOKEN")):
                        replay_label = "HISTORY PENDING"
                    else:
                        replay_label = "HISTORY NOT VERIFIED"
                    cmp_label = f"LAST CMP {price(live_cmp)} · LIVE 1M STALE · {replay_label}"
                else:
                    cmp_label = "CMP UNAVAILABLE · WAITING FOR UPSTOX"
                live_pl = per_share(live_cmp) if live_cmp is not None else "N/A"
                unresolved_label = "REVIEW" if replay_ambiguous else "PENDING"
                t1_pl = per_share(sig.get("t1")) if sig.get("watchlist_t1_hit") else unresolved_label
                t2_pl = per_share(sig.get("t2")) if sig.get("watchlist_t2_hit") else unresolved_label
                sl_pl = per_share(sig.get("sl")) if sig.get("watchlist_sl_hit") else unresolved_label
                try:
                    signal_dt_display = parse_signal_datetime(sig).strftime("%Y-%m-%d %H:%M:%S")
                except Exception:
                    signal_dt_display = str(sig.get("signal_date") or "") + " " + str(sig.get("signal_time") or "TIME INVALID")
                time_line = (
                    f"SIGNAL TIME {signal_dt_display}"
                    f"  ·  ENTRY {lifecycle_clock(sig.get('entry_triggered_at'), sig.get('fill_at'))}"
                    f"  ·  T1 {lifecycle_clock(sig.get('watchlist_t1_hit_at'), sig.get('t1_hit_at'))}"
                    f"  ·  T2 {lifecycle_clock(sig.get('watchlist_t2_hit_at'), sig.get('t2_hit_at'))}"
                    f"  ·  SL {lifecycle_clock(sig.get('watchlist_sl_hit_at'), sig.get('sl_hit_at'))}"
                )
                pnl_line = (
                    f"P/L PER SHARE  LIVE {live_pl}  ·  T1 {t1_pl}"
                    f"  ·  T2 {t2_pl}  ·  SL {sl_pl}"
                )
                chronology_status = str(sig.get("watchlist_chronology_status") or "").upper()
                replay_post_entry_count = int(safe_float(
                    sig.get("watchlist_replay_post_entry_evidence_count"), 0) or 0)
                # Content-driven height prevents lifecycle timestamps/P&L/audit rows
                # from being clipped on compact Android screens.
                card_height = dp(
                    22 * 5 + 44 + 24
                    + (20 if sig.get("watchlist_audit_outcome_label") else 0)
                    + (20 if chronology_status in ("REVIEW_REQUIRED", "AMBIGUOUS_SEQUENCE") else 0)
                    + 42
                )
                card = RoundedPanel(
                    orientation="vertical", spacing=dp(3), padding=dp(8),
                    size_hint_y=None, height=card_height, bg="#0B0E14", border="#263244")
                card.add_widget(LeftLabel(
                    text=f"[b]#{rank}  {symbol} · {direction}[/b]",
                    size_hint_y=None, height=dp(22)))
                card.add_widget(LeftLabel(
                    text=f"SIGNAL ENTRY {price(entry)}  ·  FILL {price(fill)}  ·  {entry_status}",
                    size_hint_y=None, height=dp(22)))
                card.add_widget(LeftLabel(
                    text=f"{escape_markup(cmp_label)}  ·  T1 {price(sig.get('t1'))}  ·  T2 {price(sig.get('t2'))}  ·  SL {price(sig.get('sl'))}",
                    size_hint_y=None, height=dp(22)))
                card.add_widget(LeftLabel(
                    text="  ·  ".join(milestone), size_hint_y=None, height=dp(22)))
                card.add_widget(LeftLabel(
                    text=f"[color=#94A3B8]{escape_markup(time_line)}[/color]",
                    size_hint_y=None, height=dp(44)))
                card.add_widget(LeftLabel(
                    text=f"[color=#E5E7EB]{escape_markup(pnl_line)}[/color]",
                    size_hint_y=None, height=dp(22)))
                if chronology_status == "REVIEW_REQUIRED":
                    card.add_widget(LeftLabel(
                        text="[color=#F59E0B][b]CHRONOLOGY WARNING · PRE-ENTRY MILESTONE REJECTED · REVIEW AUDIT[/b][/color]",
                        size_hint_y=None, height=dp(20)))
                elif chronology_status == "AMBIGUOUS_SEQUENCE":
                    reason = escape_markup(str(sig.get("watchlist_replay_ambiguity_reason") or
                                               "Target/stop ordering cannot be established inside one 1-minute candle"))
                    card.add_widget(LeftLabel(
                        text=f"[color=#F59E0B][b]AMBIGUOUS 1M SEQUENCE · {reason} · {replay_post_entry_count} POST-ENTRY CANDLES[/b][/color]",
                        size_hint_y=None, height=dp(20)))
                audited_label = str(sig.get("watchlist_audit_outcome_label") or "").strip()
                if audited_label:
                    card.add_widget(LeftLabel(
                        text=f"[color=#38BDF8]AUDITED OUTCOME: {escape_markup(audited_label)}[/color]",
                        size_hint_y=None, height=dp(20)))
                listing.add_widget(card)

            if len(rows) > len(shown):
                listing.add_widget(LeftLabel(
                    text=f"[color=#94A3B8]Showing {len(shown)} of {len(rows)} active signals. Open Full Watchlist for all.[/color]",
                    size_hint_y=None, height=dp(30)))
        except Exception as exc:
            self.dashboard_watchlist_summary.text = (
                "[color=#F59E0B]Watchlist lifecycle unavailable. See crash log.[/color]")
            write_crash_log("DASHBOARD WATCHLIST SUMMARY", exc)

    def refresh_active_watchlist(self):
        if not hasattr(self, "active_watchlist_list"):
            return
        self.start_watchlist_historical_replay()
        self.active_watchlist_list.clear_widgets()
        rows = self._active_watchlist_rows()
        if hasattr(self, "watchlist_symbols_list"):
            self.render_watchlist_symbols()
        triggered_rows = [x for x in rows if x["triggered"] or
                          x["signal"].get("watchlist_entry_triggered")]
        triggered_count = len(triggered_rows)
        ranked_count = sum(1 for x in rows if x["rankable"])
        t1_count = sum(1 for x in triggered_rows if x["signal"].get("watchlist_t1_hit"))
        t2_count = sum(1 for x in triggered_rows if x["signal"].get("watchlist_t2_hit"))
        sl_count = sum(1 for x in triggered_rows if x["signal"].get("watchlist_sl_hit"))
        learning_stats = lifecycle_learning_stats()
        self.active_watchlist_summary.text = (
            f"[b]{len(rows)}/100[/b] active signals  •  [b]{triggered_count}[/b] ENTRY CONFIRMED  •  "
            f"{ranked_count} performance-ranked\\n"
            f"[color=#22C55E]T1 HIT: {t1_count}[/color]  •  "
            f"[color=#22C55E]T2 HIT: {t2_count}[/color]  •  "
            f"[color=#F59E0B]SL HIT: {sl_count}[/color]\\n"
            f"[color=#94A3B8]Counts use completed-candle confirmed milestones; unavailable evidence is not counted as a hit.\\n"
            f"Learning ledger: {learning_stats['signals']} signals · {learning_stats['labelled']} audited labels · "
            f"{learning_stats['pending']} pending · {learning_stats['ambiguous']} ambiguous.\\n"
            f"Sort: highest measured live R to lowest; pending/unavailable evidence follows[/color]")
        self.refresh_dashboard_watchlist_summary()
        if not rows:
            self.active_watchlist_list.add_widget(LeftLabel(
                text="No active signals found. Validate or import signals to populate this list.",
                size_hint_y=None, height=dp(52)))
            return
        for rank, item in enumerate(rows, 1):
            sig = item["signal"]
            symbol = str(sig.get("stock", sig.get("symbol", "UNKNOWN")))
            direction = str(sig.get("direction", "—")).upper()
            quality = sig.get("technical_quality") if isinstance(sig.get("technical_quality"), dict) else {}
            grade = str(sig.get("grade") or quality.get("grade") or "—")
            perf = item["perf_r"]
            if perf is None:
                perf_text = "PENDING — no comparable live R"
                accent = THEME["orange"]
            else:
                perf_text = f"{perf:+.2f}R live"
                accent = THEME["green"] if perf >= 0 else THEME["red"]
            state = "ENTRY TRIGGERED" if item["triggered"] else "WAITING / EVIDENCE PENDING"
            ml_state = str((sig.get("ml_validation") or {}).get("status") or "ML PENDING")
            zone_state = str((sig.get("zone_probability_alignment") or {}).get("status") or ("ZONE LINKED" if sig.get("zone_id") else "MANUAL"))
            try:
                stamp = parse_signal_datetime(sig).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                stamp = f"{sig.get('signal_date','')} {sig.get('signal_time','TIME INVALID')}".strip()
            # Explicitly label the grade as quality, not lifecycle/performance.
            # Give the card enough vertical room for wrapped diagnostics on phones.
            alignment = sig.get("zone_probability_alignment") if isinstance(sig.get("zone_probability_alignment"), dict) else {}
            ml_info = sig.get("ml_validation") if isinstance(sig.get("ml_validation"), dict) else {}
            detail = str(alignment.get("eligibility_reason") or alignment.get("reason") or ml_info.get("reason") or "")
            detail = detail.replace("\n", " ").strip()
            if len(detail) > 145:
                detail = detail[:142] + "..."
            grade_text = f"QUALITY {grade}"
            card = RoundedPanel(orientation="vertical", spacing=dp(3), padding=dp(7),
                                size_hint_y=None, height=dp(258), bg="#101010", border="#263244")
            card.add_widget(LeftLabel(
                text=f"[b]#{rank}  {symbol}  •  {direction}[/b]     [color=#94A3B8]{escape_markup(grade_text)}[/color]",
                size_hint_y=None, height=dp(22)))
            card.add_widget(LeftLabel(text=f"[color={accent}][b]{perf_text}[/b][/color]   •   {state}",
                                      size_hint_y=None, height=dp(22)))
            display_price = item.get("display_price")
            price_source = item.get("price_source", "LAST CMP")
            price_age = item.get("live_quote_age")
            if price_source in ("LIVE LTP", "LIVE 1M") and price_age is not None:
                source_label = "LIVE 1M CLOSE"
                try:
                    candle_clock = parse_iso_timestamp(live_market_timestamp).strftime("%H:%M:%S")
                except Exception:
                    candle_clock = "TIME N/A"
                price_label = f"{source_label} {display_price:.2f} · CANDLE {candle_clock}"
                price_color = "#10B981"
            elif display_price is not None:
                price_label = f"LAST CMP {display_price:.2f} · live quote unavailable"
                price_color = "#F59E0B"
            else:
                price_label = "PRICE UNAVAILABLE"
                price_color = "#F87171"
            card.add_widget(LeftLabel(
                text=f"[color={price_color}][b]{price_label}[/b][/color]  |  SIGNAL TIME {stamp}  |  Signal Entry {safe_float(sig.get('entry'), None) if safe_float(sig.get('entry'), None) is not None else '—'}",
                size_hint_y=None, height=dp(22)))
            entry_hit = bool(sig.get("watchlist_entry_triggered") or item["triggered"])
            entry_mark = "CONFIRMED" if entry_hit else "WAITING"
            t1_mark = "HIT" if sig.get("watchlist_t1_hit") else "—"
            t2_mark = "HIT" if sig.get("watchlist_t2_hit") else "—"
            sl_mark = "HIT" if sig.get("watchlist_sl_hit") else "—"
            def _wl_clock(value):
                if not value:
                    return "—"
                try:
                    parsed = parse_iso_timestamp(value)
                    sig_dt = parse_signal_datetime(sig)
                    return parsed.strftime("%H:%M:%S" if parsed.date() == sig_dt.date() else "%d-%m %H:%M:%S")
                except Exception:
                    return str(value)
            lifecycle_times = (
                f"ENTRY {_wl_clock(sig.get('entry_triggered_at') or sig.get('fill_at'))}  |  "
                f"T1 {_wl_clock(sig.get('watchlist_t1_hit_at') or sig.get('t1_hit_at'))}  |  "
                f"T2 {_wl_clock(sig.get('watchlist_t2_hit_at') or sig.get('t2_hit_at'))}  |  "
                f"SL {_wl_clock(sig.get('watchlist_sl_hit_at') or sig.get('sl_hit_at'))}"
            )
            def _wl_price(value):
                number = safe_float(value, None)
                return f"{number:.2f}" if number is not None else "N/A"
            level_text = (
                f"LEVELS  Entry {_wl_price(sig.get('entry'))}  |  "
                f"T1 {_wl_price(sig.get('t1'))}  |  T2 {_wl_price(sig.get('t2'))}  |  "
                f"SL {_wl_price(sig.get('sl'))}"
            )
            fill_price = sig.get("watchlist_entry_fill_price")
            if fill_price is not None:
                level_text += f"  |  Fill {_wl_price(fill_price)}"
            replay_status = str(sig.get("watchlist_replay_data_status") or "HISTORICAL CANDLE REPLAY QUEUED")
            if len(replay_status) > 105:
                replay_status = replay_status[:102] + "..."
            card.add_widget(LeftLabel(
                text=f"ENTRY {entry_mark}  |  T1 {t1_mark}  |  T2 {t2_mark}  |  SL {sl_mark}",
                size_hint_y=None, height=dp(22)))
            card.add_widget(LeftLabel(
                text=f"[color=#94A3B8]{escape_markup(lifecycle_times)}[/color]",
                size_hint_y=None, height=dp(20)))
            card.add_widget(LeftLabel(
                text=f"[color=#E5E7EB]{escape_markup(level_text)}[/color]",
                size_hint_y=None, height=dp(22)))
            fill_for_pl = safe_float(item.get("fill_price"), None)
            cmp_for_pl = safe_float(item.get("display_price"), None)
            if entry_hit and fill_for_pl is not None and cmp_for_pl is not None:
                live_pl_value = (cmp_for_pl - fill_for_pl) if direction.upper() not in ("SHORT", "SELL") else (fill_for_pl - cmp_for_pl)
                live_pl_text = f"LIVE P/L/SHARE {live_pl_value:+.2f}"
            else:
                live_pl_text = "LIVE P/L/SHARE N/A"
            milestone_pl = []
            for _key, _label in (("t1", "T1"), ("t2", "T2"), ("sl", "SL")):
                if sig.get(f"watchlist_{_key}_hit") and fill_for_pl is not None:
                    _level = safe_float(sig.get(_key), None)
                    if _level is None:
                        _value = "N/A"
                    else:
                        _value = f"{((_level - fill_for_pl) if direction.upper() not in ('SHORT', 'SELL') else (fill_for_pl - _level)):+.2f}"
                else:
                    _value = "PENDING"
                milestone_pl.append(f"{_label} {_value}")
            card.add_widget(LeftLabel(
                text=f"[color=#E5E7EB]{escape_markup(live_pl_text + '  |  ' + '  |  '.join(milestone_pl))}[/color]",
                size_hint_y=None, height=dp(22)))
            card.add_widget(LeftLabel(
                text=f"[color=#94A3B8]CANDLE EVIDENCE: {escape_markup(replay_status)}[/color]",
                size_hint_y=None, height=dp(30)))
            card.add_widget(LeftLabel(
                text=f"ML: {escape_markup(ml_state)} | ZONE: {escape_markup(zone_state)}",
                size_hint_y=None, height=dp(22)))
            if detail:
                card.add_widget(LeftLabel(text=f"[color=#94A3B8]{escape_markup(detail)}[/color]",
                                          size_hint_y=None, height=dp(34), valign="top"))
            self.active_watchlist_list.add_widget(card)

    def build_admin(self):
        screen = Screen(name="admin")
        c = self.content()
        panel = RoundedPanel(orientation="vertical", spacing=dp(8), padding=dp(10), size_hint_y=None, height=dp(240))
        panel.add_widget(section_header("OWNER ADMIN • TESTING", THEME["purple"]))
        self.admin_summary = LeftLabel(text="[color=#FBBF24]Owner verification required. Sign in through the secure Firebase login screen with the configured owner account.[/color]", size_hint_y=None, height=dp(80))
        panel.add_widget(self.admin_summary)
        panel.add_widget(self.button("REFRESH SECURE OVERVIEW", self.admin_refresh, "#4C1D95", network=True))
        panel.add_widget(self.button("SIGN OUT", self.firebase_logout, "#7F1D1D", small=True))
        c.add_widget(panel)
        note = RoundedPanel(orientation="vertical", padding=dp(9), size_hint_y=None, height=dp(110))
        note.add_widget(LeftLabel(text="[color=#94A3B8]Admin access is verified by the trusted Firebase backend on every request. This tab does not expose user journals, Upstox credentials, or private signal payloads.[/color]"))
        c.add_widget(note)
        screen.add_widget(self.scroll(c))
        return screen

    def _admin_role_check(self):
        try:
            data = self.firebase.admin_overview()
            def ok(_dt):
                if hasattr(self, "admin_nav_button"):
                    self.admin_nav_button.disabled = False
                    self.admin_nav_button.opacity = 1
                self.admin_summary.text = ("[color=#10B981]OWNER VERIFIED • TESTING BACKEND[/color]\n" +
                    f"Auth users: {data.get('userCount', 0)} | Verified: {data.get('verifiedUsers', 0)} | Disabled: {data.get('disabledUsers', 0)}\n" +
                    "Role: OWNER")
            Clock.schedule_once(ok, 0)
        except Exception as exc:
            def denied(_dt):
                if hasattr(self, "admin_nav_button"):
                    self.admin_nav_button.disabled = True
                    self.admin_nav_button.opacity = 0
                self.admin_summary.text = "[color=#FBBF24]No owner access: " + str(exc).replace("[", "(").replace("]", ")") + "[/color]"
                if self.sm.current == "admin": self.show("more")
            Clock.schedule_once(denied, 0)

    def admin_refresh(self):
        self.admin_summary.text = "[color=#94A3B8]Verifying owner role with backend…[/color]"
        threading.Thread(target=self._admin_role_check, daemon=True).start()

    # ---------------- Firebase Auth / Cloud UI handlers ----------------
    def firebase_vault_save(self):
        # Source-defined configuration takes precedence; otherwise retain vault-loaded values.
        project_id = FIREBASE_PROJECT_ID.strip() or self.settings.get("firebase_project_id", "")
        api_key = FIREBASE_WEB_API_KEY.strip() or self.settings.get("firebase_api_key", "")
        if not project_id or not api_key:
            self.firebase_status.text = "[color=#FBBF24]Firebase config missing. Set source constants or restore encrypted vault.[/color]"; return
        try:
            save_credential_vault({"firebase_project_id": project_id, "firebase_api_key": api_key})
            self.settings["firebase_project_id"] = project_id
            self.settings["firebase_api_key"] = api_key
            save_settings(self.settings)
            if not getattr(self, "firebase", None):
                self.firebase = FirebaseCloud(api_key, project_id)
            else:
                self.firebase.api_key = api_key
                self.firebase.project_id = project_id
            self.firebase_status.text = "[color=#10B981]Firebase configuration loaded from program/vault.[/color]"
        except Exception as exc:
            self.firebase_status.text = f"[color=#F87171]Vault save failed: {escape_markup(str(exc))}[/color]"

    def _firebase_save_config(self):
        # Firebase secrets/config are program-defined or loaded from the encrypted vault; no UI fields.
        if FIREBASE_PROJECT_ID.strip() and FIREBASE_WEB_API_KEY.strip():
            self.settings["firebase_project_id"] = FIREBASE_PROJECT_ID.strip()
            self.settings["firebase_api_key"] = FIREBASE_WEB_API_KEY.strip()
            try:
                save_credential_vault({"firebase_project_id": self.settings["firebase_project_id"],
                                     "firebase_api_key": self.settings["firebase_api_key"]})
            except Exception: pass
        api_key = self.settings.get("firebase_api_key", "")
        project_id = self.settings.get("firebase_project_id", "")
        if not getattr(self, "firebase", None):
            self.firebase = FirebaseCloud(api_key, project_id)
        else:
            self.firebase.api_key = api_key
            self.firebase.project_id = project_id

    def _firebase_async(self, label, fn, on_success=None):
        if getattr(self, "_firebase_operation_busy", False):
            self._auth_status("Another Firebase operation is still running. Please wait.", "#FBBF24")
            return
        self._firebase_operation_busy = True
        self._auth_status(label + "…", "#FBBF24")
        def worker():
            try:
                result = fn()
                def complete(_dt):
                    self._firebase_operation_busy = False
                    if on_success: on_success(result)
                    else: self._auth_status(label + " successful", "#00D68F")
                Clock.schedule_once(complete, 0)
            except Exception as exc:
                message = str(exc).replace("[", "(").replace("]", ")")
                def failed(_dt):
                    self._firebase_operation_busy = False
                    self._auth_status(label + " failed: " + message, "#F87171")
                Clock.schedule_once(failed, 0)
        threading.Thread(target=worker, daemon=True).start()

    def firebase_signup(self):
        self._firebase_save_config()
        email, password = self.firebase_email_input.text.strip(), self.firebase_password_input.text
        if not email or len(password) < 6:
            self.firebase_status.text = "[color=#F87171]Enter email and password (minimum 6 characters).[/color]"; return
        self._firebase_async("Account creation", lambda: self.firebase.signup(email, password), self._auth_success)

    def firebase_login(self):
        self._firebase_save_config()
        email, password = self.firebase_email_input.text.strip(), self.firebase_password_input.text
        if not email or not password:
            self._auth_status("Enter email and password.", "#F87171"); return
        self._firebase_async("Login", lambda: self.firebase.login(email,password), self._auth_success)

    def firebase_backup(self):
        if not self.firebase.is_authenticated or USER_DATA_DIR is None:
            self._auth_status("Sign in before backing up account data.", "#F87171"); return
        self._firebase_save_config()
        self._firebase_async("Cloud backup", lambda: self.firebase.cloud_backup(self.signals, self.settings))

    def firebase_restore(self):
        if not self.firebase.is_authenticated or USER_DATA_DIR is None:
            self._auth_status("Sign in before restoring account data.", "#F87171"); return
        self._firebase_save_config()
        def restore():
            data = self.firebase.cloud_restore()
            signals = data.get("signals", [])
            if not isinstance(signals, list): raise RuntimeError("Cloud backup format invalid; local data unchanged.")
            # Validate cloud payload before replacing local journal.
            clean = [x for x in signals if isinstance(x, dict) and valid_record(x)]
            if len(clean) != len(signals): raise RuntimeError("Restore blocked: cloud payload contains invalid records.")
            Storage.save_signals(clean)
            self.signals = clean
            return clean
        self._firebase_async("Cloud restore", restore, lambda _r: setattr(self.firebase_status, "text", f"[color=#10B981]Restored {len(self.signals)} signals[/color]"))

    def firebase_reset_password(self):
        self._firebase_save_config()
        email = self.firebase_email_input.text.strip()
        if not email: self.firebase_status.text = "[color=#F87171]Enter account email.[/color]"; return
        self._firebase_async("Password reset email", lambda: self.firebase.reset_password(email))

    def firebase_logout(self):
        if getattr(self, "busy", False) or getattr(self, "_firebase_operation_busy", False):
            self._auth_status("Wait for the active operation to finish before signing out.", "#FBBF24")
            return
        self.firebase.logout()
        self.signals = []
        self.candle_evidence = {}
        self.pending_signal = None
        self.latest_report_text = ""
        self.latest_summary_text = ""
        self._last_structured_report = None
        self._last_report_signal_key = None
        self._reset_account_ui()
        if hasattr(self, "admin_nav_button"):
            self.admin_nav_button.disabled = True
            self.admin_nav_button.opacity = 0
        self._auth_status("Logged out. Sign in to reopen Signal Doctor Pro.", "#929292")
        if hasattr(self, "root_sm"):
            self.root_sm.current = "auth"
        if hasattr(self, "sm") and self.sm.current == "admin":
            self.sm.current = "main"

    # =============================================================
    # SCANNER PRO V8 — AUTO-ANALYTICS TAB (uses Signal Doctor inputs)
    # =============================================================
    def build_scanner(self):
        # V8 report-style UI: compact executive decision, KPI tiles, evidence charts,
        # and readable technical detail. Analysis logic is intentionally unchanged.
        screen = Screen(name="scanner")
        c = self.content()

        # Report header / linked signal identity
        header = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(9),
                            size_hint_y=None, height=dp(112), bg="#101010", border="#262626")
        header.add_widget(section_header("V8.5 • ENGINE ANALYTICS & UNIFIED DECISION REPORT", THEME["purple"]))
        self.scanner_v8_title = LeftLabel(
            text="[color=#94A3B8]Waiting for validated Signal Doctor report[/color]",
            size_hint_y=None, height=dp(38))
        header.add_widget(self.scanner_v8_title)
        refresh_row = BoxLayout(orientation="horizontal", size_hint_y=None, height=dp(42), spacing=dp(5))
        refresh_row.add_widget(self.button("REFRESH ANALYSIS", self.refresh_scanner_v8, "#4C1D95", small=True))
        refresh_row.add_widget(self.button("FULL V8 REPORT", lambda: self.show("v8report"), "#064E3B", small=True))
        c.add_widget(header)
        c.add_widget(refresh_row)

        # Executive verdict card, similar to the Report tab's summary panel
        decision_card = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(9),
                                   size_hint_y=None, height=dp(112), bg="#101010", border="#263244")
        decision_card.add_widget(section_header("UNIFIED TRADE DECISION", THEME["orange"]))
        self.scanner_v8_decision_label = LeftLabel(
            text="[color=#CBD5E1][b]WAITING FOR ANALYSIS[/b][/color]", size_hint_y=None, height=dp(34))
        self.scanner_v8_opportunity_label = LeftLabel(
            text="[color=#94A3B8]Unified decision score: —/100 • heuristic, not probability[/color]", size_hint_y=None, height=dp(24))
        decision_card.add_widget(self.scanner_v8_decision_label)
        decision_card.add_widget(self.scanner_v8_opportunity_label)
        c.add_widget(decision_card)


        # Main directional evidence card
        self.scanner_v8_direction_pie = DirectionPieChart(size_hint_y=None, height=dp(146))
        direction_card = RoundedPanel(orientation="vertical", spacing=dp(3), padding=dp(7),
                                    size_hint_y=None, height=dp(190), bg="#101010", border="#263244")
        direction_card.add_widget(section_header("DIRECTION STRENGTH • BULL / BEAR / MIXED", THEME["green"]))
        direction_card.add_widget(self.scanner_v8_direction_pie)
        c.add_widget(direction_card)

        # MTF and setup cards, with matched heights/spacing like report cards
        charts_grid = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(206))
        self.scanner_v8_mtf_pie = DirectionPieChart(size_hint_y=None, height=dp(170))
        self.scanner_v8_pattern_pie = DirectionPieChart(size_hint_y=None, height=dp(170))
        for title, chart, accent in (
            ("MTF ALIGNMENT • 1H/15M/5M", self.scanner_v8_mtf_pie, THEME["blue"]),
            ("BREAKOUT / RETEST", self.scanner_v8_pattern_pie, THEME["orange"]),
        ):
            card = RoundedPanel(orientation="vertical", spacing=dp(3), padding=dp(6),
                               size_hint_y=None, height=dp(198), bg="#101010", border="#263244")
            card.add_widget(section_header(title, accent))
            card.add_widget(chart)
            charts_grid.add_widget(card)
        grow_to_content(charts_grid, charts_grid.height)
        c.add_widget(charts_grid)


        # Score tiles in a report-like KPI grid
        score_grid = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(146))
        self.scanner_v8_score_labels = {}
        for key, title, accent in (("trend", "TREND STRENGTH", THEME["green"]),
                                   ("momentum", "MOMENTUM", THEME["blue"]),
                                   ("entry", "ENTRY READINESS", THEME["orange"]),
                                   ("risk", "RISK SCORE", THEME["purple"])):
            card = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(8),
                               size_hint_y=None, height=dp(70), bg="#101010", border="#263244")
            card.add_widget(section_header(title, accent))
            value_label = LeftLabel(text="[color=#CBD5E1][b]— / 100[/b][/color]", size_hint_y=None, height=dp(30))
            self.scanner_v8_score_labels[key] = value_label
            card.add_widget(value_label)
            score_grid.add_widget(card)
        grow_to_content(score_grid, score_grid.height)
        c.add_widget(score_grid)


        # Key insights and full technical report are separate, expandable-height panels
        self.scanner_v8_insights = AutoHeightLabel(min_height=dp(100),
            text="V8 insights will appear after the first validation.", font_size="12sp")
        insights_panel = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(9),
                                    size_hint_y=None, bg="#101010", border="#263244")
        insights_panel.bind(minimum_height=insights_panel.setter("height"))
        insights_panel.add_widget(section_header("KEY INSIGHTS & DECISION REASONS", THEME["purple"]))
        insights_panel.add_widget(self.scanner_v8_insights)
        # These report cards are now displayed on the dedicated V8 REPORT tab.
        self.scanner_v8_output = AutoHeightLabel(min_height=dp(170),
            text="Detailed evidence will appear after validation.", font_size="12sp")
        result_panel = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(9),
                                   size_hint_y=None, bg="#101010", border="#263244")
        result_panel.bind(minimum_height=result_panel.setter("height"))
        result_panel.add_widget(section_header("TECHNICAL DETAIL • DATA • CONFLICTS", THEME["orange"]))
        result_panel.add_widget(self.scanner_v8_output)
        # Keep the V8 dashboard compact; long-form text moved to V8 REPORT.
        screen.add_widget(self.scroll(c))
        return screen


    def build_v8_report(self):
        """Dedicated tab for the two long V8 report cards; independent scrolling."""
        screen = Screen(name="v8report")
        c = self.content()
        header = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(9),
                            size_hint_y=None, height=dp(92), bg="#101010", border="#262626")
        header.add_widget(section_header("V8.5 • ENGINE ANALYTICS & UNIFIED DECISION REPORT", THEME["purple"]))
        self.v8_report_identity = LeftLabel(text="[color=#94A3B8]Awaiting latest validated signal[/color]",
                                           size_hint_y=None, height=dp(32))
        header.add_widget(self.v8_report_identity)
        c.add_widget(header)
        back_row = GridLayout(cols=2, spacing=dp(5), size_hint_y=None, height=dp(42))
        back_row.add_widget(self.button("BACK TO INTELLIGENCE", lambda: self.show("scanner"), "#064E3B", small=True))
        back_row.add_widget(self.button("REFRESH V8 ANALYSIS", self.refresh_scanner_v8, "#4C1D95", small=True))
        c.add_widget(back_row)

        self.v8_report_insights = AutoHeightLabel(min_height=dp(120),
            text="Unified decision and engine analytics appear after validation.", font_size="12sp")
        insights_panel = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(9),
                                    size_hint_y=None, bg="#101010", border="#263244")
        insights_panel.bind(minimum_height=insights_panel.setter("height"))
        insights_panel.add_widget(section_header("UNIFIED DECISION & ENGINE SCORECARD", THEME["purple"]))
        insights_panel.add_widget(self.v8_report_insights)
        c.add_widget(insights_panel)

        self.v8_report_technical = AutoHeightLabel(min_height=dp(180),
            text="V8 technical details appear after validation.", font_size="12sp")
        technical_panel = RoundedPanel(orientation="vertical", spacing=dp(5), padding=dp(9),
                                    size_hint_y=None, bg="#101010", border="#263244")
        technical_panel.bind(minimum_height=technical_panel.setter("height"))
        technical_panel.add_widget(section_header("INDIVIDUAL ENGINE ANALYTICS & EVIDENCE", THEME["orange"]))
        technical_panel.add_widget(self.v8_report_technical)
        c.add_widget(technical_panel)

        # Each engine gets its own independently scrollable-height card and score/evidence text.
        self.v8_engine_labels = {}
        engine_titles = (
            "SIGNAL QUALITY ENGINE", "DIRECTIONAL EVIDENCE ENGINE", "TREND ENGINE",
            "MOMENTUM ENGINE", "BREAKOUT ENGINE", "CANDLE PATTERN ENGINE",
            "CANDLE BEHAVIOUR ENGINE", "MARKET STRUCTURE ENGINE", "ENTRY QUALITY ENGINE",
            "RISK ENGINE", "GUARDRAIL ENGINE", "DATA INTEGRITY ENGINE", "ML OUTCOME MODEL",
            "WIN PROBABILITY ENGINE",
        )
        for engine_title in engine_titles:
            engine_card = RoundedPanel(orientation="vertical", spacing=dp(4), padding=dp(8),
                                       size_hint_y=None, bg="#101010", border="#263244")
            engine_card.bind(minimum_height=engine_card.setter("height"))
            engine_card.add_widget(section_header(engine_title, THEME["blue"] if "ENGINE" in engine_title else THEME["purple"]))
            engine_label = AutoHeightLabel(min_height=dp(36), text="Waiting for validated evidence.", font_size="11sp")
            self.v8_engine_labels[engine_title] = engine_label
            engine_card.add_widget(engine_label)
            c.add_widget(engine_card)
        screen.add_widget(self.scroll(c))
        return screen


    def scanner_v8_analyze(self, signal, report):
        """Build direction evidence without promoting missing/provisional data to confirmation."""
        f = report.get("technical_features", {}) or {}
        q = report.get("technical_quality", {}) or {}
        side = str((signal or {}).get("direction", f.get("direction", "LONG"))).upper()
        side = side if side in ("LONG", "SHORT") else "LONG"
        bull = bear = neutral_weight = valid_weight = 0
        bull_reasons, bear_reasons, neutral_reasons = [], [], []
        weights = {"trend_1h": 20, "trend_15m": 20, "trend_5m": 15}
        mtf_confirmed = {"bull": 0, "bear": 0, "unknown": 0, "provisional": 0}
        for key, weight in weights.items():
            value = str(f.get(key, "") or "").upper()
            provisional = ((key == "trend_15m" and bool(f.get("trend_15m_provisional"))) or
                           (key == "trend_1h" and (_num(f.get("trend_1h_bars"), 0) or 0) < 20))
            if not value or value in ("UNKNOWN", "NONE", "UNAVAILABLE"):
                mtf_confirmed["unknown"] += 1
                neutral_reasons.append(f"{key.replace('trend_', '').upper()}: unavailable")
                continue
            if provisional:
                mtf_confirmed["provisional"] += 1
                neutral_reasons.append(f"{key.replace('trend_', '').upper()}: provisional, excluded from confirmed MTF count")
                continue
            if value.startswith("BULL"):
                bull += weight; valid_weight += weight; mtf_confirmed["bull"] += 1
                bull_reasons.append(f"{key.replace('trend_', '').upper()} bullish (confirmed)")
            elif value.startswith("BEAR"):
                bear += weight; valid_weight += weight; mtf_confirmed["bear"] += 1
                bear_reasons.append(f"{key.replace('trend_', '').upper()} bearish (confirmed)")
            elif value.startswith(("NEUTRAL", "SIDEWAYS")):
                valid_weight += weight; neutral_weight += weight
                neutral_reasons.append(f"{key.replace('trend_', '').upper()} neutral / sideways")
            else:
                mtf_confirmed["unknown"] += 1
                neutral_reasons.append(f"{key.replace('trend_', '').upper()}: unrecognized state")

        # EMA structure is direction-normalized to the signal side.
        e9, e20 = _num(f.get("ema9")), _num(f.get("ema20"))
        if e9 is not None and e20 is not None:
            valid_weight += 15
            if e9 > e20:
                bull += 15; bull_reasons.append("EMA9 above EMA20")
            elif e9 < e20:
                bear += 15; bear_reasons.append("EMA9 below EMA20")
            else:
                neutral_weight += 15; neutral_reasons.append("EMA9 equals EMA20")
        else:
            neutral_reasons.append("EMA comparison unavailable")

        price, vwap = _num(f.get("price")), _num(f.get("vwap"))
        if price is not None and vwap is not None and vwap > 0:
            valid_weight += 10
            if price > vwap:
                bull += 10; bull_reasons.append("Price above VWAP")
            elif price < vwap:
                bear += 10; bear_reasons.append("Price below VWAP")
            else:
                neutral_weight += 10; neutral_reasons.append("Price at VWAP")
        else:
            neutral_reasons.append("VWAP comparison unavailable")

        macd = _num(f.get("macd_histogram"))
        if macd is not None:
            valid_weight += 10
            if macd > 0:
                bull += 10; bull_reasons.append("MACD histogram positive")
            elif macd < 0:
                bear += 10; bear_reasons.append("MACD histogram negative")
            else:
                neutral_weight += 10; neutral_reasons.append("MACD histogram neutral")
        else:
            neutral_reasons.append("MACD histogram unavailable")

        # Breakout/retest are assigned to the signal side, not always to bullish evidence.
        breakout_raw, retest_raw = f.get("breakout_confirmed"), f.get("retest_confirmed")
        for raw, label in ((breakout_raw, "Breakout"), (retest_raw, "Retest")):
            if raw is None:
                neutral_reasons.append(f"{label} status unavailable (insufficient history)")
                continue
            valid_weight += 5
            if raw is True:
                if side == "LONG":
                    bull += 5; bull_reasons.append(f"{label} confirmed for LONG")
                else:
                    bear += 5; bear_reasons.append(f"{label} confirmed for SHORT")
            else:
                neutral_weight += 5
                neutral_reasons.append(f"{label} not confirmed")

        # Missing weight is shown separately from neutral evidence; it is not bearish or mixed evidence.
        missing_weight = max(0, 100 - valid_weight)
        observed_total = bull + bear + neutral_weight
        if observed_total <= 0:
            bias, arrow, strength = "INSUFFICIENT DATA", "—", None
        else:
            if bull > bear and bull - bear >= 15:
                bias, arrow = "BULLISH", "UP"
            elif bear > bull and bear - bull >= 15:
                bias, arrow = "BEARISH", "DOWN"
            else:
                bias, arrow = "MIXED / SIDEWAYS", "NEUTRAL"
            directional_total = bull + bear
            # Do not publish a 100% directional score from a tiny evidence sample.
            strength = round(abs(bull - bear) / directional_total * 100, 1) if directional_total >= 25 else None

        mtf_bull = mtf_confirmed["bull"]
        mtf_bear = mtf_confirmed["bear"]
        mtf_neutral = mtf_confirmed["unknown"] + mtf_confirmed["provisional"] + max(0, 3-mtf_bull-mtf_bear-mtf_confirmed["unknown"]-mtf_confirmed["provisional"])
        breakout = breakout_raw is True
        retest = retest_raw is True
        pattern_confirmed = int(breakout) + int(retest)
        pattern_waiting = 2 - pattern_confirmed
        coverage = round(valid_weight)

        conflicts = []
        momentum_conflict = None
        if bias == "BULLISH" and macd is not None and macd < 0:
            momentum_conflict = "Bearish momentum conflict: bullish directional evidence but MACD histogram is negative; swing divergence is not confirmed"
        elif bias == "BEARISH" and macd is not None and macd > 0:
            momentum_conflict = "Bullish momentum conflict: bearish directional evidence but MACD histogram is positive; swing divergence is not confirmed"
        if mtf_bull and mtf_bear:
            conflicts.append("Confirmed multi-timeframe directions conflict")
        if momentum_conflict:
            conflicts.append(momentum_conflict)
        warnings = f.get("feature_warnings", []) or []
        if coverage < 90 or warnings or mtf_confirmed["provisional"] or mtf_confirmed["unknown"]:
            integrity_status = "PARTIAL DATA"
        elif conflicts:
            integrity_status = "DATA VERIFIED • ANALYTICAL CONFLICT"
        else:
            integrity_status = "DATA VERIFIED • NO CONFLICTS"
        return {
            "features": f, "quality": q, "direction": bias, "arrow": arrow,
            "bull": bull, "bear": bear, "mixed": neutral_weight, "missing": missing_weight,
            "strength": strength, "aligned": (mtf_bull if bias == "BULLISH" else mtf_bear if bias == "BEARISH" else 0),
            "mtf_bull": mtf_bull, "mtf_bear": mtf_bear, "mtf_neutral": mtf_neutral,
            "mtf_provisional": mtf_confirmed["provisional"], "mtf_unknown": mtf_confirmed["unknown"],
            "breakout": breakout, "retest": retest,
            "pattern_confirmed": pattern_confirmed, "pattern_waiting": pattern_waiting,
            "bull_reasons": bull_reasons, "bear_reasons": bear_reasons,
            "neutral_reasons": neutral_reasons, "coverage": coverage,
            "integrity_status": integrity_status, "conflicts": conflicts,
            "momentum_divergence": momentum_conflict,
        }

    def refresh_scanner_v8(self, *_):
        r = self._last_structured_report
        if not r:
            waiting = "WAITING — NO CURRENT VALIDATED REPORT"
            self.scanner_v8_title.text = "[color=#94A3B8]No current validated Signal Doctor report[/color]"
            self.scanner_v8_output.text = waiting + "\nValidate a signal first. Previous analysis is not displayed as current."
            self.scanner_v8_insights.text = "[color=#94A3B8]No current analysis available. Cached prior scores are intentionally hidden.[/color]"
            if hasattr(self, "scanner_v8_decision_label"):
                self.scanner_v8_decision_label.text = "[color=#FBBF24][b]WAITING FOR VALIDATED REPORT[/b][/color]"
            if hasattr(self, "scanner_v8_opportunity_label"):
                self.scanner_v8_opportunity_label.text = "[color=#94A3B8]Unified decision score: —/100 • no current report[/color]"
            for engine_label in getattr(self, "v8_engine_labels", {}).values():
                engine_label.text = "[color=#94A3B8]No current validated evidence.[/color]"
            for chart in (getattr(self, "scanner_v8_direction_pie", None),
                          getattr(self, "scanner_v8_mtf_pie", None),
                          getattr(self, "scanner_v8_pattern_pie", None)):
                if chart: chart.set_data([], "Waiting for report", "No current validated data")
            if hasattr(self, "v8_report_insights"):
                self.v8_report_insights.text = self.scanner_v8_insights.text
                self.v8_report_technical.text = self.scanner_v8_output.text
                if hasattr(self, "v8_report_identity"):
                    self.v8_report_identity.text = self.scanner_v8_title.text
            return
        signal = getattr(self, "_last_validated_signal", {}) or {}
        if not signal:
            # The report still carries direction and some identifiers; this fallback is display-only.
            signal = {"stock": self.info_stock.text, "direction": "LONG"}
        self.refresh_scanner_v8_from_data(signal, r)

    def refresh_scanner_v8_from_data(self, signal, report):
        try:
            d = self.scanner_v8_analyze(signal, report)
            lifecycle_verdict = str(report.get("verdict", "") or "").upper()
            entry_triggered = bool(report.get("entry_triggered"))
            t1_hit = bool(report.get("t1_hit")) or "T1 HIT" in lifecycle_verdict or "T1 CONVERTED" in str(report.get("status", "")).upper()
            t2_hit = bool(report.get("t2_hit")) or lifecycle_verdict == "T2 HIT"
            sl_hit = bool(report.get("sl_hit")) or lifecycle_verdict == "SL HIT"
            ambiguous = bool(report.get("ambiguous_sequence")) or "AMBIGUOUS" in lifecycle_verdict
            existing_trade_mode = bool(entry_triggered or t1_hit or t2_hit or sl_hit)
            self.scanner_v8_direction_pie.set_data(
                [("Bullish", d["bull"], "#22C55E"), ("Bearish", d["bear"], "#F87171"), ("Neutral", d["mixed"], "#64748B"), ("Missing", d["missing"], "#334155")],
                f"{d['direction']} {d['arrow']}", f"Direction strength {d['strength']}%")
            self.scanner_v8_mtf_pie.set_data(
                [("Bull", d["mtf_bull"], "#22C55E"), ("Bear", d["mtf_bear"], "#F87171"), ("Neutral / missing", d["mtf_neutral"], "#64748B")],
                f"Confirmed BULL {d['mtf_bull']} / BEAR {d['mtf_bear']}", "Provisional / missing excluded")
            self.scanner_v8_pattern_pie.set_data(
                [("Confirmed", d["pattern_confirmed"], "#F59E0B"), ("Waiting", d["pattern_waiting"], "#64748B")],
                f"{d['pattern_confirmed']}/2 confirmed", "Breakout & retest")
            q = d["quality"]
            components = q.get("components", {}) or {}
            component_lines = "\n".join(f"{k.replace('_',' ').title()}: {v}" for k, v in components.items()) or "Component scores unavailable"
            warnings = d["features"].get("feature_warnings", []) or []
            winp_snapshot = d["features"].get("win_probability", {}) or {}
            if existing_trade_mode:
                winp_display = "NOT APPLICABLE — ENTRY ALREADY TRIGGERED (PRE-ENTRY MODEL)"
            elif winp_snapshot.get("available"):
                winp_display = f"{winp_snapshot.get('probability_pct')}% P(T1 BEFORE SL)"
            else:
                winp_display = str(winp_snapshot.get("status", "NOT TRAINED"))
            report_text = (
                f"SCANNER V8.4 • ADAPTIVE EVIDENCE INTEGRITY\nSTOCK: {signal.get('stock', d['features'].get('symbol', '—'))}\n\n"
                f"DIRECTION: {d['direction']} {d['arrow']}\nDIRECTIONAL EVIDENCE STRENGTH: {d['strength']}% (NOT WIN PROBABILITY)\n"
                f"ML CANDLE BEHAVIOUR: {d['features'].get('ml_behaviour', {}).get('behaviour', 'UNAVAILABLE')} | EVIDENCE SCORE: {d['features'].get('ml_behaviour', {}).get('score', '—')} | FEATURE COVERAGE: {d['features'].get('ml_behaviour', {}).get('coverage_pct', 0)}% (NOT A PREDICTION)\n"
                f"ML OUTCOME MODEL: {d['features'].get('ml_prediction', {}).get('predicted_class') or d['features'].get('ml_prediction', {}).get('reason', 'NOT AVAILABLE')} (RESEARCH ONLY)\n"
                f"WIN PROBABILITY: {winp_display} | {winp_snapshot.get('reason', '')}\n"
                f"SCORE MEANINGS: Trend strength / Momentum / Entry quality / Risk score / Win probability are separate metrics.\nINTEGRITY: {d['integrity_status']} • COVERAGE: {d['coverage']}%\n"
                f"BULL EVIDENCE: {d['bull']}\nBEAR EVIDENCE: {d['bear']}\n"
                f"MULTI-TIMEFRAME: 1H {d['features'].get('trend_1h','—')} | 15M {d['features'].get('trend_15m','—')} | 5M {d['features'].get('trend_5m','—')}\n"
                f"BREAKOUT: {'CONFIRMED' if d['breakout'] else 'NOT CONFIRMED'} | RETEST: {'CONFIRMED' if d['retest'] else 'NOT CONFIRMED'}\n\n"
                f"SIGNAL DOCTOR TECHNICAL SCORE: {q.get('score','—')}/100 | GRADE {q.get('grade','—')} | {q.get('action','—')}\n\n"
                f"DIRECTION REASONS:\n" + "\n".join(d['bull_reasons'] + d['bear_reasons'] + d['neutral_reasons']) + "\n\n"
                f"TECHNICAL COMPONENTS:\n{component_lines}\n\n"
                f"DATA / FEATURE WARNINGS:\n" + ("\n".join(warnings) if warnings else "None") + "\n\n" + f"EVIDENCE INTEGRITY: {d['integrity_status']} | COVERAGE: {d['coverage']}% | CONFLICTS: {'; '.join(d['conflicts']) if d['conflicts'] else 'None'}" +
                "\n\nNote: V8 reads Signal Doctor Pro's latest validation data. Scores are evidence-weighted heuristics, not a win-probability forecast."
            )
            # Unified V8.3 feature adapter: derive each tile from the same normalized
            # V3.1 feature dictionary. Missing inputs are not scored as zero.
            f8 = d["features"] or {}
            def clamp100(v):
                return max(0, min(100, int(round(v))))
            def score_from_points(points, maximum, min_evidence=1):
                return clamp100(100.0 * points / maximum) if maximum and maximum >= min_evidence else None

            # Trend score V3.6: fixed 100-point scale prevents MTF-only evidence
            # from saturating the tile. Alignment is one input, not trend strength.
            trend_pts, trend_evidence = 0, 0
            trend_weights = (("trend_1h", 18), ("trend_15m", 12), ("trend_5m", 10))
            for tk, tw in trend_weights:
                tv = str(f8.get(tk, "")).upper()
                provisional = ((tk == "trend_15m" and bool(f8.get("trend_15m_provisional"))) or
                               (tk == "trend_1h" and (_num(f8.get("trend_1h_bars"), 0) or 0) < 20))
                if tv.startswith(("BULL", "BEAR")) and not provisional:
                    trend_evidence += tw
                    if tv.startswith(d["direction"][:4]): trend_pts += tw
            e9v, e20v, e50v = (_num(f8.get(k)) for k in ("ema9", "ema20", "ema50"))
            if e9v is not None and e20v is not None:
                trend_evidence += 30
                ema_aligned = ((d["direction"] == "BULLISH" and e9v > e20v) or
                               (d["direction"] == "BEARISH" and e9v < e20v))
                if ema_aligned:
                    trend_pts += 20
                    # Separation adds strength only when EMA ordering agrees with the signal side.
                    sep_pct = abs(e9v-e20v)/max(abs(e20v), 1e-9)*100
                    trend_pts += min(10, round(sep_pct/0.5*10)) if sep_pct >= 0.05 else 0
            slope8 = _num(f8.get("ema20_slope_pct", f8.get("trend_1h_slope_pct")))
            if slope8 is not None:
                trend_evidence += 10
                directional_slope = slope8 if d["direction"] == "BULLISH" else -slope8
                trend_pts += max(0, min(10, round(directional_slope/0.25*10)))
            structure8 = str(f8.get("trend_1h_structure", f8.get("market_structure", ""))).upper()
            if structure8 in ("HH/HL", "LH/LL"):
                trend_evidence += 20
                if (d["direction"] == "BULLISH" and structure8 == "HH/HL") or (d["direction"] == "BEARISH" and structure8 == "LH/LL"):
                    trend_pts += 20
            trend_tile = clamp100(trend_pts) if trend_evidence > 0 else None
            trend_maturity = clamp100(trend_evidence)  # separate evidence-maturity indicator
            v3_trend_component = _num(components.get("trend"))
            if trend_tile is None:
                score_reconciliation = "Trend score insufficient: no valid trend evidence is available."
            elif v3_trend_component is None:
                score_reconciliation = "Original V3 trend component unavailable; V8 trend score shown independently."
            elif abs(trend_tile - v3_trend_component * 5) >= 35:
                score_reconciliation = (f"Large scale difference: V8 Trend Strength {trend_tile}/100 vs V3 trend component "
                                    f"{v3_trend_component:g}/20. Not directly comparable: V3 technical contribution and V8 trend-strength models use different inputs/denominators; do not treat as a scoring contradiction.")
            else:
                score_reconciliation = (f"V8 Trend Strength {trend_tile}/100; original V3 trend component "
                                    f"{v3_trend_component:g}/20. Models use different evidence scales.")

            # Momentum: RSI zone + directional MACD evidence, normalized by available evidence.
            mom_pts, mom_max = 0, 0
            rsi8 = _num(f8.get("rsi"))
            if rsi8 is not None and 0 <= rsi8 <= 100:
                mom_max += 60
                if d["direction"] == "BULLISH":
                    mom_pts += 60 if 52 <= rsi8 <= 68 else 40 if 48 <= rsi8 < 52 or 68 < rsi8 <= 74 else 20 if 40 <= rsi8 < 48 else 0
                elif d["direction"] == "BEARISH":
                    mom_pts += 60 if 32 <= rsi8 <= 48 else 40 if 48 < rsi8 <= 52 or 26 <= rsi8 < 32 else 20 if 52 < rsi8 <= 60 else 0
            macd8 = _num(f8.get("macd_histogram"))
            if macd8 is not None:
                mom_max += 40
                if (d["direction"] == "BULLISH" and macd8 > 0) or (d["direction"] == "BEARISH" and macd8 < 0): mom_pts += 40
            momentum_tile = score_from_points(mom_pts, mom_max)


            # Entry quality: signal-price proximity, VWAP alignment, setup and R:R.
            entry_pts, entry_max = 0, 0
            px8, ent8, vw8 = _num(f8.get("price")), _num(signal.get("entry")), _num(f8.get("vwap"))
            if px8 is not None and ent8 is not None and ent8 > 0:
                entry_max += 35
                dev = abs(px8-ent8)/ent8*100
                entry_pts += 35 if dev <= .35 else 24 if dev <= .8 else 8
            if px8 is not None and vw8 is not None:
                entry_max += 25
                if (d["direction"] == "BULLISH" and px8 >= vw8) or (d["direction"] == "BEARISH" and px8 <= vw8): entry_pts += 25
            if f8.get("breakout_confirmed") is not None:
                entry_max += 20
                if f8.get("breakout_confirmed") is True: entry_pts += 20
            if f8.get("retest_confirmed") is not None:
                entry_max += 20
                if f8.get("retest_confirmed") is True: entry_pts += 20
            entry_tile = score_from_points(entry_pts, entry_max)
            if existing_trade_mode:
                entry_tile = None  # pre-entry readiness is not a post-entry management metric


            # Risk: R:R, stop distance vs ATR, and capital/quantity feasibility.
            risk_pts, risk_max = 0, 0
            rr8 = _num(f8.get("rr_t1"))
            sl8 = _num(signal.get("sl"))
            atr8 = _num(f8.get("atr_pct"))
            if rr8 is not None:
                risk_max += 50
                risk_pts += 50 if rr8 >= 2 else 35 if rr8 >= 1.5 else 20 if rr8 >= 1.2 else 0
            if px8 is not None and sl8 is not None and px8 > 0:
                risk_max += 30
                stop_pct = abs(px8-sl8)/px8*100
                risk_pts += 30 if stop_pct <= 2 else 20 if stop_pct <= 4 else 8 if stop_pct <= 6 else 0
            if atr8 is not None and px8 is not None and px8 > 0:
                risk_max += 20
                atr_pct8 = atr8
                risk_pts += 20 if atr_pct8 <= 2 else 12 if atr_pct8 <= 4 else 5 if atr_pct8 <= 6 else 0
            risk_tile = score_from_points(risk_pts, risk_max)
            score_map = {"trend": trend_tile, "momentum": momentum_tile, "entry": entry_tile, "risk": risk_tile}
            for key, val in score_map.items():
                display = "INSUFFICIENT DATA" if val is None else f"{val} / 100"
                self.scanner_v8_score_labels[key].text = f"[color=#CBD5E1][b]{display}[/b][/color]"
            overall = q.get("score", "—")
            # V8 composite is a transparent heuristic, not a win probability.
            mtf_alignment_pct = round((d["aligned"] / 3) * 100) if d["direction"] in ("BULLISH", "BEARISH") else 0
            setup_pct = round((d["pattern_confirmed"] / 2) * 100)
            v3_quality_pct = _num(overall, 0) or 0
            v8_base_opportunity = round(0.40 * (d.get("strength") or 0) + 0.30 * mtf_alignment_pct + 0.20 * setup_pct + 0.10 * v3_quality_pct)
            conflict_penalty = min(30, 15 * len(d["conflicts"]))
            v8_opportunity = max(0, v8_base_opportunity - conflict_penalty)
            # Evidence conflicts cap opportunity score; this is a heuristic ranking, not probability.
            if d["conflicts"]:
                v8_opportunity = min(v8_opportunity, 59)
            if not d["breakout"] or not d["retest"]:
                v8_opportunity = min(v8_opportunity, 69)
            freshness = d["features"].get("data_fresh")
            last_candle_diag = d["features"].get("last_candle_time") or d["features"].get("candle_time")
            data_age_diag = d["features"].get("data_age_minutes")
            # V3.8 integrity rule: boolean PASS is insufficient without visible timestamp/age.
            if not last_candle_diag or str(last_candle_diag).upper() in ("UNAVAILABLE", "UNKNOWN", "NONE") or data_age_diag is None:
                freshness = None
            freshness_note = next((w for w in (d["features"].get("feature_warnings", []) or [])
                                if "stale" in str(w).lower() or "outside current session" in str(w).lower()), None)
            if freshness is None and not freshness_note:
                freshness_note = "Freshness timestamp or data-age diagnostics unavailable"
            unified = unified_trade_decision(
                d["direction"], d["mtf_bull"], d["mtf_bear"], d["breakout"], d["retest"],
                d["conflicts"], _num(overall), entry_tile, data_fresh=freshness, freshness_note=freshness_note)
            verdict = unified["decision"]

            # Lifecycle-aware classification: once a trade has triggered, V8
            # must report the observed trade state, not issue a fresh-entry WAIT.
            # Freshness still appears separately as a monitoring/data-integrity
            # warning and never fabricates T2/SL outcomes.
            if ambiguous:
                verdict = "MANUAL REVIEW — AMBIGUOUS CANDLE SEQUENCE"
                decision_reasons = ["Candle chronology is ambiguous; no terminal outcome is asserted."]
            elif t2_hit:
                verdict = "T2 HIT — TRADE TARGET COMPLETED"
                decision_reasons = ["Target 2 is confirmed by the linked Signal Doctor lifecycle report."]
            elif sl_hit:
                verdict = "SL HIT — TRADE STOPPED"
                decision_reasons = ["Stop loss is confirmed by the linked Signal Doctor lifecycle report."]
            elif t1_hit:
                verdict = "T1 HIT — POST-T1 MANAGEMENT"
                decision_reasons = [
                    "Target 1 is confirmed by the linked Signal Doctor lifecycle report.",
                    "This is an existing trade, not a new-entry opportunity.",
                    "T2 and post-T1 stop outcome remain pending until audited candle evidence confirms them."
                ]
            elif entry_triggered:
                verdict = "ENTRY TRIGGERED — TRADE TRACKING"
                decision_reasons = [
                    "Entry is already triggered; evaluate trade management rather than new-entry eligibility.",
                    "Freshness / evidence warnings remain visible separately."
                ]
            else:
                decision_reasons = unified["reasons"]

            # V8.4: opportunity is a pre-entry metric only. Existing trades are
            # displayed in management mode; do not show a misleading 0/100 opportunity.
            if existing_trade_mode:
                v8_opportunity_display = "NOT APPLICABLE — EXISTING TRADE"
            else:
                v8_opportunity_display = f"{v8_opportunity}/100"

            # Each engine remains independently scored. The unified score is a
            # transparent weighted synthesis of available engine outputs only.
            v3 = report.get("v3_intelligence", {}) or {}
            structure_engine = v3.get("market_structure", {}) or {}
            entry_engine = v3.get("entry_quality", {}) or {}
            guardrail_engine = report.get("decision_guardrails", {}) or {}
            pattern_engine = report.get("pattern_decision_intelligence", {}) or {}
            ml_behaviour = f8.get("ml_behaviour", {}) or {}
            breakout_engine = f8.get("breakout_strength", {}) or {}
            candle_engine = f8.get("candlestick_patterns", {}) or {}
            engine_scores = [
                ("Directional evidence", d.get("strength"), 15),
                ("Signal quality", _num(q.get("score")), 20),
                ("Trend", trend_tile if trend_evidence > 0 else None, 15),
                ("Momentum", momentum_tile, 10),
                ("Breakout", _num(breakout_engine.get("score")), 10),
                ("Candle behaviour", _num(ml_behaviour.get("score")), 10),
                ("Entry quality", None if existing_trade_mode else _num(entry_engine.get("score", entry_tile)), 10),
                ("Risk", risk_tile, 10),
            ]
            available_engines = [(name, float(score), weight) for name, score, weight in engine_scores if score is not None]
            unified_weight = sum(weight for _, _, weight in available_engines)
            unified_score = (round(sum(score * weight for _, score, weight in available_engines) / unified_weight)
                             if unified_weight else None)
            unified_coverage = unified_weight
            unified_score_display = "INSUFFICIENT DATA" if unified_score is None else f"{unified_score}/100"
            ml_validation = ml_validation_gate(f8.get("win_probability", {}), data_fresh=freshness)
            if not existing_trade_mode and not ambiguous:
                if freshness is not True:
                    verdict = "WAIT — STALE / UNVERIFIED DATA"
                    decision_reasons = ["Freshness is not verified; new-entry decisions are blocked."]
                elif unified_score is None or unified_coverage < 40:
                    verdict = "WAIT — INSUFFICIENT ENGINE EVIDENCE"
                    decision_reasons = ["Too few independent engine outputs are available to form a reliable unified assessment."]
                elif unified_score < 40:
                    verdict = "REJECT — UNIFIED EVIDENCE SCORE LOW"
                    decision_reasons = [f"Unified evidence score is {unified_score}/100, below the minimum review threshold of 40."]
                elif unified_score < 60:
                    verdict = "WAIT — UNIFIED EVIDENCE NOT STRONG ENOUGH"
                    decision_reasons = [f"Unified evidence score is {unified_score}/100; at least 60 is required for a trade-eligible candidate."]
                elif d.get("direction") not in ("BULLISH", "BEARISH"):
                    verdict = "WAIT — DIRECTION UNRESOLVED"
                    decision_reasons = ["Directional engine has not established a bullish or bearish thesis."]
                elif entry_tile is None:
                    verdict = "WAIT — ENTRY EVIDENCE INSUFFICIENT"
                    decision_reasons = ["Entry-readiness engine has insufficient evidence; directional strength alone cannot authorize entry."]
                elif _num(overall) is None:
                    verdict = "WAIT — TECHNICAL QUALITY UNAVAILABLE"
                    decision_reasons = ["Signal quality engine did not return a valid score."]
                elif not d.get("breakout") or not d.get("retest"):
                    verdict = "WAIT — BREAKOUT / RETEST NOT CONFIRMED"
                    decision_reasons = ["Unified score is adequate, but breakout and retest confirmation are mandatory setup gates."]
                elif (_num(overall) is not None and _num(overall) < 50) or entry_tile < 50:
                    verdict = "REJECT — SETUP QUALITY INSUFFICIENT"
                    decision_reasons = ["Unified score cannot override weak technical quality or entry readiness."]
                elif not ml_validation.get("eligible"):
                    verdict = "WAIT — ML VALIDATION: " + str(ml_validation.get("status", "UNAVAILABLE"))
                    decision_reasons = [str(ml_validation.get("reason", "ML validation did not approve this setup."))]
                else:
                    verdict = f"TRADE-ELIGIBLE CANDIDATE — {d['direction']}"
                    decision_reasons = ["Deterministic integrity, risk, setup and lifecycle checks passed.",
                                        str(ml_validation.get("reason", "ML validation passed."))]
            engine_score_lines = [
                f"{name}: {'INSUFFICIENT DATA' if score is None else f'{score:.0f}/100'}"
                for name, score, _weight in engine_scores
            ]
            unified_reasons = []
            if d.get("direction") == "INSUFFICIENT DATA":
                unified_reasons.append("Directional engine lacks sufficient valid evidence")
            elif d.get("direction") == "MIXED / SIDEWAYS":
                unified_reasons.append("Directional evidence is balanced; no decisive directional edge")
            if d.get("conflicts"):
                unified_reasons.extend(d["conflicts"])
            if not existing_trade_mode:
                if not d.get("breakout"):
                    unified_reasons.append("Breakout is not confirmed")
                if not d.get("retest"):
                    unified_reasons.append("Retest is not confirmed")
            if d["features"].get("data_fresh") is not True:
                unified_reasons.append("Freshness is stale or unverified; new-entry decision is blocked")
            if q.get("reasons"):
                unified_reasons.extend(str(x) for x in q.get("reasons", [])[:4])
            unified_reasons.extend(str(x) for x in (guardrail_engine.get("warnings", []) or [])[:4])
            if existing_trade_mode:
                unified_reasons.append("Existing trade lifecycle takes priority; no new-entry recommendation is issued")
            if ambiguous:
                unified_reasons.append("Ambiguous candle sequence requires manual audit")
            unified_reasons = list(dict.fromkeys(unified_reasons))
            if not unified_reasons:
                unified_reasons = ["Available engine evidence is directionally consistent; continue lifecycle monitoring"]
            for reason in decision_reasons:
                if reason not in unified_reasons:
                    unified_reasons.append(reason)
            decision_reasons = unified_reasons

            raw_components = components
            raw_component_total = sum(_num(v, 0) or 0 for v in raw_components.values())
            f_coverage = f8
            sector_denominator = 90 + (5 if _num(f_coverage.get("market_breadth")) is not None else 0) + (5 if _num(f_coverage.get("sector_strength")) is not None else 0)
            technical_score_note = (f"Component subtotal {raw_component_total:g}/{sector_denominator}; normalized score {q.get('score','—')}/100. "
                                    "Normalization explains why component points need not add to the displayed percentage.")

            engine_analytics_lines = [
                "ENGINE-BY-ENGINE ANALYTICS (independent outputs)",
                "1) SIGNAL QUALITY ENGINE — " + (f"{q.get('score','—')}/100 | Grade {q.get('grade','—')} | {q.get('action','—')}"),
                "   Components: " + (", ".join(f"{k.replace('_',' ').title()}={v}" for k, v in components.items()) or "Unavailable"),
                "   " + technical_score_note,
                "2) DIRECTION ENGINE — " + (f"{d['direction']} | Strength {d['strength']}/100" if d.get("strength") is not None else "INSUFFICIENT DATA"),
                f"   Bull evidence={d['bull']} | Bear evidence={d['bear']} | Neutral={d['mixed']} | Missing={d['missing']} | Coverage={d['coverage']}%",
                "3) TREND ENGINE — " + (f"{trend_tile}/100 | Evidence maturity {trend_maturity}/100" if trend_evidence > 0 else "INSUFFICIENT DATA"),
                f"   Confirmed MTF: 1H={f8.get('trend_1h','—')} | 15M={f8.get('trend_15m','—')} | 5M={f8.get('trend_5m','—')} | provisional={d['mtf_provisional']} | unavailable={d['mtf_unknown']}",
                "4) MOMENTUM ENGINE — " + (f"{momentum_tile}/100" if momentum_tile is not None else "INSUFFICIENT DATA"),
                f"   RSI={f8.get('rsi','—')} | MACD histogram={f8.get('macd_histogram','—')} | MACD directional confirmation={f8.get('macd_confirmed','UNKNOWN')}",
                "5) BREAKOUT ENGINE — " + (f"{breakout_engine.get('score')}/100 | {breakout_engine.get('label','—')}" if breakout_engine.get('score') is not None else "INSUFFICIENT DATA"),
                f"   Breakout confirmed={f8.get('breakout_confirmed','UNKNOWN')} | Retest confirmed={f8.get('retest_confirmed','UNKNOWN')}",
                "6) CANDLE PATTERN ENGINE — " + (", ".join(candle_engine.get("detected", []) or []) or candle_engine.get("status", "NO PATTERN")),
                "   Candidate patterns only; completed-candle context required; pattern alone is not entry authorization.",
                "7) CANDLE BEHAVIOUR ENGINE — " + (f"{ml_behaviour.get('behaviour','UNAVAILABLE')} | Evidence {ml_behaviour.get('score','—')}/100 | Coverage {ml_behaviour.get('coverage_pct','—')}%"),
                "   Classification source: rule-based heuristic unless a trained model is explicitly identified.",
                "8) MARKET STRUCTURE ENGINE — " + f"{structure_engine.get('regime','UNKNOWN')} | {structure_engine.get('structure','UNKNOWN')} | Strength {structure_engine.get('trend_strength','UNKNOWN')}",
                "   " + ("; ".join(structure_engine.get("notes", []) or []) or "Completed-candle structure assessment"),
                "9) ENTRY QUALITY ENGINE — " + (f"{entry_engine.get('score','—')}/100 | {entry_engine.get('label','—')}" if not existing_trade_mode else "NOT APPLICABLE — EXISTING TRADE (pre-entry score not reused)"),
                "   Strengths: " + ("; ".join(entry_engine.get("strengths", []) or []) or "None recorded"),
                "   Risks: " + ("; ".join(entry_engine.get("risks", []) or []) or "None recorded"),
                "10) RISK ENGINE — " + (f"{risk_tile}/100" if risk_tile is not None else "INSUFFICIENT DATA"),
                "   R:R=" + str(f8.get("rr_t1", "—")) + " | Stop=" + str(signal.get("sl", "—")) + " | ATR=" + str(f8.get("atr_pct", "—")) + "%",
                "11) GUARDRAIL ENGINE — " + str(guardrail_engine.get("decision", "UNAVAILABLE")),
                "   " + ("; ".join(guardrail_engine.get("warnings", []) or []) or "No guardrail warnings"),
                "12) DATA INTEGRITY ENGINE — " + f"{d['integrity_status']} | Feature coverage {d['coverage']}% | Last candle {f8.get('last_candle_time','UNAVAILABLE')} | Age {f8.get('data_age_minutes','—')} min",
                "13) ML OUTCOME MODEL — " + str((f8.get("ml_prediction", {}) or {}).get("predicted_class") or (f8.get("ml_prediction", {}) or {}).get("reason", "NOT TRAINED / UNAVAILABLE")),
                "   Candle behaviour classification is separate from the calibrated T1 outcome forecast.",
                "14) WIN PROBABILITY ENGINE — " + winp_display,
                "   " + ("Pre-entry probability is intentionally hidden after entry trigger. " if existing_trade_mode else "") + str(f8.get("win_probability", {}).get("reason", "No trained probability model")),
                "15) ML VALIDATION ENGINE — " + ("NOT APPLICABLE — EXISTING TRADE" if existing_trade_mode else str(ml_validation.get("status", "UNAVAILABLE"))),
                "   " + ("Post-entry lifecycle is governed by audited execution evidence." if existing_trade_mode else str(ml_validation.get("reason", "ML validation unavailable."))),
            ]

            # Split the numbered engine diagnostics into separate UI cards.
            engine_title_map = {
                1: "SIGNAL QUALITY ENGINE", 2: "DIRECTIONAL EVIDENCE ENGINE",
                3: "TREND ENGINE", 4: "MOMENTUM ENGINE", 5: "BREAKOUT ENGINE",
                6: "CANDLE PATTERN ENGINE", 7: "CANDLE BEHAVIOUR ENGINE",
                8: "MARKET STRUCTURE ENGINE", 9: "ENTRY QUALITY ENGINE",
                10: "RISK ENGINE", 11: "GUARDRAIL ENGINE",
                12: "DATA INTEGRITY ENGINE", 13: "ML OUTCOME MODEL",
                14: "WIN PROBABILITY ENGINE", 15: "ML VALIDATION ENGINE",
            }
            grouped_engine_text = {}
            active_engine = None
            for engine_line in engine_analytics_lines:
                head, sep, tail = engine_line.partition(") ")
                if sep and head.isdigit() and int(head) in engine_title_map:
                    active_engine = engine_title_map[int(head)]
                    grouped_engine_text[active_engine] = tail
                elif active_engine:
                    grouped_engine_text[active_engine] += "\n" + engine_line
            for engine_title, engine_label in getattr(self, "v8_engine_labels", {}).items():
                engine_body = grouped_engine_text.get(engine_title, "Engine evidence unavailable.")
                engine_label.text = "[color=#E2E8F0]" + escape_markup(engine_body) + "[/color]"

            def score_grade(score):
                if score is None: return "UNGRADED"
                try: score = int(score)
                except Exception: return "UNGRADED"
                return "A" if score >= 85 else "B" if score >= 70 else "C" if score >= 55 else "D" if score >= 40 else "F"
            thesis_grade = score_grade(d["strength"])
            entry_grade = score_grade(entry_tile)
            insight_lines = [
                f"DIRECTIONAL THESIS: {d['direction']} | {str(d['strength']) if d['strength'] is not None else 'INSUFFICIENT DATA'}/100 | Grade {thesis_grade} (heuristic)",
                f"ENTRY READINESS: {('INSUFFICIENT DATA' if entry_tile is None else str(entry_tile) + '/100 | Grade ' + entry_grade)}",
                f"PRE-ENTRY OPPORTUNITY: {v8_opportunity_display} (not applicable after entry; not probability)",
                f"V3.1 QUALITY SCORE: {overall}/100 • Grade {q.get('grade','—')}",
                f"V8 DIRECTION: {d['direction']} {d['arrow']} • Evidence strength {str(d['strength']) if d['strength'] is not None else 'INSUFFICIENT DATA'} (not win probability)",
                f"MTF: {d['aligned']}/3 timeframes aligned with direction",
                f"SETUP: Breakout {'✓' if d['breakout'] else '—'} | Retest {'✓' if d['retest'] else '—'}",
                f"TRADE LIFECYCLE STATE: {verdict}",
                f"V8 MODE: {'POST-ENTRY MANAGEMENT' if existing_trade_mode else 'PRE-ENTRY EVALUATION'}",
                "DECISION REASONS: " + "; ".join(decision_reasons),
                f"DATA INTEGRITY: {d['integrity_status']} • FEATURE COVERAGE: {d['coverage']}%",
                f"LINKED TRADE FLAGS: ENTRY={entry_triggered} | T1={t1_hit} | T2={t2_hit} | SL={sl_hit} | AMBIGUOUS={ambiguous}",
                "INTEGRITY EXPLANATION: Coverage measures available weighted features; PARTIAL DATA may still occur when warnings or candle/history limitations exist.",
                f"ANALYTICAL FLAGS: {'; '.join(d['conflicts'] + ([d.get('momentum_divergence')] if d.get('momentum_divergence') else [])) if (d['conflicts'] or d.get('momentum_divergence')) else 'None detected'}",
                f"FEATURE COVERAGE: Trend {('available' if trend_tile is not None else 'insufficient')} | Momentum {('available' if momentum_tile is not None else 'insufficient')} | Entry {('available' if entry_tile is not None else 'insufficient')} | Risk {('available' if risk_tile is not None else 'insufficient')}",
                f"TREND SCORE METHOD: fixed-scale evidence score (MTF 40 + EMA structure/separation 30 + slope 10 + structure 20); TREND EVIDENCE MATURITY: {trend_maturity}/100",
                "DATA QUALITY: feature coverage is separate from evidence maturity and history sufficiency; warnings can mark evidence PARTIAL despite 100% feature coverage.",
                "MOMENTUM CONFLICT: " + (d.get("momentum_divergence") or "None detected; MACD sign alone does not prove swing divergence"),
                "SCORE RECONCILIATION: " + score_reconciliation,
                "SCORE DEFINITIONS: Directional thesis=direction evidence; Trend tile=trend strength; Momentum=momentum evidence; Entry readiness=confirmation/readiness; Risk=relative risk evidence. Thesis and entry readiness are graded separately; scores are not probabilities.",
                "SCORE STATES: 0 means no positive contribution from that component; it does NOT automatically mean missing data. Missing/unavailable values are shown as INSUFFICIENT DATA.",
                "DATA FRESHNESS: " + ("PASS — timestamp and data age verified" if freshness is True else "STALE / UNVERIFIED — new entries are blocked; existing trade outcome remains governed by lifecycle evidence"),
                "LAST CANDLE: " + str(last_candle_diag or "UNAVAILABLE") +
                " | DATA AGE: " + str(data_age_diag if data_age_diag is not None else "UNAVAILABLE") + " minutes",
            ]
            insight_lines.extend([
                "",
                "UNIFIED DECISION ENGINE",
                f"UNIFIED EVIDENCE SCORE: {unified_score_display} | Engine coverage: {unified_coverage}/100 | weighted available-engine synthesis (not probability)",
                f"FINAL DECISION: {verdict}",
                "DECISION REASONS:",
                *[f"• {reason}" for reason in unified_reasons],
                "ENGINE SCORE SUMMARY:",
                *[f"• {line}" for line in engine_score_lines],
                "",
                *engine_analytics_lines,
            ])
            if hasattr(self, "scanner_v8_decision_label"):
                self.scanner_v8_decision_label.text = "[color=#FBBF24][b]" + escape_markup(str(verdict)) + "[/b][/color]"
            if hasattr(self, "scanner_v8_opportunity_label"):
                self.scanner_v8_opportunity_label.text = "[color=#CBD5E1]Unified decision score: " + str(unified_score_display) + f" • coverage {unified_coverage}/100 • heuristic, not probability[/color]"
            self.scanner_v8_insights.text = "[color=#E2E8F0]" + escape_markup("\n".join(insight_lines)) + "[/color]"
            self.scanner_v8_output.text = f"[color=#E2E8F0]{escape_markup(report_text)}[/color]"
            # Mirror live text into the dedicated V8 REPORT tab.
            self.v8_report_insights.text = self.scanner_v8_insights.text
            self.v8_report_technical.text = self.scanner_v8_output.text
            self.scanner_v8_title.text = f"[color=#E2E8F0]{escape_markup(signal.get('stock','—'))} • V8 auto-linked to current Signal Doctor report[/color]"
            if hasattr(self, "v8_report_identity"):
                self.v8_report_identity.text = self.scanner_v8_title.text
        except Exception as exc:
            write_crash_log("SCANNER V8 AUTO REPORT", exc)
            safe_error = escape_markup(str(exc) or exc.__class__.__name__)
            # Clear dependent visuals on failure: don't leave stale charts/tiles beside new errors.
            for chart_name in ("scanner_v8_direction_pie", "scanner_v8_mtf_pie", "scanner_v8_pattern_pie"):
                chart = getattr(self, chart_name, None)
                if chart is not None:
                    try:
                        chart.set_data([], "Analysis unavailable", "Refresh after correcting the render/data issue")
                    except Exception:
                        pass
            for engine_label in getattr(self, "v8_engine_labels", {}).values():
                try: engine_label.text = "[color=#F87171]Engine analysis unavailable; refresh after validation.[/color]"
                except Exception: pass
            for label in getattr(self, "scanner_v8_score_labels", {}).values():
                try:
                    label.text = "[color=#CBD5E1][b]INSUFFICIENT DATA[/b][/color]"
                except Exception:
                    pass
            if hasattr(self, "scanner_v8_decision_label"):
                self.scanner_v8_decision_label.text = "[color=#FBBF24][b]WAIT — ANALYSIS FAILED[/b][/color]"
            if hasattr(self, "scanner_v8_opportunity_label"):
                self.scanner_v8_opportunity_label.text = "[color=#94A3B8]Unified decision score unavailable[/color]"
            if hasattr(self, "scanner_v8_insights"):
                self.scanner_v8_insights.text = "[color=#F87171]Analysis failed safely. Refresh after validation; stale values cleared.[/color]"
            self.scanner_v8_output.text = f"[color=#F87171]V8 report rendering failed: {safe_error}\nPrevious analysis cleared to prevent misleading display.[/color]"
            self.v8_report_insights.text = self.scanner_v8_insights.text
            self.v8_report_technical.text = self.scanner_v8_output.text

    def scanner_v8_clear(self, *_):
        self.scanner_v8_output.text = "V8 uses Signal Doctor's latest validated report; no separate scanner input fields."
        self.v8_report_insights.text = self.scanner_v8_insights.text
        self.v8_report_technical.text = self.scanner_v8_output.text
        for chart in (self.scanner_v8_direction_pie, self.scanner_v8_mtf_pie, self.scanner_v8_pattern_pie):
            chart.set_data([], "Waiting for report", "No linked signal data")
        for engine_label in getattr(self, "v8_engine_labels", {}).values():
            engine_label.text = "[color=#94A3B8]Waiting for validated evidence.[/color]"
        for label in getattr(self, "scanner_v8_score_labels", {}).values():
            label.text = "[color=#CBD5E1][b]— / 100[/b][/color]"
        if hasattr(self, "scanner_v8_decision_label"):
            self.scanner_v8_decision_label.text = "[color=#CBD5E1][b]WAITING FOR ANALYSIS[/b][/color]"
        if hasattr(self, "scanner_v8_opportunity_label"):
            self.scanner_v8_opportunity_label.text = "[color=#94A3B8]Unified decision score: —/100 • heuristic, not probability[/color]"
        if hasattr(self, "scanner_v8_insights"):
            self.scanner_v8_insights.text = "Waiting for a validated Signal Doctor report."

    def set_output(self, text):
        self.activity_text = text
        # V3.1: always escape, so "[" / "]" in errors or reports can't break Kivy markup.
        self.output.text = f"[color=#94A3B8]{escape_markup(text)}[/color]"
        up = text.strip().upper()
        if up.startswith(("ERROR:", "VALIDATION ERROR:", "REFRESH ERROR:")) or "\nERROR —" in up:
            self.header_badge.update("ERROR", THEME["red_dark"])
        elif up.startswith(("FETCHING LIVE", "PLEASE WAIT", "PREVIOUS LIVE REQUEST")):
            self.header_badge.update("WORKING", "#B45309")
        elif up.startswith(("REQUEST COMPLETED", "LIVE REQUEST COMPLETED")):
            self.header_badge.update("DONE", THEME["blue_dark"])
        else:
            # Header, Dashboard and Watchlist share the same active-lifecycle count.
            try:
                active_count = len(self._active_watchlist_rows())
            except Exception:
                active_count = sum(
                    1 for sig in (getattr(self, "signals", []) or [])
                    if isinstance(sig, dict) and not lifecycle_finalized(sig)
                    and str(sig.get("status", "ACTIVE") or "ACTIVE").upper()
                        not in {"CANCELLED", "REJECTED", "EXPIRED", "ARCHIVED", "DELETED", "AUDIT_PENDING"}
                )
            self.header_badge.update(f"{active_count} ACTIVE", THEME["blue_dark"])

    def set_network_state(self, busy):
        self.busy = busy
        for b in self.network_buttons:
            b.disabled = busy
            b.opacity = 0.55 if busy else 1.0

    def run_background(self, worker, silent=False):
        if self.busy:
            if not silent:
                self.set_output("Previous live request in progress...")
            return
        self.set_network_state(True)
        if not silent:
            self.set_output("Fetching live candles...")
        starting_text = self.activity_text

        def finish(*_):
            self.set_network_state(False)
            # Only replace the loading text if the worker did not publish a result.
            if self.activity_text == starting_text:
                self.set_output("Live request completed." if not silent else "Request completed.")

        def wrapped():
            try:
                worker()
            except Exception as exc:
                write_crash_log("BACKGROUND REQUEST", exc)
                msg = friendly_error(exc)
                Clock.schedule_once(lambda *_: self.set_output(f"Error: {msg}"), 0)
            finally:
                Clock.schedule_once(finish, 0)

        threading.Thread(target=wrapped, daemon=True).start()

    def paste_token(self):
        self.set_output("Upstox token configuration is app-owner managed; no token entry UI is available.")

    def save_token(self):
        self.set_output("Upstox token configuration is app-owner managed. Use the secure shared-token provisioning script.")

    def load_token(self, silent=False):
        try:
            token_value = Storage.load_token()
            if not silent:
                self.set_output(
                    "Shared Upstox token is configured (value hidden)." if token_value
                    else "Shared Upstox token is not configured. App owner must provision it."
                )
            return token_value
        except Exception as exc:
            if not silent:
                self.set_output("Shared Upstox token unavailable: " + friendly_error(exc))
            return ""

    def get_upstox_token(self):
        """Resolve the token for a request without rendering it in the UI."""
        if not getattr(self, "firebase", None) or not self.firebase.is_authenticated:
            raise RuntimeError("Sign in before using Upstox market data.")
        return Storage.load_token()

    def set_input_mode(self, mode):
        self.input_mode = mode
        if mode != "MANUAL" and not self.import_panel.children:
            for child in getattr(self, "_import_children", []):
                self.import_panel.add_widget(child)
        if mode == "MANUAL":
            if self.import_panel.children:
                self._import_children = list(reversed(self.import_panel.children))
                self.import_panel.clear_widgets()
            self.import_panel.height = 0
            self.import_panel.opacity = 0
            self.import_hint.text = "[color=#64748B][size=10sp]Manual entry selected.[/size][/color]"
            self.set_output("Manual mode active.")
        elif mode == "PASTE":
            self.import_panel.height = dp(160)
            self.import_panel.opacity = 1
            self.import_hint.text = "[color=#64748B][size=10sp]Paste signal text and parse.[/size][/color]"
            self.set_output("Paste mode active.")
        else:
            self.import_panel.height = dp(160)
            self.import_panel.opacity = 1
            self.import_hint.text = "[color=#F59E0B][size=10sp]Scanner-ready hook active.[/size][/color]"
            self.set_output("Scanner mode active.")

    def set_direction(self, direction):
        self.direction_value = direction
        if hasattr(self, "long_button"):
            self.long_button.background_color = rgba("#064E3B" if direction == "LONG" else "#101010")
            self.short_button.background_color = rgba("#7F1D1D" if direction == "SHORT" else "#101010")
        if hasattr(self, "direction_hint"):
            self.direction_hint.text = f"[b][color={THEME['green'] if direction == 'LONG' else THEME['red']}]Side: {direction}[/color][/b]"

    def _raw_form(self):
        return {k: w.text.strip() for k, w in self.fields.items()} | {"direction": self.direction_value}

    def read_form(self):
        return build_signal(self._raw_form())

    def fill_form(self, s):
        self.direction_value = s.get("direction", "LONG")
        for key in ("stock", "signal_time", "entry", "sl", "t1", "t2"):
            if key in self.fields:
                value = s.get(key, "")
                self.fields[key].text = "" if value is None else (fmt(value) if key in ("entry", "sl", "t1", "t2") and value != "" else str(value))
        self.fields["signal_date"].text = s.get("signal_date", now_ist().strftime("%Y-%m-%d"))
        self.set_direction(self.direction_value)

    def load_scanner_signal(self, signal_dict):
        if not isinstance(signal_dict, dict):
            raise ValueError("Scanner signal must be a dictionary")
        signal = build_signal(signal_dict)
        self.fill_form(signal)
        self.set_input_mode("SCANNER")
        self.preview_current()
        return signal

    def paste_to_import(self):
        self.import_input.text = Clipboard.paste().strip()
        self.set_output("Clipboard pasted.")

    def preview_import(self):
        try:
            signal = parse_signal_text(self.import_input.text)
            self.fill_form(signal)
            self.pending_signal = signal
            self.preview_current()
            self.set_output("Signal parsed successfully. Confirm & Validate.")
        except Exception as exc:
            self.pending_signal = None
            self.set_output(f"Import error: {exc}")

    def preview_current(self):
        try:
            signal = self.read_form()
            self.pending_signal = signal
            rr1 = abs(signal["t1"] - signal["entry"]) / abs(signal["entry"] - signal["sl"])
            rr2 = (abs(signal["t2"] - signal["entry"]) / abs(signal["entry"] - signal["sl"])) if signal["t2"] is not None else None
            text = (f"[b]PREVIEW — {escape_markup(signal['stock'])} | {signal['direction']}[/b]\n"
                    f"Entry {signal['entry']:.2f} | SL {signal['sl']:.2f} | T1 {signal['t1']:.2f}"
                    + (f" | T2 {signal['t2']:.2f}" if signal['t2'] is not None else "")
                    + f"\nR:R T1 {rr1:.2f}:1" + (f" | T2 {rr2:.2f}:1" if rr2 is not None else ""))
            self.preview_label.text = text
            self.set_output("Preview passed local checks.")
            return signal
        except Exception as exc:
            self.pending_signal = None
            self.preview_label.text = f"[color={THEME['red']}]Error: {escape_markup(str(exc))}[/color]"
            self.set_output(f"Validation error: {exc}")
            return None

    def clear_form(self):
        self.pending_signal = None
        for key, w in self.fields.items():
            w.text = "" if key != "signal_date" else now_ist().strftime("%Y-%m-%d")
        self.set_direction("LONG")
        self.preview_label.text = "[color=#64748B]Form cleared.[/color]"
        self.set_output("Form cleared.")

    def upsert(self, signal):
        """Insert a new immutable trade, or return the existing exact trade unchanged."""
        incoming_id = str(signal.get("signal_id") or signal.get("id") or "")
        if not incoming_id:
            raise ValueError("Signal has no immutable signal_id")
        immutable_fields = ("stock", "direction", "signal_date", "signal_time",
                            "entry", "sl", "t1", "t2")
        incoming_key = tuple(str(signal.get(k, "")) for k in immutable_fields)
        with self.lock:
            for item in self.signals:
                existing_id = str(item.get("signal_id") or item.get("id") or "")
                existing_key = tuple(str(item.get(k, "")) for k in immutable_fields)
                if existing_id == incoming_id or existing_key == incoming_key:
                    return item
            self.signals.append(signal)
            Storage.save_signals(self.signals)
            return signal

    def confirm_and_validate(self):
        signal = self.preview_current()
        if signal is None:
            return
        signal = self.upsert(signal)
        self.pending_signal = signal
        try:
            token = self.get_upstox_token()
        except Exception as exc:
            self.set_output("Upstox token unavailable: " + friendly_error(exc))
            return
        self.run_background(lambda: self._validate_worker(signal, token))

    def validate_current(self):
        self.confirm_and_validate()

    def _ensure_symbols_async(self):
        if UpstoxClient._symbol_map is not None or getattr(self, "_loading_symbols", False):
            return
        self._loading_symbols = True

        def work():
            try:
                UpstoxClient()._load_map()
            except Exception as exc:
                write_crash_log("SYMBOL LOAD", exc)
            finally:
                self._loading_symbols = False

        threading.Thread(target=work, daemon=True).start()

    def update_stock_suggestions(self, widget, text):
        box = getattr(self, "stock_suggestion_box", None)
        if box is None:
            return
        box.clear_widgets()
        q = text.strip().upper()
        if len(q) < 2:
            return
        if UpstoxClient._symbol_map is None:
            self._ensure_symbols_async()
            return
        for symbol in [x for x in UpstoxClient._symbol_map if x.startswith(q)][:2]:
            box.add_widget(self.button(symbol, lambda v=symbol: self.select_stock(v),
                                       "#101010", small=True))

    def select_stock(self, symbol):
        self.fields["stock"].text = symbol
        self.stock_suggestion_box.clear_widgets()
        self.fields["entry"].focus = True

    def _validate_worker(self, signal, token):
        try:
            report = self.validate_signal(signal, token)
            Clock.schedule_once(lambda *_: self.apply_result(signal, report), 0)
            # Once a signal has been accepted and validated, keep the global tracker running.
            Clock.schedule_once(lambda *_: self.auto_start(), 0)
        except Exception as exc:
            write_crash_log("VALIDATE", exc)
            msg = friendly_error(exc)
            Clock.schedule_once(lambda *_: self.set_output(f"Error: {msg}"), 0)

    def validate_signal(self, signal, token):
        if str(signal.get("direction", "")).upper() != "LONG":
            raise ValueError("LONG-only policy: SHORT signals are disabled")
        lifecycle_defaults(signal)
        if lifecycle_finalized(signal):
            raise ValueError("This signal is finalized and locked. Create a new signal with a new ID for a new trade.")
        if signal.get("session_state") == "CLOSED" or signal.get("status") == "AUDIT_PENDING":
            raise ValueError("This signal is awaiting EOD audit. Live validation is stopped after session close.")
        client = UpstoxClient(token)
        details = client.resolve_instrument_details(signal["stock"])
        instrument_key = details["instrument_key"]
        tick = safe_float(details.get("tick_size", 0), 0.0)
        # V3.1: shared signal dict is mutated only while holding the lock.
        with self.lock:
            signal["instrument_key"] = instrument_key
            signal["tick_size"] = tick
        tick_warnings = []
        if tick > 0:
            for level_name, level_key in (("Entry", "entry"), ("SL", "sl"), ("T1", "t1"), ("T2", "t2")):
                value = signal.get(level_key)
                if value is not None and not is_price_on_tick(value, tick):
                    tick_warnings.append(f"{level_name} {fmt(value)} is not aligned to instrument tick {tick:g}")
        else:
            tick_warnings.append("Instrument tick size unavailable; price-step validation skipped")
        signal_day = str(signal.get("signal_date", ""))
        if signal_day == now_ist().strftime("%Y-%m-%d"):
            candles = client.fetch_5min_candles(instrument_key)
        else:
            candles = client.fetch_historical_1min_candles(instrument_key, signal_day)
        one_minute_candles = getattr(client, "last_1m_candles", [])
        one_minute_fetch_seconds = getattr(client, "last_1m_fetch_seconds", None)
        hourly_candles, hourly_fetch_warning = None, ""
        try:
            hourly_candles = client.fetch_hourly_candles(instrument_key)
        except Exception as hourly_exc:
            hourly_fetch_warning = "Historical 1H fetch failed: " + friendly_error(hourly_exc)
            write_crash_log("HOURLY HISTORY", hourly_exc)
        try:
            ltp = client.fetch_ltp(instrument_key)
        except Exception:
            ltp = None
        policy = self.settings["post_t1_policy"]
        report = CandleValidator(policy).validate(signal, candles, ltp=ltp)
        report["validation_snapshot_state"] = canonical_validation_state(report)
        # Setup cancellation is a lifecycle/execution state, not a final outcome.
        if report["validation_snapshot_state"] == "SETUP_INVALIDATED_BEFORE_ENTRY":
            report["verdict"] = "INVALIDATED — STOP BREACHED BEFORE ENTRY"
            report["status"] = "SETUP INVALIDATED BEFORE ENTRY · EOD AUDIT PENDING"
        report["post_t1_policy"] = policy
        report["ltp_available"] = ltp is not None
        report["last_candle_time"] = candles[-1].get("timestamp", "") if candles else ""
        signal["market_data_asof"] = report["last_candle_time"] or signal.get("market_data_asof")
        signal.setdefault("frozen_levels", {k: signal.get(k) for k in ("entry", "sl", "t1", "t2")})
        # Preserve source event times separately from processing time.
        signal["entry_triggered"] = bool(report.get("entry_triggered"))
        signal["t1_hit"] = bool(report.get("t1_hit"))
        signal["t2_hit"] = bool(report.get("t2_hit"))
        signal["sl_hit"] = bool(report.get("sl_hit"))
        signal["post_t1_stop_hit"] = bool(report.get("post_t1_stop_hit"))
        signal["ambiguous_sequence"] = bool(report.get("ambiguous_sequence"))
        if report.get("entry_triggered"):
            signal["entry_triggered_at"] = report.get("entry_trigger_time") or signal.get("entry_triggered_at")
        for _field, _report_key in (("t1_hit_at", "t1_hit_time"), ("t2_hit_at", "t2_hit_time"),
                                    ("sl_hit_at", "sl_hit_time"), ("post_t1_stop_time", "post_t1_stop_time")):
            if report.get(_report_key):
                signal[_field] = report.get(_report_key)
        report["outcome_data_source"] = "COMPLETED_5M_AGGREGATED_FROM_1M"
        report["gtei_version"] = GTEI_VERSION
        report["event_time_display_timezone"] = "Asia/Kolkata"
        report["event_time_storage_timezone"] = "UTC"
        report["event_time_resolution"] = "CANDLE_BASED_5M"
        # Persist candle-by-candle evidence for the signal lifecycle (append/merge by candle timestamp).
        try:
            evidence_rows = build_candle_lifecycle(signal, candles)
            sid = str(signal.get("signal_id") or signal.get("id") or "")
            if sid and evidence_rows:
                with self.lock:
                    old = self.candle_evidence.get(sid, [])
                    merged = {str(x.get("timestamp")): x for x in old if x.get("timestamp")}
                    for row in evidence_rows: merged[str(row.get("timestamp"))] = row
                    self.candle_evidence[sid] = [merged[k] for k in sorted(merged)]
                    _save_candle_evidence(self.candle_evidence)
                report["candle_evidence_count"] = len(self.candle_evidence.get(sid, []))
                report["candle_evidence"] = self.candle_evidence.get(sid, [])
        except Exception as track_exc:
            write_crash_log("5M CANDLE EVIDENCE", track_exc)
            report["candle_evidence_error"] = str(track_exc)
        # Preserve authoritative 1-minute OHLCV separately for 3/5/10 sequence analysis.
        report["_chart_candles_1m"] = [dict(x) for x in one_minute_candles]
        try:
            sid_1m = str(signal.get("signal_id") or signal.get("id") or "")
            if sid_1m and one_minute_candles:
                one_map = _load_json_map(CANDLE_1M_TRACK_FILE)
                old_1m = {str(x.get("timestamp") or x.get("dt")):x for x in one_map.get(sid_1m,[]) if isinstance(x,dict)}
                for x in one_minute_candles:
                    old_1m[str(x.get("timestamp") or x.get("dt"))] = {k:(v.isoformat() if isinstance(v,datetime) else v) for k,v in x.items()}
                one_map[sid_1m] = [old_1m[k] for k in sorted(old_1m)]
                _save_json_map(CANDLE_1M_TRACK_FILE, one_map)
        except Exception as seq_store_exc:
            write_crash_log("1M SEQUENCE EVIDENCE SAVE", seq_store_exc)
        report["data_pipeline"] = {"master_interval":"1M", "master_candle_count":len(one_minute_candles),
            "derived_5m_count":len(candles), "last_1m_timestamp":one_minute_candles[-1].get("timestamp","") if one_minute_candles else "",
            "last_5m_timestamp":candles[-1].get("timestamp","") if candles else "",
            "fetch_duration_seconds":one_minute_fetch_seconds, "aggregation":"NSE-open-aligned; complete bars only"}
        if ltp is None:
            report["feed_status"] = "LTP_UNAVAILABLE"
            report["reasons"].append("Live LTP unavailable; candle-derived outcome evidence is retained, but live assessment is suspended")
            if not is_final_verdict(report.get("verdict", ""), signal.get("t2")):
                report["verdict"] = "DATA FEED DEGRADED — CANDLE SNAPSHOT ONLY"
                report["status"] = "LIVE ASSESSMENT SUSPENDED"
                report["live_score"] = report["live_t1_chance"] = None
                report["live_t2_chance"] = report["live_sl_risk"] = None
        else:
            report["feed_status"] = "LIVE"
        report["execution_warnings"] = tick_warnings
        report["instrument_tick_size_rupees"] = tick
        if tick_warnings:
            report["reasons"].extend(tick_warnings)
            # Missing/untrusted instrument metadata is NOT proof that price levels
            # are invalid. Only a positively identified off-tick level can block
            # execution; preserve the actual candle-derived outcome.
            tick_is_known = tick > 0
            hard_tick_mismatch = tick_is_known and any(("off tick" in str(w).lower()) or ("tick mismatch" in str(w).lower()) or ("not aligned" in str(w).lower()) for w in tick_warnings)
            report["execution_valid"] = not hard_tick_mismatch
            report["tick_validation"] = "MISMATCH" if hard_tick_mismatch else "UNAVAILABLE_OR_WARNING"
            if hard_tick_mismatch and not is_final_verdict(report.get("verdict",""), signal.get("t2")):
                report["verdict"] = "EXECUTION BLOCKED — TICK SIZE MISMATCH"
                report["status"] = "EXECUTION INVALID"
        else:
            report["execution_valid"] = True
            report["tick_validation"] = "PASS"

        # Technical quality + intelligence. V3.1: each layer has its own try/except so a
        # failure in one analytics engine can no longer wipe out the quality grade,
        # features and guardrails of the others.
        now_ref = now_ist()
        closed_candles = [c for c in candles if c["dt"] + timedelta(minutes=5) <= now_ref]
        quality_features = {}
        try:
            quality_features = features_from_5m_candles(signal, candles, hourly_candles)
            # Add execution-level 1M evidence using completed bars only; retain the
            # 5M-derived feature set as the main technical scoring basis.
            now_gate = now_ist()
            closed_1m = [c for c in one_minute_candles if isinstance(c.get("dt"), datetime)
                         and c["dt"] + timedelta(minutes=1) <= now_gate]
            quality_features["master_1m_count"] = len(one_minute_candles)
            quality_features["closed_1m_count"] = len(closed_1m)
            quality_features["last_1m_timestamp"] = one_minute_candles[-1].get("timestamp", "") if one_minute_candles else ""
            quality_features["candlestick_patterns_1m"] = candle_pattern_engine(closed_1m, signal.get("direction", "LONG"))
            quality_features["breakout_strength_1m"] = breakout_strength_engine(closed_1m, signal.get("direction", "LONG"))
            if hourly_fetch_warning:
                quality_features.setdefault("feature_warnings", []).append(hourly_fetch_warning)
            report["technical_quality"] = evaluate_signal(quality_features)
            report["technical_features"] = quality_features
        except Exception as quality_exc:
            write_crash_log("QUALITY ENGINE", quality_exc)
            report["technical_quality"] = {
                "score": 0, "grade": "UNGRADED", "action": "QUALITY UNAVAILABLE",
                "direction": signal.get("direction", "LONG"), "components": {},
                "reasons": ["Technical scoring error: " + str(quality_exc)],
                "gates_passed": False, "score_is_probability": False,
            }
            report["technical_features"] = quality_features
        # V5.4.45: central pre-entry ML validation. Existing lifecycle outcomes remain authoritative.
        if report.get("entry_triggered") or report.get("t1_hit") or report.get("t2_hit") or report.get("sl_hit"):
            ml_validation = {"status": "POST_ENTRY_NOT_APPLICABLE", "eligible": True, "applicable": False,
                             "reason": "Existing trade lifecycle is governed by observed candle and execution evidence."}
        else:
            ml_validation = ml_validation_gate(quality_features.get("win_probability", {}),
                                               data_fresh=quality_features.get("data_fresh"))
            ml_validation["applicable"] = True
        report["ml_validation"] = ml_validation
        # V5.4.53: keep probability agreement separate from ML approval.
        # MATCHED means the two probabilities agree; it does NOT mean the setup passed ML.
        if signal.get("zone_id"):
            zone_p = safe_float(signal.get("profit_zone_p_t1"), None)
            validation_p = safe_float((quality_features.get("win_probability") or {}).get("probability_pct"), None)
            zone_pct = zone_p * 100.0 if zone_p is not None and 0.0 <= zone_p <= 1.0 else None
            validation_pct = validation_p if validation_p is not None and 0.0 <= validation_p <= 100.0 else None
            if zone_pct is not None and validation_pct is not None:
                delta = abs(zone_pct - validation_pct)
                probabilities_agree = delta <= 25.0
                alignment_status = "MATCHED" if probabilities_agree else "DIVERGENT"
                alignment_reason = ("Zone and validation probabilities agree within 25 percentage points."
                                    if probabilities_agree else
                                    "Zone and validation T1 probabilities differ by more than 25 percentage points.")
            else:
                delta = None
                probabilities_agree = False
                alignment_status = "UNAVAILABLE"
                missing = []
                if zone_pct is None: missing.append("zone probability")
                if validation_pct is None: missing.append("validation probability")
                alignment_reason = "Missing or invalid " + " and ".join(missing) + "."
            ml_eligible = ml_validation.get("eligible") is True
            trade_eligible = bool(probabilities_agree and ml_eligible)
            zone_alignment = {
                "status": alignment_status,
                "probabilities_agree": probabilities_agree,
                "ml_eligible": ml_eligible,
                "trade_eligible": trade_eligible,
                # Backward-compatible field: means combined trade eligibility.
                "eligible": trade_eligible,
                "zone_t1_probability_pct": None if zone_pct is None else round(zone_pct, 1),
                "validation_t1_probability_pct": None if validation_pct is None else round(validation_pct, 1),
                "absolute_delta_pct_points": None if delta is None else round(delta, 1),
                "max_allowed_delta_pct_points": 25.0,
                "zone_model_version": signal.get("zone_model_version"),
                "reason": alignment_reason,
                "eligibility_reason": ("Probability agreement and ML gate both passed." if trade_eligible else
                    "Probability agreement passed; ML gate: " + str(ml_validation.get("status", "UNKNOWN"))
                    if probabilities_agree else alignment_reason),
            }
            report["zone_probability_alignment"] = zone_alignment
            ml_validation["zone_alignment"] = zone_alignment
            # Do not overwrite ML_REVIEW / ML_REJECT / model-integrity statuses with a
            # fabricated mismatch. A mismatch is represented only by the alignment object.
            if not probabilities_agree:
                ml_validation["eligible"] = False
                if alignment_status == "DIVERGENT":
                    ml_validation["zone_alignment_blocked"] = True
            signal["zone_probability_alignment"] = zone_alignment
            signal["profit_zone_alignment"] = trade_eligible
        direction = signal.get("direction", "LONG")
        try:
            report["decision_guardrails"] = decision_guardrails(quality_features, direction)
        except Exception as exc:
            write_crash_log("GUARDRAILS", exc)
            report["decision_guardrails"] = {"warnings": ["Guardrail engine error: " + str(exc)],
                                              "tags": [], "decision": "UNKNOWN"}
        try:
            report["excursion_intelligence"] = excursion_metrics(signal, report)
        except Exception as exc:
            write_crash_log("EXCURSION", exc)
            report["excursion_intelligence"] = {}
        try:
            report["pattern_decision_intelligence"] = pattern_decision_intelligence(
                quality_features, report["technical_quality"], report["decision_guardrails"], report)
            report["decision_guardrails"]["tags"] = sorted(set(
                report["decision_guardrails"].get("tags", []) +
                report["pattern_decision_intelligence"].get("cause_tags", [])))
        except Exception as exc:
            write_crash_log("PATTERN INTELLIGENCE", exc)
            report["pattern_decision_intelligence"] = {}
        try:
            report["v3_intelligence"] = v3_intelligence_engine(quality_features, signal, report, closed_candles)
        except Exception as exc:
            write_crash_log("V3 INTELLIGENCE", exc)
            report["v3_intelligence"] = {}
        try:
            report["decision_consistency"] = decision_consistency_audit(
                quality_features, report.get("technical_quality", {}),
                report.get("decision_guardrails", {}), report, signal)
        except Exception as consistency_exc:
            write_crash_log("DECISION CONSISTENCY", consistency_exc)
            report["decision_consistency"] = {"conflicts": ["Decision consistency audit unavailable: " + str(consistency_exc)]}
        report["price_reference"] = ("LIVE_LTP" if ltp is not None else "LAST_COMPLETED_CANDLE_CLOSE")
        report["live_price_available"] = ltp is not None
        if ltp is None:
            report["reasons"].append("Live price unavailable: displayed CMP is last candle close; move is price distance, not trade P/L")
        fp = journal_fingerprint(signal, report, policy)
        with self.lock:
            repeat = is_final_verdict(report["verdict"], signal["t2"]) and signal.get("journal_fp") == fp
            snapshot_state = report.get("validation_snapshot_state", canonical_validation_state(report))
            signal.update(last_cmp=report["cmp"], last_verdict=report["verdict"],
                          status=("SETUP_INVALIDATED" if snapshot_state == "SETUP_INVALIDATED_BEFORE_ENTRY" else "TRACKING"),
                          validation_state="VALIDATED",
                          tracking_state=("WAITING_ENTRY" if snapshot_state == "WAITING_FOR_ENTRY" else "TRACKING"),
                          setup_state=snapshot_state,
                          execution_state=("NOT_TRIGGERED" if not report.get("entry_triggered") else "TRIGGERED"),
                          audit_state="NOT_DUE", last_checked_at=now_text(),
                          max_price_seen=report["max_price_seen"],
                          min_price_seen=report["min_price_seen"],
                          mfe=report["mfe"], mae=report["mae"], journal_fp=fp)
            tq = report.get("technical_quality", {}) or {}
            signal["technical_quality"] = {"score": tq.get("score"), "grade": tq.get("grade"),
                                            "data_quality": tq.get("data_quality"),
                                            "gates_passed": tq.get("gates_passed") is True}
            signal["quality_grade"] = str(tq.get("grade") or "UNGRADED")
            signal["data_completeness"] = safe_float(tq.get("data_quality"), None)
            signal["quality_gates_passed"] = tq.get("gates_passed") is True
            signal["market_data_fresh"] = quality_features.get("data_fresh") is True
            signal["ml_validation"] = dict(report.get("ml_validation", {}))
            # Every grade is logged, including blocked/rejected validations.
            # Outcome labels are attached later by the independent final audit.
            try:
                grade_response_record_validation(signal, report)
                lifecycle_learning_upsert(signal, stage="VALIDATION")
            except Exception as grade_registry_exc:
                write_crash_log("GRADE RESPONSE REGISTRY", grade_registry_exc)
            # Zone/validation probability alignment is attached above for live-zone signals.
            canonical_event_append(signal, "SIGNAL_VALIDATED", {"validation_snapshot": report.get("verdict", ""), "market_data_asof": signal.get("market_data_asof"), "frozen_levels": signal.get("frozen_levels")}, event_time=signal.get("market_data_asof"), state="SIGNAL_VALIDATED")
            lifecycle_event(signal, "SIGNAL_VALIDATED", {"validation_snapshot": report.get("verdict", ""),
                           "validation_status": report.get("status", ""), "snapshot_state": snapshot_state,
                           "grade": report.get("technical_quality", {}).get("grade", "")})
            if snapshot_state == "SETUP_INVALIDATED_BEFORE_ENTRY":
                lifecycle_event(signal, "SETUP_INVALIDATED_BEFORE_ENTRY", {"reason": report.get("status", ""),
                               "finalized": False})
            lifecycle_event(signal, "TRACKING_SNAPSHOT", {"cmp": report.get("cmp"),
                           "entry_triggered": report.get("entry_triggered"), "t1_hit": report.get("t1_hit"),
                           "t2_hit": report.get("t2_hit"), "sl_hit": report.get("sl_hit"),
                           "post_t1_stop_hit": report.get("post_t1_stop_hit"),
                           "ambiguous_sequence": report.get("ambiguous_sequence")})
            # Each observed lifecycle milestone gets its own idempotent canonical event.
            # The event ledger and signal root therefore agree on source candle times.
            milestone_events = (
                ("ENTRY_TRIGGERED", "entry_triggered", "entry_trigger_time"),
                ("T1_HIT", "t1_hit", "t1_hit_time"),
                ("T2_HIT", "t2_hit", "t2_hit_time"),
                ("SL_HIT", "sl_hit", "sl_hit_time"),
                ("POST_T1_STOP_HIT", "post_t1_stop_hit", "post_t1_stop_time"),
            )
            for event_type, flag_key, time_key in milestone_events:
                if report.get(flag_key) and report.get(time_key):
                    event_payload = {"event_type": event_type, "source": "COMPLETED_5M_CANDLE",
                                     "event_time": report.get(time_key), "frozen_levels": signal.get("frozen_levels")}
                    canonical_event_append(signal, event_type, event_payload,
                                           event_time=report.get(time_key), state=event_type)
                    lifecycle_event(signal, event_type, event_payload, event_time=report.get(time_key))
            report["lifecycle_state"] = "TRACKING"
            report["final_outcome"] = ""
            report["is_finalized"] = False
            Storage.save_signals(self.signals)
            if not repeat:
                Storage.append_journal(signal, report)
        # UI-only chart payload: attach after journaling so raw candles are not copied into the CSV journal.
        report["_chart_candles"] = candles[:] if candles else []
        return report

    def _tile(self, group, key, value, color=None):
        try:
            self.tiles[group][key].update(value, color)
        except Exception as exc:
            write_crash_log(f"TILE {group}.{key}", exc)

    def apply_result(self, signal, r):
        self._last_structured_report = r
        self._last_validated_signal = dict(signal or {})
        try:
            tq_grade = r.get("technical_quality", {}) or {}
            grade = str(tq_grade.get("grade") or "UNGRADED")
            score = tq_grade.get("score", "—")
            completeness = tq_grade.get("data_quality", "—")
            gates = "PASS" if tq_grade.get("gates_passed") is True else "BLOCKED"
            grade_color = "#00D68F" if grade in ("A+", "A", "B+") else "#F59E0B" if grade in ("B", "C") else "#F87171"
            if hasattr(self, "report_grade_value"):
                self.report_grade_value.text = f"[b][color={grade_color}]{escape_markup(grade)}[/color][/b] · {escape_markup(str(score))}/100"
                zone_status = str((r.get("zone_probability_alignment") or {}).get("status") or "NOT ZONE-LINKED")
                self.report_grade_detail.text = f"Data completeness: {escape_markup(str(completeness))}% | Hard gates: {gates} | ML: {escape_markup(str((r.get('ml_validation') or {}).get('status', '—')))} | Zone: {escape_markup(zone_status)}"
        except Exception as grade_exc:
            write_crash_log("REPORT GRADE UI", grade_exc)
        # V5.4.20: render the prediction in the standard REPORT tab as well as V8.
        try:
            if hasattr(self, "report_win_probability_value"):
                tf = r.get("technical_features", {}) or {}
                wp = tf.get("win_probability", {}) or {}
                if bool(r.get("entry_triggered")) or bool(r.get("t1_hit")) or bool(r.get("t2_hit")) or bool(r.get("sl_hit")):
                    self.report_win_probability_value.text = "[color=#FBBF24]NOT APPLICABLE — ENTRY ALREADY TRIGGERED[/color]"
                    self.report_win_probability_detail.text = "This is a pre-entry forecast. It is not recalculated after entry or after a lifecycle outcome."
                elif wp.get("available") and wp.get("probability_pct") is not None:
                    self.report_win_probability_value.text = "[b][color=#22C55E]" + str(wp.get("probability_pct")) + "%[/color][/b]"
                    mv = r.get("ml_validation", {}) or {}
                    self.report_win_probability_detail.text = (
                        "Estimated probability of T1 being reached before SL. "
                        "Model status: " + str(wp.get("status", "AVAILABLE")) +
                        " | Feature coverage: " + str(wp.get("feature_coverage_pct", "—")) + "%\n" +
                        "ML validation: " + str(mv.get("status", "NOT EVALUATED")) + " — " +
                        str(mv.get("reason", "No validation verdict.")) + "\nZone alignment: " +
                        str((r.get("zone_probability_alignment") or {}).get("status", "NOT ZONE-LINKED"))
                    )
                else:
                    self.report_win_probability_value.text = "[color=#FBBF24]" + escape_markup(str(wp.get("status", "PREDICTION UNAVAILABLE"))) + "[/color]"
                    mv = r.get("ml_validation", {}) or {}
                    self.report_win_probability_detail.text = (
                        escape_markup(str(wp.get("reason", "Required model or features are unavailable."))) +
                        "\nML validation: " + escape_markup(str(mv.get("status", "NOT EVALUATED"))) +
                        " — " + escape_markup(str(mv.get("reason", "Train and validate the audited pre-entry model.")))
                    )
        except Exception as winp_ui_exc:
            write_crash_log("WIN PROBABILITY UI", winp_ui_exc)
        try:
            evidence = r.get("candle_evidence", [])
            lines = ["CANDLES SAVED: %d | source: completed 5-minute bars" % len(evidence),
                     "BEHAVIOR GUIDE: MOM=close change vs previous bar; VOLx=current volume / prior-20-bar avg; EMA9/20=short trend; ENTRY/T1/T2/SL=level touched from signal lifecycle.",
                     "TIME | O/H/L/C | VOL | MOM | VOLx | EMA9/20 | BEHAVIOR | ENTRY | T1 | T2 | SL | AMBIG"]
            for x in evidence[-30:]:
                behavior = ("BULL candle" if x.get("candle") == "BULLISH" else "BEAR candle" if x.get("candle") == "BEARISH" else "DOJI")
                if x.get("above_ema9") and x.get("above_ema20"): behavior += "; above EMA9/20"
                elif not x.get("above_ema9") and not x.get("above_ema20"): behavior += "; below EMA9/20"
                if x.get("volume_ratio") is not None: behavior += "; volume %s" % ("high" if x.get("volume_ratio",0)>=1.5 else "low" if x.get("volume_ratio",0)<0.7 else "normal")
                if x.get("momentum") is not None: behavior += "; momentum %s" % ("positive" if x.get("momentum",0)>0 else "negative" if x.get("momentum",0)<0 else "flat")
                lines.append("%s | %.2f/%.2f/%.2f/%.2f | %.0f | %s | %s | %.2f/%.2f | %s | %s | %s | %s | %s | %s" % (
                    x.get("timestamp",""), x.get("open",0),x.get("high",0),x.get("low",0),x.get("close",0),x.get("volume",0),
                    ("%+.2f" % x.get("momentum")) if x.get("momentum") is not None else "—",
                    ("%.2fx" % x.get("volume_ratio")) if x.get("volume_ratio") is not None else "—", x.get("ema9_sma",0),x.get("ema20_sma",0), behavior,
                    "Y" if x.get("entry_triggered") else "N", "Y" if x.get("t1_hit") else "N", "Y" if x.get("t2_hit") else "N",
                    "Y" if x.get("sl_hit") else "N", "Y" if x.get("ambiguous") else "N"))
            if not evidence: lines.append("No eligible completed post-signal 5-minute candles yet.")
            explain = (signal.get("watchlist_lifecycle_explainability") or {}) if isinstance(signal, dict) else {}
            selection = (signal.get("profit_zone_selection_reason") or {}) if isinstance(signal, dict) else {}
            lines.extend(["", "SIGNAL DECISION EXPLAINABILITY", "SELECTION REASON:"])
            lines.extend(["• " + str(v) for v in (selection.get("reasons") or ["Selection evidence not stored for this signal."])])
            lines.extend(["ENTRY TRIGGER:", str(explain.get("entry_reason") or "Awaiting confirmed entry."),
                          "ENTRY PRICE CONTINUITY:", str(explain.get("continuity") or "Not evaluated until entry."),
                          "INDICATOR CONTINUITY (LATEST):"])
            lines.extend(["• " + str(v) for v in (explain.get("latest_indicator_summary") or ["Indicator history unavailable."])])
            lines.append("SELECTION → LATEST INDICATOR COMPARISON:")
            for key, val in (explain.get("baseline_to_latest_indicator_status") or {}).items():
                lines.append("• %s: %s" % (key, val))
            counts = explain.get("indicator_condition_counts") or {}
            if counts:
                lines.append("INDICATOR HISTORY COUNTS (maintained / broken / unavailable):")
                for key, val in counts.items():
                    lines.append("• %s: %s / %s / %s" % (key, val.get("maintained",0), val.get("broken",0), val.get("unavailable",0)))
            candle_checks = explain.get("indicator_continuity") or []
            if candle_checks:
                lines.append("CANDLE-BY-CANDLE CONTINUITY (latest 15 completed bars):")
                for item in candle_checks[-15:]:
                    checks = item.get("checks") or {}
                    short = " | ".join("%s=%s" % (k.replace("_", " "), v) for k, v in checks.items())
                    lines.append("• %s | Zone=%s | %s" % (item.get("timestamp", "—"), item.get("zone_validity", "UNAVAILABLE"), short or "Indicator evidence unavailable"))
            lines.extend(["FINAL OUTCOME REASON:", str(explain.get("outcome_reason") or "No decisive audited outcome yet."),
                          "EVIDENCE SCOPE:", str(explain.get("continuity_scope_warning") or "Indicator evidence scope unavailable."),
                          "NOTE: EMA/RSI/RVOL/momentum are contextual continuity checks, not retroactively treated as original selection gates. Missing history is UNAVAILABLE, never inferred."])
            self.report_candle_timeline.text = "\n".join(lines)
        except Exception as timeline_exc: write_crash_log("UNIFIED CANDLE UI", timeline_exc)
        try:
            self.refresh_scanner_v8_from_data(self._last_validated_signal, r)
        except Exception as scanner_exc:
            write_crash_log("SCANNER V8 REFRESH", scanner_exc)
        try:
            if hasattr(self, "signal_chart"):
                self.signal_chart.update_chart(r.get("_chart_candles", []), signal, r)
            if hasattr(self, "track_chart"):
                self.track_chart.update_chart(r.get("_chart_candles", []), signal, r)
        except Exception as chart_exc:
            write_crash_log("CANDLE CHART", chart_exc)
        self._last_report_signal_key = (signal.get("stock"), signal.get("signal_date"),
                                        signal.get("signal_time"), signal.get("direction"))
        # Prevents the worker completion callback from replacing the verdict badge.
        self.activity_text = "VALIDATION RESULT"
        try:
            G, R, B, O = THEME["green"], THEME["red"], THEME["blue"], THEME["orange"]
            if "OPEN" in r["market_state"]:
                self.banner.update("MARKET OPEN — LIVE REVIEW", "LIVE",
                                   "#064E3B", G, THEME["green_dark"])
            else:
                self.banner.update("MARKET CLOSED — REVIEW", "CLOSED",
                                   "#7F1D1D", R, THEME["red_dark"])

            dcol = G if signal["direction"] == "LONG" else R
            self.info_stock.text = (f"[color=#94A3B8]Stock: [/color][b]{escape_markup(signal['stock'])}[/b] "
                                    f"[color=#94A3B8]|[/color] [b][color={dcol}]{signal['direction']}[/color][/b]")
            self.info_time.text = f"[color=#94A3B8]Signal Time: {signal['signal_date']} {signal['signal_time']}[/color]"
            self.info_checked.text = f"[color=#94A3B8]Checked At: {now_text()}[/color]"

            entry, cmp_v = signal["entry"], r["cmp"]
            fill = r["fill_price"] or entry
            move = (cmp_v - fill) if signal["direction"] == "LONG" else (fill - cmp_v)
            self._tile("levels", "entry", fmt(entry), G)
            self._tile("levels", "fill", fmt(fill) if r["entry_triggered"] else "—", G)
            self._tile("levels", "cmp", fmt(cmp_v), B)
            self._tile("levels", "sl", fmt(signal["sl"]), R)
            self._tile("levels", "t1", fmt(signal["t1"]), G)
            self._tile("levels", "t2", "—" if signal["t2"] is None else fmt(signal["t2"]), G)
            move_pct = (move / entry * 100.0) if entry else 0.0
            move_label = f"{move:+.2f} ({move_pct:+.2f}%) · NOT P/L"
            self._tile("levels", "move", move_label, G if move >= 0 else R)
            risk = (fill - signal["sl"] if signal["direction"] == "LONG"
                    else signal["sl"] - fill)
            reward1 = (signal["t1"] - fill if signal["direction"] == "LONG"
                       else fill - signal["t1"])
            reward2 = (None if signal["t2"] is None else
                       (signal["t2"] - fill if signal["direction"] == "LONG"
                        else fill - signal["t2"]))
            if risk > 0 and reward1 > 0 and (reward2 is None or reward2 > 0):
                rr1 = reward1 / risk
                rr2 = None if reward2 is None else reward2 / risk
                self._tile("levels", "rr", f"{rr1:.2f} / " + ("—" if rr2 is None else f"{rr2:.2f}"), B)
                self._tile("levels", "risk", fmt(risk), R)
                amt = self.settings.get("risk_per_trade", 0.0)
                qty_text = (str(int(amt // risk)) if amt >= risk else
                            "RISK TOO SMALL" if amt > 0 else "—")
                self._tile("levels", "qty", qty_text, O)
            else:
                self._tile("levels", "rr", "INVALID", R)
                self._tile("levels", "risk", fmt(abs(fill - signal["sl"])), R)
                self._tile("levels", "qty", "—", O)

            for key, rk in (("entry", "entry_triggered"), ("t1", "t1_hit"),
                            ("t2", "t2_hit"), ("sl", "sl_hit")):
                self._tile("seq", key, bool(r[rk]))
            if signal["t2"] is None:
                self.tiles["seq"]["t2"].value.text = "[color=#94A3B8]N/A[/color]"
            amb = r["ambiguous_sequence"]
            self.amb_label.text = (
                "[color=#94A3B8][size=10sp]Ambiguous Sequence: [/size][/color]"
                f"[b][color={O if amb else G}]{'YES' if amb else 'NO'}[/color][/b]")

            base = fill if fill else entry
            mfe_p = r["mfe"] / base * 100 if base else 0.0
            mae_p = r["mae"] / base * 100 if base else 0.0
            self._tile("exc", "mfe", f"+{fmt(r['mfe'])} ({mfe_p:.2f}%)", G)
            self._tile("exc", "mae", f"-{fmt(r['mae'])} ({mae_p:.2f}%)", R)
            self._tile("exc", "max", fmt(r["max_price_seen"]), G)
            self._tile("exc", "min", fmt(r["min_price_seen"]), R)

            # Separate observed lifecycle events from forward-looking estimates.
            # A confirmed T1 hit must not be rendered as a 0% model estimate.
            if r.get("t1_hit") and not r.get("ambiguous_sequence"):
                outcome_score = 100.0 if r.get("t2_hit") else 95.0
                self._tile("model", "score", f"{outcome_score:.1f}/100", B)
                self._tile("model", "t1", "HIT ✓", G)
                self._tile("model", "t2",
                           "N/A" if signal["t2"] is None else
                           ("HIT ✓" if r.get("t2_hit") else "PENDING"), O)
                self._tile("model", "sl",
                           "HIT" if r.get("sl_hit") else "NOT HIT", R)
            elif r.get("ambiguous_sequence"):
                self._tile("model", "score", "REVIEW", O)
                self._tile("model", "t1", "AMBIGUOUS", O)
                self._tile("model", "t2", "AMBIGUOUS" if signal["t2"] is not None else "N/A", O)
                self._tile("model", "sl", "AMBIGUOUS", O)
            else:
                live_score = safe_float(r.get("live_score"), -1.0)
                t1_est = safe_float(r.get("live_t1_chance"), -1.0)
                t2_est = safe_float(r.get("live_t2_chance"), -1.0)
                sl_est = safe_float(r.get("live_sl_risk"), -1.0)
                self._tile("model", "score",
                           f"{live_score:.1f}/100" if live_score >= 0 else "N/A", B)
                self._tile("model", "t1",
                           f"{t1_est:.1f}%" if t1_est >= 0 else "N/A", G)
                self._tile("model", "t2",
                           "N/A" if signal["t2"] is None else
                           (f"{t2_est:.1f}%" if t2_est >= 0 else "N/A"), O)
                self._tile("model", "sl",
                           f"{sl_est:.1f}%" if sl_est >= 0 else "N/A", R)

            v = r["verdict"].upper()
            if "SL HIT" in v or "FAILED" in v or v.startswith("EXIT"):
                vc, bg = R, THEME["red_dark"]
            elif "AMBIGUOUS" in v or "CAUTION" in v or "WARNING" in v or "WAIT" in v or "STOPPED" in v:
                vc, bg = O, "#92400E"
            else:
                vc, bg = G, THEME["green_dark"]
            self.verdict_label.text = f"[b][color={vc}][size=16sp]{escape_markup(r['verdict'])}[/size][/color][/b]"
            self.verdict_status.text = f"[color=#94A3B8][size=10sp]{escape_markup(r['status'])}[/size][/color]"
            self.refresh_header_active_count()

            self.latest_report_text = self.plain_report(signal, r)
            quality = r.get("technical_quality", {})
            qline = (f"TECH QUALITY: {quality.get('score', '—')}/100 | {quality.get('grade', '—')} | "
                     f"{quality.get('action', 'NOT SCORED')} | DATA {quality.get('data_quality', '—')}%") if quality else ""
            lines = [qline] if qline else []
            lines += ["- " + x for x in r["reasons"][-5:]]
            self.output.text = "\n".join(f"[color=#94A3B8]{escape_markup(x)}[/color]" for x in lines) \
                or "[color=#94A3B8]- Complete.[/color]"
        except Exception as exc:
            write_crash_log("APPLY RESULT", exc)
            self.set_output(f"Render error: {exc}")

    @staticmethod
    def plain_report(s, r):
        tq = r.get("technical_quality", {})
        tf = r.get("technical_features", {})
        bp = tf.get("breakout_strength", {}) or {}
        cp = tf.get("candlestick_patterns", {}) or {}
        return "\n".join([
            f"{r['market_state']}",
            f"{s['stock']} {s['direction']} | {s['signal_date']} {s['signal_time']}",
            f"Entry {fmt(s['entry'])} | CMP {fmt(r['cmp'])} | SL {fmt(s['sl'])} | T1 {fmt(s['t1'])}",
            f"VERDICT: {r['verdict']} ({r['status']})",
            ("DECISION CONSISTENCY: " + str(r.get("decision_consistency", {}))),
            ("DATA PIPELINE: " + str(r.get("data_pipeline", {}))),
            (f"TECHNICAL QUALITY: {tq.get('score', '—')}/100 | Grade {tq.get('grade', '—')} | {tq.get('action', 'NOT SCORED')} | Core data completeness {tq.get('data_quality', '—')}%"),
            ("T1 WIN PROBABILITY: " + (str(tf.get("win_probability", {}).get("probability_pct")) + "% P(T1 BEFORE SL)" if tf.get("win_probability", {}).get("available") else str(tf.get("win_probability", {}).get("status", "UNAVAILABLE"))) + " | " + str(tf.get("win_probability", {}).get("reason", ""))),
            "Probability model provenance: audited pre-entry candle snapshots with chronological holdout; paper validation only until forward-tested.",
            ("Technical factors: " + "; ".join(f"{k}={v}" for k, v in tq.get("components", {}).items())),
            "Signal-quality and component scores are heuristic rankings; the separately labelled T1-before-SL probability is shown only when its calibrated model is available and validated.",
            ("PRICE ACTION / CANDLE REVIEW (5M): " + (", ".join(cp.get("detected", [])) or "No heuristic pattern detected")),
            ("1M MICRO-PATTERNS: " + (", ".join((tf.get("candlestick_patterns_1m", {}) or {}).get("detected", [])) or "No heuristic pattern detected")),
            ("1M BREAKOUT: " + str((tf.get("breakout_strength_1m", {}) or {}).get("score", "—")) + "/100 | " + str((tf.get("breakout_strength_1m", {}) or {}).get("label", "UNAVAILABLE"))),
            ("CANDLE STATUS: " + str(cp.get("status", "UNAVAILABLE"))),
            ("CANDLE METRICS: " + str(cp.get("metrics", {}))),
            ("BREAKOUT STRENGTH: " + (str(bp.get("score")) + "/100 | " + str(bp.get("label"))) if bp.get("score") is not None else "BREAKOUT STRENGTH: " + str(bp.get("label", "UNAVAILABLE"))),
            ("BREAKOUT LEVEL: " + str(bp.get("level", "—")) + " | CLOSE BEYOND: " + str(bp.get("close_beyond_pct", "—")) + "% | RVOL: " + str(bp.get("rvol", "—"))),
            ("BREAKOUT SCORE PARTS: " + str(bp.get("components", {}))),
            "Price-action labels are heuristic evidence, not probabilities or trade instructions.",
            ("Execution notes: " + "; ".join(r.get("execution_warnings", []))),
            ("Why: " + "; ".join(r["reasons"])),
            ("Quality notes: " + "; ".join(tq.get("reasons", []))),
            ("Data notes: " + "; ".join(tf.get("feature_warnings", []))),
            ("1H CONTEXT: " + str(tf.get("trend_1h", "UNKNOWN")) + " | " + str(tf.get("trend_1h_strength", "UNKNOWN")) + " | " + str(tf.get("trend_1h_alignment", "UNKNOWN")) + " | STRUCTURE " + str(tf.get("trend_1h_structure", "UNKNOWN"))),
            ("DECISION GUARDRAILS: " + "; ".join(r.get("decision_guardrails", {}).get("warnings", []))),
            ("CAUSE TAGS: " + ", ".join(r.get("decision_guardrails", {}).get("tags", []))),
            ("EXCURSION: " + str(r.get("excursion_intelligence", {}))),
        ])

    @staticmethod
    def _finished(s):
        lifecycle_defaults(s)
        return lifecycle_finalized(s)

    def refresh_all(self, silent=False):
        try:
            token = self.get_upstox_token()
        except Exception as exc:
            if not silent:
                self.set_output("Upstox token unavailable: " + friendly_error(exc))
            return
        today = now_ist().strftime("%Y-%m-%d")
        newly_pending, pending = [], []
        with self.lock:
            for signal in self.signals:
                lifecycle_defaults(signal)
                if signal.get("signal_date") != today and not self._finished(signal):
                    if signal.get("audit_state") != "AUDIT_PENDING":
                        signal["session_state"] = "CLOSED"
                        signal["tracking_state"] = "STOPPED_SESSION_END"
                        signal["audit_state"] = "AUDIT_PENDING"
                        signal["status"] = "AUDIT_PENDING"
                        signal["audit_pending_at"] = now_text()
                        lifecycle_event(signal, "SESSION_CLOSED", {"reason": "intraday session ended"})
                        lifecycle_event(signal, "EOD_AUDIT_PENDING", {"reason": "await candle-based outcome verification"})
                        newly_pending.append(signal)
                    pending.append(signal)
            if newly_pending:
                Storage.save_signals(self.signals)
            todo = [s for s in self.signals
                    if s.get("signal_date") == today
                    and s.get("session_state") != "CLOSED"
                    and not self._finished(s)]
        if not todo and not pending:
            if not silent:
                self.set_output("No active signals for today.")
            return
        self.run_background(lambda: self._refresh_worker(token, silent, todo, pending), silent=silent)

    def _audit_one(self, signal, token):
        """Audit one prior-day signal (background thread). Network runs outside the lock;
        the live signal is mutated only under the lock, from an audited copy."""
        import copy as _copy
        sid = str(signal.get("signal_id") or signal.get("id") or "")
        name = f"{signal.get('stock', '?')} {signal.get('signal_date', '')}"
        with self.lock:
            if lifecycle_finalized(signal):
                # Backfill older finalized signals into the all-audit registry.
                try:
                    registry = ml_upsert_signal_audit_record(
                        SIGNAL_AUDIT_DATASET_FILE, signal, signal.get("final_report", {}),
                    getattr(self, "candle_evidence", {}).get(str(signal.get("signal_id") or signal.get("id") or ""), []))
                    suffix = " | AUDIT REGISTRY SYNCED" if registry.get("saved") else (
                        " | AUDIT REGISTRY DEFERRED: " + str(registry.get("reason", "unknown")))
                except Exception as registry_exc:
                    write_crash_log("AUDIT REGISTRY BACKFILL", registry_exc)
                    suffix = " | AUDIT REGISTRY DEFERRED"
                return f"{name}: audit already finalized{suffix}"
            stored_rows = list(self.candle_evidence.get(sid, []))
            policy = self.settings["post_t1_policy"]
            can_refetch = bool(token) and (_time.time() - safe_float(signal.get("audit_last_refetch"), 0.0) > 1800)
            trial = _copy.deepcopy(signal)
        attempt = {"n": 0}

        def fetch(sig):
            attempt["n"] += 1
            client = UpstoxClient(token)
            key = sig.get("instrument_key") or client.resolve_instrument_details(sig["stock"])["instrument_key"]
            bars_5m = client.fetch_historical_1min_candles(key, sig["signal_date"])
            try:
                bars_1m = getattr(client,"last_1m_candles",[]) or []
                if bars_1m:
                    one_map=_load_json_map(CANDLE_1M_TRACK_FILE)
                    old={str(x.get("timestamp") or x.get("dt")):x for x in one_map.get(sid,[]) if isinstance(x,dict)}
                    for x in bars_1m:
                        old[str(x.get("timestamp") or x.get("dt"))]={k:(v.isoformat() if isinstance(v,datetime) else v) for k,v in x.items()}
                    one_map[sid]=[old[k] for k in sorted(old)]
                    _save_json_map(CANDLE_1M_TRACK_FILE,one_map)
            except Exception as save_exc:
                write_crash_log("AUDIT 1M EVIDENCE SAVE",save_exc)
            return bars_5m

        result = run_signal_audit(trial, stored_rows, policy, fetch if can_refetch else None)
        with self.lock:
            if attempt["n"]:
                signal["audit_last_refetch"] = _time.time()
            new_rows = result.get("new_rows")
            if new_rows:
                merged = {str(x.get("timestamp")): x for x in self.candle_evidence.get(sid, []) if x.get("timestamp")}
                for row in new_rows:
                    merged[str(row.get("timestamp"))] = row
                self.candle_evidence[sid] = [merged[k] for k in sorted(merged)]
                _save_candle_evidence(self.candle_evidence)
            if result.get("ok") and not result.get("already_finalized"):
                signal.update(trial)
                report_row = dict(result["report"])
                report_row["market_state"] = "MARKET CLOSED — AUDIT FINALIZED"
                report_row["status"] = report_row.get("audit_status", "FINALIZED")
                # Use the application's existing policy-aware realised-R calculation;
                # unresolved session-end positions correctly retain None.
                report_row["realized_r"] = realized_r_for(signal, report_row, policy)
                # Link exact frozen levels to a discovered zone before recording feedback.
                zone_link = pz_link_signal_to_zone(signal)
                zone_feedback = pz_record_audited_outcome(signal, report_row, account_id=str(getattr(self.firebase, 'uid', '') or 'default'))
                report_row["profit_zone_link"] = zone_link
                report_row["profit_zone_feedback"] = zone_feedback
                Storage.save_signals(self.signals)
                Storage.append_journal(signal, report_row)
                # First persist EVERY finalized audit (including no-entry, invalidated,
                # ambiguous and unresolved). This registry is separate from supervised labels.
                try:
                    audit_registry = ml_upsert_signal_audit_record(
                        SIGNAL_AUDIT_DATASET_FILE, signal, report_row,
                        self.candle_evidence.get(sid, []))
                    grade_feedback = grade_response_attach_outcome(signal, report_row)
                    lifecycle_learning_upsert(signal, stage="FINAL_AUDIT", report=report_row,
                                              features={"supervised_ml_status": "AWAITING_ELIGIBILITY_CHECK"})
                    registry_note = ("AUDIT REGISTRY SAVED" if audit_registry.get("saved")
                                     else "AUDIT REGISTRY DEFERRED: " + str(audit_registry.get("reason", "unknown")))
                except Exception as registry_exc:
                    write_crash_log("AUDIT INTELLIGENCE REGISTRY", registry_exc)
                    registry_note = "AUDIT REGISTRY DEFERRED: " + friendly_error(registry_exc)
                # Supervised ML remains restricted to verified paper executions and
                # decisive, non-ambiguous labels; the registry above never weakens those gates.
                try:
                    ml_sync = ml_upsert_audited_signal(
                        ML_DATASET_FILE, signal,
                        self.candle_evidence.get(sid, []),
                        report_row)
                    if ml_sync.get("eligible"):
                        canonical_event_append(signal, "ML_FEEDBACK_ACCEPTED", {"dataset": str(ML_DATASET_FILE), "label": ml_sync.get("label"), "rows": ml_sync.get("rows")}, event_time=signal.get("audited_at"), state="ML_FEEDBACK_ACCEPTED")
                        # Only the lifecycle's primary T1-before-SL model is auto-trained.
                        winp_result = winp_train_dataset(ML_DATASET_FILE)
                        ml_note = ("AUDITED ML DATA SAVED | T1 WIN-PROBABILITY PROMOTED; Brier=" + str(winp_result.get("test_brier_score"))
                                   if winp_result.get("trained") else
                                   "AUDITED ML DATA SAVED | T1 MODEL NOT PROMOTED: " + str(winp_result.get("reason", "safe training gate")))
                    else:
                        ml_note = "ML sample skipped: " + str(ml_sync.get("reason", "not eligible"))
                    lifecycle_learning_upsert(signal, stage="ML_ELIGIBILITY", report=report_row,
                        features={"supervised_ml_eligible": bool(ml_sync.get("eligible")),
                                  "supervised_ml_status": ("ELIGIBLE_LABELLED_SAMPLE" if ml_sync.get("eligible")
                                      else "NOT_ELIGIBLE: " + str(ml_sync.get("reason", "gate")))})
                except Exception as ml_exc:
                    write_crash_log("AUTO ML LEARNING", ml_exc)
                    ml_note = "ML update deferred safely: " + friendly_error(ml_exc)
                try:
                    one_map=_load_json_map(CANDLE_1M_TRACK_FILE)
                    one_rows=one_map.get(sid,[])
                    seq_sync=sequence_upsert_audited_signal(SEQUENCE_DATASET_FILE,signal,one_rows,report_row)
                    seq_label=_sequence_outcome_label(report_row)
                    if seq_label:
                        backend_upsert_audited_outcome(str(signal.get("signal_id") or signal.get("id") or ""),seq_label,
                            report_row.get("realized_r",report_row.get("realised_r")),report_row)
                    if seq_sync.get("eligible"):
                        seq_note=" | SEQUENCE RESEARCH DATA SAVED (manual training only)"
                    else: seq_note=" | SEQUENCE SAMPLE SKIPPED: "+str(seq_sync.get("reason"))
                except Exception as seq_exc:
                    write_crash_log("SEQUENCE ML AUDIT",seq_exc); seq_note=" | SEQUENCE ML deferred: "+friendly_error(seq_exc)
                pz_note = (" | PROFIT ZONE FEEDBACK SAVED" if zone_feedback.get("saved")
                           else " | PROFIT ZONE FEEDBACK: " + str(zone_feedback.get("reason", "not linked")))
                return f"{name}: AUDIT FINALIZED — {report_row.get('verdict', '')} ({result.get('source')}) | {registry_note} | {ml_note}{seq_note}{pz_note}"
            reason = str(result.get("reason", "Audit evidence incomplete"))
            if not signal.get("audit_pending_journaled"):
                pending_row = {
                    "market_state": "MARKET CLOSED — SESSION EXPIRY",
                    "cmp": signal.get("last_cmp", 0), "ltp_available": False,
                    "last_candle_time": "", "entry_triggered": False,
                    "entry_trigger_time": "", "t1_hit": False, "t1_hit_time": "",
                    "t2_hit": False, "t2_hit_time": "", "sl_hit": False,
                    "sl_hit_time": "", "ambiguous_sequence": False, "mfe": signal.get("mfe", 0),
                    "mae": signal.get("mae", 0), "max_price_seen": signal.get("max_price_seen", 0),
                    "min_price_seen": signal.get("min_price_seen", 0),
                    "verdict": "EOD AUDIT PENDING — SESSION CLOSED", "status": "AUDIT_PENDING",
                    "live_score": 0, "live_t1_chance": 0, "live_t2_chance": 0, "live_sl_risk": 0,
                    "reasons": ["Intraday tracking stopped; " + reason[:200]],
                    "post_t1_policy": policy,
                }
                signal["audit_pending_journaled"] = True
                Storage.save_signals(self.signals)
                Storage.append_journal(signal, pending_row)
            return f"{name}: AUDIT PENDING — {reason[:140]}"

    def _refresh_worker(self, token, silent, todo, pending=None):
        lines = []
        refreshed = []
        for s in (pending or []):
            try:
                lines.append(self._audit_one(s, token))
            except Exception as exc:
                write_crash_log(f"AUDIT {s.get('stock', '?')}", exc)
                lines.append(f"{s.get('stock', '?')}: AUDIT ERROR — {friendly_error(exc)}")
        for s in todo:
            try:
                r = self.validate_signal(s, token)
                refreshed.append((s, r))
                lines.append(f"{s['stock']} {s['direction']}: {r['verdict']} | CMP {fmt(r['cmp'])}")
            except Exception as exc:
                write_crash_log(f"REFRESH {s.get('stock', '?')}", exc)
                lines.append(f"{s.get('stock', '?')}: ERROR — {friendly_error(exc)}")
        text = "REFRESH ALL — " + now_text() + "\n" + "\n".join(lines)

        def show(*_):
            self.latest_summary_text = text
            viewed_key = self._last_report_signal_key
            if viewed_key:
                for refreshed_signal, refreshed_report in refreshed:
                    key = (refreshed_signal.get("stock"), refreshed_signal.get("signal_date"),
                           refreshed_signal.get("signal_time"), refreshed_signal.get("direction"))
                    if key == viewed_key:
                        self.apply_result(refreshed_signal, refreshed_report)
                        break
            self.set_output(text)
        Clock.schedule_once(show, 0)

    def view_signals(self):
        if not self.signals:
            self.set_output("No active signals.")
            return
        rows = [f"{i}. {s['stock']} {s['direction']} | {s.get('status', 'PENDING')} | "
                f"Validation: {s.get('last_verdict', 'NOT VALIDATED')} | Audit: {s.get('audit_state', 'NOT DUE')}"
                for i, s in enumerate(self.signals, 1)]
        self.set_output("ACTIVE SIGNALS\n" + "\n".join(rows))
        self.show("main")

    def _acquire_overnight_background_lock(self):
        """Best-effort Android partial wake lock for a scan while app is backgrounded."""
        with self._overnight_wakelock_lock:
            if self._overnight_wakelock is not None:
                try:
                    if self._overnight_wakelock.isHeld():
                        return True
                except Exception:
                    self._overnight_wakelock = None
            try:
                from jnius import autoclass
                PythonActivity = autoclass("org.kivy.android.PythonActivity")
                Context = autoclass("android.content.Context")
                PowerManager = autoclass("android.os.PowerManager")
                activity = PythonActivity.mActivity
                manager = activity.getSystemService(Context.POWER_SERVICE)
                lock = manager.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK,
                                           "SignalDoctorPro:OvernightScan")
                lock.setReferenceCounted(False)
                lock.acquire()
                self._overnight_wakelock = lock
                return True
            except Exception as exc:
                logging.warning("Overnight scan wake lock unavailable: %s", friendly_error(exc))
                self._overnight_wakelock = None
                return False

    def _release_overnight_background_lock(self):
        with self._overnight_wakelock_lock:
            lock = self._overnight_wakelock
            self._overnight_wakelock = None
            if lock is not None:
                try:
                    if lock.isHeld():
                        lock.release()
                except Exception as exc:
                    logging.warning("Overnight scan wake lock release failed: %s", friendly_error(exc))

    def on_pause(self):
        # Returning True lets Kivy keep the application paused/backgrounded instead
        # of treating the pause as a request to exit the app.
        # The scan worker is independent of UI rendering and owns a partial wake lock.
        return True

    def on_resume(self):
        # Reconcile the service-owned status after returning from Android background.
        try:
            self._poll_overnight_service_status()
        except Exception:
            pass
        return None

    def on_stop(self):
        self.stop_live_profit_intelligence()
        self._release_overnight_background_lock()
        return super().on_stop()

    def auto_start(self):
        if self.auto_event:
            self.set_output("Auto refresh already running.")
            return
        self.auto_event = Clock.schedule_interval(
            lambda *_: (self.refresh_all(silent=True)
                        if in_refresh_window()
                        and self.auto_pause_date != now_ist().strftime("%Y-%m-%d") else None),
            AUTO_REFRESH_SECONDS)
        self.set_output("Auto refresh started (5m interval, trading days only; keep the app in the foreground).")
        self.header_badge.update("AUTO ON", THEME["green_dark"])

    def auto_stop(self):
        if self.auto_event:
            self.auto_event.cancel()
            self.auto_event = None
        self.set_output("Auto refresh stopped.")

    def export_journal(self):
        if not JOURNAL_FILE.exists():
            self.set_output("No journal yet.")
            return
        name = f"signal_doctor_journal_{now_ist().strftime('%Y%m%d_%H%M')}.csv"
        try:
            where = export_file(name, JOURNAL_FILE.read_bytes())
            self.set_output(f"Journal exported:\n{where}")
        except Exception as exc:
            self.set_output(f"Export error: {exc}")

    def copy_journal(self):
        if not JOURNAL_FILE.exists():
            self.set_output("No journal yet.")
            return
        rows = JOURNAL_FILE.read_text(encoding="utf-8").splitlines()
        Clipboard.copy("\n".join(rows[-300:]))
        self.set_output("Journal copied to clipboard.")

    def copy_report(self):
        text = (self.latest_report_text or "").replace("[b]", "").replace("[/b]", "")
        if not text:
            self.set_output("No report to copy.")
            return
        Clipboard.copy(text)
        self.set_output("Report copied.")

    def copy_summary(self):
        if not self.latest_summary_text:
            self.set_output("No summary.")
            return
        Clipboard.copy(self.latest_summary_text.replace("[b]", "").replace("[/b]", ""))
        self.set_output("Summary copied.")

    def build_profit_intelligence(self):
        screen = Screen(name="profit_intelligence")
        root = BoxLayout(orientation="vertical", spacing=dp(7), padding=dp(8))
        panel = RoundedPanel(orientation="vertical", spacing=dp(6), padding=dp(9),
                             size_hint_y=None, height=dp(270), bg="#101010", border="#14532D")
        panel.add_widget(section_header("PROFIT INTELLIGENCE • LIVE NIFTY 500 PREDICTIONS", THEME["green"]))
        panel.add_widget(LeftLabel(text="[color=#94A3B8]Independent daily market-leader discovery plus existing live Profit Zone / ML validation across official NIFTY 500 constituents.[/color]", size_hint_y=None, height=dp(38)))
        actions = GridLayout(cols=2, spacing=dp(6), size_hint_y=None, height=dp(132))
        actions.add_widget(self.button("START LIVE NIFTY 500", self.start_live_profit_intelligence, "#064E3B", network=True, small=True))
        actions.add_widget(self.button("STOP LIVE", self.stop_live_profit_intelligence, "#7F1D1D", small=True))
        actions.add_widget(self.button("TRAIN HISTORICAL ML", self.start_profit_zone_training, "#064E3B", small=True))
        actions.add_widget(self.button("HISTORICAL RESEARCH SCAN", self.start_profit_zone_scan, "#334155", small=True))
        actions.add_widget(self.button("OVERNIGHT NEXT-SESSION SCAN", self.start_overnight_scan, "#1D4ED8", small=True))
        actions.add_widget(self.button("PREMARKET ASSESSMENT SCAN", self.start_premarket_assessment_scan, "#0F766E", small=True))
        panel.add_widget(actions)
        self.shadow_mode_button = self.button("UPSTOX SHADOW MODE: OFF · READ-ONLY", self.toggle_upstox_shadow_mode, "#475569", small=True)
        if bool(self.settings.get("upstox_shadow_mode", False)):
            self.shadow_mode_button.text = "UPSTOX SHADOW MODE: ON · READ-ONLY"
            self.shadow_mode_button.background_color = rgba("#065F46")
        panel.add_widget(self.shadow_mode_button)
        self.profit_zone_status = LeftLabel(text="[color=#FBBF24]READY • Upstox is read-only; shadow mode records decisions without broker orders.[/color]", size_hint_y=None, height=dp(38))
        panel.add_widget(self.profit_zone_status)
        root.add_widget(panel)
        sv=ScrollView(do_scroll_x=False, bar_width=dp(3),
                      scroll_type=["bars", "content"], do_scroll_y=True)
        self.profit_zone_scroll = sv
        # Content-driven Label; force a second fit after async text changes.
        self.profit_zone_output=Label(
            text="[color=#CBD5E1]No scan results yet.\n\nTap HISTORICAL RESEARCH SCAN for stored NSE equities, or START LIVE NIFTY 500 for current live candidates.\n\nDiscovery only: this screen does not place trades.[/color]",
            size_hint=(1, None), height=dp(180), halign="left", valign="top",
            markup=True, color=(0.82,0.86,0.92,1), font_size="12sp",
            padding=(dp(8),dp(8)))
        self.profit_zone_output.bind(
            width=self._fit_profit_zone_output,
            texture_size=self._fit_profit_zone_output)
        sv.add_widget(self.profit_zone_output)
        root.add_widget(sv)
        screen.add_widget(root)
        return screen

    def toggle_upstox_shadow_mode(self):
        enabled = not bool(self.settings.get("upstox_shadow_mode", False))
        self.settings["upstox_shadow_mode"] = enabled
        save_settings(self.settings)
        if getattr(self, "shadow_mode_button", None):
            self.shadow_mode_button.text = "UPSTOX SHADOW MODE: ON · READ-ONLY" if enabled else "UPSTOX SHADOW MODE: OFF · READ-ONLY"
            self.shadow_mode_button.background_color = rgba("#065F46" if enabled else "#475569")
        self._profit_zone_status("Shadow ON: Upstox live quotes, validation and shadow records only; no wallet fills or broker orders." if enabled else "Shadow OFF: virtual paper-wallet execution may run; no broker orders are submitted.", "#00D68F" if enabled else "#929292")

    def _fit_profit_zone_output(self, widget, _value=None):
        """Recalculate wrapped text geometry after width or texture changes."""
        if widget is None:
            return
        try:
            widget.text_size = (max(1, float(widget.width) - dp(16)), None)
            widget.texture_update()
            widget.height = max(dp(180), float(widget.texture_size[1]) + dp(24))
        except Exception:
            pass

    def _publish_profit_zone_output(self, text, preserve_scroll=True):
        """Publish on Kivy's main thread and force a content-fit pass."""
        def apply(*_):
            widget = getattr(self, "profit_zone_output", None)
            if widget is None:
                return
            scroll = getattr(self, "profit_zone_scroll", None)
            old_scroll = getattr(scroll, "scroll_y", 1) if scroll is not None else 1
            widget.text = str(text or "[color=#FBBF24]No report content returned.[/color]")
            self._fit_profit_zone_output(widget)
            Clock.schedule_once(lambda *_: self._fit_profit_zone_output(widget), 0.05)
            if scroll is not None:
                scroll.scroll_y = old_scroll if preserve_scroll else 1
        Clock.schedule_once(apply, 0)

    def _profit_zone_status(self, message, color="#929292"):
        safe=escape_markup(str(message))
        if self.profit_zone_status:
            Clock.schedule_once(lambda *_: setattr(self.profit_zone_status,"text",f"[color={color}]{safe}[/color]"),0)

    def start_profit_zone_training(self):
        if self.profit_zone_running or self.profit_zone_live_running:
            self._profit_zone_status("Another Profit Intelligence task is already running. Wait for it to finish.","#FBBF24"); return
        if USER_DATA_DIR is None:
            self._profit_zone_status("Sign in first to initialize account storage.","#F87171"); return
        self.profit_zone_running=True
        self._profit_zone_status("Training T1 and T2 models independently…", "#FBBF24")
        if self.profit_zone_output:
            self.profit_zone_output.text = "[b]ZONE ML TRAINING[/b]\n\nBuilding labelled pivot outcomes. Please wait…"
        def worker():
            auto_rescan = False
            try:
                engine=ProfitZoneEngine(USER_DATA_DIR)
                result=engine.train()
                t1=result.get("t1") or {}; t2=result.get("t2") or {}
                def target_line(name, obj):
                    status = obj.get("status", "NOT TRAINED")
                    if status == "TRAINED":
                        return (f"{name}: TRAINED | samples {obj.get('samples', 0):,} | "
                                f"balanced accuracy {float(obj.get('test_balanced_accuracy', 0))*100:.1f}% | "
                                f"Brier {obj.get('test_brier', '—')}")
                    return (f"{name}: {status} | samples {obj.get('samples', 0):,} | "
                            f"positive {obj.get('positive_samples', 0):,} / negative {obj.get('negative_samples', 0):,}")
                lines = ["[b]ZONE ML TRAINING REPORT[/b]",
                         f"Labelled outcomes: {result.get('samples', 0):,}",
                         target_line("T1 BEFORE SL", t1), target_line("T2 BEFORE SL", t2),
                         "\nMetrics are chronological holdout diagnostics, not guaranteed live win rates."]
                msg = "\n".join(lines)
                auto_rescan = bool(t1.get("status") == "TRAINED" or t2.get("status") == "TRAINED")
                self.profit_zone_training_summary = msg
                def publish_training(*_):
                    self._publish_profit_zone_output(
                        msg + ("\n\n[b]Refreshing zone predictions with the newly trained model…[/b]"
                               if auto_rescan else "\n\nTrain with more labelled history, then scan again."),
                        preserve_scroll=False)
                    self._profit_zone_status("Training complete • T1 " + t1.get("status", "NOT TRAINED") + " • T2 " + t2.get("status", "NOT TRAINED"), "#00D68F" if auto_rescan else "#FBBF24")
                Clock.schedule_once(publish_training, 0)
            except Exception as exc:
                msg="TRAINING ERROR: "+friendly_error(exc)
                previous = getattr(self, "profit_zone_last_good_report", "")
                display_error = (previous + "\n\n[color=#F87171][b]" + escape_markup(msg)
                                 + "[/b][/color]" if previous else
                                 "[color=#F87171][b]" + escape_markup(msg) + "[/b][/color]")
                self._publish_profit_zone_output(display_error, preserve_scroll=True)
                self._profit_zone_status(msg,"#F87171")
            finally:
                self.profit_zone_running=False
                if auto_rescan:
                    Clock.schedule_once(lambda *_: self.start_profit_zone_scan(), 0.8)
        threading.Thread(target=worker,daemon=True).start()

    def _paper_monitor_tick(self):
        """Poll every open paper position independently of the visible Wallet tab.

        This monitor is started/stopped with Live Profit Intelligence and runs in a
        worker thread. It never submits broker orders; it only marks virtual positions.
        """
        if self.paper_monitor_busy or not getattr(self, "firebase", None) or not self.firebase.is_authenticated:
            return
        if not in_market_hours():
            return
        uid = str(self.firebase.uid or "default")
        try:
            positions = wallet_snapshot(uid).get("positions", [])
        except Exception as exc:
            backend_record_error("PAPER_MONITOR_SNAPSHOT", exc)
            return
        if not positions:
            return
        token = self.get_upstox_token()
        if not token:
            pz_pipeline_record("PAPER-MONITOR", uid, "PAPER_MONITOR", "UPSTOX_TOKEN_UNAVAILABLE",
                               detail="Open paper positions were not marked; monitoring will retry.")
            return
        self.paper_monitor_busy = True
        def worker():
            cycle = "PAPER-MON-" + uuid.uuid4().hex[:16].upper()
            try:
                client = UpstoxClient(token)
                for position in positions:
                    sid = str(position.get("signal_id") or "")
                    symbol = str(position.get("symbol") or "").upper().strip()
                    if not sid or not symbol:
                        pz_pipeline_record(cycle, uid, "PAPER_MONITOR", "POSITION_IDENTITY_MISSING",
                                           symbol=symbol, signal_id=sid)
                        continue
                    try:
                        details = client.resolve_instrument_details(symbol)
                        ltp = client.fetch_ltp(details["instrument_key"])
                        if safe_float(ltp, None) is None:
                            pz_pipeline_record(cycle, uid, "PAPER_MONITOR", "LIVE_LTP_UNAVAILABLE",
                                               symbol=symbol, signal_id=sid)
                            continue
                        marked = wallet_mark_price(sid, ltp, uid)
                        pz_pipeline_record(cycle, uid, "PAPER_MONITOR",
                            "POSITION_CLOSED" if marked.get("closed") else "POSITION_MARKED",
                            symbol=symbol, signal_id=sid,
                            detail=json.dumps(marked, default=str)[:2500])
                        if marked.get("closed"):
                            with self.lock:
                                live_signal = next((x for x in self.signals or []
                                    if str(x.get("signal_id") or x.get("id") or "") == sid), None)
                                if live_signal is not None:
                                    stamp = now_text()
                                    live_signal.update({"is_finalized": True, "status": "CLOSED",
                                        "audit_state": "FINALIZED", "tracking_state": "FINALIZED",
                                        "execution_state": "COMPLETED", "completed_at": stamp,
                                        "audited_at": stamp, "paper_exit_reason": marked.get("exit_reason"),
                                        "paper_realized_pnl": marked.get("realized_pnl")})
                                    try: Storage.save_signals(self.signals)
                                    except Exception as save_exc:
                                        backend_record_error("PAPER_MONITOR_SIGNAL_SAVE", save_exc)
                    except Exception as exc:
                        backend_record_error("PAPER_MONITOR_SYMBOL_" + symbol, exc)
                        pz_pipeline_record(cycle, uid, "PAPER_MONITOR", type(exc).__name__.upper(),
                                           symbol=symbol, signal_id=sid, detail=friendly_error(exc))
            finally:
                self.paper_monitor_busy = False
        threading.Thread(target=worker, name="sdp-paper-position-monitor", daemon=True).start()

    def start_live_profit_intelligence(self):
        if USER_DATA_DIR is None:
            self._profit_zone_status("Sign in first to initialize account storage.", "#F87171"); return
        if self.profit_zone_live_event is not None:
            self._profit_zone_status("Live NIFTY 500 scanner is already running.", "#FBBF24"); return
        if self.profit_zone_running or self.profit_zone_live_running:
            self._profit_zone_status("Another Profit Intelligence task is running. Wait for it to finish.", "#FBBF24"); return
        try:
            if not Storage.load_token():
                raise RuntimeError("No saved Upstox token. Open MORE → UPSTOX ACCESS TOKEN, save and validate a fresh token.")
        except Exception as exc:
            self._profit_zone_status(friendly_error(exc), "#F87171"); return
        self.profit_zone_live_stop.clear()
        self._profit_zone_status("Starting live NIFTY 500 feed…", "#FBBF24")
        if self.profit_zone_output:
            self.profit_zone_output.text=("[b]LIVE PROFIT INTELLIGENCE[/b]\n\nConnecting to Upstox for completed 5-minute candles. "
                "Historical candles are used only for ML feature warm-up; only fresh live-session zones are displayed.")
        self._run_live_profit_scan()
        self.profit_zone_live_event=Clock.schedule_interval(lambda *_: self._run_live_profit_scan(), 300)
        # Separate 60-second LTP polling for all OPEN wallet positions, whether or not
        # the user has opened Wallet or Watchlist. Existing watchlist polling remains.
        self._paper_monitor_tick()
        if self.paper_monitor_event is None:
            self.paper_monitor_event = Clock.schedule_interval(lambda *_: self._paper_monitor_tick(), 60)

    def stop_live_profit_intelligence(self):
        self.profit_zone_live_stop.set()
        if self.profit_zone_live_event is not None:
            try: self.profit_zone_live_event.cancel()
            except Exception: pass
            self.profit_zone_live_event=None
        # STOP LIVE disables new zone scans only. Keep monitoring already-open
        # virtual positions so their T1/T2/SL lifecycle can still complete.
        self._profit_zone_status("New live scans stopped; monitoring continues for open paper positions.", "#FBBF24")


    def _process_profit_zones_automatic(self, zones, token):
        """Existing automatic pipeline with durable stage-level evidence diagnostics."""
        uid=str(getattr(self.firebase,"uid","") or "default")
        cycle="PZC-"+uuid.uuid4().hex[:20].upper()
        stats={"created":0,"validated":0,"validation_attempted":0,"validation_passed":0,
               "validation_failed":0,"executed":0,"blocked":0,"candidates":0,
               "processed_candidates":0,"deferred_candidates":0,"duplicates":0,
               "same_stock_suppressed":0,
               "finalized_duplicates_skipped":0,"validation_errors":0,
               "qualification_rejected":0,"paper_qualified":0,"paper_not_triggered":0,
               "signal_build_rejected":0,"holly_shadow_evaluated":0,
               "holly_shadow_eligible":0,"holly_shadow_queued_candidates":0,"reasons":{}}
        def reject(stage,reason,zone=None,signal=None,detail=""):
            stats["blocked"]+=1
            key=str(reason or "UNKNOWN")
            stats["reasons"][key]=stats["reasons"].get(key,0)+1
            pz_pipeline_record(cycle,uid,stage,key,
                zone.get("symbol","") if isinstance(zone,dict) else "",
                signal.get("signal_id","") if isinstance(signal,dict) else "",detail)
        if not token:
            reject("AUTH","UPSTOX_TOKEN_MISSING")
            return stats
        if not zones:
            pz_pipeline_record(cycle,uid,"DISCOVERY","NO_FRESH_ZONES")
            return stats
        # Generative/local Holly AI is disabled in V5.4.44; ML validation is independent.
        raw_candidates=[z for z in zones if isinstance(z,dict)
            and str(z.get("direction","")).upper()=="LONG"
            and z.get("data_freshness")=="LIVE"
            and safe_float(z.get("candle_age_hours"),999)<=0.25]
        # Enforce one candidate per stock at the automatic-pipeline boundary too.
        # This protects against duplicate rows from either live or historical scan paths.
        candidates=pz_dedupe_zones(raw_candidates)
        stats["same_stock_suppressed"] = max(0, len(raw_candidates)-len(candidates))
        stats["candidates"]=len(candidates)
        excluded=sum(1 for z in zones if isinstance(z,dict))-len(raw_candidates)
        if excluded:
            pz_pipeline_record(cycle,uid,"DISCOVERY_GATE","NOT_LONG_OR_NOT_FRESH",
                               detail=f"{excluded} zone rows excluded from automatic signal generation.")
        candidates.sort(key=lambda z:safe_float(z.get("rank"),0),reverse=True)
        # Drop candidates that can never trade again BEFORE applying the cycle cap,
        # otherwise they occupy the top slots and starve newer zones.
        backend_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            filled_ids={str(r[0]) for r in db.execute("SELECT signal_id FROM wallet_positions")}
        today=now_ist().strftime("%Y-%m-%d")
        with self.lock:
            known={str(x.get("zone_id")):x for x in self.signals if x.get("zone_id")}
        actionable=[]
        for z in candidates:
            old=known.get(str(z.get("zone_id") or pz_stable_zone_id(z)))
            if old is not None:
                closed_reason=None
                if lifecycle_finalized(old):
                    closed_reason="FINALIZED_SIGNAL_NOT_REOPENED"
                    stats["finalized_duplicates_skipped"]+=1
                elif str(old.get("signal_id") or old.get("id") or "") in filled_ids:
                    closed_reason="ALREADY_PAPER_FILLED"
                elif (old.get("signal_date")!=today or old.get("session_state")=="CLOSED"
                      or old.get("status") in ("AUDIT_PENDING","SETUP_INVALIDATED")):
                    closed_reason="EXPIRED_OR_INVALIDATED"
                if closed_reason:
                    stats["duplicates"]+=1
                    pz_pipeline_record(cycle,uid,"SIGNAL_IDENTITY",closed_reason,
                        symbol=z.get("symbol",""),signal_id=old.get("signal_id",""))
                    continue
            actionable.append(z)
        candidates=actionable
        selected_candidates = candidates[:PZ_AUTO_MAX_SIGNALS_PER_CYCLE]
        stats["deferred_candidates"] = max(0, len(candidates) - len(selected_candidates))
        if stats["deferred_candidates"]:
            pz_pipeline_record(cycle,uid,"DISCOVERY_GATE","CYCLE_CAP_DEFERRED",
                detail=f"{stats['deferred_candidates']} fresh candidates deferred to later cycles; no candidate discarded.")
        for zone in selected_candidates:
            stats["processed_candidates"] += 1
            signal=pz_signal_from_zone(zone)
            if not signal:
                stats["signal_build_rejected"]+=1
                reject("SIGNAL_BUILD","INVALID_ZONE_LEVELS_OR_ID",zone=zone,
                       detail="Requires LONG, symbol, stable zone ID and valid SL<Entry<T1<T2.")
                continue
            sid=signal["signal_id"]
            with self.lock:
                existing=next((x for x in self.signals
                    if str(x.get("signal_id") or x.get("id") or "")==sid
                    or str(x.get("zone_id") or "")==signal["zone_id"]),None)
                if existing is not None:
                    # Saved by the old code with off-tick prices: repair (it was never filled).
                    if not lifecycle_finalized(existing) and zone.get("tick_size"):
                        for k in ("entry","sl","t1","t2"):
                            existing[k]=signal[k]
                        existing["frozen_levels"]=dict(signal["frozen_levels"])
                    signal=existing
                    stats["duplicates"]+=1
                    pz_pipeline_record(cycle,uid,"SIGNAL_IDENTITY","EXISTING_SIGNAL_REUSED",
                                       zone=zone,signal=signal)
                    if lifecycle_finalized(signal):
                        stats["finalized_duplicates_skipped"] += 1
                        pz_pipeline_record(cycle,uid,"SIGNAL_IDENTITY","FINALIZED_SIGNAL_NOT_REOPENED",
                                           zone=zone,signal=signal,
                                           detail="A finalized signal remains immutable; a new zone identity is required for a new trade.")
                        continue
                else:
                    self.signals.append(signal)
                    stats["created"]+=1
                    Storage.save_signals(self.signals)
            try:
                stats["validation_attempted"] += 1
                report=self.validate_signal(signal,token)
                stats["validated"]+=1  # validation completed; pass/fail is tracked separately below
                tq=report.get("technical_quality") or {}
                validation_ok = (report.get("feed_status") == "LIVE"
                                 and report.get("execution_valid") is True
                                 and report.get("ltp_available") is True)
                if validation_ok:
                    stats["validation_passed"] += 1
                else:
                    stats["validation_failed"] += 1
                    pz_pipeline_record(cycle,uid,"VALIDATION", "VALIDATION_COMPLETED_WITH_GATES_FAILED",
                        zone=zone,signal=signal,
                        detail=json.dumps({"feed_status":report.get("feed_status"),
                            "execution_valid":report.get("execution_valid"),
                            "ltp_available":report.get("ltp_available"),
                            "verdict":report.get("verdict")},default=str))
                signal["profit_zone_alignment"]=bool((report.get("zone_probability_alignment") or {}).get("eligible", False)) if signal.get("zone_id") else True
                signal["market_data_fresh"]=bool(signal.get("market_data_fresh")
                    and report.get("feed_status")=="LIVE" and report.get("execution_valid") is True)
                signal["quality_grade"]=str(tq.get("grade") or "UNGRADED")
                signal["data_completeness"]=safe_float(tq.get("data_quality"),None)
                signal["quality_gates_passed"]=tq.get("gates_passed") is True
                signal["auto_validation_report"]={"verdict":report.get("verdict"),
                    "feed_status":report.get("feed_status"),"execution_valid":report.get("execution_valid"),
                    "grade":signal["quality_grade"],"data_completeness":signal["data_completeness"],
                    "validated_at":now_text()}
                Storage.save_signals(self.signals)
                ltp=safe_float(report.get("cmp"),None)
                qualification=paper_signal_qualification(signal)
                if qualification.get("eligible"):
                    stats["paper_qualified"] += 1
                if not qualification.get("eligible"):
                    stats["qualification_rejected"]+=1
                    reject("PAPER_QUALIFICATION","PAPER_QUALIFICATION_FAILED",zone,signal,
                           "; ".join(qualification.get("reasons") or []))
                elif report.get("sl_hit") or report.get("t1_hit"):
                    stats["paper_not_triggered"]+=1
                    reject("PAPER_EXECUTION","SETUP_ALREADY_RESOLVED_NO_LATE_ENTRY",zone,signal)
                elif ltp is None:
                    stats["paper_not_triggered"]+=1
                    reject("PAPER_EXECUTION","LIVE_PRICE_UNAVAILABLE",zone,signal)
                elif bool(self.settings.get("upstox_shadow_mode", False)):
                    shadow = {"mode": "UPSTOX_READ_ONLY_SHADOW", "status": "SHADOW_QUALIFIED",
                        "observed_ltp": ltp, "observed_at": now_text(),
                        "qualification": qualification, "ml_validation": report.get("ml_validation"),
                        "zone_probability_alignment": report.get("zone_probability_alignment")}
                    signal["shadow_mode"] = shadow
                    stats["shadow_qualified"] = stats.get("shadow_qualified", 0) + 1
                    pz_pipeline_record(cycle,uid,"SHADOW_EXECUTION","SHADOW_SIGNAL_QUALIFIED",
                        zone=zone,signal=signal,detail=json.dumps(shadow,default=str)[:2500])
                    Storage.save_signals(self.signals)
                else:
                    fill=wallet_auto_execute_signal(signal,ltp,uid)
                    if fill.get("executed"):
                        stats["executed"]+=1
                        pz_pipeline_record(cycle,uid,"PAPER_EXECUTION","PAPER_FILL_CONFIRMED",
                                           zone=zone,signal=signal,detail=json.dumps(fill,default=str)[:2500])
                    else:
                        stats["paper_not_triggered"]+=1
                        reject("PAPER_EXECUTION",fill.get("reason") or "PAPER_ENTRY_NOT_TRIGGERED",
                               zone,signal,json.dumps(fill,default=str)[:2500])
                Storage.save_signals(self.signals)
            except Exception as exc:
                stats["validation_errors"]+=1
                tb = traceback.extract_tb(exc.__traceback__)
                frame = tb[-1] if tb else None
                location = (f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}" if frame else "unknown")
                exception_detail = f"{type(exc).__name__}: {friendly_error(exc)} | at {location}"
                reject("VALIDATION_OR_EXECUTION_EXCEPTION",type(exc).__name__.upper(),
                       zone,signal,exception_detail)
                signal["auto_pipeline_error"]=friendly_error(exc)
                signal["auto_pipeline_error_at"]=now_text()
                signal["auto_pipeline_cycle_id"]=cycle
                backend_record_error("PZ_AUTO_PIPELINE",exc)
                try: Storage.save_signals(self.signals)
                except Exception as save_exc:
                    pz_pipeline_record(cycle,uid,"PERSISTENCE","SIGNAL_SAVE_FAILED",
                                       zone=zone,signal=signal,detail=friendly_error(save_exc))
        return stats


    def _run_live_profit_scan(self):
        if self.profit_zone_live_running or self.profit_zone_live_stop.is_set(): return
        if self.profit_zone_running:
            self._profit_zone_status("Historical ML task active; live scan will resume next cycle.", "#FBBF24"); return
        if not in_refresh_window():
            self._profit_zone_status("Market closed • waiting for the next NSE session.", "#929292"); return
        self.profit_zone_live_running=True
        self._profit_zone_status("Fetching live NIFTY 500 completed 5-minute candles…", "#FBBF24")
        def worker():
            try:
                token=Storage.load_token()
                if not token: raise RuntimeError("Upstox token missing or expired. Save a fresh token in MORE.")
                client=UpstoxClient(token); engine=ProfitZoneEngine(USER_DATA_DIR)
                def progress(index,total,symbol,found,errors):
                    Clock.schedule_once(lambda *_: self._profit_zone_status(
                        f"Live scan {index}/{total} • {symbol} • {found} zones • {errors} feed errors", "#FBBF24"),0)
                results,processed,total,errors,trained=engine.scan_live_nifty500(client,progress_callback=progress)
                feed_cycle="FEED-"+uuid.uuid4().hex[:20].upper()
                feed_uid=str(getattr(self.firebase,"uid","") or "default")
                for feed_symbol,feed_error in (errors or []):
                    pz_pipeline_record(feed_cycle,feed_uid,"MARKET_DATA",
                                       "SYMBOL_FEED_ERROR",symbol=feed_symbol,detail=str(feed_error))
                pipeline_stats = self._process_profit_zones_automatic(results, token)
                models=engine._load_models()
                lines=["[b]LIVE PROFIT INTELLIGENCE • NIFTY 500[/b]",
                    f"Updated: {now_ist().strftime('%d-%b-%Y %H:%M:%S IST')}",
                    f"Universe: official NIFTY 500 | Live feed: {processed}/{total} official symbols processed | Feed errors: {len(errors)} (includes instrument-map misses; all persisted)",
                    f"Models: T1 {'READY' if models.get('t1') else 'UNAVAILABLE'} | T2 {'READY' if models.get('t2') else 'UNAVAILABLE'}",
                    ("Automatic pipeline: unique-stock candidates {candidates} • same-stock duplicates suppressed {same_stock_suppressed} • processed {processed_candidates} • deferred {deferred_candidates} • created {created} • reused {duplicates} • paper-qualified {paper_qualified} • fills {executed}".format(**pipeline_stats)),
                    ("Validation: attempted {validation_attempted} • completed {validated} • passed {validation_passed} • gates failed {validation_failed} • exceptions {validation_errors}".format(**pipeline_stats)),
                    ("Paper: qualification rejects {qualification_rejected} • entry not triggered {paper_not_triggered} • finalized duplicates skipped {finalized_duplicates_skipped} • invalid builds {signal_build_rejected}".format(**pipeline_stats)),
                    "Generative AI: DISABLED | Profit-zone learning: audited local ML only",
                    ("Pipeline rejection reasons: " + (", ".join(f"{k}={v}" for k,v in sorted(pipeline_stats.get("reasons",{}).items())) or "none")),
                    "Fresh Upstox completed 5-minute candles only. Virtual paper trading only; no broker orders.", ""]
                leaders = list(getattr(engine, "last_market_leaders", []) or [])
                leader_stats = getattr(engine, "last_market_leader_stats", {}) or {}
                overnight = overnight_compare_live(now_ist().date().isoformat(), results, leaders)
                if overnight.get("available"):
                    lines.extend(["", "[b]OVERNIGHT → MORNING LIVE MATCH AUDIT[/b]",
                        f"Target session: {overnight['target_date']} | Overnight candidates: {overnight['total']} | Live Profit Zone matches: {len(overnight['matches'])} | Leader-only matches: {len(overnight['leader_only'])} | Not matched: {len(overnight['missed'])}"])
                    for item in overnight["matches"][:30]:
                        lines.append(f"MATCH • {item.get('symbol')} | overnight rank {item.get('rank',0):.1f} | live Profit Zone candidate confirmed")
                    for item in overnight["leader_only"][:20]:
                        lines.append(f"LEADER-ONLY • {item.get('symbol')} | overnight rank {item.get('rank',0):.1f} | live leader, no live Profit Zone match")
                    if not overnight["matches"] and not overnight["leader_only"]:
                        lines.append("No overnight candidates appeared in today's live Profit Zone or daily-leader lists.")
                lines.extend(["", "[b]DAILY MARKET LEADERS • INDEPENDENT DISCOVERY[/b]",
                    f"Live symbols ranked: {leader_stats.get('ranked',0)} | Insufficient live bars: {leader_stats.get('insufficient_live_bars',0)}",
                    "Ranking uses session gain (or intraday change), 15m momentum, acceleration, relative volume and proximity to day high. This is a market-performance ranking, not a win probability."])
                if leaders:
                    for n, leader in enumerate(leaders[:30], 1):
                        change = leader.get("day_change_pct")
                        if change is None:
                            change_text = f"intraday {leader.get('intraday_change_pct',0):+.2f}% (prior close unavailable)"
                        else:
                            change_text = f"day {change:+.2f}%"
                        lines.append(
                            f"[b]{n}. {leader['symbol']} • {change_text} • Discovery {leader['leader_score']:.1f}/100[/b]\n"
                            f"Price ₹{leader['price']:.2f} | 15m {leader.get('momentum_15m_pct') if leader.get('momentum_15m_pct') is not None else '—'}% | "
                            f"30m {leader.get('momentum_30m_pct') if leader.get('momentum_30m_pct') is not None else '—'}% | "
                            f"RVOL {leader.get('rvol') if leader.get('rvol') is not None else '—'} | "
                            f"Day high ₹{leader['day_high']:.2f} | From high {leader.get('distance_from_day_high_pct') if leader.get('distance_from_day_high_pct') is not None else '—'}% | "
                            f"{leader.get('market_leader_type','ACTIVE')}\n")
                else:
                    lines.append("No symbols had enough valid live 1-minute bars to rank in this scan.")
                if results:
                    for n,z in enumerate(results[:30],1):
                        p1="UNAVAILABLE" if z.get("p_t1") is None else f"{z['p_t1']*100:.1f}% model estimate"
                        p2="UNAVAILABLE" if z.get("p_t2") is None else f"{z['p_t2']*100:.1f}% model estimate"
                        lines.append(f"[b]{n}. {z['symbol']} • {z['direction']} • LIVE[/b]\n"
                            f"Live 1m price ₹{z['price']:.2f} | Zone ₹{z['zone_low']:.2f}–₹{z['zone_high']:.2f}\n"
                            f"Entry ₹{z['entry']:.2f} | SL ₹{z['sl']:.2f} | T1 ₹{z['t1']:.2f} | T2 ₹{z['t2']:.2f}\n"
                            f"NET after estimated costs/share: T1 ₹{z['net_t1_per_share']:.2f} | T2 ₹{z['net_t2_per_share']:.2f} | Stop risk ₹{z['net_stop_risk_per_share']:.2f}\n"
                            f"Net T1 R:R {z['net_t1_rr']:.2f} | Est. round-trip cost {z['estimated_round_trip_cost_pct']:.3f}% (spread proxy)\n"
                            f"T1-before-SL {p1} | T2-before-SL {p2} (sequence estimates, not net-win probabilities)\n"
                            f"Zone quality {z.get('zone_quality_score',0):.1f}/100 ({z.get('zone_quality_label','—')}) | "
                            f"Structure {z.get('structural_quality',0):.1f} | Behaviour {z.get('behavioural_quality',0):.1f} | "
                            f"Execution {z.get('execution_quality',0):.1f} ({z.get('zone_execution_state','—')})\n"
                            f"Session {((z.get('behaviour_dna') or {}).get('session','—'))} | Previous {((z.get('behaviour_dna') or {}).get('previous_session','—'))} | "
                            f"Transition {((z.get('behaviour_dna') or {}).get('transition','—'))} | "
                            f"Pivot age {z['age_bars']} bars | Zone ID {str(z.get('zone_id') or pz_stable_zone_id(z))[:10]} | "
                            f"Same-zone source rows {int(z.get('duplicate_count',1) or 1)} | Last completed 5m candle {z['last_candle']}\n")
                else: lines.append("No eligible fresh profit zones in this cycle. No setup is not an error.")
                diag_rows=pz_pipeline_recent_diagnostics(str(getattr(self.firebase,"uid","") or "default"),12)
                if diag_rows:
                    lines.append("\n[b]PIPELINE EVIDENCE / REJECTION DETAILS (recent 12)[/b]")
                    for d in diag_rows:
                        lines.append(f"{d.get('stage')} | {d.get('reason')} | {d.get('symbol') or '—'} | {(d.get('detail') or '')[:220]}")
                if errors:
                    from collections import Counter
                    stage_counts = Counter((str(err).split(" | ",1)[0] or "UNKNOWN") for _,err in errors)
                    lines.append("\n[b]FEED / DATA ISSUES BY STAGE[/b]")
                    lines.extend(f"{stage}: {count}" for stage,count in sorted(stage_counts.items()))
                    lines.append("\n[b]FEED / DATA ISSUES (first 20; exception class and source location included)[/b]")
                    lines.extend(f"{sym}: {err}" for sym,err in errors[:20])
                try:
                    pz_summary = pz_closed_loop_summary()
                    ml_summary = ml_audit_dataset(ML_DATASET_FILE)
                    seq_summary = sequence_dataset_diagnostics(SEQUENCE_DATASET_FILE)
                    lines.extend(["", "[b]CLOSED-LOOP LEARNING STATUS[/b]",
                        f"Verified Profit Zone outcomes: {pz_summary.get('audited_signals',0)} | Zones with outcomes: {pz_summary.get('zones_with_outcomes',0)}",
                        f"Candle ML: {ml_summary.get('audited_signals',0)} audited signals | training gate: {'READY' if ml_summary.get('train_eligible') else 'COLLECTING / BLOCKED'}",
                        f"Sequence ML: {seq_summary.get('audited_signals',0)} audited signals | training gate: {'READY' if seq_summary.get('train_eligible') else 'COLLECTING / BLOCKED'}"])
                except Exception as diag_exc:
                    lines.append("Closed-loop learning diagnostics unavailable: " + friendly_error(diag_exc))
                report="\n".join(lines)
                self.profit_zone_live_last_run=now_ist().isoformat(timespec="seconds")
                if results:
                    self.profit_zone_last_good_report = report
                    self.profit_zone_last_good_results = list(results)
                    self.profit_zone_last_good_at = self.profit_zone_live_last_run
                    display_report = report
                elif getattr(self, "profit_zone_last_good_report", ""):
                    display_report = (
                        self.profit_zone_last_good_report
                        + "\n\n[color=#FBBF24][b]LATEST CYCLE: 0 ELIGIBLE ZONES[/b][/color]"
                        + "\nPrevious successful zone snapshot retained; verify its timestamps before acting."
                    )
                else:
                    display_report = report
                self._publish_profit_zone_output(display_report, preserve_scroll=True)
                self._profit_zone_status(
                    f"LIVE UPDATE • {len(results)} fresh zones • {processed}/{total} symbols • {len(errors)} errors",
                    "#00D68F" if processed else "#F87171")
            except Exception as exc:
                message="LIVE SCAN ERROR: "+friendly_error(exc)
                previous = getattr(self, "profit_zone_last_good_report", "")
                display_error = (
                    previous + "\n\n[color=#F87171][b]" + escape_markup(message)
                    + "[/b][/color]\nPrevious successful results are retained; check their timestamps."
                    if previous else
                    "[color=#F87171][b]" + escape_markup(message) + "[/b][/color]"
                )
                self._publish_profit_zone_output(display_error, preserve_scroll=True)
                self._profit_zone_status(message,"#F87171")
            finally: self.profit_zone_live_running=False
        threading.Thread(target=worker,daemon=True).start()

    def start_premarket_assessment_scan(self):
        """Assess prior-session NIFTY 500 long Profit Zones from direct Upstox V3 history."""
        if self.profit_zone_running or self.profit_zone_live_running:
            self._profit_zone_status("Another Profit Intelligence scan is running. Wait for it to finish.", "#FBBF24")
            return
        if USER_DATA_DIR is None:
            self._profit_zone_status("Sign in first to initialize account storage.", "#F87171")
            return
        self.profit_zone_running = True
        today = now_ist().date()
        cutoff = today - timedelta(days=1)
        self._profit_zone_status("Premarket assessment running · fetching previous-session data directly from Upstox V3…", "#FBBF24")
        self._publish_profit_zone_output(
            "[b]PREMARKET ASSESSMENT SCAN STARTED[/b]\n\n"
            f"Target session: {today.isoformat()}\n"
            f"Historical cutoff: {cutoff.isoformat()} (all candles after cutoff excluded)\n"
            "Source: Upstox V3 Historical Candle API · 5-minute candles\n"
            "Local candle database: NOT USED\n\nScanning official NIFTY 500 constituents…", preserve_scroll=False)
        def progress(index, total, symbol, found, errors=0):
            msg = ("[b]PREMARKET ASSESSMENT[/b]\n\n"
                   f"Target: {today.isoformat()} · Cutoff: {cutoff.isoformat()}\n"
                   f"Progress: {index:,}/{total:,}\nCurrent: {escape_markup(symbol)}\n"
                   f"Candidate zones: {found:,} · Feed errors: {errors:,}\n"
                   "Direct Upstox V3 data · future candles excluded.")
            Clock.schedule_once(lambda *_: self._publish_profit_zone_output(msg, preserve_scroll=True), 0)
            self._profit_zone_status(f"Premarket {index:,}/{total:,} · {found:,} candidates", "#FBBF24")
        def worker():
            try:
                token = self.get_upstox_token()
                if not token:
                    raise RuntimeError("No saved Upstox access token. Save and validate a fresh token first.")
                client = UpstoxClient(token)
                engine = ProfitZoneEngine(USER_DATA_DIR)
                results, scanned, asof, target, errors = engine.scan_overnight(
                    client, progress_callback=progress,
                    asof_date=cutoff.isoformat(), target_date=today.isoformat(), limit=100)
                lines = [
                    "[b]PREMARKET ASSESSMENT RESULTS[/b]",
                    f"Target session: {target} | Data cutoff: {asof}",
                    f"Official NIFTY 500 resolved/scanned: {scanned} | Candidates: {len(results)} | Feed errors: {len(errors)}",
                    "Source: Upstox V3 Historical Candle API · 5-minute OHLCV · direct per-symbol fetch.",
                    "Integrity: local candle database NOT USED; candles after the cutoff date excluded.",
                    "Scope: existing LONG Profit Zone candidates only; this is a premarket watchlist, not a confirmed signal or trade instruction.",
                    "Candidates are saved to the existing overnight candidate registry and shown on Dashboard.", ""]
                for n, z in enumerate(results[:100], 1):
                    prob = "N/A" if z.get("p_t1") is None else f"{z['p_t1'] * 100:.1f}% model estimate"
                    lines.append(
                        f"[b]{n}. {escape_markup(str(z.get('symbol', '—')))} · LONG · Rank {safe_float(z.get('rank'), 0):.1f} · {escape_markup(str(z.get('zone_quality_label', '—')))}[/b]\n"
                        f"Previous close ₹{safe_float(z.get('price'), 0):.2f} | Zone ₹{safe_float(z.get('zone_low'), 0):.2f}–₹{safe_float(z.get('zone_high'), 0):.2f}\n"
                        f"Entry ₹{safe_float(z.get('entry'), 0):.2f} | SL ₹{safe_float(z.get('sl'), 0):.2f} | T1 ₹{safe_float(z.get('t1'), 0):.2f}\n"
                        f"Structure {safe_float(z.get('structural_quality'), 0):.1f} | Behaviour {safe_float(z.get('behavioural_quality'), 0):.1f} | Execution {safe_float(z.get('execution_quality'), 0):.1f} | T1 model estimate {prob}\n")
                if errors:
                    lines += ["", "Feed errors (first 15):"]
                    lines.extend(f"{escape_markup(str(sym))}: {escape_markup(str(err))}" for sym, err in errors[:15])
                if not results:
                    lines += ["", "No eligible zones returned. Review feed errors and data sufficiency; no candidates were fabricated."]
                report = "\n".join(lines)
                self.profit_zone_last_good_report = report
                self.profit_zone_last_good_results = list(results)
                self.profit_zone_last_good_at = now_ist().isoformat(timespec="seconds")
                self._publish_profit_zone_output(report, preserve_scroll=False)
                Clock.schedule_once(lambda *_: self.refresh_dashboard_premarket_assessment(), 0)
                self._profit_zone_status(f"PREMARKET COMPLETE · {len(results)} candidates · target {target}", "#00D68F")
            except Exception as exc:
                msg = "PREMARKET SCAN ERROR: " + friendly_error(exc)
                self._publish_profit_zone_output("[color=#F87171][b]" + escape_markup(msg) + "[/b][/color]", preserve_scroll=True)
                self._profit_zone_status(msg, "#F87171")
            finally:
                self.profit_zone_running = False
        threading.Thread(target=worker, name="sdp-premarket-upstox-v3", daemon=True).start()

    def _overnight_service_state_file(self):
        """Shared app-private status file used by the Android foreground service."""
        if USER_DATA_DIR is None:
            return None
        return Path(USER_DATA_DIR) / "overnight_service_state.json"

    def _poll_overnight_service_status(self, *_):
        """Refresh the UI from service-owned state; safe to call after app resume."""
        state_file = self._overnight_service_state_file()
        if state_file is None or not state_file.exists():
            return True
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
            status = str(state.get("status", "RUNNING")).upper()
            message = str(state.get("message", "Overnight scan service running"))
            if self.profit_zone_status:
                color = "#00D68F" if status == "COMPLETE" else ("#F87171" if status == "ERROR" else "#FBBF24")
                self._profit_zone_status(message, color)
            report = str(state.get("report", ""))
            if report and self.profit_zone_output:
                self._publish_profit_zone_output(report, preserve_scroll=False)
            if status in ("COMPLETE", "ERROR", "STOPPED"):
                self.profit_zone_running = False
                event = getattr(self, "_overnight_service_poll_event", None)
                if event:
                    event.cancel()
                    self._overnight_service_poll_event = None
                return False
        except Exception as exc:
            logging.warning("Overnight service status read failed: %s", friendly_error(exc))
        return True

    def _start_android_overnight_service(self):
        """Launch the separately packaged Android foreground service; no server required."""
        if USER_DATA_DIR is None or not getattr(self.firebase, "uid", ""):
            self._profit_zone_status("Sign in first; local account storage is required.", "#F87171")
            return False
        try:
            from jnius import autoclass
            activity = autoclass("org.kivy.android.PythonActivity").mActivity
            package_name = str(activity.getPackageName())
            service_class = autoclass(package_name + ".ServiceSdpscan")
            state_file = self._overnight_service_state_file()
            if state_file:
                atomic_write(state_file, json.dumps({
                    "status": "STARTING", "message": "Starting Android foreground scan service…",
                    "updated_at": now_ist().isoformat(timespec="seconds"), "progress": 0,
                    "total": 500, "report": ""
                }, ensure_ascii=False).encode("utf-8"))
            # Service receives only the authenticated UID; token remains in the encrypted
            # app-private vault and is read by the service process from the same sandbox.
            try:
                request_path = Path(BASE_DIR) / "sdp_overnight_service_request.json"
                atomic_write(request_path, json.dumps({"uid": str(self.firebase.uid),
                    "updated_at": now_ist().isoformat(timespec="seconds")}).encode("utf-8"))
            except Exception:
                pass
            service_class.start(activity, str(self.firebase.uid))
            self.profit_zone_running = True
            self._profit_zone_status("ANDROID FOREGROUND SERVICE RUNNING • backend host not required", "#00D68F")
            if self.profit_zone_output:
                self.profit_zone_output.text = (
                    "[b]OVERNIGHT SCAN • ANDROID FOREGROUND SERVICE[/b]\n\n"
                    "Running in a separate Android service process. You may minimize the app.\n"
                    "A persistent notification remains visible while scanning.\n"
                    "Market data: Upstox V3 directly. Storage and ML: this device.\n"
                    "No VPS or backend host is used for this scan."
                )
            old_event = getattr(self, "_overnight_service_poll_event", None)
            if old_event:
                old_event.cancel()
            self._overnight_service_poll_event = Clock.schedule_interval(
                self._poll_overnight_service_status, 2.0)
            return True
        except Exception as exc:
            self.profit_zone_running = False
            self._profit_zone_status("ANDROID SERVICE START FAILED: " + friendly_error(exc), "#F87171")
            write_crash_log("ANDROID OVERNIGHT SERVICE START", exc)
            return False

    def start_overnight_scan(self):
        # Android builds delegate overnight work to a dedicated foreground service.
        # The existing ProfitZoneEngine and scan_overnight() pipeline are not modified.
        try:
            from jnius import autoclass as _android_autoclass
            _android_autoclass("org.kivy.android.PythonActivity")
            _is_android_runtime = True
        except Exception:
            _is_android_runtime = False
        if _is_android_runtime:
            if self.profit_zone_running or self.profit_zone_live_running:
                self._profit_zone_status("Another Profit Intelligence scan is running. Wait for it to finish.", "#FBBF24")
                return
            self._start_android_overnight_service()
            return
        if self.profit_zone_running or self.profit_zone_live_running:
            self._profit_zone_status("Another Profit Intelligence scan is running. Wait for it to finish.","#FBBF24"); return
        if USER_DATA_DIR is None:
            self._profit_zone_status("Sign in first to initialize account storage.","#F87171"); return
        self.profit_zone_running=True
        self._overnight_scan_started_at = now_ist().isoformat(timespec="seconds")
        wake_lock_ok = self._acquire_overnight_background_lock()
        background_note = ("Android partial wake lock acquired; scan can continue while the app is backgrounded."
                           if wake_lock_ok else
                           "Wake lock unavailable; background continuation depends on Android battery policy.")
        self._profit_zone_status("Overnight scan running • background mode enabled" if wake_lock_ok else
                                 "Overnight scan running • background continuation not guaranteed", "#FBBF24")
        if self.profit_zone_output:
            self.profit_zone_output.text=("[b]OVERNIGHT SCAN STARTED[/b]\n\n"
                "Fetching completed 5-minute historical candles directly from Upstox V3. Local candle database is not used.\n\n"
                + background_note + "\nKeep Signal Doctor Pro installed and do not Force Stop it.")
        def progress(index,total,symbol,found,errors=0):
            msg=(f"[b]OVERNIGHT SCAN[/b]\n\nProgress: {index:,}/{total:,} symbols\n"
                 f"Current: {escape_markup(symbol)}\nCandidates: {found:,} • Errors: {errors:,}\nFuture candles excluded.")
            Clock.schedule_once(lambda *_: setattr(self.profit_zone_output,"text",msg),0)
            self._profit_zone_status(f"Overnight {index:,}/{total:,} • {found:,} candidates","#FBBF24")
        def worker():
            try:
                token = self.get_upstox_token()
                if not token:
                    raise RuntimeError("No saved Upstox access token. Open MORE → UPSTOX ACCESS TOKEN, save and validate a fresh token.")
                client = UpstoxClient(token)
                engine=ProfitZoneEngine(USER_DATA_DIR)
                results,total,asof_date,target_date,errors=engine.scan_overnight(client,progress_callback=progress,limit=100)
                lines=["[b]OVERNIGHT PREDICTOR • NEXT SESSION[/b]",
                       f"Historical data cutoff: {asof_date} (IST) | Target session: {target_date}",
                       f"Universe: official NIFTY 500 | Historical symbols scanned: {total} | Ranked candidates: {len(results)} | Symbol errors: {len(errors)}",
                       "Method: confirmed LONG Profit Zone candidates ranked by existing structural, behaviour, execution and ML evidence.",
                       "Data source: UPSTOX V3 HISTORICAL CANDLE API • 5-minute interval • direct per-symbol fetch.",
                       "Data window: one-month API window ending at cutoff. Upstox V3 limits 1–15 minute history requests to one month.",
                       "Integrity: local candle database NOT USED; only completed candles dated on/before cutoff were used. This is a candidate ranking, not a guaranteed performer forecast.",
                       "Background: Android partial wake lock is held during this scan; app may be minimized/locked. Force Stop, device shutdown, OEM task-kill or lost network can still interrupt it.",""]
                for n,z in enumerate(results[:100],1):
                    p1="N/A" if z.get("p_t1") is None else f"{z['p_t1']*100:.1f}% model estimate"
                    lines.append(f"[b]{n}. {z['symbol']} • Rank {z.get('rank',0):.1f} • {z.get('zone_quality_label','—')}[/b]\n"
                        f"As-of close ₹{z.get('price',0):.2f} | Zone ₹{z.get('zone_low',0):.2f}–₹{z.get('zone_high',0):.2f}\n"
                        f"Entry ₹{z.get('entry',0):.2f} | SL ₹{z.get('sl',0):.2f} | T1 ₹{z.get('t1',0):.2f} | T2 ₹{z.get('t2',0):.2f}\n"
                        f"Structure {z.get('structural_quality',0):.1f} | Behaviour {z.get('behavioural_quality',0):.1f} | Execution {z.get('execution_quality',0):.1f} | T1 {p1}\n"
                        f"Last candle {z.get('last_candle','—')} | Future data used: NO\n")
                lines.extend(["", "Morning comparison: the next live NIFTY 500 scan will automatically compare its Profit Zone candidates and daily leaders with this saved target-session list.",
                              "MATCH = symbol appears in morning live Profit Zone results; LEADER-ONLY = appears only in daily market leaders."])
                if errors: lines.append("Feed/history errors (first 15):\n"+"\n".join(f"{a}: {b}" for a,b in errors[:15]))
                report="\n".join(lines)
                self._publish_profit_zone_output(report,preserve_scroll=False)
                self._profit_zone_status(f"OVERNIGHT COMPLETE • {len(results)} candidates • target {target_date}","#00D68F")
            except Exception as exc:
                msg="OVERNIGHT SCAN ERROR: "+friendly_error(exc)
                self._publish_profit_zone_output("[color=#F87171][b]"+escape_markup(msg)+"[/b][/color]",preserve_scroll=True)
                self._profit_zone_status(msg,"#F87171")
            finally:
                self.profit_zone_running=False
                self._release_overnight_background_lock()
        # Non-daemon worker is not discarded merely because the UI thread is paused.
        threading.Thread(target=worker, name="sdp-overnight-upstox-v3", daemon=False).start()

    def start_profit_zone_scan(self):
        if self.profit_zone_running or self.profit_zone_live_running:
            self._profit_zone_status("Another Profit Intelligence task is already running. Wait for it to finish.","#FBBF24"); return
        if USER_DATA_DIR is None:
            self._profit_zone_status("Sign in first to initialize account storage.","#F87171"); return
        self.profit_zone_running=True
        self._profit_zone_status("Scanning all symbols with stored NSE 5-minute candles…","#FBBF24")
        if self.profit_zone_output:
            self.profit_zone_output.text="[b]SCAN STARTED[/b]\n\nConnecting to local historical database…\nWaiting for first progress update."
        def progress(index, total, symbol, found):
            pct=(100.0*index/total) if total else 100.0
            msg=f"[b]SCANNING NSE HISTORY[/b]\n\nProgress: {index:,} / {total:,} symbols ({pct:.1f}%)\nCurrent: {escape_markup(symbol)}\nCandidate zones found: {found:,}\n\nPlease keep the app open until scan completes."
            Clock.schedule_once(lambda *_: setattr(self.profit_zone_output,"text",msg),0)
            self._profit_zone_status(f"Scanning {index:,}/{total:,} • {found:,} zones", "#FBBF24")
        def worker():
            try:
                engine=ProfitZoneEngine(USER_DATA_DIR)
                results,symbol_count,trained=engine.scan(progress_callback=progress)
                rows=[]
                for n,z in enumerate(results[:20],1):
                    prob="UNAVAILABLE — train model" if z["p_t1"] is None else f"{z['p_t1']*100:.1f}% model estimate"
                    prob2="UNAVAILABLE — train T2 model" if z.get("p_t2") is None else f"{z['p_t2']*100:.1f}% model estimate"
                    freshness = z.get("data_freshness", "UNKNOWN")
                    age_hours = z.get("candle_age_hours")
                    freshness_text = (f"STALE DATA • {age_hours:.1f}h old" if freshness == "STALE" and age_hours is not None else freshness)
                    rows.append(
                        f"[b]{n}. {z['symbol']} • {z['direction']}[/b]\n"
                        f"Zone ₹{z['zone_low']:.2f}–₹{z['zone_high']:.2f} | Current ₹{z['price']:.2f}\n"
                        f"Entry ₹{z['entry']:.2f} | SL ₹{z['sl']:.2f} | T1 ₹{z['t1']:.2f} | T2 ₹{z['t2']:.2f}\n"
                        f"NET/share after estimated costs: T1 ₹{z['net_t1_per_share']:.2f} | T2 ₹{z['net_t2_per_share']:.2f} | Stop risk ₹{z['net_stop_risk_per_share']:.2f} | Net T1 R:R {z['net_t1_rr']:.2f}\n"
                        f"Estimated round-trip cost {z['estimated_round_trip_cost_pct']:.3f}% (spread proxy)\n"
                        f"T1-before-SL: {prob} | T2-before-SL: {prob2} (sequence estimates, not net-win probabilities)\n"
                        f"Pivot age {z['age_bars']} bars | Distance {z['distance_atr']:.2f} ATR | Rank {z['rank']:.1f}\n"
                        f"Setup: {'TRIGGERED' if z['triggered'] else 'WAITING'} | Stored bars {z['bars_available']}\n"
                        f"Last candle {z['last_candle']} | Data: {freshness_text} | Model: {z['status']}\n")
                body="\n".join(rows) if rows else "No eligible confirmed pivot zones found in the stored history."
                fresh_count = sum(1 for z in results if z.get("data_freshness") == "FRESH")
                stale_count = sum(1 for z in results if z.get("data_freshness") == "STALE")
                header=(f"SCAN COMPLETE | {symbol_count} symbols with candle history | "
                        f"{len(results)} unique symbols (max 1 zone per stock) | ML {'TRAINED' if trained else 'NOT TRAINED'}\n"
                        f"Data freshness: {fresh_count} fresh / {stale_count} stale zones (fresh = candle age ≤24h).\n"
                        "Top 20 COST-FILTERED historical research candidates (NOT live; no trades placed).\n\n")
                model_note = (self.profit_zone_training_summary.replace("[b]", "").replace("[/b]", "") + "\n\n") if self.profit_zone_training_summary else ""
                full=model_note+header+body+"\n\nIMPORTANT: T1/T2 values are historical model estimates, not guarantees or calibrated live win rates. Zones with STALE or UNKNOWN data must not be used for paper/live entries. Refresh the historical 5-minute database before evaluating current setups. Discovery only: no signals or orders are created."
                if results:
                    self.profit_zone_last_good_report = full
                    self.profit_zone_last_good_results = list(results)
                    self.profit_zone_last_good_at = now_ist().isoformat(timespec="seconds")
                self._publish_profit_zone_output(full, preserve_scroll=False)
                self._profit_zone_status(f"Scan complete • {symbol_count} symbols • {len(results)} zones","#00D68F")
            except Exception as exc:
                msg="SCAN ERROR: "+friendly_error(exc)
                previous = getattr(self, "profit_zone_last_good_report", "")
                display_error = (previous + "\n\n[color=#F87171][b]" + escape_markup(msg)
                                 + "[/b][/color]" if previous else
                                 "[color=#F87171][b]" + escape_markup(msg) + "[/b][/color]")
                self._publish_profit_zone_output(display_error, preserve_scroll=True)
                self._profit_zone_status(msg,"#F87171")
            finally:
                self.profit_zone_running=False
        threading.Thread(target=worker,daemon=True).start()

    def show_intelligence(self):
        report = self._last_structured_report
        if not report:
            self.set_output("Validate a signal first to view its 1H context and decision guardrails.")
            return
        f = report.get("technical_features", {}) or {}
        g = report.get("decision_guardrails", {}) or {}
        q = report.get("technical_quality", {}) or {}
        pdi = report.get("pattern_decision_intelligence", {}) or {}
        v3 = report.get("v3_intelligence", {}) or {}
        ms = v3.get("market_structure", {}) or {}
        eq = v3.get("entry_quality", {}) or {}
        fi = v3.get("failure_intelligence", {}) or {}
        pipeline = report.get("data_pipeline", {}) or {}
        lines = [
            "SIGNAL DOCTOR PRO V3.9 — UNIFIED DECISION / UI STABILITY / DATA INTEGRITY",
            "DATA PIPELINE: MASTER 1M | 1M CANDLES: " + str(pipeline.get("master_candle_count", "UNAVAILABLE")) +
            " | DERIVED 5M: " + str(pipeline.get("derived_5m_count", "UNAVAILABLE")),
            "FETCH DURATION: " + str(pipeline.get("fetch_duration_seconds", "UNAVAILABLE")) + "s | LAST 1M: " + str(pipeline.get("last_1m_timestamp", "UNAVAILABLE")),
            f"1H TREND: {f.get('trend_1h', 'UNKNOWN')} | STRENGTH: {f.get('trend_1h_strength', 'UNKNOWN')}",
            f"ALIGNMENT: {f.get('trend_1h_alignment', 'UNKNOWN')} | STRUCTURE: {f.get('trend_1h_structure', 'UNKNOWN')}",
            f"1H EMA20: {f.get('trend_1h_ema20', '—')} | EMA50: {f.get('trend_1h_ema50', '—')} | SLOPE: {f.get('trend_1h_slope_pct', '—')}%",
            f"1H RSI(14): {f.get('trend_1h_rsi14', '—')} | BARS: {f.get('trend_1h_bars', 0)} | SOURCE: {f.get('trend_1h_source', 'UNKNOWN')}",
            f"15M TREND: {f.get('trend_15m') or 'UNAVAILABLE'}" + (" (provisional)" if f.get("trend_15m_provisional") else ""),
            "",
            "DECISION: " + str(g.get("decision", "UNKNOWN")),
        ]
        lines.extend("- " + x for x in g.get("warnings", []))
        lines.append("CAUSE TAGS: " + (", ".join(g.get("tags", [])) or "None"))
        lines.append("QUALITY: " + str(q.get("score", "—")) + "/100 | GRADE: " + str(q.get("grade", "—")) +
                     " | DATA COMPLETENESS: " + str(q.get("data_quality", "—")) + "%")
        lines.append("COMPONENTS: " + (", ".join(f"{k}={v}" for k, v in q.get("components", {}).items()) or "Unavailable"))
        lines.append("QUALITY REASONS: " + ("; ".join(q.get("reasons", [])) or "None"))
        lines.append("")
        lines.append("PATTERN DETECTED: " + (", ".join(pdi.get("patterns", [])) or "No confirmed pattern labels"))
        bp = pdi.get("breakout_strength", {}) or {}; cp = pdi.get("candlestick_patterns", {}) or {}; cm = cp.get("metrics", {}) or {}
        lines += ["", "PRICE ACTION / CANDLE REVIEW", "CANDLE PATTERNS: " + (", ".join(cp.get("detected", [])) or "No heuristic pattern detected"),
                  "PATTERN STATUS: " + str(cp.get("status", "UNAVAILABLE")), "LATEST PATTERN BAR: " + str(cp.get("latest_time", "—"))]
        if cm: lines.append("CANDLE METRICS: body=" + str(cm.get("body_pct", "—")) + "% | upper wick=" + str(cm.get("upper_wick_pct", "—")) + "% | lower wick=" + str(cm.get("lower_wick_pct", "—")) + "% | close location=" + str(cm.get("close_location_pct", "—")) + "%")
        cp1 = f.get("candlestick_patterns_1m", {}) or {}; bp1 = f.get("breakout_strength_1m", {}) or {}
        lines.append("1M MICRO-PATTERNS: " + (", ".join(cp1.get("detected", [])) or "No heuristic pattern detected") + " | STATUS: " + str(cp1.get("status", "UNAVAILABLE")))
        lines.append("1M BREAKOUT STRENGTH: " + (str(bp1.get("score")) + "/100 — " + str(bp1.get("label")) if bp1.get("score") is not None else str(bp1.get("label", "UNAVAILABLE"))))
        lines.append("1M CLOSED CANDLES: " + str(f.get("closed_1m_count", "UNAVAILABLE")) + " | 1M MASTER CANDLES: " + str(f.get("master_1m_count", "UNAVAILABLE")))
        lines += ["BREAKOUT STRENGTH: " + (str(bp.get("score")) + "/100 — " + str(bp.get("label")) if bp.get("score") is not None else str(bp.get("label", "UNAVAILABLE"))),
                  "LEVEL: " + str(bp.get("level", "—")) + " | CLOSE BEYOND: " + str(bp.get("close_beyond_pct", "—")) + "% | RVOL: " + str(bp.get("rvol", "—")) + "x",
                  "BREAKOUT COMPONENTS: " + (", ".join(f"{k}={v}" for k,v in bp.get("components", {}).items()) or "Unavailable"),
                  "BREAKOUT NOTES: " + ("; ".join(bp.get("notes", [])) or "No notes"),
                  "PRICE ACTION DISCLAIMER: Pattern/breakout labels are heuristics, not probabilities or instructions."]
        lines.append("SETUP STRENGTHS:")
        lines.extend("+ " + x for x in pdi.get("strengths", []) or ["No strong contributor confirmed"])
        lines.append("SETUP WEAKNESSES / CONFLICTS:")
        lines.extend("- " + x for x in pdi.get("weaknesses", []) or ["No major weakness detected from available features"])
        lines.append("OUTCOME CONTRIBUTION NOTES:")
        lines.extend("- " + x for x in pdi.get("outcome_notes", []) or ["No outcome notes"])
        lines.append("INTELLIGENCE TAGS: " + (", ".join(pdi.get("cause_tags", [])) or "None"))
        lines.append("EVIDENCE COVERAGE: " + str(pdi.get("evidence_coverage_pct", "—")) + "%")
        lines.append("EVIDENCE AVAILABLE: " + (", ".join(pdi.get("evidence_available", [])) or "None"))
        lines.append("EVIDENCE MISSING: " + (", ".join(pdi.get("evidence_unavailable", [])) or "None"))
        lines.append("BREAKOUT LEVEL: " + str(pdi.get("breakout_level", "—")) + " | RETEST LEVEL: " + str(pdi.get("retest_level", "—")))
        lines.append("WEAKNESS STATUS: " + str(pdi.get("weakness_status", "UNKNOWN")))
        lines.append("DISCLAIMER: " + pdi.get("disclaimer", "Heuristic contributor labels; not causal proof."))
        lines += [
            "",
            "V3 INTELLIGENCE ENGINES",
            f"MARKET REGIME: {ms.get('regime', 'UNKNOWN')} | TREND: {ms.get('trend_strength', 'UNKNOWN')} | STRUCTURE: {ms.get('structure', 'UNKNOWN')}",
            f"STRUCTURE RANGE: {ms.get('range_low', '—')}–{ms.get('range_high', '—')} | BREAKOUT: {ms.get('breakout', '—')} | ALIGNMENT: {ms.get('directional_alignment', '—')}",
            "STRUCTURE NOTES: " + "; ".join(ms.get("notes", [])),
            f"ENTRY QUALITY: {eq.get('score', '—')}/100 {eq.get('label', 'UNKNOWN')} | SIGNAL RANK: {v3.get('rank_label', 'UNKNOWN')} {v3.get('rank_score', '—')}",
            "ENTRY STRENGTHS: " + ("; ".join(eq.get("strengths", [])) or "None confirmed"),
            "ENTRY RISKS: " + ("; ".join(eq.get("risks", [])) or "None listed"),
            "FAILURE ANALYSIS: " + ("; ".join(fi.get("candidate_contributors", [])) or "Unavailable"),
            "FAILURE TAGS: " + (", ".join(fi.get("tags", [])) or "None"),
            "V3 DISCLAIMER: " + v3.get("disclaimer", "Heuristic analytics only."),
            "",
            "Grade is independent of data completeness; insufficient core evidence is UNGRADED, not F.",
        ]
        self.set_output("\n".join(lines))
        self.show("main")   # the activity log lives on the SIGNAL screen

    def show_journal_analytics(self):
        a = journal_analytics(JOURNAL_FILE)
        dash = lambda v, unit="": "—" if v is None else f"{v}{unit}"
        lines = [
            "MULTI-SESSION JOURNAL ANALYTICS",
            f"Distinct signals: {a['signals']} | Resolved outcomes: {a['resolved']}",
            f"Wins: {a['wins']} | Losses: {a['losses']} | Scratches: {a['scratches']} | Ambiguous: {a['ambiguous']} | Open/unknown: {a['open_or_unknown']}",
            f"Never triggered: {a['no_entry']} | Unresolved at close: {a['unresolved_at_close']}",
            f"Win rate (resolved): {dash(a['win_rate'], '%')}",
            f"Average win: {dash(a['avg_win_r'], 'R')} | Average loss: {dash(a['avg_loss_r'], 'R')}",
            f"Expectancy: {dash(a['expectancy_r'], 'R')}/trade",
            f"Profit factor: {dash(a['profit_factor'])}",
            f"Max drawdown: {dash(a['max_drawdown_r'], 'R')}",
            f"Longest win/loss streak: {a['longest_win_streak']} / {a['longest_loss_streak']}",
            "",
        ]
        lines.extend("- " + n for n in a.get("notes", []))
        self.set_output("\n".join(lines))
        self.show("main")

    def show_report(self):
        if not self.latest_report_text:
            self.set_output("No report.")
            return
        self.set_output(self.latest_report_text)
        self.show("main")

    def clear_signals(self):
        now = _time.time()
        if now - self._clear_armed > 5:
            self._clear_armed = now
            self.set_output(f"Tap CLEAR SIGNALS again to delete all {len(self.signals)} signals.")
            return
        self._clear_armed = 0.0
        with self.lock:
            self.signals = []
            Storage.save_signals(self.signals)
        self.set_output("All signals cleared.")

    def _pick(self):
        txt = self.idx_input.text.strip()
        if not txt.isdigit():
            raise ValueError("Enter signal number")
        i = int(txt)
        if not 1 <= i <= len(self.signals):
            raise ValueError(f"Invalid number (1-{len(self.signals)})")
        return i - 1

    def load_signal_to_form(self):
        try:
            with self.lock:
                index = self._pick()
                s = dict(self.signals[index])
            # Validate a stored record before mutating the form; corrupted records get
            # a specific recoverable message rather than a generic ERROR badge.
            required = ("stock", "direction", "signal_date", "signal_time", "entry", "sl", "t1", "t2")
            missing = [k for k in required if k not in s or s.get(k) in (None, "")]
            if missing:
                raise ValueError("Stored signal is incomplete: missing " + ", ".join(missing))
            if str(s.get("direction","")).upper() not in ("LONG", "SHORT"):
                raise ValueError("Stored signal has invalid direction")
            self.fill_form(s)
            self.show("main")
            self.set_output(f"Loaded {s.get('stock','UNKNOWN')} into form. Ready to validate.")
            if hasattr(self, "header_badge"):
                self.header_badge.update("READY", THEME.get("green", "#047857"))
        except Exception as exc:
            write_crash_log("LOAD ACTIVE SIGNAL", exc)
            self.set_output(f"LOAD SIGNAL ERROR: {friendly_error(exc)}")

    def remove_signal(self):
        try:
            with self.lock:
                s = self.signals.pop(self._pick())
                Storage.save_signals(self.signals)
        except Exception as exc:
            self.set_output(f"Error: {exc}")
            return
        self.set_output(f"Removed {s['stock']}.")

    def save_risk(self):
        text = self.risk_input.text.strip()
        value = 0.0 if not text else safe_float(text, -1.0)
        if value < 0:
            self.set_output("Risk must be positive.")
            return
        self.settings["risk_per_trade"] = value
        save_settings(self.settings)
        self.set_output(f"Risk saved: Rs {value:g}")

    def cycle_policy(self):
        i = POLICIES.index(self.settings["post_t1_policy"])
        self.settings["post_t1_policy"] = POLICIES[(i + 1) % len(POLICIES)]
        save_settings(self.settings)
        p = self.settings["post_t1_policy"]
        self.policy_button.text = f"STOP: {p}"
        self.set_output(f"Post-T1 stop policy = {p}")




# ============================================================
# V5.4.36 — PROFIT ZONE CLOSED-LOOP LEARNING / INTEGRITY
# ============================================================
PZ_CLOSED_LOOP_VERSION = "1.0"


def pz_stable_zone_id(zone):
    """Stable LONG zone identity across refreshes; excludes scan timestamp."""
    if not isinstance(zone, dict) or str(zone.get("direction", "")).upper() != "LONG":
        return ""
    def px(value):
        number = safe_float(value, None)
        return "" if number is None else f"{number:.2f}"
    parts = (
        str(zone.get("symbol") or "").upper().strip(), "LONG",
        px(zone.get("entry")), px(zone.get("sl")), px(zone.get("t1")), px(zone.get("t2")),
        str(zone.get("universe") or "NIFTY500"),
        str(zone.get("model_version") or "UNVERSIONED"),
    )
    if not parts[0] or any(not x for x in parts[2:6]):
        return ""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def pz_dedupe_zones(zones):
    """Return at most one strongest LONG zone per symbol; prevent repeated stock cards."""
    best_by_symbol = {}
    duplicate_counts = {}
    for zone in zones or []:
        if not isinstance(zone, dict) or str(zone.get("direction", "")).upper() != "LONG":
            continue
        symbol = str(zone.get("symbol") or zone.get("stock") or "").upper().strip()
        if not symbol:
            continue
        zid = pz_stable_zone_id(zone)
        if not zid:
            continue
        duplicate_counts[symbol] = duplicate_counts.get(symbol, 0) + 1
        item = dict(zone)
        item["zone_id"] = zid
        prior = best_by_symbol.get(symbol)
        if prior is None or safe_float(item.get("rank"), -1) > safe_float(prior.get("rank"), -1):
            best_by_symbol[symbol] = item
    for symbol, item in best_by_symbol.items():
        item["duplicate_count"] = duplicate_counts.get(symbol, 1)
        item["suppressed_same_symbol_zones"] = max(0, item["duplicate_count"] - 1)
    return sorted(best_by_symbol.values(), key=lambda z: safe_float(z.get("rank"), 0), reverse=True)


def pz_closed_loop_init():
    backend_init()
    with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS profit_zone_outcomes (
                signal_id TEXT PRIMARY KEY,
                zone_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                outcome_label TEXT NOT NULL,
                realized_r REAL,
                model_version TEXT,
                signal_created_at TEXT,
                entry_triggered_at TEXT,
                completed_at TEXT,
                audited_at TEXT NOT NULL,
                evidence_status TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_pz_outcomes_zone ON profit_zone_outcomes(zone_id, audited_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_pz_outcomes_model ON profit_zone_outcomes(model_version, audited_at)")
        db.execute("INSERT OR REPLACE INTO backend_meta(key,value) VALUES(?,?)",
                   ("pz_closed_loop_version", PZ_CLOSED_LOOP_VERSION))
        db.commit()


def pz_link_signal_to_zone(signal):
    """Link a signal to the closest exact-level zone; never fuzzy-match price-only."""
    if not isinstance(signal, dict) or str(signal.get("direction", "")).upper() != "LONG":
        return {"linked": False, "reason": "LONG_ONLY"}
    if signal.get("zone_id"):
        return {"linked": True, "zone_id": signal["zone_id"], "existing": True}
    symbol = str(signal.get("stock") or signal.get("symbol") or "").upper().strip()
    if not symbol:
        return {"linked": False, "reason": "MISSING_SYMBOL"}
    vals = [safe_float(signal.get(k), None) for k in ("entry", "sl", "t1", "t2")]
    if any(v is None for v in vals):
        return {"linked": False, "reason": "MISSING_LEVELS"}
    try:
        pz_closed_loop_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            rows = db.execute("""
                SELECT zone_id, model_version, entry, stop_loss, target1, target2, payload_json
                FROM profit_zone_evidence
                WHERE symbol=? AND direction='LONG'
                ORDER BY observed_at DESC LIMIT 100
            """, (symbol,)).fetchall()
        matches = []
        for row in rows:
            zvals = [safe_float(x, None) for x in row[2:6]]
            if any(v is None for v in zvals):
                continue
            # Exact rounded levels only. No nearest-price guessing.
            if all(round(a, 2) == round(b, 2) for a, b in zip(vals, zvals)):
                matches.append(row)
        if len(matches) != 1:
            return {"linked": False, "reason": "NO_UNIQUE_EXACT_ZONE_MATCH"}
        row = matches[0]
        signal["zone_id"] = row[0]
        signal["zone_model_version"] = row[1]
        try:
            zone_payload = json.loads(row[6] or "{}")
            feats = zone_payload.get("model_features")
            if isinstance(feats, list) and len(feats) == 6:
                signal["zone_model_features"] = [float(v) for v in feats]
        except Exception:
            pass
        return {"linked": True, "zone_id": row[0], "model_version": row[1]}
    except Exception as exc:
        return {"linked": False, "reason": "ZONE_LINK_FAILED: " + str(exc)}


def pz_record_audited_outcome(signal, report, account_id='default'):
    """Persist one verified executed-trade outcome per signal/zone; ambiguous/no-entry excluded."""
    if not isinstance(signal, dict) or not isinstance(report, dict):
        return {"saved": False, "reason": "INVALID_INPUT"}
    if str(signal.get("direction", "")).upper() != "LONG":
        return {"saved": False, "reason": "LONG_ONLY"}
    if report.get("ambiguous_sequence"):
        return {"saved": False, "reason": "AMBIGUOUS_SEQUENCE"}
    if not report.get("entry_triggered"):
        return {"saved": False, "reason": "NO_VERIFIED_ENTRY"}
    label = ("T2_HIT" if report.get("t2_hit") else "T1_HIT" if report.get("t1_hit")
             else "SL_HIT" if report.get("sl_hit") else "")
    if not label:
        return {"saved": False, "reason": "NO_DECISIVE_OUTCOME"}
    sid = str(signal.get("signal_id") or signal.get("id") or "").strip()
    if not sid:
        return {"saved": False, "reason": "MISSING_SIGNAL_ID"}
    linked = pz_link_signal_to_zone(signal)
    if not linked.get("linked"):
        return {"saved": False, "reason": linked.get("reason", "ZONE_NOT_LINKED")}
    # A zone outcome is valid only when a verified paper BUY fill exists.
    try:
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            fill = db.execute("""
                SELECT 1 FROM wallet_orders
                WHERE signal_id=? AND side='BUY' AND status='FILLED' LIMIT 1
            """, (sid,)).fetchone()
        if not fill:
            return {"saved": False, "reason": "NO_VERIFIED_PAPER_FILL"}
        audited = str(signal.get("audited_at") or report.get("audited_at") or now_text())
        payload = {
            "signal_id": sid, "zone_id": signal.get("zone_id"),
            "symbol": signal.get("stock"), "direction": "LONG",
            "outcome_label": label,
            "realized_r": safe_float(report.get("realized_r", report.get("realised_r")), None),
            "model_version": signal.get("zone_model_version") or signal.get("model_version"),
            "signal_created_at": signal.get("created_at") or signal.get("signal_created_at"),
            "entry_triggered_at": signal.get("entry_triggered_at") or report.get("entry_trigger_time"),
            "completed_at": signal.get("completed_at"),
            "audited_at": audited, "evidence_status": "VERIFIED_EXECUTED_AUDITED",
            "model_features": signal.get("zone_model_features"),
        }
        pz_closed_loop_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            cur = db.execute("""
                INSERT OR IGNORE INTO profit_zone_outcomes
                (signal_id,zone_id,symbol,outcome_label,realized_r,model_version,
                 signal_created_at,entry_triggered_at,completed_at,audited_at,
                 evidence_status,payload_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """, (sid, payload["zone_id"], str(payload["symbol"] or "").upper(),
                  label, payload["realized_r"], payload["model_version"],
                  payload["signal_created_at"], payload["entry_triggered_at"],
                  payload["completed_at"], audited, payload["evidence_status"],
                  json.dumps(payload, ensure_ascii=False, default=str)))
            db.commit()
            saved = cur.rowcount > 0
        # Audited outcomes remain available to the local ML datasets; Holly AI is disabled.
        return {"saved": saved, "duplicate": not saved, "zone_id": payload["zone_id"],
                "signal_id": sid, "label": label}
    except Exception as exc:
        backend_record_error("PZ_AUDITED_OUTCOME", exc)
        return {"saved": False, "reason": "PERSISTENCE_FAILED: " + str(exc)}


def pz_closed_loop_summary():
    try:
        pz_closed_loop_init()
        with db_session(str(BACKEND_DB_FILE), timeout=15) as db:
            rows = db.execute("""
                SELECT outcome_label, COUNT(*), COUNT(DISTINCT zone_id)
                FROM profit_zone_outcomes
                GROUP BY outcome_label
            """).fetchall()
            total = db.execute("SELECT COUNT(*) FROM profit_zone_outcomes").fetchone()[0]
            zones = db.execute("SELECT COUNT(DISTINCT zone_id) FROM profit_zone_outcomes").fetchone()[0]
        return {"audited_signals": int(total), "zones_with_outcomes": int(zones),
                "labels": {str(r[0]): int(r[1]) for r in rows},
                "model_update_policy": "AUDITED_OUTCOMES_ONLY; promote only after chronological holdout"}
    except Exception as exc:
        return {"audited_signals": 0, "zones_with_outcomes": 0, "labels": {},
                "reason": str(exc)}



if __name__ == "__main__":
    try:
        SignalDoctorApp().run()
    except Exception as exc:
        write_crash_log("APP STARTUP", exc)
        print(f"Crash log: {CRASH_LOG_FILE}")
        raise

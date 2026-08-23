"""
SMC Logic - Happiness Hanson (HCNFX Academy) - EXACT Strategy

Sequence (all must happen IN ORDER):
1. BOS on 15min (price breaks previous swing high/low)
2. FVG forms IMMEDIATELY after BOS (confirms strong institutional push)
3. Price retraces and sweeps liquidity ($$$)
4. Price taps the 15min Order Block (last opposite candle before BOS impulse)
5. CHoCH on 1/3/5min (structure shift inside OB)
6. Price retests the CHoCH level (new LTF OB/FVG) = ENTRY
7. SL = below the sweep area
8. TP = next major level
"""

import numpy as np
import pandas as pd
from datetime import datetime, timezone


def _swing_points(high, low, n=3):
    size = len(high)
    ph = [False] * size
    pl = [False] * size
    for i in range(n, size - n):
        if high[i] == max(high[i - n: i + n + 1]):
            ph[i] = True
        if low[i] == min(low[i - n: i + n + 1]):
            pl[i] = True
    return ph, pl


def _atr(high, low, close, length=14):
    tr = [0.0] * len(high)
    for i in range(1, len(high)):
        tr[i] = max(high[i] - low[i],
                    abs(high[i] - close[i - 1]),
                    abs(low[i] - close[i - 1]))
    return pd.Series(tr).rolling(length, min_periods=1).mean().values


# ── BIAS (top-down) ───────────────────────────────────────────────────────────
def get_bias(df, swing_n=3):
    if df is None or len(df) < 20:
        return "ranging"
    h = df["high"].values
    l = df["low"].values
    c = df["close"].values
    ph, pl = _swing_points(h, l, swing_n)
    highs = [h[i] for i in range(len(h)) if ph[i]]
    lows  = [l[i] for i in range(len(l)) if pl[i]]
    if len(highs) >= 2 and len(lows) >= 2:
        hh = highs[-1] > highs[-2]
        hl = lows[-1]  > lows[-2]
        ll = lows[-1]  < lows[-2]
        lh = highs[-1] < highs[-2]
        if hh and hl: return "bullish"
        if ll and lh: return "bearish"
    # Midpoint fallback
    lookback = min(50, len(c))
    mid = (float(max(h[-lookback:])) + float(min(l[-lookback:]))) / 2
    curr = float(c[-1])
    if curr > mid * 1.005 and float(min(l[-10:])) > mid: return "bullish"
    if curr < mid * 0.995 and float(max(h[-10:])) < mid: return "bearish"
    return "ranging"


def get_overall_bias(df_daily, df_4h, df_1h, df_15min):
    biases = {
        "daily": get_bias(df_daily),
        "4h":    get_bias(df_4h),
        "1h":    get_bias(df_1h),
        "15min": get_bias(df_15min),
    }
    bull = sum(1 for v in biases.values() if v == "bullish")
    bear = sum(1 for v in biases.values() if v == "bearish")

    if bull >= 3:   direction = "bullish"
    elif bear >= 3: direction = "bearish"
    else:           direction = "ranging"

    # 4H must not conflict when only 3/4 aligned
    h4 = biases.get("4h", "ranging")
    if direction == "bullish" and h4 == "bearish" and bull < 4:
        direction = "ranging"
    if direction == "bearish" and h4 == "bullish" and bear < 4:
        direction = "ranging"

    return biases, direction, bull, bear


# ── KILL ZONE (WAT UTC+1) ─────────────────────────────────────────────────────
KILL_ZONES = {
    "Asian":  (1,  5),
    "London": (7,  10),
    "NY AM":  (14, 17),
    "NY PM":  (18, 21),
}

def get_kill_zone(dt: datetime):
    hour_wat = (dt.hour + 1) % 24
    for name, (start, end) in KILL_ZONES.items():
        if start <= hour_wat < end:
            return name
    return None


# ── STEP 1: BOS ON 15MIN ─────────────────────────────────────────────────────
def detect_bos(df, direction="bullish", swing_n=3):
    """
    Detect the most recent BOS on 15min.
    Returns (bos_found, bos_level, bos_bar, impulse_start_bar)
    impulse_start_bar = where the strong move started (before BOS)
    """
    if df is None or len(df) < 20:
        return False, None, None, None

    h = df["high"].values
    l = df["low"].values
    c = df["close"].values
    ph, pl = _swing_points(h, l, swing_n)

    last_bos_level    = None
    last_bos_bar      = None
    last_impulse_start = None

    if direction == "bullish":
        # Find swing highs and look for price closing above them
        swing_highs = [(i, h[i]) for i in range(len(h)) if ph[i]]
        for sh_i, sh_level in reversed(swing_highs[-5:]):
            for j in range(sh_i + 1, len(df)):
                if c[j] > sh_level:
                    last_bos_level     = sh_level
                    last_bos_bar       = j
                    last_impulse_start = sh_i
                    break
            if last_bos_bar:
                break
    else:
        swing_lows = [(i, l[i]) for i in range(len(l)) if pl[i]]
        for sl_i, sl_level in reversed(swing_lows[-5:]):
            for j in range(sl_i + 1, len(df)):
                if c[j] < sl_level:
                    last_bos_level     = sl_level
                    last_bos_bar       = j
                    last_impulse_start = sl_i
                    break
            if last_bos_bar:
                break

    if last_bos_level:
        return True, last_bos_level, last_bos_bar, last_impulse_start
    return False, None, None, None


# ── STEP 2: FVG IMMEDIATELY AFTER BOS ────────────────────────────────────────
def detect_fvg_after_bos(df, direction="bullish", bos_bar=None,
                          impulse_start=None, window=8, min_gap_pct=0.0003):
    """
    FVG must form within `window` bars of the BOS impulse.
    This confirms the BOS was driven by strong institutional order flow.
    min_gap_pct = minimum gap size (0.03% = ~1.2 pips on Gold at 4000)
    """
    if df is None or bos_bar is None:
        return False, None

    h = df["high"].values
    l = df["low"].values
    c = df["close"].values
    n = len(df)

    # Search from impulse start to BOS bar + small window
    search_start = max(2, impulse_start if impulse_start else bos_bar - window)
    search_end   = min(n, bos_bar + window)

    best_fvg = None

    for i in range(search_start + 2, search_end):
        if direction == "bullish" and l[i] > h[i - 2]:
            top = l[i]
            bot = h[i - 2]
            gap = top - bot
            mid = (top + bot) / 2
            if gap >= mid * min_gap_pct:
                if best_fvg is None or gap > (best_fvg["top"] - best_fvg["bot"]):
                    best_fvg = {"top": top, "bot": bot, "bar": i}

        elif direction == "bearish" and h[i] < l[i - 2]:
            top = l[i - 2]
            bot = h[i]
            gap = top - bot
            mid = (top + bot) / 2
            if gap >= mid * min_gap_pct:
                if best_fvg is None or gap > (best_fvg["top"] - best_fvg["bot"]):
                    best_fvg = {"top": top, "bot": bot, "bar": i}

    if best_fvg:
        return True, best_fvg
    return False, None


# ── STEP 3: LIQUIDITY SWEPT ───────────────────────────────────────────────────
def detect_liquidity_sweep(df, direction="bullish", bos_bar=None, lookback=30):
    """
    After BOS, price must retrace and sweep a liquidity level ($$$).
    Bullish: equal lows or swing low swept (wick below, close above)
    Bearish: equal highs or swing high swept (wick above, close below)
    Returns (swept, sweep_level, sweep_bar)
    """
    if df is None or bos_bar is None:
        return False, None, None

    h = df["high"].values
    l = df["low"].values
    c = df["close"].values
    n = len(df)

    search_start = bos_bar
    search_end   = min(n, bos_bar + lookback)

    if direction == "bullish":
        # Look for wick below recent low then close back above
        for i in range(search_start, search_end - 1):
            prev_lows = [l[j] for j in range(max(0, i - 10), i)]
            if not prev_lows:
                continue
            recent_low = min(prev_lows)
            # Wick swept below but body closed above = liquidity taken
            if l[i] < recent_low and c[i] > recent_low:
                return True, float(recent_low), i
            # Equal lows (2+ touches at same level)
            for j in range(max(search_start, i - 8), i):
                if abs(l[i] - l[j]) / max(l[j], 0.0001) < 0.001:
                    return True, float(l[i]), i

    else:
        for i in range(search_start, search_end - 1):
            prev_highs = [h[j] for j in range(max(0, i - 10), i)]
            if not prev_highs:
                continue
            recent_high = max(prev_highs)
            if h[i] > recent_high and c[i] < recent_high:
                return True, float(recent_high), i
            for j in range(max(search_start, i - 8), i):
                if abs(h[i] - h[j]) / max(h[j], 0.0001) < 0.001:
                    return True, float(h[i]), i

    return False, None, None


# ── STEP 4: ORDER BLOCK ───────────────────────────────────────────────────────
def get_order_block(df, direction="bullish", impulse_start=None, search_back=15):
    """
    OB = the last opposite-coloured candle BEFORE the impulsive move.
    For bullish: last RED candle before the bullish BOS impulse.
    For bearish: last GREEN candle before the bearish BOS impulse.
    """
    if df is None or impulse_start is None:
        return None

    h = df["high"].values
    l = df["low"].values
    o = df["open"].values
    c = df["close"].values

    start = max(0, impulse_start - search_back)
    ob    = None

    if direction == "bullish":
        # Last red (bearish) candle before impulse
        for k in range(impulse_start, start - 1, -1):
            if c[k] < o[k]:
                ob = {"top": h[k], "bot": l[k], "bar": k,
                      "direction": "bullish"}
                break
    else:
        # Last green (bullish) candle before impulse
        for k in range(impulse_start, start - 1, -1):
            if c[k] > o[k]:
                ob = {"top": h[k], "bot": l[k], "bar": k,
                      "direction": "bearish"}
                break

    return ob


def price_in_ob(price, ob):
    if ob is None:
        return False
    return ob["bot"] <= price <= ob["top"]


# ── STEP 5+6: CHoCH ON LTF + RETEST ─────────────────────────────────────────
def detect_choch_and_retest(df, direction="bullish", swing_n=2):
    """
    CHoCH on LTF (1/3/5min):
    - Price makes lower lows inside OB (for bullish)
    - Then breaks the most recent lower high with a BODY close = CHoCH
    - Then retests that CHoCH level = ENTRY

    Returns (choch_found, retest_found, choch_level, entry_price, conf_type)
    """
    if df is None or len(df) < 10:
        return False, False, None, None, None

    h = df["high"].values[-40:]
    l = df["low"].values[-40:]
    o = df["open"].values[-40:]
    c = df["close"].values[-40:]
    n = len(h)
    ph, pl = _swing_points(h, l, swing_n)

    choch_found   = False
    retest_found  = False
    choch_level   = None
    entry_price   = None
    conf_type     = None

    if direction == "bullish":
        swing_highs = [(i, h[i]) for i in range(n) if ph[i]]
        if not swing_highs:
            return False, False, None, None, None

        last_lh = swing_highs[-1][1]

        # CHoCH: body close above last lower high
        body_high = max(o[-1], c[-1])
        if body_high > last_lh and c[-2] <= last_lh:
            choch_found = True
            choch_level = last_lh
            conf_type   = "CHoCH"

            # Retest: after CHoCH, price came back near that level
            # and found support (close above it again)
            for k in range(max(0, n - 8), n):
                if l[k] <= choch_level * 1.001 and c[k] >= choch_level:
                    retest_found = True
                    entry_price  = float(c[k])
                    break

        # Also check engulfing (no CHoCH needed)
        if not choch_found and n >= 3:
            if (c[-1] > o[-1] and c[-2] < o[-2]
                    and o[-1] <= c[-2] and c[-1] >= o[-2]):
                choch_found  = True
                retest_found = True
                entry_price  = float(c[-1])
                conf_type    = "Engulfing"
                choch_level  = float(l[-1])

    else:  # bearish
        swing_lows = [(i, l[i]) for i in range(n) if pl[i]]
        if not swing_lows:
            return False, False, None, None, None

        last_hl = swing_lows[-1][1]

        body_low = min(o[-1], c[-1])
        if body_low < last_hl and c[-2] >= last_hl:
            choch_found = True
            choch_level = last_hl
            conf_type   = "CHoCH"

            for k in range(max(0, n - 8), n):
                if h[k] >= choch_level * 0.999 and c[k] <= choch_level:
                    retest_found = True
                    entry_price  = float(c[k])
                    break

        if not choch_found and n >= 3:
            if (c[-1] < o[-1] and c[-2] > o[-2]
                    and o[-1] >= c[-2] and c[-1] <= o[-2]):
                choch_found  = True
                retest_found = True
                entry_price  = float(c[-1])
                conf_type    = "Engulfing"
                choch_level  = float(h[-1])

    return choch_found, retest_found, choch_level, entry_price, conf_type


def get_confirmation(df_5min, df_1min, direction):
    """
    Check 5min first then 1min for CHoCH + retest.
    Returns (choch, retest, choch_level, entry_price, conf_type, tf_name)
    """
    for tf_name, df in [("5min", df_5min), ("1min", df_1min)]:
        if df is None or len(df) < 10:
            continue
        choch, retest, level, entry, ctype = detect_choch_and_retest(df, direction)
        if choch:
            return choch, retest, level, entry, ctype, tf_name
    return False, False, None, None, None, None


# ── SESSION LEVELS ────────────────────────────────────────────────────────────
def get_session_levels(df_1h):
    if df_1h is None or "datetime" not in df_1h.columns:
        return {}
    df = df_1h.copy()
    df["hour_wat"] = (df["datetime"].dt.hour + 1) % 24
    sessions = {
        "Asian":  (1,  5),
        "London": (7,  10),
        "NY AM":  (14, 17),
        "NY PM":  (18, 21),
    }
    result = {}
    for name, (start, end) in sessions.items():
        mask = (df["hour_wat"] >= start) & (df["hour_wat"] < end)
        sub  = df[mask]
        if len(sub) >= 1:
            result[name] = {
                "high": float(sub["high"].max()),
                "low":  float(sub["low"].min()),
            }
    return result


def get_prev_day_levels(df_daily):
    if df_daily is None or len(df_daily) < 2:
        return None, None
    prev = df_daily.iloc[-2]
    return float(prev["high"]), float(prev["low"])


def get_tp(direction, entry, session_levels, df_4h, prev_high, prev_low):
    min_dist = 0.003
    tp = None
    if direction == "bullish":
        candidates = [v["high"] for v in session_levels.values()
                      if v["high"] > entry * (1 + min_dist)]
        if prev_high and prev_high > entry * (1 + min_dist):
            candidates.append(prev_high)
        if candidates:
            tp = max(candidates)
        elif df_4h is not None and len(df_4h) >= 10:
            tp = float(df_4h["high"].tail(50).max())
    else:
        candidates = [v["low"] for v in session_levels.values()
                      if v["low"] < entry * (1 - min_dist)]
        if prev_low and prev_low < entry * (1 - min_dist):
            candidates.append(prev_low)
        if candidates:
            tp = min(candidates)
        elif df_4h is not None and len(df_4h) >= 10:
            tp = float(df_4h["low"].tail(50).min())
    return round(tp, 2) if tp else None


# ── MASTER ANALYSIS ───────────────────────────────────────────────────────────
def run_full_analysis(df_daily, df_4h, df_1h, df_15min,
                      df_5min=None, df_1min=None):

    result = {
        "biases":          {},
        "direction":       "ranging",
        "bull_count":      0,
        "bear_count":      0,
        "kill_zone":       None,
        "steps": {
            "bos":        {"found": False, "level": None, "bar": None},
            "fvg":        {"found": False, "zone": None},
            "liquidity":  {"found": False, "level": None, "bar": None},
            "ob":         {"found": False, "zone": None, "tapped": False},
            "choch":      {"found": False, "retest": False, "level": None,
                           "type": None, "tf": None},
        },
        "steps_complete":  0,
        "ob_tapped":       False,
        "trade": {
            "signal":  None,
            "entry":   None,
            "sl":      None,
            "tp":      None,
            "quality": None,
        },
        "session_levels":  {},
    }

    # Bias
    biases, direction, bull, bear = get_overall_bias(
        df_daily, df_4h, df_1h, df_15min)
    result["biases"]     = biases
    result["direction"]  = direction
    result["bull_count"] = bull
    result["bear_count"] = bear

    if direction == "ranging":
        return result

    # Kill zone
    if df_15min is not None and "datetime" in df_15min.columns and len(df_15min) >= 2:
        last_dt = df_15min["datetime"].iloc[-2]
        if hasattr(last_dt, "to_pydatetime"):
            last_dt = last_dt.to_pydatetime()
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        result["kill_zone"] = get_kill_zone(last_dt)

    # Session levels
    session_levels = get_session_levels(df_1h)
    result["session_levels"] = session_levels
    prev_h, prev_l = get_prev_day_levels(df_daily)

    if df_15min is None or len(df_15min) < 20:
        return result

    current_price = float(df_15min["close"].iloc[-2])
    steps_complete = 0

    # ── STEP 1: BOS ───────────────────────────────────────────────────────────
    bos_found, bos_level, bos_bar, impulse_start = detect_bos(df_15min, direction)
    result["steps"]["bos"] = {
        "found": bos_found, "level": bos_level, "bar": bos_bar}

    if not bos_found:
        return result
    steps_complete += 1

    # ── STEP 2: FVG IMMEDIATELY AFTER BOS ────────────────────────────────────
    fvg_found, fvg_zone = detect_fvg_after_bos(
        df_15min, direction, bos_bar, impulse_start)
    result["steps"]["fvg"] = {"found": fvg_found, "zone": fvg_zone}

    if not fvg_found:
        result["steps_complete"] = steps_complete
        return result
    steps_complete += 1

    # ── STEP 3: LIQUIDITY SWEEP ───────────────────────────────────────────────
    liq_found, liq_level, liq_bar = detect_liquidity_sweep(
        df_15min, direction, bos_bar)
    result["steps"]["liquidity"] = {
        "found": liq_found, "level": liq_level, "bar": liq_bar}

    if not liq_found:
        result["steps_complete"] = steps_complete
        return result
    steps_complete += 1

    # ── STEP 4: ORDER BLOCK ───────────────────────────────────────────────────
    ob = get_order_block(df_15min, direction, impulse_start)
    ob_tapped = price_in_ob(current_price, ob) if ob else False

    # Freshness: reject if price has been inside OB too long
    if ob and ob_tapped and len(df_15min) >= 3:
        prev_price = float(df_15min["close"].iloc[-3])
        if price_in_ob(prev_price, ob):
            bars_inside = len(df_15min) - 2 - ob.get("bar", 0)
            if bars_inside > 4:
                ob_tapped = False

    result["steps"]["ob"] = {
        "found": ob is not None, "zone": ob, "tapped": ob_tapped}
    result["ob_tapped"] = ob_tapped

    if ob is None:
        result["steps_complete"] = steps_complete
        return result
    steps_complete += 1

    # ── STEP 5+6: CHoCH + RETEST ──────────────────────────────────────────────
    if ob_tapped:
        choch, retest, choch_level, entry_price, conf_type, conf_tf = \
            get_confirmation(df_5min, df_1min, direction)

        result["steps"]["choch"] = {
            "found":  choch,
            "retest": retest,
            "level":  choch_level,
            "type":   conf_type,
            "tf":     conf_tf,
        }

        if choch:
            steps_complete += 1

        # ── TRADE SIGNAL ──────────────────────────────────────────────────────
        if choch and retest and entry_price:
            steps_complete += 1  # retest = final step
            signal = "BUY" if direction == "bullish" else "SELL"

            # Entry at retest price
            entry = round(entry_price, 2)

            # SL = below the liquidity sweep area (the $$$ level)
            buf = 0.0005
            if signal == "BUY":
                sl = round(liq_level * (1 - buf), 2) if liq_level else \
                     round(ob["bot"] * (1 - buf), 2)
            else:
                sl = round(liq_level * (1 + buf), 2) if liq_level else \
                     round(ob["top"] * (1 + buf), 2)

            tp = get_tp(direction, entry, session_levels, df_4h, prev_h, prev_l)

            result["trade"] = {
                "signal":  signal,
                "entry":   entry,
                "sl":      sl,
                "tp":      round(tp, 2) if tp else None,
                "quality": "HIGH ✅",
            }

        elif choch and not retest:
            # CHoCH confirmed but waiting for retest
            result["trade"]["signal"] = "WAITING_RETEST"

    result["steps_complete"] = steps_complete
    return result

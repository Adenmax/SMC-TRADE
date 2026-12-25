"""
XAUUSD "Hold-or-Fail" POI model  (bias -> POI -> three Cs)

Bias        : 4H (reference) and 1H swing structure.
POI         : 4H / 1H fair value gap, order block, or BOS/CHoCH level. Closest one to price.
Hold / fail : a POI FAILS only on a BODY CLOSE through it on the SAME timeframe. Failed zones flip.
C1 reaction : held (tapped, no body close through) or failed (flipped).
C2 shift    : held   -> 5m CHoCH in trade direction.
              failed -> price returns to retest the flip zone.
C3 trigger  : held   -> retest of the 5m CHoCH level  (counter-trend to 4H: engulfing instead)
              failed -> engulfing candle at the flip zone.
Stop        : beyond the swing / POI.   Target: higher-timeframe liquidity.

Sell setups are evaluated by mirroring the data (negating prices) so buy and sell
share one code path.
"""
import numpy as np
import pandas as pd
from datetime import timezone
from zoneinfo import ZoneInfo

CFG = dict(
    n_htf=3, n_ltf=2,
    fvg_min_atr=0.15,
    poi_lookback={"4h": 40, "1h": 80},
    fail_max_age={"4h": 12, "1h": 48},
    near_atr=1.5,
    tap_lb=36,
    retest_tol=0.0003,
    sl_buf=0.0002,
    min_rr=1.5,
    min_risk_atr5=0.6,
    counter_trend_ok=True,
    max_candidates=4,
    use_15m_filter=True,
    m15_n=2, m15_lookback=64, m15_flips=3,
)

# Kill zones in New York time (video: Asia 8pm-12am, London 2-5am, NY AM 7-10am, NY PM 1-4pm).
# The model works best in Asian, London and New York morning, so NY PM is off by default.
NY = ZoneInfo("America/New_York")
SESSIONS_NY = {"Asian": (20, 24), "London": (2, 5), "NY AM": (7, 10), "NY PM": (13, 16)}
ACTIVE_SESSIONS = ("Asian", "London", "NY AM")


def get_session(dt):
    """Name of the kill zone containing dt (a timezone-aware datetime), else None."""
    if dt is None:
        return None
    hour = dt.astimezone(NY).hour
    for name, (a, b) in SESSIONS_NY.items():
        if a <= hour < b:
            return name
    return None


# ───────────────────────── helpers ─────────────────────────
def closed(df):
    """Drop the still-forming last candle."""
    return df.iloc[:-1].reset_index(drop=True)


def atr_last(df, n=14):
    h, l, c = df["high"].values, df["low"].values, df["close"].values
    tr = np.maximum(h[1:] - l[1:], np.maximum(abs(h[1:] - c[:-1]), abs(l[1:] - c[:-1])))
    return float(pd.Series(tr).rolling(n, min_periods=1).mean().iloc[-1]) if len(tr) else 0.0


def pivots(h, l, n):
    hi, lo = [], []
    for i in range(n, len(h) - n):
        if h[i] > max(h[i - n:i]) and h[i] >= max(h[i + 1:i + n + 1]):
            hi.append(i)
        if l[i] < min(l[i - n:i]) and l[i] <= min(l[i + 1:i + n + 1]):
            lo.append(i)
    return hi, lo


def get_bias(df, n=3):
    h, l = df["high"].values, df["low"].values
    hi, lo = pivots(h, l, n)
    if len(hi) < 2 or len(lo) < 2:
        return "range"
    hh, hl = h[hi[-1]] > h[hi[-2]], l[lo[-1]] > l[lo[-2]]
    lh, ll = h[hi[-1]] < h[hi[-2]], l[lo[-1]] < l[lo[-2]]
    if hh and hl:
        return "bull"
    if lh and ll:
        return "bear"
    return "range"



# ───────────────────────── 15-minute session bias (second video) ─────────────────────────
def session_bias_15m(df):
    """Direction of the latest structure break on the 15m chart (a body close beyond a swing).
    Bullish -> buys only, bearish -> sells only. Choppy / no recent break -> 'unclear' = no trade."""
    h, l, c = df["high"].values, df["low"].values, df["close"].values
    n_ = CFG["m15_n"]
    hi, lo = pivots(h, l, n_)
    brk, used_h, used_l = [], set(), set()
    for j in range(n_ + 2, len(df)):
        ch = [p for p in hi if p <= j - 1 - n_]
        if ch and ch[-1] not in used_h:
            p = ch[-1]
            if c[j] > h[p] and (j - 1 < p + 1 or np.max(c[p + 1:j]) <= h[p]):
                used_h.add(p); brk.append((j, 1, float(h[p])))
        cl = [p for p in lo if p <= j - 1 - n_]
        if cl and cl[-1] not in used_l:
            p = cl[-1]
            if c[j] < l[p] and (j - 1 < p + 1 or np.min(c[p + 1:j]) >= l[p]):
                used_l.add(p); brk.append((j, -1, float(l[p])))
    recent = [b for b in brk if b[0] >= len(df) - CFG["m15_lookback"]]
    if not recent:
        return dict(dir="unclear", why="no structure break on the 15m in the last %d candles" % CFG["m15_lookback"])
    seq = [b[1] for b in recent[-5:]]
    flips = sum(1 for a, b in zip(seq[:-1], seq[1:]) if a != b)
    if flips >= CFG["m15_flips"]:
        return dict(dir="unclear", why="15m is choppy - direction flipped %d times in the last 5 breaks" % flips)
    last = recent[-1]
    return dict(dir="bull" if last[1] > 0 else "bear", level=last[2], flips=flips,
                why="last 15m break: body close %s %.2f" % ("above" if last[1] > 0 else "below", last[2]))

# ───────────────────────── POI finders ─────────────────────────
def find_fvgs(df, tf, atr):
    h, l = df["high"].values, df["low"].values
    out = []
    for i in range(2, len(df)):
        if l[i] > h[i - 2] and (l[i] - h[i - 2]) >= CFG["fvg_min_atr"] * atr:
            out.append(dict(type="FVG", tf=tf, dir="bull", top=float(l[i]), bot=float(h[i - 2]),
                            bar=i, eval_from=i + 1))
        if h[i] < l[i - 2] and (l[i - 2] - h[i]) >= CFG["fvg_min_atr"] * atr:
            out.append(dict(type="FVG", tf=tf, dir="bear", top=float(l[i - 2]), bot=float(h[i]),
                            bar=i, eval_from=i + 1))
    return out


def find_bos_zones(df, tf, atr):
    """Order blocks + BOS/CHoCH level zones, both created by a structure break."""
    h, l, o, c = (df[k].values for k in ("high", "low", "open", "close"))
    n = CFG["n_htf"]
    hi, lo = pivots(h, l, n)
    out, used_h, used_l = [], set(), set()
    for j in range(n + 2, len(df)):
        ch = [p for p in hi if p <= j - 1 - n]
        if ch and ch[-1] not in used_h:
            p = ch[-1]
            if c[j] > h[p] and (j - 1 < p + 1 or np.max(c[p + 1:j]) <= h[p]):
                used_h.add(p)
                a = max(0, j - 12)
                s = a + int(np.argmin(l[a:j]))
                for k in range(min(s + 1, j - 1), max(0, s - 6) - 1, -1):
                    if c[k] < o[k]:
                        out.append(dict(type="Order block", tf=tf, dir="bull", top=float(h[k]),
                                        bot=float(l[k]), bar=k, eval_from=j + 1))
                        break
                out.append(dict(type="BOS/CHoCH level", tf=tf, dir="bull",
                                top=float(h[p] + 0.25 * atr), bot=float(h[p] - 0.25 * atr),
                                bar=j, eval_from=j + 1))
        cl = [p for p in lo if p <= j - 1 - n]
        if cl and cl[-1] not in used_l:
            p = cl[-1]
            if c[j] < l[p] and (j - 1 < p + 1 or np.min(c[p + 1:j]) >= l[p]):
                used_l.add(p)
                a = max(0, j - 12)
                s = a + int(np.argmax(h[a:j]))
                for k in range(min(s + 1, j - 1), max(0, s - 6) - 1, -1):
                    if c[k] > o[k]:
                        out.append(dict(type="Order block", tf=tf, dir="bear", top=float(h[k]),
                                        bot=float(l[k]), bar=k, eval_from=j + 1))
                        break
                out.append(dict(type="BOS/CHoCH level", tf=tf, dir="bear",
                                top=float(l[p] + 0.25 * atr), bot=float(l[p] - 0.25 * atr),
                                bar=j, eval_from=j + 1))
    return out


def zone_state(df, z):
    """held/pending vs failed. FAIL = body close through the zone on the zone's own timeframe."""
    h, l, c = df["high"].values, df["low"].values, df["close"].values
    tapped, fail = False, None
    for j in range(z["eval_from"], len(df)):
        if z["dir"] == "bull":
            if c[j] < z["bot"]:
                fail = j
                break
            if l[j] <= z["top"]:
                tapped = True
        else:
            if c[j] > z["top"]:
                fail = j
                break
            if h[j] >= z["bot"]:
                tapped = True
    flip_valid = False
    if fail is not None:  # flip invalid if price later closes back through the far side
        later = c[fail + 1:]
        flip_valid = (len(later) == 0) or (z["dir"] == "bull" and later.max() <= z["top"]) \
            or (z["dir"] == "bear" and later.min() >= z["bot"])
    return dict(tapped=tapped, fail=fail, flip_valid=flip_valid)


def dist_to(price, z):
    if z["bot"] <= price <= z["top"]:
        return 0.0
    return min(abs(price - z["top"]), abs(price - z["bot"]))


def candidates(df4, df1, price):
    atr1 = atr_last(df1)
    out = []
    for tf, df in (("4h", df4), ("1h", df1)):
        atr = atr_last(df)
        zones = find_fvgs(df, tf, atr) + find_bos_zones(df, tf, atr)
        n = len(df)
        for z in zones:
            if z["bar"] < n - CFG["poi_lookback"][tf]:
                continue
            st = zone_state(df, z)
            if st["fail"] is None:
                scen, direction = "hold", z["dir"]
            elif st["flip_valid"] and (n - 1 - st["fail"]) <= CFG["fail_max_age"][tf]:
                scen, direction = "fail", ("bear" if z["dir"] == "bull" else "bull")
            else:
                continue
            d = dist_to(price, z)
            if d <= CFG["near_atr"] * atr1:
                out.append(dict(z=z, scen=scen, dir=direction, dist=d, tf=tf))
    out.sort(key=lambda x: (round(x["dist"], 2), 0 if x["tf"] == "4h" else 1, -x["z"]["bar"]))
    return out[:CFG["max_candidates"]]


# ───────────────────────── lower-timeframe logic (buy form) ─────────────────────────
def engulf_bull(o, c, e):
    return e >= 1 and c[e] > o[e] and c[e - 1] < o[e - 1] and o[e] <= c[e - 1] and c[e] >= o[e - 1]


def eval_hold_buy(A, z, counter):
    o, h, l, c = A["o"], A["h"], A["l"], A["c"]
    n, nl = len(c), CFG["n_ltf"]
    start = max(0, n - CFG["tap_lb"])
    tap = next((j for j in range(start, n) if l[j] <= z["top"] and h[j] >= z["bot"]), None)
    if tap is None:
        return None, "POI held so far - waiting for price to tap it"
    hi, _ = pivots(h, l, nl)
    choch = None
    for k in range(tap + 1, n):
        cand = [p for p in hi if k - 45 <= p <= k - 1 - nl]
        if len(cand) < 2:
            continue
        p = cand[-1]
        L = h[p]
        if h[cand[-2]] <= L:
            continue                               # need lower-high structure
        if k - 1 >= p + 1 and np.max(c[p + 1:k]) > L:
            continue                               # only the first break counts
        if c[k] > L:
            choch = (k, float(L))
            break
    if choch is None:
        return None, "tapped - waiting for 5m bullish CHoCH"
    k, L = choch
    pre_low = float(np.min(l[tap:k + 1]))               # the swing low that led into the CHoCH
    if k + 1 < n and np.min(c[k + 1:]) < pre_low:
        return None, "setup invalidated - price closed below the swing low after the CHoCH"
    if counter:
        e = next((e for e in range(max(k, n - 2), n) if engulf_bull(o, c, e)), None)
        if e is None:
            return None, "CHoCH done - counter-trend, waiting for bullish engulfing"
        trig, entry, kind = e, float(c[e]), "bullish engulfing (counter-trend)"
    else:
        tol = abs(L) * CFG["retest_tol"]
        away = L + 0.75 * A["atr"]              # price must first move away from the level

        def is_retest(x):
            return l[x] <= L + tol and c[x] > L and np.max(h[k:x]) >= away

        m = next((x for x in range(max(k + 1, n - 2), n) if is_retest(x)), None)
        if m is None:
            if any(is_retest(x) for x in range(k + 1, max(k + 1, n - 2))):
                return None, "retest already happened earlier - setup stale"
            return None, "CHoCH @ %.2f confirmed - waiting for retest" % abs(L)
        trig, entry, kind = m, L, "retest of CHoCH level"
    swing = float(np.min(l[tap:trig + 1]))
    return dict(trig=trig, entry=entry, swing=swing, wide=min(z["bot"], swing),
                kind=kind, choch=L, tap=tap), "signal"


def eval_fail_buy(A, z):
    """z is the flipped zone acting as support. Price returns, bullish engulfing triggers."""
    o, h, l, c = A["o"], A["h"], A["l"], A["c"]
    n = len(c)
    start = max(0, n - CFG["tap_lb"])
    touch = next((j for j in range(start, n) if l[j] <= z["top"] and h[j] >= z["bot"]), None)
    if touch is None:
        return None, "POI failed and flipped - waiting for price to retest the flip zone"
    atr5 = A["atr"]
    for e in range(max(touch, n - 2, 1), n):
        if engulf_bull(o, c, e) and l[e] <= z["top"] + 0.25 * atr5:
            swing = float(np.min(l[touch:e + 1]))
            return dict(trig=e, entry=float(c[e]), swing=swing, wide=min(z["bot"], swing),
                        kind="engulfing at flip zone", choch=None, tap=touch), "signal"
    return None, "flip zone retested - waiting for engulfing candle"


# ───────────────────────── targets ─────────────────────────
def htf_targets(df1, df4, entry_s, risk, sign):
    levels = []
    for df, nn in ((df1, 3), (df4, 2)):
        a = df["high"].values if sign > 0 else -df["low"].values
        hi, _ = pivots(a, a, nn)
        levels += [float(a[p]) for p in hi[-30:]]
    cand = sorted(v for v in levels if v >= entry_s + risk)
    merged = []
    for v in cand:
        if merged and abs(v - merged[-1][0]) <= 0.0004 * abs(entry_s):
            merged[-1][1] += 1
        else:
            merged.append([v, 1])
    out = []
    for v, cnt in merged[:2]:
        out.append((v * sign, "equal highs/lows" if cnt >= 2 else "HTF swing liquidity",
                    round((v - entry_s) / risk, 1)))
    return out


# ───────────────────────── master ─────────────────────────
def analyze(symbol, raw4, raw1, raw5, raw15=None):
    r = dict(signal=None, log=[])
    df4, df1, df5 = closed(raw4), closed(raw1), closed(raw5)
    if min(len(df4), len(df1), len(df5)) < 40:
        r["log"].append("not enough candles")
        return r
    price = float(df5["close"].iloc[-1])
    b4, b1 = get_bias(df4), get_bias(df1)
    ref = b4 if b4 != "range" else b1
    r.update(price=price, bias4=b4, bias1=b1)
    r["log"].append("price %.2f | bias 4H=%s 1H=%s" % (price, b4, b1))

    sb = None
    if raw15 is not None and CFG["use_15m_filter"]:
        df15 = closed(raw15)
        if len(df15) >= 30:
            sb = session_bias_15m(df15)
            r["log"].append("15m session bias: %s (%s)" % (sb["dir"], sb["why"]))
            if sb["dir"] == "unclear":
                r["log"].append("no trade: 15m structure is unclear - wait for the market to show its hand")
                return r

    cands = candidates(df4, df1, price)
    if not cands:
        r["log"].append("no POI within %.1f ATR of price" % CFG["near_atr"])
        return r

    A0 = dict(o=df5["open"].values, h=df5["high"].values, l=df5["low"].values,
              c=df5["close"].values, atr=atr_last(df5))
    for cd in cands:
        z, scen, direction = cd["z"], cd["scen"], cd["dir"]
        sign = 1 if direction == "bull" else -1
        A = A0 if sign > 0 else dict(o=-A0["o"], h=-A0["l"], l=-A0["h"], c=-A0["c"], atr=A0["atr"])
        zs = z if sign > 0 else dict(z, top=-z["bot"], bot=-z["top"])
        counter = (ref == "bear" and direction == "bull") or (ref == "bull" and direction == "bear")
        desc = "%s %s %s %.2f-%.2f (%s)" % (z["tf"].upper(), z["dir"], z["type"], z["bot"], z["top"], scen)
        if scen == "hold":
            if counter and not CFG["counter_trend_ok"]:
                res, stage = None, "counter-trend setups disabled"
            else:
                res, stage = eval_hold_buy(A, zs, counter)
        else:
            res, stage = eval_fail_buy(A, zs)
        r["log"].append("POI %s -> %s" % (desc, stage))
        if res is None:
            continue
        if sb is not None and sb["dir"] != direction:
            r["log"].append("  skipped: trade is against the 15m session bias (%s)" % sb["dir"])
            continue

        buf = CFG["sl_buf"]
        entry_s = res["entry"]
        sl_s = res["swing"] - abs(res["swing"]) * buf
        risk = entry_s - sl_s
        min_risk = CFG["min_risk_atr5"] * A["atr"]
        if risk < min_risk:
            sl_s, risk = entry_s - min_risk, min_risk
        wide_s = res["wide"] - abs(res["wide"]) * buf
        tps = htf_targets(df1, df4, entry_s, risk, sign)
        if not tps or tps[0][2] < CFG["min_rr"]:
            r["log"].append("  skipped: no HTF target at >= %.1fR" % CFG["min_rr"])
            continue

        dt = df5["datetime"].iloc[res["trig"]]
        dt = dt.to_pydatetime() if hasattr(dt, "to_pydatetime") else dt
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if scen == "hold":
            scenario = ("A" if direction == "bull" else "B")
        else:
            scenario = ("D" if direction == "bull" else "C")
        r["signal"] = dict(
            id="%s|%s|%s|%s|%.2f|%s" % (symbol, scenario, z["tf"], z["type"], z["top"], dt.isoformat()),
            side="BUY" if sign > 0 else "SELL", scenario=scenario, scen=scen, counter=counter,
            zone=z, zone_desc=desc, kind=res["kind"],
            choch=(res["choch"] * sign if res["choch"] is not None else None),
            entry=entry_s * sign, sl=sl_s * sign, sl_wide=wide_s * sign,
            targets=tps, price=price, bias4=b4, bias1=b1, m15=sb, time=dt, session=get_session(dt))
        return r
    return r

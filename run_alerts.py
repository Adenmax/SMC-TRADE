"""
Runner for the XAUUSD hold-or-fail model.
Fetches 4H / 1H / 15m / 5m candles, runs smc_logic.analyze, sends ONE Telegram alert per confirmed setup.

Credits: 4 requests per symbol per run, and it only runs inside the Asian / London / NY-AM
kill zones (about 120 runs a day), so roughly 480 credits a day per symbol (free limit 800).
"""
import os
import json
import time
from datetime import datetime, timezone

import pandas as pd
import requests

import smc_logic
from smc_logic import analyze, get_session, ACTIVE_SESSIONS

API_KEY = os.environ["TWELVE_DATA_API_KEY"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
STATE_FILE = "state.json"
FORCE_RUN = os.environ.get("FORCE_RUN", "").lower() == "true"      # manual runs ignore the session filter

NAMES = {"XAU/USD": "Gold (XAU/USD)"}
SYMBOLS = [s.strip() for s in os.environ.get("SYMBOLS", "XAU/USD").split(",") if s.strip()]


# ───────────── state ─────────────
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"sent": []}


def save_state(st):
    st["sent"] = st.get("sent", [])[-100:]
    with open(STATE_FILE, "w") as f:
        json.dump(st, f, indent=2)


# ───────────── data ─────────────
def fetch(symbol, interval, size):
    for attempt in range(3):
        try:
            r = requests.get("https://api.twelvedata.com/time_series", timeout=30, params=dict(
                symbol=symbol, interval=interval, outputsize=size, apikey=API_KEY, order="ASC"))
            d = r.json()
            if d.get("code") == 429:
                wait = 20 * (attempt + 1)
                print("rate limit on %s %s - waiting %ss" % (symbol, interval, wait))
                time.sleep(wait)
                continue
            if "values" not in d:
                print("no data for %s %s: %s" % (symbol, interval, d.get("message", d)))
                return None
            df = pd.DataFrame(d["values"])
            df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
            for c in ("open", "high", "low", "close"):
                df[c] = df[c].astype(float)
            return df.sort_values("datetime").reset_index(drop=True)
        except Exception as e:
            print("fetch error %s %s: %s" % (symbol, interval, e))
            time.sleep(8)
    return None


# ───────────── message ─────────────
def fmt(x):
    return "%.2f" % x


def build_message(symbol, sig):
    label = NAMES.get(symbol, symbol)
    buy = sig["side"] == "BUY"
    z = sig["zone"]
    tf = z["tf"].upper()
    bull_word = "bullish" if buy else "bearish"
    arrow = "🟢 BUY" if buy else "🔴 SELL"
    bias = {"bull": "bullish", "bear": "bearish", "range": "ranging"}
    session = sig.get("session") or "outside kill zone"

    titles = {
        "A": "Scenario A - POI held, CHoCH retest",
        "B": "Scenario B - POI held, CHoCH retest",
        "C": "Scenario C - POI failed, flip-zone retest + engulfing",
        "D": "Scenario D - POI failed, flip-zone retest + engulfing",
    }
    title = titles[sig["scenario"]]
    if sig["scen"] == "hold" and sig["counter"]:
        title = "Scenario %s - POI held, COUNTER-TREND, engulfing trigger" % sig["scenario"]

    lines = ["<b>⚡ %s - %s</b>" % (arrow, label), title,
             "%s  |  4H %s, 1H %s" % (session, bias.get(sig["bias4"]), bias.get(sig["bias1"])), ""]
    lines.append("<b>POI:</b> %s %s %s  %s - %s" % (tf, z["dir"], z["type"], fmt(z["bot"]), fmt(z["top"])))
    if sig["scen"] == "hold":
        lines.append("✅ C1  POI respected (no %s body close through it)" % tf)
        lines.append("✅ C2  5m %s CHoCH @ %s" % (bull_word, fmt(sig["choch"])))
        lines.append("✅ C3  %s" % (sig["kind"][0].upper() + sig["kind"][1:]))
        sl_note = "below swing low" if buy else "above swing high"
    else:
        lines.append("✅ C1  POI FAILED (%s body close through it) - zone flipped" % tf)
        lines.append("✅ C2  Price returned to retest the flip zone")
        lines.append("✅ C3  %s engulfing candle" % bull_word.capitalize())
        sl_note = "under the retest low" if buy else "above the retest high"

    if sig.get("m15"):
        lines.append("✅ 15m session bias: %s (%s)" % ({"bull": "bullish", "bear": "bearish"}[sig["m15"]["dir"]], sig["m15"]["why"]))
    lines.append("")
    lines.append("<b>Entry  %s</b>  (price now %s)" % (fmt(sig["entry"]), fmt(sig["price"])))
    lines.append("<b>SL     %s</b>  %s" % (fmt(sig["sl"]), sl_note))
    if abs(sig["sl_wide"] - sig["sl"]) > 0.05 * abs(sig["entry"] - sig["sl"]):
        lines.append("Wide SL %s  (beyond the POI - cut size if you use it)" % fmt(sig["sl_wide"]))
    for i, (price, label_t, rr) in enumerate(sig["targets"], 1):
        lines.append("<b>TP%d    %s</b>  %.1fR  %s" % (i, fmt(price), rr, label_t))
    lines.append("")
    lines.append("Avoid NFP / CPI / FOMC. Confirm on the chart before entering.")
    return "\n".join(lines)


def send(text):
    r = requests.post("https://api.telegram.org/bot%s/sendMessage" % BOT_TOKEN, timeout=15,
                      json=dict(chat_id=CHAT_ID, text=text, parse_mode="HTML"))
    if r.status_code != 200:
        print("telegram error:", r.text)
    return r.status_code == 200


# ───────────── main ─────────────
def market_closed(now):
    wd, hr = now.weekday(), now.hour
    return wd == 5 or (wd == 6 and hr < 22) or (wd == 4 and hr >= 22)


def main():
    now = datetime.now(timezone.utc)
    session = get_session(now)
    print("UTC %s | kill zone: %s | forced: %s" % (now.strftime("%a %H:%M"), session, FORCE_RUN))
    if not FORCE_RUN:
        if market_closed(now):
            print("market closed - nothing to do")
            return
        if session not in ACTIVE_SESSIONS:
            print("outside Asian / London / NY-AM kill zones - skipping (saves API credits)")
            return

    state = load_state()
    for n, symbol in enumerate(SYMBOLS):
        if n:
            time.sleep(15)
        d4 = fetch(symbol, "4h", 120)
        time.sleep(8)
        d1 = fetch(symbol, "1h", 150)
        time.sleep(8)
        d5 = fetch(symbol, "5min", 150)
        time.sleep(8)
        d15 = fetch(symbol, "15min", 150)
        if d4 is None or d1 is None or d5 is None or d15 is None:
            print("%s: missing data, skipping this run" % symbol)
            continue

        res = analyze(symbol, d4, d1, d5, d15)
        for line in res["log"]:
            print("  " + line)
        sig = res["signal"]
        if not sig:
            print("%s: no confirmed setup" % symbol)
            continue
        if sig["id"] in state["sent"]:
            print("%s: setup already alerted (%s)" % (symbol, sig["id"]))
            continue
        if send(build_message(symbol, sig)):
            state["sent"].append(sig["id"])
            print("%s: ALERT SENT %s %s" % (symbol, sig["side"], sig["id"]))
    save_state(state)


if __name__ == "__main__":
    main()

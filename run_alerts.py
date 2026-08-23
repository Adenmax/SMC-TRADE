import os
import json
import time
import requests
import pandas as pd
from datetime import datetime, timezone
from smc_logic import run_full_analysis, get_confirmation

TWELVE_DATA_API_KEY = os.environ["TWELVE_DATA_API_KEY"]
TELEGRAM_BOT_TOKEN  = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID    = os.environ["TELEGRAM_CHAT_ID"]
STATE_FILE          = "state.json"

SYMBOLS   = {"XAU/USD": "Gold (XAU/USD)", "GBP/JPY": "GBP/JPY"}
CORE_TFS  = ["1day", "4h", "1h", "15min"]
ENTRY_TFS = ["5min", "1min"]


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def fetch_tf(symbol, interval, outputsize=100):
    for attempt in range(3):
        try:
            resp = requests.get(
                "https://api.twelvedata.com/time_series",
                params={"symbol": symbol, "interval": interval,
                        "outputsize": outputsize,
                        "apikey": TWELVE_DATA_API_KEY,
                        "order": "ASC"},
                timeout=30,
            )
            data = resp.json()
            if data.get("code") == 429:
                wait = 20 * (attempt + 1)
                print(f"Rate limit [{symbol} {interval}], waiting {wait}s")
                time.sleep(wait)
                continue
            if "values" not in data:
                print(f"No data [{symbol} {interval}]: {data.get('message','')}")
                return None
            df = pd.DataFrame(data["values"])
            df["datetime"] = pd.to_datetime(df["datetime"])
            for col in ["open", "high", "low", "close"]:
                df[col] = df[col].astype(float)
            return df.sort_values("datetime").reset_index(drop=True)
        except Exception as e:
            print(f"Error [{symbol} {interval}]: {e}")
            time.sleep(10)
    return None


def send_telegram(text):
    resp = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
        json={"chat_id": TELEGRAM_CHAT_ID,
              "text": text, "parse_mode": "HTML"},
        timeout=10,
    )
    if resp.status_code != 200:
        print(f"Telegram error: {resp.text}")


def bias_emoji(b):
    if b == "bullish": return "🟢"
    if b == "bearish": return "🔴"
    return "⚪"


def step_emoji(v):
    return "✅" if v else "❌"


def calc_rr(entry, sl, tp):
    if entry and sl and tp:
        risk = abs(entry - sl)
        if risk > 0:
            return round(abs(tp - entry) / risk, 1)
    return None


def build_entry_message(symbol, label, price, r):
    trade     = r["trade"]
    biases    = r["biases"]
    steps     = r["steps"]
    kz        = r["kill_zone"] or "Outside kill zone"
    direction = r["direction"]

    signal = trade["signal"]
    entry  = trade["entry"]
    sl     = trade["sl"]
    tp     = trade["tp"]
    rr     = calc_rr(entry, sl, tp)
    rr_str = f"  ({rr}R)" if rr else ""

    emoji     = "🟢 BUY" if signal == "BUY" else "🔴 SELL"
    bias_line = (f"{bias_emoji(biases.get('daily'))}D "
                 f"{bias_emoji(biases.get('4h'))}4H "
                 f"{bias_emoji(biases.get('1h'))}1H "
                 f"{bias_emoji(biases.get('15min'))}15m")

    bos   = steps["bos"]
    fvg   = steps["fvg"]
    liq   = steps["liquidity"]
    ob    = steps["ob"]
    choch = steps["choch"]

    ob_str  = f"{ob['zone']['bot']:.2f} - {ob['zone']['top']:.2f}" \
              if ob["zone"] else "N/A"
    fvg_str = f"{fvg['zone']['bot']:.2f} - {fvg['zone']['top']:.2f}" \
              if fvg["zone"] else "N/A"
    liq_str = f"{liq['level']:.2f}" if liq["level"] else "N/A"

    conf_type = choch.get("type", "CHoCH")
    conf_tf   = choch.get("tf", "5min")
    conf_lvl  = choch.get("level")
    lvl_str   = f" @ {conf_lvl:.2f}" if conf_lvl else ""

    msg  = f"<b>⚡ {emoji} — {label}</b>\n"
    msg += f"Price: <b>{price:.2f}</b>  |  {kz}\n"
    msg += f"Bias: {bias_line}\n\n"
    msg += f"<b>Setup Sequence:</b>\n"
    msg += f"  ✅ 1. BOS on 15min @ {bos['level']:.2f}\n"
    msg += f"  ✅ 2. FVG after BOS: {fvg_str}\n"
    msg += f"  ✅ 3. Liquidity swept: {liq_str}\n"
    msg += f"  ✅ 4. OB tapped: {ob_str}\n"
    msg += f"  ✅ 5. {conf_type} ({conf_tf}){lvl_str}\n"
    msg += f"  ✅ 6. Retest confirmed — Entry now\n\n"
    msg += f"<b>Entry:  {entry:.2f}</b>\n"
    msg += f"<b>SL:     {sl:.2f}</b>  (below sweep area)\n"
    msg += f"<b>TP:     {tp:.2f}</b>{rr_str}\n" if tp else ""
    msg += f"\n<b>All 6 steps complete — Enter now</b>"
    msg += f"\nAlways confirm on chart before entering."
    return msg


def build_waiting_message(symbol, label, price, r, wait_type="ob"):
    biases    = r["biases"]
    steps     = r["steps"]
    kz        = r["kill_zone"] or "Outside kill zone"
    direction = r["direction"]
    count     = r["steps_complete"]

    emoji     = "🟢" if direction == "bullish" else "🔴"
    bias_line = (f"{bias_emoji(biases.get('daily'))}D "
                 f"{bias_emoji(biases.get('4h'))}4H "
                 f"{bias_emoji(biases.get('1h'))}1H "
                 f"{bias_emoji(biases.get('15min'))}15m")

    bos   = steps["bos"]
    fvg   = steps["fvg"]
    liq   = steps["liquidity"]
    ob    = steps["ob"]
    choch = steps["choch"]

    ob_str  = f"{ob['zone']['bot']:.2f} - {ob['zone']['top']:.2f}" \
              if ob.get("zone") else "Pending"
    fvg_str = f"{fvg['zone']['bot']:.2f} - {fvg['zone']['top']:.2f}" \
              if fvg.get("zone") else "Pending"
    liq_str = f"{liq['level']:.2f}" if liq.get("level") else "Pending"

    msg  = f"<b>{emoji} {direction.upper()} SETUP — {label}</b>\n"
    msg += f"Price: <b>{price:.2f}</b>  |  {kz}\n"
    msg += f"Bias: {bias_line}\n\n"
    msg += f"<b>Sequence ({count}/6):</b>\n"
    msg += f"  {step_emoji(bos['found'])} 1. BOS on 15min"
    if bos["level"]: msg += f" @ {bos['level']:.2f}"
    msg += "\n"
    msg += f"  {step_emoji(fvg['found'])} 2. FVG after BOS: {fvg_str}\n"
    msg += f"  {step_emoji(liq['found'])} 3. Liquidity swept: {liq_str}\n"
    msg += f"  {step_emoji(ob['found'])} 4. Order Block: {ob_str}\n"

    if wait_type == "ob":
        msg += f"  ❌ 5. CHoCH on 1/3/5min — WAITING\n"
        msg += f"  ❌ 6. Retest — WAITING\n\n"
        msg += f"<b>⏳ OB tapped — Watch for CHoCH on 1/3/5min</b>\n"
        if direction == "bullish":
            msg += "Price must break most recent lower high with body close\n"
        else:
            msg += "Price must break most recent higher low with body close\n"
        msg += "Bot checks every 5min and alerts when retest confirmed."

    elif wait_type == "retest":
        conf_type = choch.get("type", "CHoCH")
        conf_tf   = choch.get("tf", "5min")
        msg += f"  ✅ 5. {conf_type} ({conf_tf}) confirmed\n"
        msg += f"  ❌ 6. Retest — WAITING\n\n"
        msg += f"<b>⏳ CHoCH confirmed — Waiting for retest</b>\n"
        msg += f"Price must pull back to CHoCH level\n"
        msg += "That retest is your entry point. Bot will alert."

    return msg


def fast_confirmation_check(symbol, direction, state_data):
    """
    Only fetch 5min + 1min to check CHoCH + retest.
    Used when OB is already tapped (saves API credits).
    """
    dfs = {}
    for i, tf in enumerate(ENTRY_TFS):
        if i > 0:
            time.sleep(5)
        df = fetch_tf(symbol, tf, outputsize=50)
        if df is not None:
            dfs[tf] = df

    df_5min = dfs.get("5min")
    df_1min = dfs.get("1min")

    if df_5min is None:
        return None

    choch, retest, level, entry_price, conf_type, conf_tf = \
        get_confirmation(df_5min, df_1min, direction)

    return {
        "choch":       choch,
        "retest":      retest,
        "level":       level,
        "entry_price": entry_price,
        "type":        conf_type,
        "tf":          conf_tf,
    }


def main():
    state      = load_state()
    now_minute = datetime.now(timezone.utc).minute
    full_run   = (now_minute % 15 == 0)

    for symbol, label in SYMBOLS.items():
        sym_state = state.get(symbol, {})
        ob_tapped = sym_state.get("ob_tapped", False)
        direction = sym_state.get("direction")
        choch_confirmed = sym_state.get("choch_confirmed", False)

        # ── FAST PATH: OB tapped, check confirmation ──────────────────────────
        if ob_tapped and direction and not full_run:
            print(f"Fast check [{symbol}] — {direction} OB tapped...")
            result = fast_confirmation_check(symbol, direction, sym_state)

            if result is None:
                print(f"Could not fetch entry TF data for {symbol}")
                continue

            if result["choch"] and result["retest"] and result["entry_price"]:
                # All done — send entry alert
                entry  = round(result["entry_price"], 2)
                sl     = sym_state.get("sl")
                tp     = sym_state.get("tp")
                rr     = calc_rr(entry, sl, tp)
                rr_str = f"  ({rr}R)" if rr else ""

                conf_type = result.get("type", "CHoCH")
                conf_tf   = result.get("tf", "5min")
                conf_lvl  = result.get("level")
                lvl_str   = f" @ {conf_lvl:.2f}" if conf_lvl else ""

                signal = "🟢 BUY" if direction == "bullish" else "🔴 SELL"
                ob_data = sym_state.get("ob")
                ob_str  = f"{ob_data['bot']:.2f}-{ob_data['top']:.2f}" \
                          if ob_data else "N/A"
                liq_lvl = sym_state.get("liq_level")

                msg  = f"<b>⚡ {signal} — {label}</b>\n"
                msg += f"Price: <b>{entry:.2f}</b>\n\n"
                msg += f"<b>Sequence complete:</b>\n"
                msg += f"  ✅ 1. BOS on 15min\n"
                msg += f"  ✅ 2. FVG after BOS\n"
                msg += f"  ✅ 3. Liquidity swept"
                if liq_lvl: msg += f" @ {liq_lvl:.2f}"
                msg += "\n"
                msg += f"  ✅ 4. OB tapped: {ob_str}\n"
                msg += f"  ✅ 5. {conf_type} ({conf_tf}){lvl_str}\n"
                msg += f"  ✅ 6. Retest confirmed\n\n"
                msg += f"<b>Entry:  {entry:.2f}</b>\n"
                if sl: msg += f"<b>SL:     {sl:.2f}</b>  (below sweep area)\n"
                if tp: msg += f"<b>TP:     {tp:.2f}</b>{rr_str}\n"
                msg += f"\n<b>All 6 steps complete — Enter now</b>"
                msg += f"\nAlways confirm on chart before entering."

                send_telegram(msg)
                print(f"⚡ ENTRY alert sent for {symbol} @ {entry}")
                state[symbol]["ob_tapped"]       = False
                state[symbol]["choch_confirmed"] = False

            elif result["choch"] and not result["retest"] and not choch_confirmed:
                # CHoCH confirmed but waiting for retest
                conf_type = result.get("type", "CHoCH")
                conf_tf   = result.get("tf", "5min")
                direction_str = "bullish" if direction == "bullish" else "bearish"
                signal_str    = "🟢" if direction == "bullish" else "🔴"

                msg  = f"<b>{signal_str} CHoCH Confirmed — {label}</b>\n"
                msg += f"<b>{conf_type} ({conf_tf})</b>\n\n"
                msg += f"Step 5 complete ✅\n"
                msg += f"Now waiting for price to RETEST the CHoCH level\n"
                msg += f"That retest = your entry\n"
                msg += f"Bot will alert when retest happens."

                send_telegram(msg)
                print(f"CHoCH alert sent for {symbol}")
                state[symbol]["choch_confirmed"] = True

            else:
                print(f"No confirmation yet [{symbol}]")

            continue

        # ── FULL RUN ──────────────────────────────────────────────────────────
        if not full_run and not ob_tapped:
            print(f"Skipping [{symbol}] — not due")
            continue

        print(f"\nFull analysis [{symbol}]...")
        dfs = {}
        for i, tf in enumerate(CORE_TFS):
            if i > 0:
                time.sleep(8)
            df = fetch_tf(symbol, tf)
            if df is not None:
                dfs[tf] = df

        time.sleep(8)
        df_5min = fetch_tf(symbol, "5min", outputsize=50)
        time.sleep(5)
        df_1min = fetch_tf(symbol, "1min", outputsize=50)

        df_15min = dfs.get("15min")
        if df_15min is None or len(df_15min) < 20:
            print(f"Not enough data for {symbol}")
            continue

        bar_time  = df_15min["datetime"].iloc[-2].isoformat()
        last_seen = sym_state.get("last_bar")
        if last_seen == bar_time and not ob_tapped:
            print(f"No new bar [{symbol}]")
            continue

        r = run_full_analysis(
            df_daily=dfs.get("1day"),
            df_4h=dfs.get("4h"),
            df_1h=dfs.get("1h"),
            df_15min=df_15min,
            df_5min=df_5min,
            df_1min=df_1min,
        )

        price     = float(df_15min["close"].iloc[-2])
        signal    = r["trade"]["signal"]
        direction = r["direction"]
        steps     = r["steps"]
        count     = r["steps_complete"]

        if signal in ("BUY", "SELL"):
            msg = build_entry_message(symbol, label, price, r)
            send_telegram(msg)
            print(f"⚡ {signal} sent for {symbol} @ {price:.2f}")
            state[symbol] = {"last_bar": bar_time, "ob_tapped": False,
                             "choch_confirmed": False}

        elif signal == "WAITING_RETEST":
            # CHoCH done, waiting for retest
            last_wr = sym_state.get("last_waiting_retest")
            if last_wr != bar_time:
                msg = build_waiting_message(symbol, label, price, r, "retest")
                send_telegram(msg)
                print(f"⏳ Waiting retest [{symbol}]")
            ob    = steps["ob"].get("zone")
            trade = r["trade"]
            liq   = steps["liquidity"]
            state[symbol] = {
                "last_bar":            bar_time,
                "last_waiting_retest": bar_time,
                "ob_tapped":           True,
                "choch_confirmed":     True,
                "direction":           direction,
                "ob":                  ob,
                "liq_level":           liq.get("level"),
                "sl":                  trade.get("sl"),
                "tp":                  trade.get("tp"),
            }

        elif r["ob_tapped"]:
            # OB tapped, waiting for CHoCH
            last_w = sym_state.get("last_waiting_bar")
            if last_w != bar_time:
                msg = build_waiting_message(symbol, label, price, r, "ob")
                send_telegram(msg)
                print(f"⏳ OB tapped [{symbol}] — watching for CHoCH")
            ob    = steps["ob"].get("zone")
            trade = r["trade"]
            liq   = steps["liquidity"]
            state[symbol] = {
                "last_bar":        bar_time,
                "last_waiting_bar": bar_time,
                "ob_tapped":       True,
                "choch_confirmed": False,
                "direction":       direction,
                "ob":              ob,
                "liq_level":       liq.get("level"),
                "sl":              trade.get("sl"),
                "tp":              trade.get("tp"),
            }

        else:
            if direction == "ranging":
                print(f"Ranging [{symbol}]")
            else:
                print(f"No signal [{symbol}] {direction} | "
                      f"{count}/6 steps | price={price:.2f}")
            state.setdefault(symbol, {})["last_bar"]  = bar_time
            state.setdefault(symbol, {})["ob_tapped"] = False

        if symbol != list(SYMBOLS.keys())[-1]:
            time.sleep(10)

    save_state(state)


if __name__ == "__main__":
    main()

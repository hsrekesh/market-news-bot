"""
Planner: entry/exit plan, position size, risk check (PASS / WARN / BLOCK),
plan tracking and the evening plan. Used by reportcard.py and radar.py.

Rules are fixed and written down here, so every plan is made the same way:
  Entry   = reference price (last close). The plan only counts as "entered" if the
            next session opens within +/- 0.5 x ATR of it (no chasing gaps).
  Stop    = below the 20-day support, but kept between 1 and 3 x ATR from entry.
  Targets = T1 at 1.5 x risk, T2 at 3 x risk (R = entry - stop).
  Size    = (capital x risk-per-idea %) / R, capped at max position % of capital.
  ATR     = average daily range of the last 14 days (how much it normally moves).
Planning aid only. It does not place orders and is not advice.
"""
import datetime as dt
import math

import radar as R


def atr(bars, n=14):
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(len(bars) - n, len(bars)):
        b, p = bars[i], bars[i - 1]
        trs.append(max(b["h"] - b["l"], abs(b["h"] - p["c"]), abs(b["l"] - p["c"])))
    return sum(trs) / n


def make_plan(cfg, bars, pb=None):
    pb = pb or {}
    style = pb.get("style", "breakout")
    a = atr(bars)
    if not a:
        return None
    close = bars[-1]["c"]
    support = min(b["l"] for b in bars[-20:])
    resistance = max(b["h"] for b in bars[-20:])
    if style == "pullback":
        # range mode: wait for a dip toward support instead of buying at the close
        ma20 = sum(b["c"] for b in bars[-20:]) / 20
        entry = min(close, max(support + 0.5 * a, min(ma20, close - 0.5 * a)))
    else:
        entry = close
    stop = support - 0.25 * a
    stop = min(stop, entry - 1.0 * a)   # at least 1 ATR room
    stop = max(stop, entry - pb.get("max_stop_atr", 3.0) * a)   # cap the risk
    risk = entry - stop
    t1, t2 = entry + pb.get("t1_r", 1.5) * risk, entry + pb.get("t2_r", 3.0) * risk
    if style == "pullback" and resistance > t1:
        t2 = max(t1, min(t2, resistance))  # in a range, the top of the range is the realistic target
    capital = float(cfg.get("capital", 100000))
    risk_money = capital * cfg.get("risk_per_idea_pct", 1.0) / 100 * pb.get("size_mult", 1.0)
    shares = int(risk_money // risk) if risk > 0 else 0
    max_shares = int(capital * cfg.get("max_position_pct", 20) / 100 // entry)
    capped = shares > max_shares
    shares = min(shares, max_shares)
    hi52 = max(b["h"] for b in bars[-250:])
    return {
        "style": style, "close": round(close, 2),
        "entry": round(entry, 2), "zone_lo": round(entry - 0.5 * a, 2), "zone_hi": round(entry + 0.5 * a, 2),
        "stop": round(stop, 2), "t1": round(t1, 2), "t2": round(t2, 2),
        "atr": round(a, 2), "atr_pct": round(100 * a / entry, 2),
        "risk_per_share": round(risk, 2), "risk_pct": round(100 * risk / entry, 2),
        "rr_t1": round((t1 - entry) / risk, 2) if risk else 0, "rr_t2": round((t2 - entry) / risk, 2) if risk else 0,
        "resistance": round(resistance, 2), "resistance_before_t1": resistance < t1 and resistance > entry * 1.003,
        "hi52": round(hi52, 2), "t2_above_52w_high": t2 > hi52,
        "shares": shares, "capped": capped,
        "position_value": round(shares * entry), "money_at_risk": round(shares * risk),
    }


def nifty_trend():
    try:
        nb = R.bars_from_chart(R.yahoo_chart("^NSEI", "1y", "1d"))
        closes = [b["c"] for b in nb]
        return closes[-1] > R.sma(closes, 50), closes[-1] > R.sma(closes, 200)
    except Exception as e:  # noqa: BLE001
        R.log("nifty trend failed: %s" % e)
        return None, None


def risk_check(cfg, state, stock, plan, overall, chg_pct, sent, nifty, pb=None):
    """Returns (verdict, [(level, reason)]). BLOCK beats WARN beats PASS."""
    pb = pb or {}
    items = []
    if pb.get("min_overall") and overall < pb["min_overall"] and overall >= 45:
        items.append(("BLOCK", "in this market mode the bot only plans for scores %d+ (this one: %d)"
                      % (pb["min_overall"], overall)))
    today_n = sum(1 for p in state.get("plans", []) if p.get("created") == dt.datetime.now(R.IST).strftime("%Y-%m-%d"))
    if pb.get("max_new_plans") is not None and today_n >= pb["max_new_plans"]:
        items.append(("BLOCK", "already %d new plans today, the limit in this market mode" % today_n))
    if plan["rr_t1"] < cfg.get("min_reward_risk", 1.0):
        items.append(("BLOCK", "target 1 is too close: only %.1fx the risk" % plan["rr_t1"]))
    if plan["atr_pct"] > cfg.get("max_atr_pct", 4.0):
        items.append(("WARN", "very jumpy: normally moves %.1f%% a day" % plan["atr_pct"]))
    if plan["risk_pct"] > cfg.get("max_stop_pct", 8.0):
        items.append(("BLOCK", "stop is %.1f%% away, more than your %s%% limit" % (
            plan["risk_pct"], cfg.get("max_stop_pct", 8.0))))
    if plan["resistance_before_t1"]:
        items.append(("WARN", "recent high ₹%.0f sits before target 1, price may stall there" % plan["resistance"]))
    if overall < 45:
        items.append(("BLOCK", "overall signals are weak (%d/100)" % overall))
    elif overall < 55:
        items.append(("WARN", "signals only mixed (%d/100)" % overall))
    if abs(chg_pct) >= cfg.get("chase_move_pct", 4.0):
        items.append(("WARN", "moved %+.1f%% today, entering after a big move is risky" % chg_pct))
    if sent and sent.get("n") and sent.get("outlets", 0) < 2:
        items.append(("WARN", "news comes from a single outlet"))
    if sent and sent.get("n") and sent.get("avg", 0) <= -2:
        items.append(("BLOCK", "news flow clearly negative (%+.1f)" % sent["avg"]))
    above50, above200 = nifty
    if above50 is False and above200 is False:
        items.append(("WARN", "overall market (Nifty 50) is in a downtrend"))
    if plan["shares"] < 1:
        items.append(("BLOCK", "one share costs more than your position limit allows"))
    # sector concentration among open plans
    sector = stock.get("sector")
    if sector:
        open_same = [p for p in state.get("plans", []) if p.get("status") in ("waiting", "open")
                     and p.get("sector") == sector and p["sym"] != stock["yahoo"]]
        if len(open_same) >= cfg.get("max_plans_per_sector", 2):
            items.append(("WARN", "already %d active plans in %s" % (len(open_same), sector)))
    for p in state.get("plans", []):
        if p["sym"] == stock["yahoo"] and p.get("status") in ("waiting", "open"):
            items.append(("WARN", "a plan for this stock is already active (from %s)" % p["date"]))
            break
    verdict = "BLOCK" if any(l == "BLOCK" for l, _ in items) else "WARN" if items else "PASS"
    return verdict, items


def render_plan(plan, verdict, items):
    icon = {"PASS": "✅ PASS", "WARN": "⚠️ WARN", "BLOCK": "⛔ BLOCK"}[verdict]
    if plan.get("style") == "pullback":
        entry_line = ("Entry: wait for a dip to ₹%.2f (now ₹%.2f) within the next %d trading days; "
                      "skipped if it never dips" % (plan["entry"], plan["close"], 3))
    else:
        entry_line = "Entry: ₹%.2f, only if tomorrow opens between ₹%.2f and ₹%.2f" % (
            plan["entry"], plan["zone_lo"], plan["zone_hi"])
    L = ["🎯 <b>PLAN - %s style (if you were interested)</b>" % (
             "dip-buy" if plan.get("style") == "pullback" else "follow-strength"),
         entry_line,
         "Stop: ₹%.2f (−%.1f%%) - exit here if wrong" % (plan["stop"], plan["risk_pct"]),
         "Target 1: ₹%.2f (+%.1f%%) | Target 2: ₹%.2f (+%.1f%%)" % (
             plan["t1"], R.pct(plan["t1"], plan["entry"]), plan["t2"], R.pct(plan["t2"], plan["entry"])),
         "Risk ₹1 to aim for ₹%.1f (T1) or ₹%.1f (T2). Normal daily move: ₹%.2f (%.1f%%)" % (
             plan["rr_t1"], plan["rr_t2"], plan["atr"], plan["atr_pct"]),
         "Size for your rules: %d shares ≈ ₹%s, money at risk ≈ ₹%s%s" % (
             plan["shares"], format(plan["position_value"], ","), format(plan["money_at_risk"], ","),
             " (capped by max position)" if plan["capped"] else "")]
    if plan["t2_above_52w_high"]:
        L.append("Note: target 2 is above the 52-week high (₹%.0f), so it is less likely." % plan["hi52"])
    L.append("")
    L.append("🛡 <b>RISK CHECK: %s</b>" % icon)
    if not items:
        L.append("No rule broken.")
    for lvl, why in items:
        L.append("%s %s" % ("⛔" if lvl == "BLOCK" else "⚠️", R.esc(why)))
    return "\n".join(L)


def record_plan(state, stock, plan, verdict, overall, date, pb=None):
    pb = pb or {}
    plans = state.setdefault("plans", [])
    for p in plans:  # one active plan per stock
        if p["sym"] == stock["yahoo"] and p.get("status") in ("waiting", "open"):
            return
    if verdict == "BLOCK":
        return
    plans.append({"sym": stock["yahoo"], "name": stock["name"], "sector": stock.get("sector"),
                  "date": date, "verdict": verdict, "overall": overall, "status": "waiting",
                  "style": plan.get("style", "breakout"), "regime": pb.get("mode"),
                  "created": dt.datetime.now(R.IST).strftime("%Y-%m-%d"),
                  **{k: plan[k] for k in ("entry", "zone_lo", "zone_hi", "stop", "t1", "t2")}})
    del plans[:-300]


# --------------------------------------------------------------------------- #
# Plan tracking: what really happened after each plan
# --------------------------------------------------------------------------- #
def update_plans(cfg, state):
    plans = [p for p in state.get("plans", []) if p.get("status") in ("waiting", "open")]
    changes = []
    expiry = cfg.get("plan_expiry_days", 15)
    for sym in {p["sym"] for p in plans}:
        try:
            bars = R.bars_from_chart(R.yahoo_chart(sym, "6mo", "1d"))
        except Exception as e:  # noqa: BLE001
            R.log("plan price failed %s: %s" % (sym, e))
            continue
        days = [dt.datetime.fromtimestamp(b["t"], R.IST).strftime("%Y-%m-%d") for b in bars]
        for p in plans:
            if p["sym"] != sym:
                continue
            after = [(d, b) for d, b in zip(days, bars) if d > p["date"]]
            if not after:
                continue
            if p["status"] == "waiting" and p.get("style") == "pullback":
                for d0, b0 in after[:3]:
                    if b0["l"] <= p["entry"]:
                        fill = min(b0["o"], p["entry"])
                        p.update(status="open", fill=round(fill, 2), fill_date=d0)
                        changes.append("▶️ %s: dipped to the entry, in at ₹%.2f" % (p["name"], fill))
                        break
                else:
                    if len(after) >= 3:
                        p.update(status="missed", closed=after[2][0])
                        changes.append("⏭ %s: never dipped to ₹%.2f in 3 days - plan skipped" % (p["name"], p["entry"]))
                    continue
                if p["status"] != "open":
                    continue
            elif p["status"] == "waiting":
                d0, b0 = after[0]
                if p["zone_lo"] <= b0["o"] <= p["zone_hi"]:
                    p.update(status="open", fill=round(b0["o"], 2), fill_date=d0)
                    changes.append("▶️ %s: entered at ₹%.2f" % (p["name"], b0["o"]))
                else:
                    p.update(status="missed", closed=d0)
                    changes.append("⏭ %s: opened at ₹%.2f, outside the entry zone - plan skipped" % (p["name"], b0["o"]))
                    continue
            r = p["fill"] - p["stop"]
            held = [(d, b) for d, b in after if d >= p["fill_date"]]
            for n, (d, b) in enumerate(held):
                if b["l"] <= p["stop"]:  # if stop and target both hit the same day, assume stop (cautious)
                    exit_px = min(p["stop"], b["o"]) if n > 0 else p["stop"]
                    p.update(status="stopped", exit=round(exit_px, 2), closed=d)
                    break
                if b["h"] >= p["t2"]:
                    p.update(status="target2", exit=p["t2"], closed=d, t1_hit=True)
                    break
                if b["h"] >= p["t1"] and not p.get("t1_hit"):
                    p["t1_hit"] = True
                    changes.append("🎯 %s: reached target 1 (₹%.2f)" % (p["name"], p["t1"]))
                if n + 1 >= expiry:
                    p.update(status="expired", exit=round(b["c"], 2), closed=d)
                    break
            if p["status"] in ("stopped", "target2", "expired"):
                p["r"] = round((p["exit"] - p["fill"]) / r, 2) if r > 0 else 0
                p["ret_pct"] = round(R.pct(p["exit"], p["fill"]), 2)
                word = {"stopped": "🛑 hit stop", "target2": "🏁 reached target 2", "expired": "⌛ time limit reached"}[p["status"]]
                changes.append("%s %s at ₹%.2f (%+.1f%%, %+.1fR)" % (word, p["name"], p["exit"], p["ret_pct"], p["r"]))
        R.time.sleep(0.3)
    return changes


def plan_stats(state, days=60):
    cut = (dt.datetime.now(R.IST) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    closed = [p for p in state.get("plans", []) if p.get("r") is not None and p["date"] >= cut]
    if not closed:
        return "No finished plans yet."
    wins = sum(1 for p in closed if p["r"] > 0)
    t1 = sum(1 for p in closed if p.get("t1_hit"))
    avg_r = sum(p["r"] for p in closed) / len(closed)
    by = {}
    for p in closed:
        by.setdefault(p["verdict"], []).append(p["r"])
    L = ["%d finished plans: %d ended in profit (%d%%), %d reached target 1, average %+.2fR per plan." % (
        len(closed), wins, round(100 * wins / len(closed)), t1, avg_r)]
    for v, rs in sorted(by.items()):
        L.append("  %s plans: %d, average %+.2fR" % (v, len(rs), sum(rs) / len(rs)))
    bym = {}
    for p in closed:
        bym.setdefault((p.get("regime") or "?", p.get("style", "breakout")), []).append(p["r"])
    for (mode, style), rs in sorted(bym.items()):
        L.append("  %s mode, %s style: %d plans, average %+.2fR" % (mode, style, len(rs), sum(rs) / len(rs)))
    L.append("(R = the amount risked. +1R means you gained what you risked. Above 0 on average "
             "over 30+ plans would mean the rules are working.)")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# Evening plan
# --------------------------------------------------------------------------- #
def evening_plan(cfg, state):
    names = {s["yahoo"]: s for s in cfg["universe"]}
    L = ["🌙 <b>EVENING PLAN - %s</b>" % dt.datetime.now(R.IST).strftime("%a %d %b"), ""]
    try:
        import regime as RG
        sec = RG.section(cfg, state)
        if sec:
            L += [sec, ""]
    except Exception as e:  # noqa: BLE001
        R.log("mode section failed: %s" % e)
    try:
        nb = R.bars_from_chart(R.yahoo_chart("^NSEI", "1y", "1d"))
        c = [b["c"] for b in nb]
        L.append("📊 <b>Market today</b>: Nifty 50 %.0f (%+.2f%%), %s its 50-day and %s its 200-day average." % (
            c[-1], R.pct(c[-1], c[-2]), "above" if c[-1] > R.sma(c, 50) else "below",
            "above" if c[-1] > R.sma(c, 200) else "below"))
    except Exception as e:  # noqa: BLE001
        L.append("📊 Market today: data unavailable (%s)" % R.esc(e))
    L.append("")

    changes = update_plans(cfg, state)
    L.append("📒 <b>Your plans - what happened</b>")
    L += [R.esc(x) for x in changes] or ["No changes today."]
    active = [p for p in state.get("plans", []) if p.get("status") in ("waiting", "open")]
    if active:
        L.append("")
        L.append("📌 <b>Active plans</b>")
        for p in active:
            if p["status"] == "waiting":
                L.append("• %s: waiting - enters only if tomorrow opens ₹%.2f–₹%.2f. Stop ₹%.2f, T1 ₹%.2f" % (
                    R.esc(p["name"]), p["zone_lo"], p["zone_hi"], p["stop"], p["t1"]))
            else:
                L.append("• %s: open since %s at ₹%.2f. Stop ₹%.2f, T1 ₹%.2f%s, T2 ₹%.2f" % (
                    R.esc(p["name"]), p["fill_date"], p["fill"], p["stop"], p["t1"],
                    " ✔" if p.get("t1_hit") else "", p["t2"]))
    L.append("")

    # tomorrow's watch: near breakout / near breakdown / near your price levels
    near_up, near_down = [], []
    for sym in state.get("watchlist", [])[:15]:
        try:
            bars = R.bars_from_chart(R.yahoo_chart(sym, "3mo", "1d"))
        except Exception:  # noqa: BLE001
            continue
        c = bars[-1]["c"]
        hi = max(b["h"] for b in bars[-21:-1])
        lo = min(b["l"] for b in bars[-21:-1])
        nm = names.get(sym, {}).get("name", sym)
        if c < hi and hi / c - 1 <= 0.015:
            near_up.append("%s: ₹%.0f, %.1f%% below its 20-day high ₹%.0f" % (nm, c, 100 * (hi / c - 1), hi))
        if c > lo and 1 - lo / c <= 0.015:
            near_down.append("%s: ₹%.0f, %.1f%% above its 20-day low ₹%.0f" % (nm, c, 100 * (1 - lo / c), lo))
        R.time.sleep(0.3)
    L.append("👀 <b>Watch tomorrow</b>")
    if near_up:
        L.append("Close to a breakout:")
        L += ["  ▲ " + R.esc(x) for x in near_up[:5]]
    if near_down:
        L.append("Close to breaking support:")
        L += ["  ▼ " + R.esc(x) for x in near_down[:5]]
    if not near_up and not near_down:
        L.append("No watchlist stock is near a key level.")
    lv = {k: v for k, v in cfg.get("price_levels", {}).items() if not k.startswith("_")}
    if lv:
        L.append("Your price levels are being watched for %d stocks." % len(lv))
    L += ["", "📈 <b>Plan scorecard (last 60 days)</b>", R.esc(plan_stats(state)), "",
          "<i>Plans follow fixed rules and are a learning tool, not advice. Nothing is bought or sold.</i>"]
    return "\n".join(L)

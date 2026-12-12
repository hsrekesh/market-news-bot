"""
Market mode (regime) + playbooks + careful self-tuning.

Every morning the bot reads the market's mood from:
  - Nifty 50 trend (50- and 200-day averages, and whether the 50-day is rising)
  - India VIX (the fear gauge) and how fast it is rising
  - Breadth: share of Nifty 50 stocks above their own 50-day average
It then picks one of four modes, each with its own playbook:
  uptrend   -> Momentum: follow strength, breakout plans
  sideways  -> Range: buy near support, nearer targets
  downtrend -> Defensive: only the strongest stocks, half size, tighter stops
  fear      -> Protect capital: almost no new plans
A new mode must show up 2 days in a row before the bot switches (no flip-flopping).
Monthly, it nudges each mode's weights toward what has worked, within strict limits.
"""
import datetime as dt

import radar as R

MODES = {
    "uptrend": ("📈", "Uptrend"),
    "sideways": ("↔️", "Sideways"),
    "downtrend": ("📉", "Downtrend"),
    "fear": ("🌪", "High fear"),
}

DEFAULT_PLAYBOOKS = {
    "uptrend": {"name": "Momentum - follow strength", "style": "breakout",
                "weights": {"technical": 0.45, "sentiment": 0.25, "fundamentals": 0.30},
                "min_overall": 55, "size_mult": 1.0, "t1_r": 1.5, "t2_r": 3.0, "max_new_plans": 3},
    "sideways": {"name": "Range - buy near support, nearer targets", "style": "pullback",
                 "weights": {"technical": 0.35, "sentiment": 0.25, "fundamentals": 0.40},
                 "min_overall": 55, "size_mult": 1.0, "t1_r": 1.3, "t2_r": 2.2, "max_new_plans": 3,
                 "max_stop_atr": 1.5},
    "downtrend": {"name": "Defensive - only the strongest, smaller size", "style": "breakout",
                  "weights": {"technical": 0.35, "sentiment": 0.25, "fundamentals": 0.40},
                  "min_overall": 68, "size_mult": 0.5, "t1_r": 1.5, "t2_r": 2.5, "max_new_plans": 1,
                  "max_stop_atr": 2.0},
    "fear": {"name": "Protect capital - news first, almost no new plans", "style": "breakout",
             "weights": {"technical": 0.25, "sentiment": 0.45, "fundamentals": 0.30},
             "min_overall": 80, "size_mult": 0.25, "t1_r": 1.5, "t2_r": 2.5, "max_new_plans": 1,
             "max_stop_atr": 2.0},
}


def playbook(cfg, state, mode=None):
    mode = mode or state.get("regime", {}).get("mode", "sideways")
    pb = dict(DEFAULT_PLAYBOOKS[mode])
    pb.update(cfg.get("playbooks", {}).get(mode, {}))
    learned = state.get("learned_weights", {}).get(mode)
    if learned and not cfg.get("lock_weights", False):
        pb["weights"] = learned
    pb["mode"] = mode
    return pb


# --------------------------------------------------------------------------- #
# Reading the mood
# --------------------------------------------------------------------------- #
def measure(cfg, rows):
    nb = R.bars_from_chart(R.yahoo_chart("^NSEI", "1y", "1d"))
    c = [b["c"] for b in nb]
    ma50, ma200 = R.sma(c, 50), R.sma(c, 200)
    ma50_old = sum(c[-70:-20]) / 50
    m = {"nifty": c[-1], "ma50": ma50, "ma200": ma200,
         "above50": c[-1] > ma50, "above200": c[-1] > ma200, "ma50_rising": ma50 > ma50_old,
         "swing5": sum(abs(R.pct(c[i], c[i - 1])) for i in range(-5, 0)) / 5}
    try:
        vb = R.bars_from_chart(R.yahoo_chart("^INDIAVIX", "3mo", "1d"))
        m["vix"] = vb[-1]["c"]
        m["vix_5d_chg"] = R.pct(vb[-1]["c"], vb[-6]["c"])
    except Exception as e:  # noqa: BLE001
        R.log("VIX failed, using Nifty swings instead: %s" % e)
        m["vix"], m["vix_5d_chg"] = None, None
    above = [r for r in rows if len(r["bars"]) >= 50
             and r["bars"][-1]["c"] > sum(b["c"] for b in r["bars"][-50:]) / 50]
    m["breadth"] = round(100 * len(above) / len(rows)) if rows else None
    return m


def classify(cfg, m):
    fear_vix = cfg.get("vix_fear_level", 20)
    if (m["vix"] is not None and (m["vix"] >= fear_vix or (m["vix_5d_chg"] or 0) >= 25)) \
            or m["swing5"] >= cfg.get("fear_daily_swing_pct", 1.6):
        return "fear"
    b = m["breadth"] if m["breadth"] is not None else 50
    if m["above50"] and m["above200"] and m["ma50_rising"] and b >= 55:
        return "uptrend"
    if (not m["above50"] and not m["above200"]) or (not m["ma50_rising"] and b <= 40):
        return "downtrend"
    return "sideways"


def why_text(m):
    parts = ["Nifty %.0f is %s its 50-day (%.0f) and %s its 200-day (%.0f) average" % (
        m["nifty"], "above" if m["above50"] else "below", m["ma50"],
        "above" if m["above200"] else "below", m["ma200"]),
        "the 50-day average is %s" % ("rising" if m["ma50_rising"] else "falling")]
    if m["breadth"] is not None:
        parts.append("%d%% of Nifty 50 stocks are above their own 50-day average" % m["breadth"])
    if m["vix"] is not None:
        parts.append("fear gauge (India VIX) %.1f, %+.0f%% in 5 days" % (m["vix"], m["vix_5d_chg"]))
    parts.append("average daily swing %.1f%%" % m["swing5"])
    return "; ".join(parts) + "."


def next_triggers(cfg, mode, m):
    """What would make the bot change its approach next."""
    t = []
    fear_vix = cfg.get("vix_fear_level", 20)
    if mode != "fear":
        t.append("High fear if India VIX goes above %s%s" % (
            fear_vix, " (now %.1f)" % m["vix"] if m["vix"] is not None else ""))
    if mode in ("sideways", "downtrend"):
        t.append("Uptrend if Nifty holds above its 50-day average (%.0f) and over 55%% of stocks join in" % m["ma50"])
    if mode in ("uptrend", "sideways"):
        t.append("Downtrend if Nifty falls below both averages (%.0f and %.0f)" % (m["ma50"], m["ma200"]))
    if mode == "uptrend":
        t.append("Sideways if fewer than 55% of stocks keep rising or the 50-day average flattens")
    if mode == "fear":
        t.append("Back to normal once VIX falls below %s and daily swings calm down" % fear_vix)
    return t


def update(cfg, state, rows):
    """Run each morning. Returns a short 'mode changed' note or None."""
    m = measure(cfg, rows)
    seen = classify(cfg, m)
    reg = state.setdefault("regime", {"mode": seen, "since": today(), "candidate": None, "count": 0,
                                      "history": []})
    changed = None
    if seen == reg["mode"]:
        reg["candidate"], reg["count"] = None, 0
    else:
        if reg.get("candidate") == seen:
            reg["count"] += 1
        else:
            reg["candidate"], reg["count"] = seen, 1
        need = 1 if seen == "fear" else cfg.get("regime_confirm_days", 2)  # react fast to fear
        if reg["count"] >= need:
            reg["history"].append({"mode": reg["mode"], "from": reg["since"], "to": today()})
            del reg["history"][:-30]
            changed = (reg["mode"], seen)
            reg.update(mode=seen, since=today(), candidate=None, count=0)
    reg["last"] = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in m.items()}
    return changed


def today():
    return dt.datetime.now(R.IST).strftime("%Y-%m-%d")


def section(cfg, state):
    """The 'before -> now -> next' block for messages."""
    reg = state.get("regime")
    if not reg or "last" not in reg:
        return ""
    m = reg["last"]
    pb = playbook(cfg, state)
    icon, name = MODES[reg["mode"]]
    L = ["🧭 <b>MARKET MODE</b>"]
    if reg.get("history"):
        h = reg["history"][-1]
        pi, pn = MODES[h["mode"]]
        L.append("Before: %s %s (%s to %s)" % (pi, pn, h["from"], h["to"]))
    L.append("Now: %s <b>%s</b> since %s" % (icon, name, reg["since"]))
    if reg.get("candidate"):
        ci, cn = MODES[reg["candidate"]]
        L.append("Possible change: today looked like %s %s (needs one more day to confirm)" % (ci, cn))
    L.append("Why: " + R.esc(why_text(m)))
    w = pb["weights"]
    L.append("What the bot does now: <b>%s</b>. Score mix: chart %d%%, news %d%%, company %d%%. "
             "Plans only for scores %d+, size x%s, at most %d new plan(s) a day." % (
                 R.esc(pb["name"]), round(100 * w["technical"]), round(100 * w["sentiment"]),
                 round(100 * w["fundamentals"]), pb["min_overall"], pb["size_mult"], pb["max_new_plans"]))
    L.append("What would change it next:")
    L += ["  • " + R.esc(x) for x in next_triggers(cfg, reg["mode"], m)]
    return "\n".join(L)


def change_alert(cfg, state, old, new):
    oi, on = MODES[old]
    ni, nn = MODES[new]
    pb_old, pb_new = playbook(cfg, state, old), playbook(cfg, state, new)
    return ("🔄 <b>MARKET MODE CHANGED: %s %s → %s %s</b>\n\n"
            "Before: %s\nFrom today: %s\n\nWhat changes for you:\n"
            "• Plan style: %s → %s\n• Minimum score for a plan: %d → %d\n"
            "• Position size: x%s → x%s\n• Max new plans a day: %d → %d\n\n"
            "Existing plans keep their own stops and targets.\n\n%s") % (
        oi, on, ni, nn, R.esc(pb_old["name"]), R.esc(pb_new["name"]),
        pb_old["style"], pb_new["style"], pb_old["min_overall"], pb_new["min_overall"],
        pb_old["size_mult"], pb_new["size_mult"], pb_old["max_new_plans"], pb_new["max_new_plans"],
        section(cfg, state))


# --------------------------------------------------------------------------- #
# Careful monthly self-tuning
# --------------------------------------------------------------------------- #
def monthly_tune(cfg, state):
    """Nudge each mode's weights toward the parts that beat the Nifty. Returns report text."""
    month = dt.datetime.now(R.IST).strftime("%Y-%m")
    if state.get("last_tune") == month:
        return None
    state["last_tune"] = month
    min_n = cfg.get("tune_min_samples", 30)
    max_step = cfg.get("tune_max_step", 0.10)
    done = [e for e in state.get("card_log", []) if e.get("r5") is not None and e.get("regime")]
    lines = ["🛠 <b>MONTHLY SELF-CHECK</b>"]
    if cfg.get("lock_weights"):
        lines.append("Weights are locked in your config, so nothing was changed.")
    for mode in MODES:
        g = [e for e in done if e["regime"] == mode]
        icon, name = MODES[mode]
        if len(g) < min_n:
            lines.append("%s %s: %d results, need %d before changing anything." % (icon, name, len(g), min_n))
            continue
        old = playbook(cfg, state, mode)["weights"]
        new = dict(old)
        notes = []
        for part, key in (("technical", "tech"), ("sentiment", "sent"), ("fundamentals", "fund")):
            hi = [e for e in g if e.get(key) is not None and e[key] >= 65]
            if len(hi) < 10:
                continue
            hit = 100 * sum(1 for e in hi if e["r5"] > e["nr5"]) / len(hi)
            if hit >= 55:
                new[part] = old[part] * (1 + max_step)
            elif hit <= 45:
                new[part] = old[part] * (1 - max_step)
            notes.append("%s high scores beat Nifty %d%% of %d times" % (part, hit, len(hi)))
        tot = sum(new.values())
        new = {k: round(max(0.1, v / tot), 3) for k, v in new.items()}
        tot = sum(new.values())
        new = {k: round(v / tot, 3) for k, v in new.items()}
        lines.append("%s %s (%d results): %s" % (icon, name, len(g), "; ".join(notes) or "no part had enough high scores"))
        if not cfg.get("lock_weights") and new != old:
            state.setdefault("learned_weights", {})[mode] = new
            lines.append("   Weights chart/news/company: %d/%d/%d%% → %d/%d/%d%%" % (
                *(round(100 * old[k]) for k in ("technical", "sentiment", "fundamentals")),
                *(round(100 * new[k]) for k in ("technical", "sentiment", "fundamentals"))))
        # plan styles: report, don't auto-switch
        plans = [p for p in state.get("plans", []) if p.get("regime") == mode and p.get("r") is not None]
        by = {}
        for p in plans:
            by.setdefault(p.get("style", "breakout"), []).append(p["r"])
        for st, rs in by.items():
            if len(rs) >= 15:
                avg = sum(rs) / len(rs)
                lines.append("   %s plans: %d finished, average %+.2fR%s" % (
                    st, len(rs), avg, " ← weak, consider changing this mode's style" if avg < -0.2 else ""))
    log_ = state.setdefault("tuning_log", [])
    log_.append({"month": month, "weights": state.get("learned_weights", {})})
    del log_[:-24]
    lines.append("")
    lines.append("<i>Changes are capped at %d%% a month and need %d+ results, so a lucky or unlucky "
                 "week can't flip the strategy. Set \"lock_weights\": true in the config to stop changes.</i>"
                 % (round(100 * max_step), min_n))
    return "\n".join(lines)

"""
Stock Report Card + Accuracy Tracker (used by radar.py).

Report card = Technical (Yahoo prices) + Sentiment (Google News + IndianAPI news,
rated by Gemini) + Fundamentals (IndianAPI.in /stock, cached to save credits).
Accuracy tracker = saves every card and checks 1 and 5 trading days later whether
the stock beat the Nifty 50. Sends a weekly accuracy report.

No buy/sell calls. Every number shown comes from a data source or is computed here.
"""
import datetime as dt
import json
import os
import re
import time
import urllib.parse

import radar as R

SAMPLE_FILE = os.path.join(R.HERE, "indianapi_sample.json")


# --------------------------------------------------------------------------- #
# IndianAPI.in with a credit budget
# --------------------------------------------------------------------------- #
def credits_left(cfg, state):
    month = dt.datetime.now(R.IST).strftime("%Y-%m")
    u = state.setdefault("indianapi_usage", {})
    if u.get("month") != month:
        u.clear()
        u.update({"month": month, "used": 0, "today": "", "today_used": 0})
    today = dt.datetime.now(R.IST).strftime("%Y-%m-%d")
    if u.get("today") != today:
        u["today"], u["today_used"] = today, 0
    return (min(cfg.get("indianapi_monthly_budget", 400) - u["used"],
                cfg.get("indianapi_daily_budget", 15) - u["today_used"]), u)


def indianapi_stock(cfg, state, name):
    key = os.environ.get("INDIANAPI_KEY", "").strip()
    if not key:
        raise RuntimeError("INDIANAPI_KEY secret missing")
    left, u = credits_left(cfg, state)
    if left <= 0:
        raise RuntimeError("IndianAPI credit budget used up for now")
    url = "%s/stock?name=%s" % (cfg.get("indianapi_base", "https://stock.indianapi.in"),
                                urllib.parse.quote(name))
    u["used"] += 1
    u["today_used"] += 1
    raw = R.http_get(url, {"X-Api-Key": key, "Accept": "application/json"}, timeout=40, retries=1)
    data = json.loads(raw.decode("utf-8"))
    if not os.path.exists(SAMPLE_FILE):  # keep one raw sample so parsing can be tuned
        R.save_json(SAMPLE_FILE, data)
    return data


def get_fundamentals(cfg, state, stock):
    """Cached /stock data, refreshed every N days (fundamentals change quarterly)."""
    cache = state.setdefault("fund_cache", {})
    c = cache.get(stock["yahoo"])
    max_age = cfg.get("fundamentals_cache_days", 7) * 86400
    if c and time.time() - c["ts"] < max_age:
        return c["data"], "cached %s" % time.strftime("%d %b", time.localtime(c["ts"]))
    data = indianapi_stock(cfg, state, stock.get("indianapi_name") or stock["news_name"])
    slim = slim_stock(data)
    cache[stock["yahoo"]] = {"ts": time.time(), "data": slim}
    return slim, "fresh"


# --------------------------------------------------------------------------- #
# Reading the /stock response whatever its exact layout
# --------------------------------------------------------------------------- #
def flatten(obj, path="", out=None):
    """Turn nested JSON into {'path': value}. Handles [{key/displayName, value}] lists."""
    if out is None:
        out = {}
    if isinstance(obj, dict):
        label = obj.get("displayName") or obj.get("key") or obj.get("name")
        if label is not None and "value" in obj and not isinstance(obj["value"], (dict, list)):
            out["%s/%s" % (path, label)] = obj["value"]
            return out
        for k, v in obj.items():
            flatten(v, "%s/%s" % (path, k), out)
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:60]):
            flatten(v, "%s[%d]" % (path, i), out)
    else:
        out[path] = obj
    return out


def num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v == v else None
    s = str(v).replace(",", "").replace("%", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


# (label, regex on the normalised key path, sensible range)
METRICS = [
    ("pe", r"(p/?e|pricetoearning|pperE|peratio)(?!.*(5y|high|low))", (0, 400)),
    ("pb", r"(p/?b|pricetobook|ppbook)", (0, 100)),
    ("roe", r"(returnon(average)?equity|\broe\b)(?!.*5y)", (-100, 200)),
    ("net_margin", r"(netprofitmargin|netmargin)", (-200, 100)),
    ("debt_equity", r"(totaldebt(/|per)?totalequity|debttoequity|debt/?equity)", (0, 50)),
    ("rev_growth", r"(revenuegrowth|revenuechange|salesgrowth)", (-100, 500)),
    ("eps_growth", r"(epsgrowth|epschange|earningsgrowth)", (-500, 1000)),
    ("div_yield", r"(dividendyield)", (0, 30)),
    ("current_ratio", r"(currentratio)", (0, 50)),
]


def norm(s):
    return re.sub(r"[^a-z0-9/\[\]]", "", s.lower())


def extract_metrics(data):
    flat = flatten(data)
    found = {}
    for label, pat, (lo, hi) in METRICS:
        for path, val in flat.items():
            p = norm(path)
            if "keymetric" not in p and "ratio" not in p and "valuation" not in p and "financial" not in p:
                continue
            if re.search(pat, p, re.I):
                v = num(val)
                if v is not None and lo <= v <= hi:
                    found[label] = {"value": v, "from": path[-70:]}
                    break
    return found


def slim_stock(data):
    """Keep what we use so the memory file stays small."""
    out = {"metrics": extract_metrics(data)}
    for k in ("companyName", "industry", "percentChange", "yearHigh", "yearLow"):
        if k in data:
            out[k] = data[k]
    news = []
    for n in (data.get("recentNews") or [])[:8]:
        if isinstance(n, dict):
            t = n.get("headline") or n.get("title") or n.get("intro")
            if t:
                news.append({"title": str(t)[:200], "link": n.get("url") or n.get("link") or "",
                             "source": n.get("source") or "IndianAPI"})
    out["news"] = news
    promoter = []
    def walk(o, inside=False):
        if isinstance(o, dict):
            here = inside or any("promoter" in str(v).lower() for v in o.values()
                                 if isinstance(v, str))
            for k, v in o.items():
                kp = here or "promoter" in k.lower()
                if isinstance(v, (dict, list)):
                    walk(v, kp)
                elif kp and re.search(r"(percent|holding|value|pct)", k.lower()):
                    x = num(v)
                    if x is not None and 0 < x <= 100:
                        promoter.append(x)
        elif isinstance(o, list):
            for v in o:
                walk(v, inside)
    walk(data.get("shareholding") or {})
    if promoter:
        out["promoter_pct_latest"] = promoter[-1]
        if len(promoter) > 1:
            out["promoter_pct_change"] = round(promoter[-1] - promoter[0], 2)
    return out


# --------------------------------------------------------------------------- #
# Scores
# --------------------------------------------------------------------------- #
def technical_score(bars):
    closes = [b["c"] for b in bars]
    c = closes[-1]
    pts, notes = 0, []
    for n, w in ((20, 15), (50, 15), (200, 15)):
        m = R.sma(closes, n)
        if m is None:
            continue
        if c > m:
            pts += w
        notes.append("%s %d-day avg" % ("above" if c > m else "below", n))
    r = R.rsi(closes[-120:])
    if r is not None:
        if 40 <= r <= 65:
            pts += 15
        elif 30 <= r < 40 or 65 < r <= 75:
            pts += 8
        notes.append("RSI %.0f" % r)
    pats = R.patterns_at(bars, len(bars) - 1)
    if "breakout20" in pats:
        pts += 15
    elif "breakdown20" not in pats:
        pts += 7
    if len(closes) > 22 and c > closes[-22]:
        pts += 10
    avgv = sum(b["v"] for b in bars[-21:-1]) / 20
    if avgv and bars[-1]["v"] > 1.3 * avgv and c > closes[-2]:
        pts += 15
    elif avgv and bars[-1]["v"] > 1.3 * avgv and c < closes[-2]:
        pts += 0
    else:
        pts += 7
    support = min(b["l"] for b in bars[-20:])
    resist = max(b["h"] for b in bars[-20:])
    return min(pts, 100), notes, pats, support, resist, r


SENT_PROMPT = """Rate how each headline is likely to affect this one company's share price.
Use ONLY the headline text. Score -5 (very negative) to +5 (very positive); 0 if neutral or unclear.
Ignore headlines not mainly about this company (score them null).
Return JSON: {"items": [{"i": index, "score": number|null, "why": "max 12 words"}],
"summary": "2 plain sentences for a non-finance reader, no buy/sell words"}
Company: %s
Headlines: %s"""


def sentiment(cfg, stock, news):
    seen, uniq = set(), []
    for n in news:
        k = re.sub(r"\W+", "", n["title"].lower())[:60]
        if k and k not in seen:
            seen.add(k)
            uniq.append(n)
    uniq = uniq[:12]
    if not uniq:
        return None
    out = R.gemini(cfg, [{"text": SENT_PROMPT % (stock["name"], json.dumps(
        [{"i": i, "t": n["title"], "src": n.get("source")} for i, n in enumerate(uniq)],
        ensure_ascii=False))}])
    scored = []
    for it in out.get("items", []):
        try:
            s = it.get("score")
            if s is None:
                continue
            s = max(-5.0, min(5.0, float(s)))
            scored.append((s, uniq[int(it["i"])], it.get("why", "")))
        except (TypeError, ValueError, IndexError, KeyError):
            continue
    if not scored:
        return {"avg": 0.0, "n": 0, "outlets": 0, "summary": out.get("summary", ""), "top": []}
    outlets = {(n.get("source") or "?").lower() for _, n, _ in scored}
    avg = sum(s for s, _, _ in scored) / len(scored)
    top = sorted(scored, key=lambda x: abs(x[0]), reverse=True)[:3]
    return {"avg": round(avg, 2), "n": len(scored), "outlets": len(outlets),
            "summary": out.get("summary", ""), "top": top}


def fundamental_score(m):
    checks = []
    if "roe" in m:
        checks.append(("ROE %.1f%%" % m["roe"]["value"], m["roe"]["value"] >= 15))
    if "net_margin" in m:
        checks.append(("net margin %.1f%%" % m["net_margin"]["value"], m["net_margin"]["value"] >= 10))
    if "debt_equity" in m:
        checks.append(("debt/equity %.2f" % m["debt_equity"]["value"], m["debt_equity"]["value"] <= 1))
    if "rev_growth" in m:
        checks.append(("revenue growth %.1f%%" % m["rev_growth"]["value"], m["rev_growth"]["value"] > 0))
    if "eps_growth" in m:
        checks.append(("EPS growth %.1f%%" % m["eps_growth"]["value"], m["eps_growth"]["value"] > 0))
    if "current_ratio" in m:
        checks.append(("current ratio %.2f" % m["current_ratio"]["value"], m["current_ratio"]["value"] >= 1))
    if len(checks) < 3:
        return None, checks
    return round(100 * sum(1 for _, ok in checks if ok) / len(checks)), checks


# --------------------------------------------------------------------------- #
# The report card
# --------------------------------------------------------------------------- #
def build_card(cfg, state, stock):
    chart = R.yahoo_chart(stock["yahoo"], "2y", "1d")
    bars = R.bars_from_chart(chart)
    if len(bars) < 210:
        raise ValueError("not enough price history")
    tech, tnotes, pats, sup, res, r = technical_score(bars)

    fund, fsrc, fnotes, fdata = None, "", [], {}
    try:
        fdata, fsrc = get_fundamentals(cfg, state, stock)
        fund, fnotes = fundamental_score(fdata.get("metrics", {}))
    except Exception as e:  # noqa: BLE001
        R.log("fundamentals failed %s: %s" % (stock["name"], e))
        fsrc = "unavailable (%s)" % str(e)[:60]

    news = []
    try:
        news += R.google_news('"%s" share when:2d' % stock["news_name"], 10)
    except Exception as e:  # noqa: BLE001
        R.log("news failed: %s" % e)
    news += fdata.get("news", [])
    sent = None
    try:
        sent = sentiment(cfg, stock, news)
    except Exception as e:  # noqa: BLE001
        R.log("sentiment failed: %s" % e)

    import regime as RG
    pb = RG.playbook(cfg, state)
    w = dict(pb["weights"])
    parts = {"technical": tech}
    sent_score = None
    if sent and sent["n"] > 0:
        sent_score = max(0, min(100, 50 + 10 * sent["avg"]))
        parts["sentiment"] = sent_score
        if sent["outlets"] < 2:
            w["sentiment"] *= 0.5  # single-source news counts half
    if fund is not None:
        parts["fundamentals"] = fund
    tw = sum(w[k] for k in parts)
    overall = round(sum(parts[k] * w[k] for k in parts) / tw) if tw else tech
    if overall >= 65:
        label = "🟢 Positive signals"
    elif overall >= 45:
        label = "🟡 Mixed signals"
    else:
        label = "🔴 Weak signals"

    last, prev = bars[-1], bars[-2]
    chg = R.pct(last["c"], prev["c"])
    L = ["📋 <b>REPORT CARD - %s</b>   ₹%.2f (%+.1f%%)" % (R.esc(stock["name"]), last["c"], chg),
         "Overall: <b>%s (%d/100)</b>" % (label, overall),
         "<i>Uses: %s</i>" % ", ".join(sorted(parts)),
         "Mode: %s %s → %s" % (RG.MODES[pb["mode"]][0], RG.MODES[pb["mode"]][1], R.esc(pb["name"])), ""]
    L.append("📈 <b>Technical %d/100</b>" % tech)
    L.append(R.esc("; ".join(tnotes)))
    for p in pats[:3]:
        bt = R.backtest(bars[-260:], p, cfg.get("backtest_horizon_days", 5))
        name = R.PATTERNS[p][0]
        if bt["enough"]:
            L.append("%s: past year, higher %d days later %d%% of %d times (avg %+.2f%%)" % (
                R.esc(name), cfg.get("backtest_horizon_days", 5), bt["up_pct"], bt["n"], bt["avg_pct"]))
        else:
            L.append("%s (too few past cases to judge)" % R.esc(name))
    L.append("Support ₹%.0f | Resistance ₹%.0f (20-day low/high)" % (sup, res))
    L.append("")
    if sent and sent["n"]:
        L.append("📰 <b>Sentiment %+.1f</b> (%d stories, %d outlets%s)" % (
            sent["avg"], sent["n"], sent["outlets"], ", single source" if sent["outlets"] < 2 else ""))
        if sent["summary"]:
            L.append(R.esc(sent["summary"]))
        for s, n, why in sent["top"]:
            L.append("%s %+d %s %s" % ("▲" if s > 0 else "▼" if s < 0 else "◆", s,
                                       R.esc(why or n["title"][:90]), R.link(n.get("link"), "link")))
    else:
        L.append("📰 <b>Sentiment</b>: no recent stories about this company")
    L.append("")
    if fund is not None:
        L.append("💰 <b>Fundamentals %d/100</b> (IndianAPI, %s)" % (fund, R.esc(fsrc)))
        L.append(R.esc("; ".join("%s %s" % (t, "✔" if ok else "✘") for t, ok in fnotes)))
    else:
        L.append("💰 <b>Fundamentals</b>: not enough data (%s) - left out of the score" % R.esc(fsrc or "none"))
    m = fdata.get("metrics", {})
    extra = []
    if "pe" in m:
        extra.append("P/E %.1f" % m["pe"]["value"])
    if "pb" in m:
        extra.append("P/B %.1f" % m["pb"]["value"])
    if "div_yield" in m:
        extra.append("dividend yield %.1f%%" % m["div_yield"]["value"])
    if "promoter_pct_latest" in fdata:
        s = "promoters hold %.1f%%" % fdata["promoter_pct_latest"]
        if fdata.get("promoter_pct_change"):
            s += " (%+.2f pts)" % fdata["promoter_pct_change"]
        extra.append(s)
    if extra:
        L.append(R.esc(" | ".join(extra)))
    import planner as P
    plan = P.make_plan(cfg, bars, pb)
    verdict = None
    if plan:
        if "_nifty" not in state:
            state["_nifty"] = P.nifty_trend()
        verdict, items = P.risk_check(cfg, state, stock, plan, overall, chg, sent, state["_nifty"], pb)
        L += ["", P.render_plan(plan, verdict, items)]
        P.record_plan(state, stock, plan, verdict, overall,
                      dt.datetime.fromtimestamp(last["t"], R.IST).strftime("%Y-%m-%d"), pb)
    L += ["", "<i>Signals summarise data; they are not buy/sell advice and can be wrong. "
          "Prices: free unofficial source, last close.</i>"]

    # save for the accuracy tracker
    log_ = state.setdefault("card_log", [])
    log_.append({"sym": stock["yahoo"], "name": stock["name"], "date": dt.datetime.fromtimestamp(
        last["t"], R.IST).strftime("%Y-%m-%d"), "close": last["c"], "overall": overall,
        "tech": tech, "sent": sent_score, "fund": fund, "verdict": verdict, "regime": pb["mode"]})
    del log_[:-600]
    return "\n".join(L)


def run_report_cards(cfg, state):
    names = {s["yahoo"]: s for s in cfg["universe"]}
    wl = [names[y] for y in state.get("watchlist", []) if y in names]
    sent_n = 0
    state.pop("_nifty", None)
    for s in wl[: cfg.get("report_cards_per_day", 5)]:
        try:
            R.tg_send(build_card(cfg, state, s), cfg)
            sent_n += 1
        except Exception as e:  # noqa: BLE001
            R.log("report card failed %s: %s" % (s["name"], e))
        time.sleep(1)
    state.pop("_nifty", None)
    return sent_n


# --------------------------------------------------------------------------- #
# Accuracy tracker
# --------------------------------------------------------------------------- #
def close_on_or_after(bars, date_str, k):
    """Close k trading days after date_str."""
    days = [dt.datetime.fromtimestamp(b["t"], R.IST).strftime("%Y-%m-%d") for b in bars]
    if date_str not in days:
        return None
    i = days.index(date_str) + k
    return bars[i]["c"] if i < len(bars) else None


def update_accuracy(cfg, state):
    log_ = state.get("card_log", [])
    pending = [e for e in log_ if e.get("r5") is None]
    if not pending:
        return
    nifty = R.bars_from_chart(R.yahoo_chart("^NSEI", "6mo", "1d"))
    for sym in {e["sym"] for e in pending}:
        try:
            bars = R.bars_from_chart(R.yahoo_chart(sym, "6mo", "1d"))
        except Exception as e:  # noqa: BLE001
            R.log("accuracy price failed %s: %s" % (sym, e))
            continue
        for e in pending:
            if e["sym"] != sym:
                continue
            n0 = close_on_or_after(nifty, e["date"], 0)
            for k in (1, 5):
                key = "r%d" % k
                if e.get(key) is not None:
                    continue
                c = close_on_or_after(bars, e["date"], k)
                n = close_on_or_after(nifty, e["date"], k)
                if c and n and n0:
                    e[key] = round(R.pct(c, e["close"]), 2)
                    e["n" + key] = round(R.pct(n, n0), 2)
        time.sleep(0.3)


def accuracy_report(state, days=28):
    cut = (dt.datetime.now(R.IST) - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    done = [e for e in state.get("card_log", []) if e.get("r5") is not None and e["date"] >= cut]
    if len(done) < 5:
        return "📏 <b>ACCURACY CHECK</b>\nOnly %d report cards have 5 days of results so far. " \
               "Need at least 5; a fair verdict needs about 100." % len(done)
    def grp(lo, hi):
        g = [e for e in done if lo <= e["overall"] < hi]
        if not g:
            return None
        beat = sum(1 for e in g if e["r5"] > e["nr5"])
        return len(g), round(100 * beat / len(g)), round(sum(e["r5"] - e["nr5"] for e in g) / len(g), 2)
    L = ["📏 <b>ACCURACY CHECK - last %d days</b> (%d cards with 5-day results)" % (days, len(done)),
         "\"Beat\" = the stock did better than the Nifty 50 over the next 5 trading days.", ""]
    for name, lo, hi, good in (("🟢 Positive", 65, 101, "beat"), ("🟡 Mixed", 45, 65, None),
                               ("🔴 Weak", 0, 45, "lag")):
        g = grp(lo, hi)
        if g:
            L.append("%s: %d cards, beat Nifty %d%% of the time, average %+.2f%% vs Nifty" % (name, *g))
    for part in ("tech", "sent", "fund"):
        g = [e for e in done if e.get(part) is not None]
        hi_ = [e for e in g if e[part] >= 65]
        if len(hi_) >= 3:
            beat = sum(1 for e in hi_ if e["r5"] > e["nr5"])
            L.append("%s score 65+: beat Nifty %d of %d times" % (
                {"tech": "Technical", "sent": "Sentiment", "fund": "Fundamentals"}[part], beat, len(hi_)))
    L += ["", "<i>About 50% is what a coin flip would give. Small samples swing a lot; "
          "judge after ~100 cards.</i>"]
    return "\n".join(L)

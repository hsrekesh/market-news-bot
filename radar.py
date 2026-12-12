#!/usr/bin/env python3
"""
Market Radar add-on (India) - runs next to your Market News Bot.

What it does, all by itself, every time GitHub runs it (about every 15 min):
  1. Dynamic watchlist  - each weekday morning it picks the Nifty 50 stocks with
                          the most news, the biggest moves and unusual volume.
  2. Setup scanner      - flags chart patterns (breakout, gap, volume spike,
                          oversold/overbought, 50-day average cross, near 52-week high).
  3. Backtest odds      - for each pattern, checks how often the same pattern on
                          that stock was followed by a rise over 5 trading days
                          in the past year. A simulation, not a prediction.
  4. Price alerts       - during market hours, alerts on sharp moves and on the
                          price levels you set in radar_config.json.
  5. Results Radar      - watches BSE for quarterly results filings, has Gemini
                          read the PDF and sends a plain-English scorecard.

Uses only Python's standard library (no installs). Never gives buy/sell calls.
"""
import base64
import datetime as dt
import html
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(HERE, "radar_config.json")
STATE_FILE = os.path.join(HERE, "radar_state.json")
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

LOG = []


def log(msg):
    line = "[%s] %s" % (dt.datetime.now(IST).strftime("%H:%M:%S"), msg)
    LOG.append(line)
    print(line, flush=True)


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            txt = f.read().strip()
            return json.loads(txt) if txt else default
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
def http_get(url, headers=None, timeout=25, retries=2):
    h = {"User-Agent": UA, "Accept": "*/*"}
    if headers:
        h.update(headers)
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            last = e
            code = getattr(e, "code", None)
            if code in (400, 401, 403, 404):
                break
            time.sleep(1.5 * (attempt + 1))
    raise last


def http_post_json(url, payload, timeout=90):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def esc(s):
    return html.escape(str(s if s is not None else ""), quote=False)


def tg_send(text, cfg=None):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        log("Telegram secrets missing - message not sent")
        return False
    chunks, buf = [], ""
    for para in text.split("\n"):
        if len(buf) + len(para) + 1 > 3800:
            chunks.append(buf)
            buf = ""
        buf += para + "\n"
    if buf.strip():
        chunks.append(buf)
    ok = True
    for c in chunks:
        for mode in ("HTML", None):
            payload = {"chat_id": chat, "text": c if mode else re.sub(r"<[^>]+>", "", c),
                       "disable_web_page_preview": True}
            if mode:
                payload["parse_mode"] = mode
            try:
                http_post_json("https://api.telegram.org/bot%s/sendMessage" % token,
                               payload, timeout=30)
                break
            except Exception as e:  # noqa: BLE001
                log("Telegram send problem (%s): %s" % (mode or "plain", e))
                if mode is None:
                    ok = False
        time.sleep(0.4)
    return ok


def link(url, label="open link"):
    if not url:
        return ""
    return '<a href="%s">%s</a>' % (html.escape(url, quote=True), esc(label))


# --------------------------------------------------------------------------- #
# Prices (Yahoo chart endpoint - free, unofficial, can lag)
# --------------------------------------------------------------------------- #
def yahoo_chart(symbol, rng="1y", interval="1d"):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/%s?range=%s&interval=%s"
           % (urllib.parse.quote(symbol), rng, interval))
    raw = json.loads(http_get(url).decode("utf-8"))
    res = (raw.get("chart") or {}).get("result") or []
    if not res:
        raise ValueError("no data for %s" % symbol)
    return res[0]


def bars_from_chart(chart):
    ts = chart.get("timestamp") or []
    q = ((chart.get("indicators") or {}).get("quote") or [{}])[0]
    out = []
    for i, t in enumerate(ts):
        try:
            o, h, l, c, v = (q["open"][i], q["high"][i], q["low"][i],
                             q["close"][i], q["volume"][i])
        except (KeyError, IndexError):
            continue
        if None in (o, h, l, c):
            continue
        out.append({"t": t, "o": float(o), "h": float(h), "l": float(l),
                    "c": float(c), "v": float(v or 0)})
    return out


# --------------------------------------------------------------------------- #
# Indicators and patterns
# --------------------------------------------------------------------------- #
def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains, losses = 0.0, 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


PATTERNS = {
    "breakout20": ("20-day breakout", "closed above its highest price of the last 20 days", +1),
    "breakdown20": ("20-day breakdown", "closed below its lowest price of the last 20 days", -1),
    "gap_up": ("Gap up", "opened at least 2% above the previous close", +1),
    "gap_down": ("Gap down", "opened at least 2% below the previous close", -1),
    "vol_spike": ("Volume spike", "traded at least twice its normal (20-day average) volume", 0),
    "oversold": ("Oversold (RSI under 30)", "has fallen fast; the RSI momentum gauge is below 30", 0),
    "overbought": ("Overbought (RSI over 70)", "has risen fast; the RSI momentum gauge is above 70", 0),
    "ma50_cross_up": ("Crossed above 50-day average", "moved back above its 50-day average price", +1),
    "ma50_cross_down": ("Fell below 50-day average", "dropped below its 50-day average price", -1),
    "near_52w_high": ("Near 52-week high", "is within 2% of its highest price of the past year", +1),
}


def patterns_at(bars, i):
    """Patterns true on bar index i, using only data up to i."""
    if i < 50:
        return []
    b = bars[i]
    prev = bars[i - 1]
    closes = [x["c"] for x in bars[: i + 1]]
    found = []
    hi20 = max(x["h"] for x in bars[i - 20:i])
    lo20 = min(x["l"] for x in bars[i - 20:i])
    if b["c"] > hi20:
        found.append("breakout20")
    if b["c"] < lo20:
        found.append("breakdown20")
    if prev["c"] > 0:
        gap = b["o"] / prev["c"] - 1
        if gap >= 0.02:
            found.append("gap_up")
        elif gap <= -0.02:
            found.append("gap_down")
    avgv = sum(x["v"] for x in bars[i - 20:i]) / 20
    if avgv > 0 and b["v"] >= 2 * avgv:
        found.append("vol_spike")
    r = rsi(closes[-120:])
    if r is not None:
        if r < 30:
            found.append("oversold")
        elif r > 70:
            found.append("overbought")
    ma_now = sum(closes[-50:]) / 50
    ma_prev = sum(closes[-51:-1]) / 50
    if prev["c"] <= ma_prev and b["c"] > ma_now:
        found.append("ma50_cross_up")
    elif prev["c"] >= ma_prev and b["c"] < ma_now:
        found.append("ma50_cross_down")
    look = bars[max(0, i - 250): i + 1]
    hi52 = max(x["h"] for x in look)
    if hi52 > 0 and b["c"] >= hi52 * 0.98 and "breakout20" not in found:
        found.append("near_52w_high")
    return found


def backtest(bars, pattern, horizon=5, min_samples=5):
    """How often pattern on this stock was followed by a rise after `horizon` bars."""
    rets = []
    last_hit = -99
    for i in range(50, len(bars) - horizon - 1):
        if i - last_hit < horizon:  # don't count overlapping signals twice
            continue
        if pattern in patterns_at(bars, i):
            last_hit = i
            rets.append(bars[i + horizon]["c"] / bars[i]["c"] - 1)
    if len(rets) < min_samples:
        return {"n": len(rets), "enough": False}
    ups = sum(1 for r in rets if r > 0)
    rets_sorted = sorted(rets)
    return {
        "n": len(rets), "enough": True,
        "up_pct": round(100 * ups / len(rets)),
        "avg_pct": round(100 * sum(rets) / len(rets), 2),
        "worst_pct": round(100 * rets_sorted[0], 2),
        "best_pct": round(100 * rets_sorted[-1], 2),
    }


# --------------------------------------------------------------------------- #
# News (Google News RSS)
# --------------------------------------------------------------------------- #
def google_news(query, max_items=8):
    url = ("https://news.google.com/rss/search?q=%s&hl=en-IN&gl=IN&ceid=IN:en"
           % urllib.parse.quote(query))
    root = ET.fromstring(http_get(url))
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src = it.find("source")
        items.append({"title": title, "link": (it.findtext("link") or "").strip(),
                      "source": src.text if src is not None else ""})
        if len(items) >= max_items:
            break
    return items


# --------------------------------------------------------------------------- #
# Gemini
# --------------------------------------------------------------------------- #
_MODELS = []


def gemini_models(cfg, key):
    """Ask Google which models this key can use; prefer cheap 'flash' ones."""
    if _MODELS:
        return _MODELS
    found = []
    try:
        raw = json.loads(http_get("https://generativelanguage.googleapis.com/v1beta/models"
                                  "?pageSize=200&key=%s" % key).decode("utf-8"))
        for m in raw.get("models", []):
            name = m.get("name", "").replace("models/", "")
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            if any(x in name for x in ("embedding", "image", "tts", "audio", "live", "vision", "aqa")):
                continue
            found.append(name)
    except Exception as e:  # noqa: BLE001
        log("model list failed: %s" % e)
    def rank(n):
        return (0 if "flash" in n and "lite" not in n else 1 if "flash" in n else 2,
                1 if ("preview" in n or "exp" in n) else 0, -len(n))
    found.sort(key=rank)
    pref = [m for m in cfg.get("gemini_models", []) if m in found]
    _MODELS[:] = pref + [m for m in found if m not in pref][:4]
    if not _MODELS:
        _MODELS[:] = cfg.get("gemini_models", ["gemini-flash-latest"])
    log("Gemini models to try: %s" % _MODELS)
    return _MODELS


def gemini(cfg, parts, want_json=True):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing")
    last = None
    for model in gemini_models(cfg, key):
        url = ("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
               % (model, key))
        body = {"contents": [{"parts": parts}],
                "generationConfig": {"temperature": 0.2}}
        if want_json:
            body["generationConfig"]["responseMimeType"] = "application/json"
        try:
            out = http_post_json(url, body, timeout=120)
            txt = out["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(txt) if want_json else txt
        except Exception as e:  # noqa: BLE001
            last = e
            log("Gemini %s failed: %s" % (model, e))
    raise RuntimeError("all Gemini models failed: %s" % last)


# --------------------------------------------------------------------------- #
# Feature 1+2+3: morning watchlist, scanner, backtest odds
# --------------------------------------------------------------------------- #
def pct(a, b):
    return (a / b - 1) * 100 if b else 0.0


def analyse_stock(stock):
    chart = yahoo_chart(stock["yahoo"], "1y", "1d")
    bars = bars_from_chart(chart)
    if len(bars) < 60:
        raise ValueError("too little history")
    last, prev = bars[-1], bars[-2]
    avgv = sum(x["v"] for x in bars[-21:-1]) / 20
    pats = patterns_at(bars, len(bars) - 1)
    return {
        "bars": bars,
        "close": last["c"],
        "chg_pct": pct(last["c"], prev["c"]),
        "chg_5d": pct(last["c"], bars[-6]["c"]),
        "vol_ratio": last["v"] / avgv if avgv else 0,
        "rsi": rsi([x["c"] for x in bars][-120:]),
        "patterns": pats,
        "bar_date": dt.datetime.fromtimestamp(last["t"], IST).strftime("%d %b"),
    }


def build_morning_report(cfg, state):
    uni = cfg["universe"]
    rows = []
    for s in uni:
        try:
            a = analyse_stock(s)
        except Exception as e:  # noqa: BLE001
            log("price failed %s: %s" % (s["yahoo"], e))
            continue
        try:
            news = google_news('"%s" share when:1d' % s["news_name"], 10)
        except Exception as e:  # noqa: BLE001
            log("news failed %s: %s" % (s["name"], e))
            news = []
        a["news"] = news
        a["stock"] = s
        # attention score: news + size of move + unusual volume
        a["score"] = (min(len(news), 10) / 10 * 4
                      + min(abs(a["chg_pct"]), 6) / 6 * 3
                      + min(a["vol_ratio"], 4) / 4 * 3
                      + (1 if a["patterns"] else 0))
        rows.append(a)
        time.sleep(cfg.get("polite_delay_sec", 0.4))
    if not rows:
        raise RuntimeError("no price data at all")

    mode_block = ""
    try:
        import regime as RG
        changed = RG.update(cfg, state, rows)
        if changed:
            tg_send(RG.change_alert(cfg, state, *changed), cfg)
        mode_block = RG.section(cfg, state)
    except Exception as e:  # noqa: BLE001
        log("market mode failed: %s" % e)

    rows.sort(key=lambda r: r["score"], reverse=True)
    n = cfg.get("watchlist_size", 15)
    always = set(cfg.get("always_watch", []))
    chosen = [r for r in rows if r["stock"]["yahoo"] in always]
    for r in rows:
        if len(chosen) >= n:
            break
        if r not in chosen:
            chosen.append(r)
    state["watchlist"] = [r["stock"]["yahoo"] for r in chosen]

    # setups with backtest odds
    setups = []
    for r in rows:
        for p in r["patterns"]:
            bt = backtest(r["bars"], p, cfg.get("backtest_horizon_days", 5))
            setups.append((r, p, bt))
    def setup_rank(x):
        r, p, bt = x
        return (r["stock"]["yahoo"] in state["watchlist"], r["score"])
    setups.sort(key=setup_rank, reverse=True)
    setups = setups[: cfg.get("max_setups", 8)]

    # plain-English AI overview of the top news names (optional)
    ai = None
    top_news = [(r["stock"]["name"], [n["title"] for n in r["news"][:4]])
                for r in chosen[:8] if r["news"]]
    if top_news:
        prompt = (
            "You explain Indian stock market news to a person with no finance background.\n"
            "Use ONLY the headlines below. Never invent numbers or facts. Never say buy, sell, "
            "hold, target price or recommend. If headlines are unclear, say so.\n"
            "Return JSON: {\"overview\": \"3-4 plain sentences on the common themes\", "
            "\"stocks\": {\"<company name>\": \"one plain sentence: why it is in the news\"}}\n\n"
            + json.dumps(top_news, ensure_ascii=False))
        try:
            ai = gemini(cfg, [{"text": prompt}])
        except Exception as e:  # noqa: BLE001
            log("AI overview skipped: %s" % e)

    # ---- render ----
    d = dt.datetime.now(IST).strftime("%a %d %b %Y")
    L = ["📡 <b>MARKET RADAR - %s</b>" % d,
         "<i>Prices are the last close (%s), from a free unofficial source.</i>" % esc(rows[0]["bar_date"]),
         ""]
    if mode_block:
        L += [mode_block, ""]
    if ai and ai.get("overview"):
        L += ["🗞 <b>WHAT'S DRIVING STOCKS</b>", esc(ai["overview"]), ""]
    L.append("👀 <b>TODAY'S WATCHLIST</b> (picked by the bot: most news, biggest moves, unusual volume)")
    for r in chosen:
        s = r["stock"]
        arrow = "▲" if r["chg_pct"] > 0 else ("▼" if r["chg_pct"] < 0 else "◆")
        line = "%s <b>%s</b> %.1f  %s%+.1f%% (5d %+.1f%%) | news %d | vol %.1fx" % (
            arrow, esc(s["name"]), r["close"], "", r["chg_pct"], r["chg_5d"],
            len(r["news"]), r["vol_ratio"])
        L.append(line)
        why = ((ai or {}).get("stocks") or {}).get(s["name"])
        if why:
            L.append("   ↳ " + esc(why))
        elif r["news"]:
            L.append("   ↳ " + esc(r["news"][0]["title"][:140]) + " " + link(r["news"][0]["link"]))
    L.append("")
    L.append("📐 <b>CHART SETUPS + BACKTEST ODDS</b>")
    if not setups:
        L.append("No clear chart patterns today.")
    for r, p, bt in setups:
        name, meaning, _ = PATTERNS[p]
        L.append("• <b>%s</b>: %s - it %s." % (esc(r["stock"]["name"]), esc(name), esc(meaning)))
        if bt["enough"]:
            L.append("   History (past year, this stock): seen %d times; %d%% of the time it was higher "
                     "%d trading days later, average %+.2f%% (range %+.1f%% to %+.1f%%)."
                     % (bt["n"], bt["up_pct"], cfg.get("backtest_horizon_days", 5),
                        bt["avg_pct"], bt["worst_pct"], bt["best_pct"]))
        else:
            L.append("   History: only %d past cases, too few to judge." % bt["n"])
    L += ["",
          "ℹ️ <i>Backtest odds describe the past on one stock and are not a prediction. "
          "This is information, not buy/sell advice. Check live prices in your broker app.</i>"]
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# Feature 4: price alerts during market hours
# --------------------------------------------------------------------------- #
def market_open(now):
    if now.weekday() >= 5:
        return False
    t = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= t <= 15 * 60 + 30


def run_price_alerts(cfg, state, now):
    today = now.strftime("%Y-%m-%d")
    sent = state.setdefault("alerts_sent", {})
    sent = {k: v for k, v in sent.items() if v == today}
    state["alerts_sent"] = sent
    levels = {k: v for k, v in cfg.get("price_levels", {}).items() if not k.startswith("_")}
    names = {s["yahoo"]: s["name"] for s in cfg["universe"]}
    syms = list(dict.fromkeys(state.get("watchlist", []) + list(levels.keys())))
    thr = cfg.get("sharp_move_pct", 3.0)
    out = []
    for sym in syms:
        try:
            ch = yahoo_chart(sym, "1d", "5m")
        except Exception as e:  # noqa: BLE001
            log("alert price failed %s: %s" % (sym, e))
            continue
        m = ch.get("meta", {})
        price = m.get("regularMarketPrice")
        prev = m.get("chartPreviousClose") or m.get("previousClose")
        mt = m.get("regularMarketTime") or 0
        if not price or not prev:
            continue
        if time.time() - mt > 45 * 60:  # stale -> holiday / no trading
            continue
        move = pct(price, prev)
        nm = names.get(sym, sym)
        if abs(move) >= thr:
            k = "%s|move|%s" % (sym, "up" if move > 0 else "down")
            if k not in sent:
                sent[k] = today
                out.append("%s <b>%s</b> is %s %.1f%% today (now %.2f, yesterday %.2f)." % (
                    "🚀" if move > 0 else "⚠️", esc(nm), "up" if move > 0 else "down",
                    abs(move), price, prev))
        lv = levels.get(sym, {})
        if lv.get("above") and price >= lv["above"]:
            k = "%s|above|%s" % (sym, lv["above"])
            if k not in sent:
                sent[k] = today
                out.append("🔔 <b>%s</b> crossed ABOVE your level %s (now %.2f)." % (esc(nm), lv["above"], price))
        if lv.get("below") and price <= lv["below"]:
            k = "%s|below|%s" % (sym, lv["below"])
            if k not in sent:
                sent[k] = today
                out.append("🔔 <b>%s</b> fell BELOW your level %s (now %.2f)." % (esc(nm), lv["below"], price))
        time.sleep(0.3)
    if out:
        tg_send("⏱ <b>PRICE ALERT</b> (%s IST)\n\n" % now.strftime("%H:%M") + "\n".join(out)
                + "\n\n<i>Free data, may lag by minutes. Not advice.</i>", cfg)
    return len(out)


# --------------------------------------------------------------------------- #
# Feature 5: Results Radar (BSE results filings -> Gemini reads PDF)
# --------------------------------------------------------------------------- #
BSE_HEADERS = {"Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com",
               "Accept": "application/json, text/plain, */*",
               "Accept-Language": "en-US,en;q=0.9", "Sec-Fetch-Site": "same-site",
               "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}


BSE_FEEDS = [
    "https://www.bseindia.com/Data/XML/FinancialResultsFeed.aspx",
    "https://www.bseindia.com/data/xml/announcements.xml",
    "https://beta.bseindia.com/data/xml/announcements.xml",
]
RESULT_WORDS = re.compile(r"(financial results?|results for the quarter|quarter ended|unaudited|audited)", re.I)


def find_pdf(url):
    """If a feed link is a BSE page, look inside it for the attached PDF."""
    if not url:
        return ""
    if url.lower().endswith(".pdf"):
        return url
    try:
        page = http_get(url, {"Referer": "https://www.bseindia.com/"}, timeout=25, retries=0).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""
    m = re.search(r"(https?://www\.bseindia\.com)?(/xml-data/corpfiling/Attach(?:Live|His)/[\w\-\.]+\.pdf)", page, re.I)
    return ("https://www.bseindia.com" + m.group(2)) if m else ""


def bse_results_rss(cfg):
    """Official BSE RSS feeds (same website the main bot already reads)."""
    codes = {s["bse"]: s for s in cfg["universe"] if s.get("bse")}
    names = [(s["bse"], re.sub(r"[^a-z]", "", s["news_name"].lower())[:10]) for s in cfg["universe"]]
    out, errors, worked = [], [], False
    for feed in cfg.get("bse_result_feeds", BSE_FEEDS):
        try:
            root = ET.fromstring(http_get(feed, {"Referer": "https://www.bseindia.com/"}, timeout=30, retries=1))
            worked = True
        except Exception as e:  # noqa: BLE001
            errors.append("%s: %s" % (feed.split("/")[-1], e))
            continue
        results_feed = "FinancialResults" in feed
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            desc = re.sub(r"<[^>]+>", " ", it.findtext("description") or "")
            lnk = (it.findtext("link") or "").strip()
            text = "%s %s %s" % (title, desc, lnk)
            if not results_feed and not RESULT_WORDS.search(text):
                continue
            code = ""
            for c in re.findall(r"\b(5\d{5})\b", text):
                if c in codes:
                    code = c
                    break
            if not code:
                flat = re.sub(r"[^a-z]", "", (title + desc).lower())
                for c, n in names:
                    if n and n in flat:
                        code = c
                        break
            out.append({"id": "rss:" + (it.findtext("guid") or lnk or title)[:200], "code": code,
                        "company": codes[code]["name"] if code in codes else title[:80],
                        "headline": (title + " - " + desc.strip())[:300], "pdf": "", "page": lnk,
                        "time": it.findtext("pubDate") or ""})
    if not worked:
        raise RuntimeError("; ".join(errors)[:300])
    seen, uniq = set(), []
    for o in out:
        if o["id"] not in seen:
            seen.add(o["id"])
            uniq.append(o)
    return uniq


def news_results(cfg):
    """Backup when BSE blocks GitHub: results headlines from Google News."""
    names = [s for s in cfg["universe"]]
    out = []
    for i in range(0, len(names), 8):
        grp = names[i:i + 8]
        q = "(%s) (results OR profit OR earnings) quarter when:1d" % " OR ".join(
            '"%s"' % s["news_name"] for s in grp)
        try:
            items = google_news(q, 20)
        except Exception as e:  # noqa: BLE001
            log("news results failed: %s" % e)
            continue
        for it in items:
            t = it["title"].lower()
            if not re.search(r"\b(q[1-4]|quarter|results?|net profit|earnings)\b", t):
                continue
            for s in grp:
                if s["news_name"].lower().split()[0] in t:
                    out.append({"id": "news:" + it["title"][:120], "code": s["bse"],
                                "company": s["name"], "headline": it["title"],
                                "pdf": "", "link": it["link"], "source": it["source"]})
                    break
        time.sleep(0.5)
    return out


def bse_results(day_from, day_to):
    url = ("https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w?pageno=1"
           "&strCat=Result&strPrevDate=%s&strScrip=&strSearch=P&strToDate=%s"
           "&strType=C&subcategory=-1" % (day_from.strftime("%Y%m%d"), day_to.strftime("%Y%m%d")))
    raw = json.loads(http_get(url, BSE_HEADERS).decode("utf-8"))
    rows = raw.get("Table") or []
    out = []
    for r in rows:
        att = r.get("ATTACHMENTNAME") or ""
        out.append({
            "id": str(r.get("NEWSID") or att or r.get("HEADLINE")),
            "code": str(r.get("SCRIP_CD") or ""),
            "company": r.get("SLONGNAME") or "",
            "headline": r.get("HEADLINE") or r.get("NEWSSUB") or "",
            "pdf": ("https://www.bseindia.com/xml-data/corpfiling/AttachLive/%s" % att) if att else "",
            "time": r.get("NEWS_DT") or r.get("DT_TM") or "",
        })
    return out


RESULT_PROMPT = """You read an Indian listed company's quarterly results filing (attached PDF).
Extract numbers EXACTLY as stated in the filing. Never estimate, never calculate, never invent.
If a number is not in the filing, use null. Prefer CONSOLIDATED figures; if only standalone exists, use it.
Amounts: give the unit the filing uses (e.g. "Rs crore", "Rs lakh", "Rs million").
Return JSON:
{
 "company": str, "period": "e.g. Q2 FY27 (quarter ended 30 Sep 2026)", "basis": "consolidated|standalone",
 "unit": str,
 "revenue": {"current": num|null, "prev_quarter": num|null, "year_ago": num|null},
 "operating_profit": {"current": num|null, "prev_quarter": num|null, "year_ago": num|null, "label": "EBITDA or the term the filing uses"},
 "net_profit": {"current": num|null, "prev_quarter": num|null, "year_ago": num|null},
 "eps": {"current": num|null, "year_ago": num|null},
 "notable": ["up to 4 short plain-English points stated in the filing, e.g. exceptional items, dividend, auditor remarks"],
 "red_flags": ["anything worrying stated in the filing: qualified audit opinion, big one-off loss, going-concern doubt; empty list if none"],
 "plain_summary": "3 sentences for a non-finance reader on what these results show. No buy/sell words."
}"""


def growth(cur, base):
    try:
        if cur is None or base in (None, 0):
            return None
        return (float(cur) / float(base) - 1) * 100 * (1 if float(base) > 0 else -1)
    except (TypeError, ValueError):
        return None


def fmt_g(g):
    return "n/a" if g is None else "%+.1f%%" % g


def render_result(item, r, cfg):
    unit = r.get("unit") or ""
    L = ["📊 <b>RESULTS RADAR - %s</b>" % esc(r.get("company") or item["company"]),
         "%s | %s" % (esc(r.get("period") or ""), esc(r.get("basis") or "")), ""]
    if r.get("plain_summary"):
        L += ["📰 <b>IN PLAIN WORDS</b>", esc(r["plain_summary"]), ""]
    L.append("🔢 <b>SCORECARD</b> (as stated in the filing, %s)" % esc(unit))
    def row(label, d):
        if not d or d.get("current") is None:
            return "%s: not found in filing" % label
        def cmp(base):
            try:
                c, b = float(d["current"]), float(base)
            except (TypeError, ValueError):
                return "n/a"
            if c < 0 <= b:
                return "turned to a loss"
            if b < 0 <= c:
                return "turned to a profit"
            if c < 0 and b < 0:
                return "loss %s" % ("smaller" if c > b else "bigger")
            return fmt_g(growth(c, b))
        return "%s: %s | vs last quarter %s | vs last year %s" % (
            label, d["current"], cmp(d.get("prev_quarter")), cmp(d.get("year_ago")))
    op = r.get("operating_profit") or {}
    L.append(row("Revenue", r.get("revenue")))
    L.append(row(op.get("label") or "Operating profit", op))
    L.append(row("Net profit", r.get("net_profit")))
    rev, npf = r.get("revenue") or {}, r.get("net_profit") or {}
    try:
        if rev.get("current") and npf.get("current") is not None:
            m_now = 100 * float(npf["current"]) / float(rev["current"])
            line = "Net margin: %.1f%%" % m_now
            if rev.get("year_ago") and npf.get("year_ago") is not None:
                line += " (a year ago %.1f%%)" % (100 * float(npf["year_ago"]) / float(rev["year_ago"]))
            L.append(line)
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    eps = r.get("eps") or {}
    if eps.get("current") is not None:
        L.append("EPS: %s (a year ago %s)" % (eps["current"], eps.get("year_ago")))
    if r.get("notable"):
        L += ["", "📌 <b>WORTH KNOWING</b>"] + ["• " + esc(x) for x in r["notable"][:4]]
    if r.get("red_flags"):
        L += ["", "🚩 <b>RED FLAGS</b>"] + ["• " + esc(x) for x in r["red_flags"][:4]]
    L += ["", "Growth % is calculated by the bot from the filing's numbers. The AI can misread a "
          "table, so check the filing before relying on any figure.",
          "Source: BSE filing " + link(item["pdf"], "open PDF")]
    return "\n".join(L)


def run_results_radar(cfg, state, now, sample_only=False):
    codes = {s["bse"]: s for s in cfg["universe"] if s.get("bse")}
    for c in cfg.get("results_extra_bse_codes", []):
        codes.setdefault(str(c), {"name": str(c)})
    seen = state.setdefault("results_seen", [])
    items = None
    try:
        items = bse_results_rss(cfg)
        state["results_source"] = "BSE official RSS feeds"
    except Exception as e:  # noqa: BLE001
        log("BSE RSS failed (%s)" % e)
    if items is None:
        try:
            items = bse_results(now - dt.timedelta(days=1), now)
            state["results_source"] = "BSE filings API"
        except Exception as e:  # noqa: BLE001
            log("BSE API blocked (%s) - using news backup" % e)
            state["results_source"] = "news backup (BSE blocked)"
            items = news_results(cfg)
    mine = [i for i in items if i["code"] in codes]
    if sample_only:  # first run: mark all seen, return newest for sample
        for i in items:
            if i["id"] not in seen:
                seen.append(i["id"])
        state["results_seen"] = seen[-3000:]
        return items[:1]
    new = [i for i in mine if i["id"] not in seen]
    done = 0
    for item in new[: cfg.get("max_results_per_run", 3)]:
        seen.append(item["id"])
        if item.get("link") and not item["pdf"]:
            tg_send("📊 <b>RESULTS NEWS - %s</b>\n%s\n<i>From %s (news, not the official filing). "
                    "The full scorecard needs the BSE filing, which GitHub can't reach right now.</i>\n%s"
                    % (esc(item["company"]), esc(item["headline"]), esc(item.get("source") or "news"),
                       link(item["link"])), cfg)
            done += 1
            continue
        if not item["pdf"] and item.get("page"):
            item["pdf"] = find_pdf(item["page"])
            if not item["pdf"]:
                tg_send("📊 <b>RESULTS FILED - %s</b>\n%s\n<i>Official BSE feed. The bot couldn't open "
                        "the PDF automatically, so no scorecard this time.</i>\n%s" % (
                            esc(item["company"]), esc(item["headline"][:250]), link(item["page"], "open on BSE")), cfg)
                done += 1
                continue
        try:
            if not item["pdf"]:
                raise ValueError("no PDF attached")
            pdf = http_get(item["pdf"], BSE_HEADERS, timeout=60)
            if len(pdf) > cfg.get("max_pdf_mb", 15) * 1024 * 1024:
                raise ValueError("PDF too large")
            r = gemini(cfg, [{"text": RESULT_PROMPT},
                             {"inline_data": {"mime_type": "application/pdf",
                                              "data": base64.b64encode(pdf).decode()}}])
            tg_send(render_result(item, r, cfg), cfg)
            hist = state.setdefault("results_history", {}).setdefault(item["code"], [])
            hist.append({"period": r.get("period"), "unit": r.get("unit"),
                         "net_profit": (r.get("net_profit") or {}).get("current"),
                         "revenue": (r.get("revenue") or {}).get("current"),
                         "eps": (r.get("eps") or {}).get("current")})
            del hist[:-12]
        except Exception as e:  # noqa: BLE001
            log("result read failed %s: %s" % (item["company"], e))
            tg_send("📊 <b>RESULTS FILED - %s</b>\n%s\nThe bot couldn't read the filing (%s). "
                    "Open it yourself: %s" % (esc(item["company"]), esc(item["headline"]),
                                              esc(type(e).__name__), link(item["pdf"], "open PDF")), cfg)
        done += 1
    state["results_seen"] = seen[-3000:]
    return done


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def due_daily(state, key, now, hhmm, weekdays_only=True):
    if weekdays_only and now.weekday() >= 5:
        return False
    h, m = map(int, hhmm.split(":"))
    if now.hour * 60 + now.minute < h * 60 + m:
        return False
    return state.get(key) != now.strftime("%Y-%m-%d")


def first_run(cfg, state, now):
    report = ["✅ <b>Market Radar add-on is LIVE</b>", ""]
    s0 = cfg["universe"][0]
    try:
        a = analyse_stock(s0)
        report.append("Prices (Yahoo): working - %s last close %.2f" % (esc(s0["name"]), a["close"]))
    except Exception as e:  # noqa: BLE001
        report.append("Prices (Yahoo): FAILING - %s" % esc(e))
    try:
        n = google_news('"%s" share when:1d' % s0["news_name"], 5)
        report.append("News (Google News): working - %d items" % len(n))
    except Exception as e:  # noqa: BLE001
        report.append("News (Google News): FAILING - %s" % esc(e))
    sample = []
    try:
        sample = run_results_radar(cfg, state, now, sample_only=True)
        report.append("Results Radar: working via %s - %d items in the last day" % (
            esc(state.get("results_source")), len(state["results_seen"])))
    except Exception as e:  # noqa: BLE001
        report.append("Results Radar (BSE): FAILING - %s" % esc(e))
    try:
        gemini(cfg, [{"text": 'Return JSON {"ok": true}'}])
        report.append("AI (Gemini): working - model %s" % esc(_MODELS[0] if _MODELS else "?"))
    except Exception as e:  # noqa: BLE001
        report.append("AI (Gemini): FAILING - %s" % esc(e))
    try:
        import reportcard as RC
        d = RC.indianapi_stock(cfg, state, cfg["universe"][0].get("indianapi_name") or cfg["universe"][0]["news_name"])
        m = RC.extract_metrics(d)
        report.append("IndianAPI.in: working - found %d of %d key figures for %s (%s)" % (
            len(m), len(RC.METRICS), esc(cfg["universe"][0]["name"]), esc(", ".join(sorted(m)) or "none")))
    except Exception as e:  # noqa: BLE001
        report.append("IndianAPI.in: FAILING - %s" % esc(e))
    report.append("Telegram: working (you are reading this)")
    report += ["", "Morning radar: weekdays after %s IST. Price alerts: market hours. "
               "Results: checked every %d min." % (cfg["morning_time_ist"], cfg["results_check_minutes"])]
    tg_send("\n".join(report), cfg)
    if sample and not sample[0].get("pdf") and sample[0].get("page"):
        sample[0]["pdf"] = find_pdf(sample[0]["page"])
    if sample and sample[0].get("pdf"):
        try:
            item = sample[0]
            pdf = http_get(item["pdf"], BSE_HEADERS, timeout=60)
            r = gemini(cfg, [{"text": RESULT_PROMPT},
                             {"inline_data": {"mime_type": "application/pdf",
                                              "data": base64.b64encode(pdf).decode()}}])
            tg_send("🧪 SAMPLE (latest BSE results filing, any company)\n\n" + render_result(item, r, cfg), cfg)
        except Exception as e:  # noqa: BLE001
            log("sample result failed: %s" % e)
    state["initialized"] = True


def main():
    now = dt.datetime.now(IST)
    try:
        cfg = load_json(CONFIG_FILE, None)
        if not cfg:
            raise ValueError("radar_config.json is empty")
    except Exception as e:  # noqa: BLE001
        tg_send("⚠️ Market Radar: radar_config.json isn't valid (%s). Undo your last edit with History in GitHub." % esc(e))
        sys.exit(1)
    if cfg.get("paused"):
        log("paused in config")
        return
    state = load_json(STATE_FILE, {})

    if not state.get("initialized") or os.environ.get("RADAR_FORCE_SELFTEST") == "1":
        first_run(cfg, state, now)
        save_json(STATE_FILE, state)
        return

    # 1) morning radar
    if due_daily(state, "last_morning", now, cfg["morning_time_ist"]):
        try:
            tg_send(build_morning_report(cfg, state), cfg)
            state["last_morning"] = now.strftime("%Y-%m-%d")
        except Exception as e:  # noqa: BLE001
            log("morning radar failed: %s" % e)
        save_json(STATE_FILE, state)
        import reportcard as RC
        try:
            RC.update_accuracy(cfg, state)
        except Exception as e:  # noqa: BLE001
            log("accuracy update failed: %s" % e)
        try:
            log("report cards sent: %d" % RC.run_report_cards(cfg, state))
        except Exception as e:  # noqa: BLE001
            log("report cards failed: %s" % e)
        save_json(STATE_FILE, state)

    # 1b) evening plan
    if due_daily(state, "last_evening", now, cfg.get("evening_time_ist", "21:30")):
        try:
            import planner as P
            tg_send(P.evening_plan(cfg, state), cfg)
            state["last_evening"] = now.strftime("%Y-%m-%d")
        except Exception as e:  # noqa: BLE001
            log("evening plan failed: %s" % e)
        save_json(STATE_FILE, state)

    # 2) price alerts
    if market_open(now) and state.get("watchlist"):
        try:
            n = run_price_alerts(cfg, state, now)
            log("price alerts sent: %d" % n)
        except Exception as e:  # noqa: BLE001
            log("price alerts failed: %s" % e)

    # 3) results radar
    last = state.get("last_results_check", 0)
    if time.time() - last >= cfg.get("results_check_minutes", 30) * 60 - 60:
        try:
            n = run_results_radar(cfg, state, now)
            state["results_fail"] = 0
            log("results analysed: %d" % n)
        except Exception as e:  # noqa: BLE001
            state["results_fail"] = state.get("results_fail", 0) + 1
            log("results radar failed: %s" % e)
            if state["results_fail"] == 12:
                tg_send("⚠️ Market Radar: BSE results feed has failed 12 times in a row (%s)." % esc(e))
        state["last_results_check"] = time.time()

    # 4) weekly heartbeat + accuracy report (Sunday)
    if now.weekday() == 6 and state.get("last_heartbeat") != now.strftime("%Y-%m-%d") and now.hour >= 10:
        try:
            import reportcard as RC
            RC.update_accuracy(cfg, state)
            import planner as P
            tg_send(RC.accuracy_report(state, cfg.get("accuracy_window_days", 28))
                    + "\n\n🎯 <b>PLANS</b>\n" + esc(P.plan_stats(state)), cfg)
            import regime as RG
            tune = RG.monthly_tune(cfg, state)
            if tune:
                tg_send(tune, cfg)
            u = state.get("indianapi_usage", {})
            tg_send("🔋 IndianAPI credits used this month: %s of budget %s" % (
                u.get("used", 0), cfg.get("indianapi_monthly_budget")), cfg)
        except Exception as e:  # noqa: BLE001
            log("accuracy report failed: %s" % e)
        tg_send("💓 Market Radar is alive. Watchlist: %d stocks. Results tracked: %d companies." % (
            len(state.get("watchlist", [])), len(state.get("results_history", {}))))
        state["last_heartbeat"] = now.strftime("%Y-%m-%d")

    save_json(STATE_FILE, state)


if __name__ == "__main__":
    main()

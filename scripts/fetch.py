#!/usr/bin/env python3
"""
KD's AI Trading Desk — data pipeline v2 (runner-safe sources).

US stocks : Nasdaq official API (no key) — per-symbol daily history.
            Outside market hours, if Nasdaq has not yet published the
            latest session (it lags hours after the close), Yahoo Finance
            chart API supplies that session instead; symbols missing from
            the primary source are filled from the other.
IN stocks : NSE official bhavcopy CSVs (no key) — full-market daily files.
US indices: Yahoo Finance chart API (^GSPC, ^DJI, ^IXIC), Stooq/Nasdaq
            fallbacks, last-known value as final fallback.
IN indices: NSE ind_close_all CSV (Nifty 50, Nifty Bank).

Runs a 6-agent desk over the results, and writes docs/data/market.json:
SCOUT (momentum+volume screen), NEWS (RSS headlines), SENTIMENT (headline
score), CHARTS (ATR entry/stop/target), SKEPTIC (risks), CHIEF (verdict).

Fail-safe: if zero symbols are fetched, the previous market.json is kept
untouched so the site never goes blank.
"""

import csv
import io
import json
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from datetime import datetime, timedelta, timezone

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
FROMDATE = (datetime.now(timezone.utc) - timedelta(days=100)).strftime("%Y-%m-%d")


def http_get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fnum(x):
    try:
        return float(str(x).replace("$", "").replace(",", "").strip() or 0)
    except Exception:
        return 0.0


# ---------------- indicators (unchanged math) ----------------
def rsi(closes, n=14):
    if len(closes) < n + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, n + 1):
        d = closes[-i] - closes[-i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag, al = sum(gains) / n, sum(losses) / n
    if al == 0:
        return 100.0
    return round(100 - 100 / (1 + ag / al), 1)


def atr(bars, n=14):
    if len(bars) < n + 1:
        return 0.0
    trs = []
    for i in range(1, n + 1):
        h, l, pc = bars[-i][2], bars[-i][3], bars[-i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return round(sum(trs) / n, 2)


def pct(a, b):
    return round((a - b) / b * 100, 2) if b else 0.0


def bias_label(trend, chg_pct, sentiment=None):
    """BULLISH/BEARISH/NEUTRAL from confluence of trend + momentum + headlines."""
    votes, why = 0, []
    if trend == "UPTREND":
        votes += 1
        why.append("uptrend")
    elif trend == "DOWNTREND":
        votes -= 1
        why.append("downtrend")
    if chg_pct >= 2:
        votes += 1
        why.append(f"up {chg_pct:+.1f}% today")
    elif chg_pct <= -2:
        votes -= 1
        why.append(f"down {chg_pct:+.1f}% today")
    if sentiment == "bullish":
        votes += 1
        why.append("bullish headlines")
    elif sentiment == "bearish":
        votes -= 1
        why.append("bearish headlines")
    label = "BULLISH" if votes >= 2 else "BEARISH" if votes <= -2 else "NEUTRAL"
    return label, why


# ---------------- US: Nasdaq API ----------------
def nasdaq_history(symbol, tries=2):
    """Daily bars (oldest->newest) as (date, o, h, l, c, v) tuples."""
    sym = symbol.replace("-", ".")  # BRK-B -> BRK.B
    url = (f"https://api.nasdaq.com/api/quote/{sym}/historical"
           f"?assetclass=stocks&fromdate={FROMDATE}&limit=9999")
    for a in range(tries):
        try:
            d = json.loads(http_get(url))
            rows = d["data"]["tradesTable"]["rows"]
            bars = []
            for r in rows:
                dt = datetime.strptime(r["date"], "%m/%d/%Y")
                bars.append((dt, fnum(r["open"]), fnum(r["high"]),
                             fnum(r["low"]), fnum(r["close"]), fnum(r["volume"])))
            bars.sort(key=lambda b: b[0])
            if len(bars) >= 25:
                return bars
        except Exception:
            time.sleep(1)
    return []


# ---------------- IN: NSE bhavcopy ----------------
def bhav_url(dt):
    return ("https://nsearchives.nseindia.com/products/content/"
            f"sec_bhavdata_full_{dt.strftime('%d%m%Y')}.csv")


def fetch_bhav(dt):
    try:
        raw = http_get(bhav_url(dt)).decode("utf-8", "ignore")
        out = {}
        for row in csv.DictReader(io.StringIO(raw), skipinitialspace=True):
            # EQ = regular equity, BE = trade-to-trade, RR = REITs.
            # Symbols move between EQ/BE (e.g. HFCL); REITs trade only in RR.
            series = row.get("SERIES", "").strip()
            if series not in ("EQ", "BE", "RR") or not row.get("SYMBOL"):
                continue
            sym = row["SYMBOL"].strip()
            if sym in out and series != "EQ":
                continue
            out[sym] = (dt, fnum(row["OPEN_PRICE"]), fnum(row["HIGH_PRICE"]),
                        fnum(row["LOW_PRICE"]), fnum(row["CLOSE_PRICE"]),
                        fnum(row["TTL_TRD_QNTY"]))
        return out if out else None
    except Exception:
        return None


def nse_history(tickers, max_days=60, budget=150):
    """{base_symbol: [bars oldest->newest]} + latest trading date.
    Parallel with a hard deadline so a blocked NSE can't stall the run."""
    today = datetime.now(timezone.utc).date()
    candidates = [today - timedelta(days=b) for b in range(100)
                  if (today - timedelta(days=b)).weekday() < 5]
    days = {}
    ex = ThreadPoolExecutor(max_workers=8)
    futs = {ex.submit(fetch_bhav, dt): dt for dt in candidates}
    done, not_done = futures_wait(futs, timeout=budget)
    for fut in done:
        try:
            bars = fut.result()
        except Exception:
            bars = None
        if bars:
            days[futs[fut]] = bars
    for fut in not_done:
        fut.cancel()
    ex.shutdown(wait=False)
    if len(days) > max_days:
        for dt in sorted(days)[:len(days) - max_days]:
            del days[dt]
    hist = {t: [] for t in tickers}
    for dt in sorted(days):
        for t in tickers:
            if t in days[dt]:
                hist[t].append(days[dt][t])
    latest = max(days) if days else None
    return hist, latest


# ---------------- indices ----------------
def idx_from_nasdaq(sym):
    url = (f"https://api.nasdaq.com/api/quote/{sym}/historical"
           f"?assetclass=index&fromdate={FROMDATE}&limit=9999")
    d = json.loads(http_get(url))
    rows = d["data"]["tradesTable"]["rows"]
    bars = sorted(
        ((datetime.strptime(r["date"], "%m/%d/%Y"), fnum(r["close"]))
         for r in rows), key=lambda b: b[0])
    if len(bars) < 2:
        raise ValueError("too few bars")
    return {"price": bars[-1][1], "chg_pct": pct(bars[-1][1], bars[-2][1])}


def idx_from_stooq(sym):
    url = f"https://stooq.com/q/d/l/?s={urllib.parse.quote(sym)}&i=d"
    lines = http_get(url).decode().strip().splitlines()
    rows = [l.split(",") for l in lines[1:] if l.strip()]
    if len(rows) < 2:
        raise ValueError("too few rows")
    return {"price": fnum(rows[-1][4]), "chg_pct": pct(fnum(rows[-1][4]), fnum(rows[-2][4]))}


# ---------------- Yahoo Finance (same-day session + indices) ----------------
def yahoo_bars(symbol, tries=3):
    """Daily bars (oldest->newest) as (date, o, h, l, c, v) tuples."""
    sym = urllib.parse.quote(symbol)
    for a in range(tries):
        host = "query1" if a % 2 == 0 else "query2"
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/{sym}"
               f"?range=6mo&interval=1d")
        try:
            d = json.loads(http_get(url))
            res = d["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            bars = []
            for i, t in enumerate(res["timestamp"]):
                c = q["close"][i]
                if c is None:
                    continue
                dt = datetime.fromtimestamp(t, timezone.utc)
                bars.append((dt, q["open"][i] or c, q["high"][i] or c,
                             q["low"][i] or c, c, q["volume"][i] or 0))
            bars.sort(key=lambda b: b[0])
            if len(bars) >= 25:
                return bars
        except Exception:
            time.sleep(2 * (2 ** a))
    return []


def idx_from_yahoo(sym):
    bars = yahoo_bars(sym)
    if len(bars) < 2:
        raise ValueError("too few bars")
    return {"price": round(bars[-1][4], 2),
            "chg_pct": pct(bars[-1][4], bars[-2][4])}


def idx_from_nse_csv():
    today = datetime.now(timezone.utc).date()
    for back in range(10):
        dt = today - timedelta(days=back)
        if dt.weekday() >= 5:
            continue
        url = ("https://nsearchives.nseindia.com/content/indices/"
               f"ind_close_all_{dt.strftime('%d%m%Y')}.csv")
        try:
            raw = http_get(url).decode("utf-8", "ignore")
            out = {}
            for row in csv.DictReader(io.StringIO(raw), skipinitialspace=True):
                name = (row.get("Index Name") or "").strip()
                if name in ("Nifty 50", "Nifty Bank"):
                    out[name] = {"price": fnum(row["Closing Index Value"]),
                                 "chg_pct": fnum(row["Change(%)"])}
            if len(out) == 2:
                return {"Nifty 50": out["Nifty 50"], "Bank Nifty": out["Nifty Bank"]}
        except Exception:
            continue
    raise ValueError("no NSE index file")


def fetch_indices(prev):
    idx = {}
    old_idx = prev.get("indices", {}) or {}
    # key migration: v1 (Yahoo) -> v2 keys, so fallback works across the switch
    for _new, _olds in (("spx", ["^GSPC"]), ("ndx", ["^IXIC"]),
                        ("dji", ["^DJI"]), ("nifty", ["^NSEI"]),
                        ("banknifty", ["^NSEBANK"])):
        for o in _olds:
            if o in old_idx and _new not in old_idx:
                old_idx[_new] = old_idx[o]

    def put(key, label, mkt, fns):
        """Try each (fn, args) source in order; last-known value is final fallback.
        If the primary (Yahoo) source fails but the previous payload is fresh
        (<26h), keep the previous index rather than an older-session fallback
        value — a refresh must never move an index backwards a session."""
        prev_age_h = None
        try:
            prev_dt = datetime.strptime(prev.get("generated_at_utc", ""),
                                        "%Y-%m-%d %H:%M UTC").replace(
                                            tzinfo=timezone.utc)
            prev_age_h = (datetime.now(timezone.utc) - prev_dt).total_seconds() / 3600
        except Exception:
            pass
        for i, (fn, args) in enumerate(fns):
            try:
                idx[key] = {"name": label, "market": mkt, **fn(*args)}
                return
            except Exception as e:
                print(f"  index {label} via {fn.__name__} failed ({e})")
                old = (prev.get("indices", {}) or {}).get(key)
                if i == 0 and old and prev_age_h is not None and prev_age_h < 26:
                    idx[key] = old
                    print(f"  index {label}: kept previous (fresh) over "
                          f"older-session fallback")
                    return
        old = (prev.get("indices", {}) or {}).get(key)
        if old:
            idx[key] = old
        print(f"  index {label}: kept previous" if old
              else f"  index {label}: no previous")

    put("spx", "S&P 500", "US", [(idx_from_yahoo, ("^GSPC",)),
                                 (idx_from_stooq, ("^spx",))])
    put("ndx", "Nasdaq", "US", [(idx_from_yahoo, ("^IXIC",)),
                                (idx_from_nasdaq, ("COMP",))])
    put("dji", "Dow Jones", "US", [(idx_from_yahoo, ("^DJI",)),
                                   (idx_from_stooq, ("^dji",))])
    try:
        nse = idx_from_nse_csv()
        idx["nifty"] = {"name": "Nifty 50", "market": "IN", **nse["Nifty 50"]}
        idx["banknifty"] = {"name": "Bank Nifty", "market": "IN", **nse["Bank Nifty"]}
    except Exception as e:
        for k, label in (("nifty", "Nifty 50"), ("banknifty", "Bank Nifty")):
            old = (prev.get("indices", {}) or {}).get(k)
            if old:
                idx[k] = old
        print(f"  NSE indices failed ({e}); kept previous")
    return idx


# ---------------- shared analysis ----------------
def analyze_bars(symbol, name, market, bars):
    closes = [b[4] for b in bars]
    vols = [b[5] for b in bars]
    price, prev = closes[-1], closes[-2]
    chg = pct(price, prev)
    avg_vol = sum(vols[-21:-1]) / 20 if len(vols) > 21 else (sum(vols) / len(vols) if vols else 1)
    vol_ratio = round((vols[-1] / avg_vol), 2) if avg_vol else 0
    r = rsi(closes)
    hi60 = max(closes[-60:]) if len(closes) >= 60 else max(closes)
    lo60 = min(closes[-60:]) if len(closes) >= 60 else min(closes)
    a = atr(bars)
    trend = ("UPTREND" if price > sum(closes[-20:]) / 20 > sum(closes[-50:]) / 50
             else "DOWNTREND" if price < sum(closes[-20:]) / 20 < sum(closes[-50:]) / 50
             else "RANGE")
    blab, bwhy = bias_label(trend, chg)
    return {
        "symbol": symbol, "name": name, "market": market,
        "price": round(price, 2), "chg_pct": chg,
        "vol_ratio": vol_ratio, "rsi_14": r, "trend": trend,
        "bias": blab, "bias_why": ", ".join(bwhy) if bwhy else "mixed signals",
        "high_60d": round(hi60, 2), "low_60d": round(lo60, 2),
        "atr_14": a, "spark": [round(c, 2) for c in closes[-30:]],
    }


def fetch_news(query, n=3):
    try:
        url = ("https://news.google.com/rss/search?q="
               + urllib.parse.quote(query + " stock") + "&hl=en-IN&gl=IN&ceid=IN:en")
        import xml.etree.ElementTree as ET
        xml = http_get(url, timeout=20).decode("utf-8", "ignore")
        return [it.find("title").text for it in ET.fromstring(xml).findall(".//item")[:n]
                if it.find("title") is not None]
    except Exception:
        return []


BULL = {"surge", "soar", "rally", "jump", "gain", "record", "upgrade", "beat",
        "bullish", "breakout", "high", "profit", "growth", "buy", "strong"}
BEAR = {"plunge", "tumble", "fall", "drop", "crash", "downgrade", "miss",
        "bearish", "warning", "loss", "fraud", "probe", "sell", "weak", "cut"}


def desk_card(s, news_items):
    """Flat schema — matches what docs/index.html card() renders."""
    txt = " ".join(news_items).lower()
    bull = sum(w in txt for w in BULL)
    bear = sum(w in txt for w in BEAR)
    label = "bullish" if bull > bear else "bearish" if bear > bull else "mixed"
    blab, bwhy = bias_label(s["trend"], s["chg_pct"], label)
    a = s["atr_14"] or s["price"] * 0.02
    bull_play = s["chg_pct"] > 0
    entry = round(s["price"], 2)
    stop = round(entry - 1.5 * a, 2) if bull_play else round(entry + 1.5 * a, 2)
    tgt1 = round(entry + 2.5 * a, 2) if bull_play else round(entry - 2.5 * a, 2)
    tgt2 = round(entry + 4.0 * a, 2) if bull_play else round(entry - 4.0 * a, 2)
    verdict = ("SETUP" if (s["vol_ratio"] >= 1.8 and abs(s["chg_pct"]) >= 3
                           and ((bull_play and s["rsi_14"] < 75)
                                or (not bull_play and s["rsi_14"] > 25)))
               else "WATCH" if s["vol_ratio"] >= 1.3 else "WAIT")
    return {
        "bias": {"label": blab,
                 "why": ", ".join(bwhy) if bwhy else "mixed signals"},
        "scout": (f"{s['chg_pct']:+.2f}% on {s['vol_ratio']}x relative volume, "
                  f"RSI {s['rsi_14']}, {s['trend']}."),
        "news": [{"title": t, "source": "Google News"} for t in news_items],
        "sentiment": {"label": label,
                      "note": f"{bull} bullish vs {bear} bearish headline signals."},
        "charts": {"levels": {"entry": entry, "stop": stop,
                              "target_1": tgt1, "target_2": tgt2}},
        "skeptic": (f"Momentum can reverse fast after a {abs(s['chg_pct']):.1f}% day; "
                    f"volume spike may be one-off; wider market can override the setup."),
        "chief": {"verdict": verdict,
                  "why": ("strong directional move with volume"
                          if verdict == "SETUP" else "not enough confirmation yet")},
    }


# ---------------- Tech & Chip predictions (rule-based, no news) ----------------
TECH_US = ["NVDA", "AVGO", "AMD", "INTC", "QCOM", "MU", "AMAT", "LRCX", "KLAC",
           "TXN", "ADI", "MRVL", "ON", "MPWR", "MSFT", "AAPL", "GOOGL", "META",
           "AMZN", "CRM", "ORCL", "ADBE", "NOW", "SNPS", "CDNS", "PLTR", "CSCO",
           "IBM", "ACN", "HPQ", "HPE", "DELL", "FTNT", "PANW", "CRWD", "APH", "GLW",
           "TER", "KEYS", "JBL", "FLEX", "TEL", "ANET", "MSI", "AKAM", "GEN",
           "SMCI", "APP"]
TECH_IN = ["TCS", "INFY", "HCLTECH", "WIPRO", "TECHM", "MPHASIS", "COFORGE",
           "PERSISTENT", "OFSS", "TATAELXSI", "KPITTECH", "CYIENT", "DIXON",
           "KAYNES", "CGPOWER", "AMBER", "SYRMA", "TATATECH", "INTELLECT", "NETWEB"]


def tech_note(group, s):
    """One-line rule-based read from trend + momentum + RSI + levels."""
    chg, rsi, trend = s["chg_pct"], s["rsi_14"], s["trend"]
    if group == "buy":
        if rsi >= 65:
            return "Uptrend + momentum aligned — strong, but hot; prefer dips"
        return "Uptrend + momentum aligned — strength favors upside"
    if group == "up":
        if chg >= 5:
            return "Sharp move on volume — momentum strong"
        if trend == "UPTREND":
            return "Uptrend intact — follow-through likely"
        return "Bouncing — trend not yet confirmed"
    if group == "down":
        if chg <= -5:
            return "Sharp selloff — selling pressure heavy"
        if trend == "DOWNTREND":
            return "Downtrend intact — avoid fresh longs"
        return "Weak day — trend mixed"
    if s["price"] >= s["high_60d"] * 0.98:
        return "Sitting near 60-day high — breakout watch"
    if s["vol_ratio"] >= 1.5:
        return "Unusual volume — something brewing"
    return "Flat but firm — on watch"


def build_tech(ok):
    """Per-market Tech & Chip groups: buy / going up / going down / watch."""
    tech = {}
    for mkt, tlist in (("US", TECH_US), ("IN", TECH_IN)):
        tsyms = [s for s in ok if s["market"] == mkt
                 and s["symbol"].replace(".NS", "") in tlist]
        up = sorted([s for s in tsyms if s["bias"] == "BULLISH"],
                    key=lambda s: s["chg_pct"], reverse=True)
        down = sorted([s for s in tsyms if s["bias"] == "BEARISH"],
                      key=lambda s: s["chg_pct"])
        buy = [s for s in up if s["trend"] == "UPTREND" and 30 <= s["rsi_14"] <= 72]
        watch = sorted([s for s in tsyms if s["bias"] == "NEUTRAL"
                        and (s["chg_pct"] >= 1 or s["vol_ratio"] >= 1.5
                             or s["price"] >= s["high_60d"] * 0.98)],
                       key=lambda s: s["chg_pct"], reverse=True)

        def row(s, group):
            return {"symbol": s["symbol"], "name": s["name"],
                    "price": s["price"], "chg_pct": s["chg_pct"],
                    "vol_ratio": s["vol_ratio"], "rsi_14": s["rsi_14"],
                    "trend": s["trend"], "bias": s["bias"],
                    "note": tech_note(group, s)}

        tech[mkt] = {"buy": [row(s, "buy") for s in buy],
                     "up": [row(s, "up") for s in up],
                     "down": [row(s, "down") for s in down],
                     "watch": [row(s, "watch") for s in watch]}
    return tech


def market_status(now):
    h = now.hour + now.minute / 60
    us_open = now.weekday() < 5 and 13.5 <= h < 20      # 9:30-16:00 ET
    ist_h = (h + 5.5) % 24
    in_open = now.weekday() < 5 and 3.75 <= ist_h < 9.5  # 9:15-15:30 IST
    return {"us_open": us_open, "india_open": in_open}


def load_tickers():
    with open("docs/data/tickers.json") as f:
        t = json.load(f)
    return ([(e["symbol"], e["name"]) for e in t["US"]],
            [(e["symbol"], e["name"]) for e in t["IN"]])


def et_now():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        return datetime.now(timezone.utc) - timedelta(hours=5)


def us_source():
    """(source, yahoo_session_date, nasdaq_session_date).
    Yahoo is primary at all hours: its daily bar carries the live
    intraday price during the session and the final close after it,
    while Nasdaq's API publishes hours late and can hang (Dec 17, 2026:
    a run stuck 57+ min in the Nasdaq fetch froze the whole site).
    Nasdaq is only the fallback when Yahoo's canary fails outright."""
    yb = yahoo_bars("NVDA")
    if yb:
        return "yahoo", yb[-1][0].date().isoformat(), None
    nb = nasdaq_history("NVDA")
    nasdaq_date = nb[-1][0].date().isoformat() if nb else None
    print("  Yahoo canary failed; US via Nasdaq fallback", flush=True)
    return "nasdaq", None, nasdaq_date


def main():
    t0 = time.time()
    prev = {}
    try:
        prev = json.load(open("docs/data/market.json"))
    except Exception:
        pass

    US_T, IN_T = load_tickers()
    print(f"universe: {len(US_T)} US + {len(IN_T)} IN", flush=True)

    # ---- US via Yahoo (live intraday + close), Nasdaq fallback ----
    src, yahoo_date, nasdaq_date = us_source()
    session_date = yahoo_date if src == "yahoo" else nasdaq_date
    primary = yahoo_bars if src == "yahoo" else nasdaq_history
    secondary = nasdaq_history if src == "yahoo" else yahoo_bars
    print(f"US source: {src}, session {session_date}", flush=True)

    def fetch_us(fetch_fn, tickers, budget=360):
        """Parallel fetch with a hard total deadline: symbols not done
        within budget seconds come back as errors for secondary fill,
        so a hanging source can never stall the run (Dec 17, 2026)."""
        def one(sn):
            sym, name = sn
            bars = fetch_fn(sym)
            return analyze_bars(sym, name, "US", bars) if bars else {"error": sym}
        workers = 4 if fetch_fn is yahoo_bars else 8
        ex = ThreadPoolExecutor(max_workers=workers)
        futs = {ex.submit(one, sn): sn for sn in tickers}
        done, not_done = futures_wait(futs, timeout=budget)
        results = []
        for fut in done:
            try:
                results.append(fut.result())
            except Exception:
                results.append({"error": futs[fut][0]})
        for fut in not_done:
            results.append({"error": futs[fut][0]})
            fut.cancel()
        ex.shutdown(wait=False)
        if not_done:
            print(f"  fetch deadline: {len(not_done)} symbols timed out "
                  f"after {budget}s", flush=True)
        return results

    us_res = fetch_us(primary, US_T)
    got = [r for r in us_res if "error" not in r]
    if src == "yahoo" and len(got) < 450:
        print(f"  Yahoo yielded only {len(got)}; refetching US via Nasdaq",
              flush=True)
        us_res = fetch_us(nasdaq_history, US_T)
        got = [r for r in us_res if "error" not in r]
        secondary = yahoo_bars
        if nasdaq_date is None:
            nb = nasdaq_history("NVDA")
            nasdaq_date = nb[-1][0].date().isoformat() if nb else None
        session_date = nasdaq_date
    missing_syms = {r["error"] for r in us_res if "error" in r}
    missing = [sn for sn in US_T if sn[0] in missing_syms]
    if missing:
        fill = fetch_us(secondary, missing, budget=180)
        filled = [r for r in fill if "error" not in r]
        if filled:
            print(f"  filled {len(filled)} missing US symbols from "
                  f"secondary source: {[r['symbol'] for r in filled]}",
                  flush=True)
        got += filled
    print(f"US: {len(got)}/{len(US_T)} symbols", flush=True)

    # ---- IN via NSE bhavcopy ----
    in_tickers = [s.replace(".NS", "") for s, _ in IN_T]
    in_name = {s.replace(".NS", ""): n for s, n in IN_T}
    print("fetching NSE bhavcopy history...", flush=True)
    in_hist, in_latest = nse_history(in_tickers)
    print(f"  NSE: {len(in_hist)} tickers, latest file {in_latest}", flush=True)

    symbols = list(got)
    for t in in_tickers:
        bars = in_hist.get(t, [])
        if len(bars) >= 25:
            symbols.append(analyze_bars(t + ".NS", in_name[t], "IN", bars))

    ok = [s for s in symbols if "error" not in s]
    print(f"fetched: {len(ok)} symbols in {time.time()-t0:.0f}s", flush=True)

    # Degrade per-market, never regress or freeze (Dec 17, 2026: sources
    # blocked intermittently in GitHub Actions and locally). A market
    # with incomplete coverage — or a US session older than live — is
    # carried from the previous payload; the other market still
    # refreshes. Only if both markets fail do we fall back to an
    # index-only refresh of the previous payload.
    us_n = sum(1 for s in ok if s["market"] == "US")
    in_n = len(ok) - us_n
    prev_session = prev.get("us_session_date")
    regress = bool(session_date and prev_session
                   and session_date < prev_session)
    if prev and (us_n < 480 or in_n < 480 or regress):
        prev_us = [s for s in prev.get("symbols", []) if s["market"] == "US"]
        prev_in = [s for s in prev.get("symbols", []) if s["market"] == "IN"]
        us_ok = us_n >= 480 and not regress
        in_ok = in_n >= 480
        print(f"degraded run (US {us_n} ok={us_ok}, IN {in_n} ok={in_ok}, "
              f"session {session_date} vs live {prev_session})", flush=True)
        if not us_ok and not in_ok:
            now = datetime.now(timezone.utc)
            prev["generated_at_utc"] = now.strftime("%Y-%m-%d %H:%M UTC")
            prev["market_status"] = market_status(now)
            prev["indices"] = fetch_indices(prev)
            with open("docs/data/market.json", "w") as f:
                json.dump(prev, f)
            print("wrote index-only refresh of previous market.json",
                  flush=True)
            return
        merged = ([s for s in ok if s["market"] == "US"] if us_ok else prev_us)
        merged += ([s for s in ok if s["market"] == "IN"] if in_ok else prev_in)
        ok = merged
        if not us_ok:
            session_date = prev_session
        print(f"merged payload: {len(ok)} symbols "
              f"({'fresh' if us_ok else 'carried'} US, "
              f"{'fresh' if in_ok else 'carried'} IN)", flush=True)
    if not ok:
        print("no symbols fetched and no previous payload; nothing to write")
        return

    us = [s for s in ok if s["market"] == "US"]
    ins = [s for s in ok if s["market"] == "IN"]
    most_bought = sorted([s for s in ok if s["chg_pct"] >= 3 and s["vol_ratio"] >= 1.5],
                         key=lambda s: (s["chg_pct"], s["vol_ratio"]), reverse=True)[:8]
    most_sold = sorted([s for s in ok if s["chg_pct"] <= -2.5 and s["vol_ratio"] >= 1.5],
                       key=lambda s: (s["chg_pct"], -s["vol_ratio"]))[:8]
    breakouts = sorted([s for s in ok if s["price"] >= s["high_60d"] * 0.985
                        and s["chg_pct"] >= 2 and s["vol_ratio"] >= 1.3],
                       key=lambda s: s["vol_ratio"], reverse=True)[:8]
    weak = sorted([s for s in ok if (s["price"] <= s["low_60d"] * 1.015
                                    or s["chg_pct"] <= -2) and s["vol_ratio"] >= 1.2],
                  key=lambda s: s["chg_pct"])[:8]

    # ---- 6-agent desk on the shortlist ----
    desk_syms = []
    for s in most_bought + most_sold + breakouts + weak:
        if s["symbol"] not in desk_syms:
            desk_syms.append(s["symbol"])
    by_sym = {s["symbol"]: s for s in ok}
    desk = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        news_map = dict(zip(desk_syms,
                            ex.map(lambda sym: fetch_news(by_sym[sym]["name"]),
                                   desk_syms)))
    for sym in desk_syms:
        desk[sym] = desk_card(by_sym[sym], news_map.get(sym, []))

    def pick(s):
        d = desk.get(s["symbol"], {})
        return {"symbol": s["symbol"], "name": s["name"], "market": s["market"],
                "price": s["price"], "chg_pct": s["chg_pct"],
                "vol_ratio": s["vol_ratio"], "rsi_14": s["rsi_14"],
                "trend": s["trend"], "desk": d}

    now = datetime.now(timezone.utc)
    tech = build_tech(ok)
    payload = {
        "generated_at_utc": now.strftime("%Y-%m-%d %H:%M UTC"),
        "us_session_date": session_date or prev.get("us_session_date"),
        "market_status": market_status(now),
        "indices": fetch_indices(prev),
        "symbols": ok,
        "screen": {
            "most_bought": [pick(s) for s in most_bought],
            "most_sold": [pick(s) for s in most_sold],
            "breakouts": [pick(s) for s in breakouts],
            "weak": [pick(s) for s in weak],
        },
        "tech": tech,
        "disclaimer": ("Educational screener only — not financial advice. "
                       "US prices via Yahoo Finance: live intraday values "
                       "during the session, final closes after it."),
    }
    with open("docs/data/market.json", "w") as f:
        json.dump(payload, f)
    print(f"wrote docs/data/market.json: {len(ok)} symbols, "
          f"{len(most_bought)} bought, {len(most_sold)} sold, "
          f"{len(breakouts)} breakouts, {len(weak)} weak, {len(desk)} desk cards, "
          f"{len(payload['indices'])} indices, "
          f"tech US {len(tech['US']['buy'])} buy/{len(tech['US']['up'])} up/"
          f"{len(tech['US']['down'])} down/{len(tech['US']['watch'])} watch, "
          f"tech IN {len(tech['IN']['buy'])} buy/{len(tech['IN']['up'])} up/"
          f"{len(tech['IN']['down'])} down/{len(tech['IN']['watch'])} watch, "
          f"total {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()

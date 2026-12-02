#!/usr/bin/env python3
"""
Forkball Signals: CAPITOL TRADES tracker (runs every 4 hours, free).

Pulls the newest US House + Senate stock-trade disclosures from Financial
Modeling Prep, works out which ones are new since the last run, writes them to
the dashboard (docs/capitol.json), and posts clean Discord alerts for the ones
worth a ping:
  - any stock you own or watch (config.yaml positions/watchlist + your Buffett
    Grades watchlist), whatever the size
  - any stock trade at or above the dollar floor (capitol.alert_min_amount)
  - anything by a spotlight politician
It also flags "repeat bets": the same politician buying (or selling) the same
ticker more than once inside a rolling window.

Data note: the STOCK Act gives members up to 45 days to disclose, so this tracks
what was newly *disclosed*, not real-time trading.

FMP free plan: page 0 only, limit <= 25 per chamber (HTTP 402 otherwise), so
each run sees the 25 newest filings per chamber and the dashboard keeps its own
rolling history.
"""

import os
import re
import sys
import json
import datetime as dt
from zoneinfo import ZoneInfo
from pathlib import Path
from collections import defaultdict

import requests

import scan  # reuse load_config, watchlist_entries, fetch_quote

ROOT = Path(__file__).parent
OUT_PATH = ROOT / "docs" / "capitol.json"
SEEN_PATH = ROOT / "docs" / "capitol_seen.json"
ET = ZoneInfo("America/New_York")

FMP_BASE = "https://financialmodelingprep.com/stable"
FMP_KEY = os.environ.get("FMP_API_KEY", "")
FEEDS = {"House": f"{FMP_BASE}/house-latest", "Senate": f"{FMP_BASE}/senate-latest"}
PAGE_SIZE = 25

CAPITOL_WEBHOOK = os.environ.get("CAPITOL_WEBHOOK") or os.environ.get("DISCORD_WEBHOOK", "")
DASHBOARD_URL = "https://waluigisforkball.github.io/forkball-signals/"
BUFFETT_WATCHLIST_URL = ("https://raw.githubusercontent.com/waluigisforkball/"
                         "buffett-grades/main/engine/watchlist.json")

PATTERN_WINDOW_DAYS = 60   # rolling window for repeat-bet detection
PATTERN_MIN_TRADES = 2     # same-direction trades on one ticker = a pattern
MAX_DISCORD_TRADES = 20    # per run; the rest are summarized with a dashboard link

GREEN, RED, GOLD, GREY = 0x30D158, 0xFF453A, 0xFFB000, 0x8E8E93


# ---------- parsing ----------

def parse_date(s):
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return dt.datetime.strptime(str(s)[:10], fmt).date()
        except (ValueError, TypeError):
            continue
    return None


def clean_name(raw: str) -> str:
    """'Paul, Rand (Senator)' -> 'Rand Paul'; 'Hon. David Taylor' -> 'David Taylor'."""
    n = re.sub(r"\s*\((Senator|Representative|Rep\.?|Sen\.?)\)\s*", " ", raw or "", flags=re.I)
    n = re.sub(r"^(Hon\.?|Honorable|Sen\.?|Senator|Rep\.?)\s+", "", n.strip(), flags=re.I)
    if "," in n:
        last, first = n.split(",", 1)
        n = f"{first.strip()} {last.strip()}"
    return re.sub(r"\s+", " ", n).strip()


def g(d: dict, *keys, default=""):
    for k in keys:
        if d.get(k) not in (None, "", "--"):
            return d[k]
    return default


def parse_amount_floor(amount_str) -> int:
    nums = [int(x) for x in re.findall(r"\d+", str(amount_str or "").replace(",", ""))]
    return min(nums) if nums else 0


def normalize(raw: dict) -> dict:
    name = g(raw, "office", "representative", "senator", "name")
    if not name:
        name = f"{g(raw, 'firstName')} {g(raw, 'lastName')}".strip()
    ticker = str(g(raw, "symbol", "ticker")).upper()
    tdate = parse_date(g(raw, "transactionDate", "transaction_date"))
    fdate = parse_date(g(raw, "disclosureDate", "disclosure_date"))
    amount = g(raw, "amount")
    return {
        "politician": clean_name(name),
        "chamber": raw.get("_chamber", ""),
        "ticker": ticker if ticker and ticker != "--" else "",
        "type": str(g(raw, "type")).upper(),
        "amount": amount,
        "amount_floor": parse_amount_floor(amount),
        "trade_date": tdate.isoformat() if tdate else "",
        "filing_date": fdate.isoformat() if fdate else "",
        "asset": g(raw, "assetDescription", default=""),
        "asset_type": g(raw, "assetType", default=""),
        "owner": g(raw, "owner", default=""),
        "link": g(raw, "link", default=""),
    }


def direction(t: dict):
    ty = t.get("type", "")
    if "PURCHASE" in ty or "BUY" in ty:
        return "BUY"
    if "SALE" in ty or "SELL" in ty:
        return "SELL"
    return None


def is_stock(t: dict) -> bool:
    """Has a ticker and isn't a bond, fund or other non-stock holding."""
    at = (t.get("asset_type") or "").lower()
    return bool(t.get("ticker")) and not any(x in at for x in ("bond", "fund", "municipal", "treasury"))


def trade_id(t: dict) -> str:
    return f"{t['politician']}:{t['ticker']}:{t['trade_date']}:{t['type']}:{t['amount_floor']}"


def pattern_id(p: dict) -> str:
    return f"pattern:{p['politician']}:{p['ticker']}:{p['direction']}:{p['trade_count']}"


def lag_days(t: dict):
    a, b = parse_date(t.get("trade_date")), parse_date(t.get("filing_date"))
    return (b - a).days if a and b else None


# ---------- inputs ----------

def fetch_feed(url: str, chamber: str) -> list[dict]:
    if not FMP_KEY:
        print(f"  FMP_API_KEY not set; cannot fetch {chamber}.", file=sys.stderr)
        return []
    try:
        r = requests.get(url, timeout=30, params={"page": 0, "limit": PAGE_SIZE, "apikey": FMP_KEY},
                         headers={"User-Agent": "forkball-signals"})
    except Exception as e:
        print(f"  {chamber} fetch failed: {e}", file=sys.stderr)
        return []
    try:
        data = r.json()
    except ValueError:
        print(f"  {chamber} FMP returned HTTP {r.status_code}, not JSON: {r.text[:300]!r}", file=sys.stderr)
        return []
    if not isinstance(data, list):
        print(f"  {chamber} unexpected FMP response: {str(data)[:300]}", file=sys.stderr)
        return []
    for it in data:
        it["_chamber"] = chamber
    return data


def my_tickers(config: dict) -> dict:
    """Ticker -> why it's yours: 'Position', 'Watchlist' or 'Buffett watchlist'."""
    mine = {}
    try:
        for t in requests.get(BUFFETT_WATCHLIST_URL, timeout=15).json().get("watchlist", {}):
            mine[t.upper()] = "Buffett watchlist"
    except Exception as e:
        print(f"  couldn't load Buffett watchlist: {e}", file=sys.stderr)
    for e in scan.watchlist_entries(config):
        mine[e["ticker"].upper()] = "Watchlist"
    for p in config.get("positions", []):
        if p.get("ticker"):
            mine[p["ticker"].upper()] = "Position"
    return mine


def load_seen() -> dict:
    if not SEEN_PATH.exists():
        return {}
    try:
        s = json.loads(SEEN_PATH.read_text())
    except Exception:
        return {}

    # Older ids used raw names like "Paul, Rand (Senator)"; map them to clean names
    # so nothing already alerted gets sent again.
    def fix(i, prefix=""):
        name, _, rest = i[len(prefix):].partition(":")
        return prefix + clean_name(name) + ":" + rest
    s["ids"] = [fix(i) for i in s.get("ids", [])]
    s["patterns_alerted"] = [fix(i, "pattern:") for i in s.get("patterns_alerted", [])]
    return s


# ---------- patterns ----------

def detect_patterns(all_trades: list[dict], today: dt.date) -> list[dict]:
    cutoff = today - dt.timedelta(days=PATTERN_WINDOW_DAYS)
    groups = defaultdict(list)
    for t in all_trades:
        d, dirn = parse_date(t.get("trade_date")), direction(t)
        if dirn and t.get("ticker") and d and d >= cutoff:
            groups[(t["politician"], t["ticker"], dirn)].append(t)
    out = []
    for (pol, tk, dirn), ts in groups.items():
        if len(ts) < PATTERN_MIN_TRADES:
            continue
        ts.sort(key=lambda x: x["trade_date"])
        out.append({
            "politician": pol, "chamber": ts[-1].get("chamber", ""), "ticker": tk, "direction": dirn,
            "trade_count": len(ts), "first_trade": ts[0]["trade_date"], "last_trade": ts[-1]["trade_date"],
            "span_days": (parse_date(ts[-1]["trade_date"]) - parse_date(ts[0]["trade_date"])).days,
            "total_amount_floor": sum(x["amount_floor"] for x in ts),
            "amounts": [x["amount"] for x in ts],
        })
    out.sort(key=lambda p: (p["trade_count"], p["last_trade"]), reverse=True)
    return out


# ---------- Discord ----------

def nice_date(s):
    d = parse_date(s)
    return f"{d.strftime('%b')} {d.day}" if d else "?"


def trade_embed(t: dict) -> dict:
    dirn = direction(t)
    icon = "🟢" if dirn == "BUY" else "🔴" if dirn == "SELL" else "⚪"
    label = dirn or (t["type"].title() or "Trade")
    name = t["ticker"] or (t["asset"][:40] or "Asset")
    who = f"**{t['politician']}** · {t['chamber']}"
    if t.get("owner") and t["owner"].lower() not in ("self", ""):
        who += f" · {t['owner']}"
    lines = [who]
    amt = (t["amount"] or "").replace(" - ", "–")
    px = f" · now ${t['price']:,.2f}" if t.get("price") else ""
    lines.append(f"{amt}{px}")
    lag = lag_days(t)
    lines.append(f"Traded {nice_date(t['trade_date'])} · disclosed {nice_date(t['filing_date'])}"
                 + (f" ({lag} days later)" if lag is not None else ""))
    if t.get("mine"):
        lines.append(f"⭐ **On your list** ({t['mine']})")
    asset = re.sub(r"\s*\(\d+\)$", "", t.get("asset") or "")
    e = {
        "title": (f"{icon} {label} {name}" + (f" · {asset[:60]}" if asset and t["ticker"] else ""))[:250],
        "description": "\n".join(lines),
        "color": GREEN if dirn == "BUY" else RED if dirn == "SELL" else GREY,
    }
    if str(t.get("link", "")).startswith("http"):
        e["url"] = t["link"]
    return e


def pattern_embed(p: dict) -> dict:
    icon = "🟢" if p["direction"] == "BUY" else "🔴"
    span = f"over {p['span_days']} days" if p["span_days"] else "on the same day"
    verb = "buys" if p["direction"] == "BUY" else "sells"
    desc = (f"{icon} {p['trade_count']} {verb} {span} "
            f"({nice_date(p['first_trade'])} → {nice_date(p['last_trade'])})\n"
            f"Amounts: {' · '.join(a.replace(' - ', '–') for a in p['amounts'])}")
    if p.get("mine"):
        desc += f"\n⭐ **On your list** ({p['mine']})"
    return {
        "title": f"🔁 Repeat bet: {p['politician']} {verb} {p['ticker']} ×{p['trade_count']}"[:250],
        "description": desc,
        "color": GOLD,
        "url": DASHBOARD_URL,
    }


def post(payload: dict):
    try:
        r = requests.post(CAPITOL_WEBHOOK, json=payload, timeout=15)
        if r.status_code >= 300:
            print(f"  discord HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr)
    except Exception as e:
        print(f"  discord post failed: {e}", file=sys.stderr)


def post_discord(trades: list[dict], patterns: list[dict]):
    if not CAPITOL_WEBHOOK or not (trades or patterns):
        return
    trades = sorted(trades, key=lambda t: (not t.get("mine"), -t["amount_floor"]))
    shown, extra = trades[:MAX_DISCORD_TRADES], len(trades) - MAX_DISCORD_TRADES
    mine_n = sum(1 for t in trades if t.get("mine")) + sum(1 for p in patterns if p.get("mine"))
    parts = []
    if trades:
        parts.append(f"{len(trades)} new trade{'s' if len(trades) != 1 else ''}")
    if patterns:
        parts.append(f"{len(patterns)} repeat bet{'s' if len(patterns) != 1 else ''}")
    header = f"🏛️ **Capitol trades:** {', '.join(parts)}" + (f" · ⭐ {mine_n} on your list" if mine_n else "")
    embeds = [pattern_embed(p) for p in patterns] + [trade_embed(t) for t in shown]
    for i in range(0, len(embeds), 10):  # Discord allows 10 embeds per message
        payload = {"username": "Forkball Capitol", "embeds": embeds[i:i + 10]}
        if i == 0:
            payload["content"] = header
        post(payload)
    if extra > 0:
        post({"username": "Forkball Capitol",
              "content": f"…and {extra} more on the dashboard: <{DASHBOARD_URL}>"})


# ---------- main ----------

def main():
    config = scan.load_config()
    cap = config.get("capitol", {})
    now_et = dt.datetime.now(ET)
    today = now_et.date()
    mine = my_tickers(config)

    raw = []
    for chamber, url in FEEDS.items():
        if cap.get(f"track_{chamber.lower()}", True):
            raw += fetch_feed(url, chamber)
    print(f"Fetched {len(raw)} raw disclosures")
    if not raw:
        print("  no data (feed down or FMP_API_KEY missing); leaving state untouched.")
        return

    fresh = [t for t in (normalize(r) for r in raw) if t["politician"]]

    # FMP only returns the newest 25 per chamber, so keep a rolling history.
    keep_days = max(cap.get("lookback_days", 14), PATTERN_WINDOW_DAYS)
    cutoff = today - dt.timedelta(days=keep_days)
    history = {}
    if OUT_PATH.exists():
        try:
            for t in json.loads(OUT_PATH.read_text()).get("trades", []):
                t["politician"] = clean_name(t.get("politician", ""))
                history[trade_id(t)] = t
        except Exception:
            pass
    for t in fresh:
        history[trade_id(t)] = t
    trades = [t for t in history.values()
              if (parse_date(t.get("filing_date")) or parse_date(t.get("trade_date")) or today) >= cutoff]
    for t in trades:
        t["is_stock"] = is_stock(t)
        t["mine"] = mine.get(t["ticker"], "") if t["ticker"] else ""
        t["lag_days"] = lag_days(t)
        t.pop("sector", None)
    by_id = {trade_id(t): t for t in trades}

    seen = load_seen()
    seen_ids = set(seen.get("ids", []))
    patterns_alerted = set(seen.get("patterns_alerted", []))
    first_run = not SEEN_PATH.exists()
    new = [] if first_run else [by_id.get(trade_id(t), t) for t in fresh if trade_id(t) not in seen_ids]
    print(f"  {len(fresh)} fetched, {len(new)} new" + (" (FIRST RUN: seeding, no alerts)" if first_run else ""))

    floor = cap.get("alert_min_amount", 50000)
    spotlight = [s.lower() for s in cap.get("spotlight_politicians", [])]

    def alertworthy(t):
        if any(s in t["politician"].lower() for s in spotlight):
            return True
        if not t.get("is_stock"):
            return False
        return bool(t.get("mine")) or t["amount_floor"] >= floor

    to_alert = [t for t in new if alertworthy(t)]
    print(f"  {len(to_alert)} worth a ping (your list, ${floor:,}+, or spotlight)")
    for t in to_alert:
        if t["ticker"]:
            q = scan.fetch_quote(t["ticker"])
            t["price"] = q["price"] if q else None

    patterns = detect_patterns(trades, today)
    for p in patterns:
        p["mine"] = mine.get(p["ticker"], "")
    new_patterns = [] if first_run else [p for p in patterns if pattern_id(p) not in patterns_alerted]
    print(f"  {len(patterns)} repeat bet(s), {len(new_patterns)} new")

    if os.environ.get("TEST_ALERT") == "true":
        # Manual "send a test alert" run: re-post a sample so the format can be checked.
        sample = sorted([t for t in trades if t.get("is_stock")], key=lambda t: (not t.get("mine"), t.get("filing_date") or ""))[:2]
        post_discord(sample, patterns[:1])
    else:
        post_discord(to_alert, new_patterns)

    trades.sort(key=lambda t: (t.get("filing_date") or "", t.get("trade_date") or ""), reverse=True)
    OUT_PATH.write_text(json.dumps({
        "generated_at": now_et.isoformat(),
        "alert_floor": floor,
        "spotlight": cap.get("spotlight_politicians", []),
        "my_tickers": mine,
        "patterns": patterns,
        "trades": trades[:600],
    }, indent=2, default=str))

    SEEN_PATH.write_text(json.dumps({
        "ids": list(seen_ids | {trade_id(t) for t in trades})[-5000:],
        "patterns_alerted": list(patterns_alerted | {pattern_id(p) for p in new_patterns})[-500:],
    }, indent=2))
    print(f"  wrote dashboard ({len(trades)} trades, {len(patterns)} repeat bets) + seen state")


if __name__ == "__main__":
    main()

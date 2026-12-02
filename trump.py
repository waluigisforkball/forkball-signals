#!/usr/bin/env python3
"""
Forkball Signals: WHITE HOUSE tracker (President Trump's OGE Form 278-T filings).

The President reports trades to the Office of Government Ethics (OGE), not to
Congress, as scanned PDFs that can run to hundreds of pages. This job:
  1. checks OGE's public disclosures API for new 278 filings by Donald J. Trump
  2. downloads each new PDF and reads it (text layer if present, otherwise OCR)
  3. picks out lines that mention companies on your list (trump_names.yaml)
  4. updates docs/trump.json for the dashboard and posts a Discord card

Scans are messy, so matches are best-effort; every alert links the original PDF.

Usage:
  python trump.py --check   # just report whether there's a new filing (for the workflow)
  python trump.py           # process new filings
"""

import os
import re
import sys
import json
import shutil
import tempfile
import subprocess
import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

ROOT = Path(__file__).parent
OUT_PATH = ROOT / "docs" / "trump.json"
SEEN_PATH = ROOT / "docs" / "trump_seen.json"
NAMES_PATH = ROOT / "trump_names.yaml"
ET = ZoneInfo("America/New_York")

API = "https://extapps2.oge.gov/201/Presiden.nsf/API.xsp/v3/rest"
BASE = "https://extapps2.oge.gov/201/Presiden.nsf/"
FILER = "Trump, Donald J"
WEBHOOK = os.environ.get("CAPITOL_WEBHOOK") or os.environ.get("DISCORD_WEBHOOK", "")
DASHBOARD_URL = "https://waluigisforkball.github.io/forkball-signals/"
UA = {"User-Agent": "forkball-signals (personal disclosure tracker)"}
KEEP_FILINGS = 12
MAX_NEW_PER_RUN = 3  # OCR is slow; catch up over several runs if many land at once


# ---------- finding filings ----------

def list_filings() -> list[dict]:
    r = requests.get(API, params={"start": 0, "length": 100, "search[value]": "Trump"}, headers=UA, timeout=60)
    r.raise_for_status()
    payload = r.json()
    rows = payload.get("data", []) if isinstance(payload, dict) else []
    out = []
    for rec in rows:
        if isinstance(rec, list):  # some DataTables APIs return arrays instead of objects
            rec = dict(zip(["type", "name", "agency", "title", "level", "docDate", "amended"], rec))
        name = re.sub(r"<[^>]+>", "", str(rec.get("name", ""))).strip()
        if not name.lower().startswith("trump, donald"):
            continue
        typ = str(rec.get("type", ""))
        m = re.search(r"""href\s*=\s*["']([^"']+)["']""", typ)
        if not m or "$FILE" not in m.group(1):
            continue  # "Request this Document" rows have no public PDF
        label = re.sub(r"<[^>]+>", "", typ).strip()
        if "278 Transaction" not in label and "Annual" not in label:
            continue
        url = m.group(1)
        if url.startswith("/"):
            url = "https://extapps2.oge.gov" + url
        elif not url.startswith("http"):
            url = BASE + url
        doc_id = re.search(r"/([0-9A-F]{32})/", url)
        out.append({
            "id": doc_id.group(1) if doc_id else url,
            "kind": "Annual report" if "Annual" in label else "Periodic transaction report",
            "label": label,
            "posted": (rec.get("docDate") or "")[:10],
            "url": url.replace(" ", "%20"),
        })
    out.sort(key=lambda f: f["posted"], reverse=True)
    if not out:
        print(f"  API returned {len(rows)} rows (recordsFiltered={payload.get('recordsFiltered') if isinstance(payload, dict) else '?'}); "
              f"sample: {str(rows[:2])[:600]}", file=sys.stderr)
    return out


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


# ---------- reading a PDF ----------

def pdf_text(url: str) -> tuple[str, int]:
    tmp = Path(tempfile.mkdtemp())
    try:
        pdf = tmp / "f.pdf"
        with requests.get(url, headers=UA, timeout=180, stream=True) as r:
            r.raise_for_status()
            with open(pdf, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
        info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True).stdout
        pages = int(re.search(r"Pages:\s+(\d+)", info).group(1)) if "Pages:" in info else 0
        text = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True).stdout
        if len(re.findall(r"[A-Za-z]{3,}", text)) > max(200, pages * 40):
            return text, pages  # has a usable text layer
        print(f"  no text layer; running OCR on {pages} pages…")
        subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", str(pdf), str(tmp / "p")], check=True)
        chunks = []
        for img in sorted(tmp.glob("p-*.png")):
            res = subprocess.run(["tesseract", str(img), "-", "--psm", "6"], capture_output=True, text=True)
            chunks.append(res.stdout)
            img.unlink()
        return "\n".join(chunks), pages
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------- matching your companies ----------

def squash(s: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", s.upper()).strip()


DIR_BUY = re.compile(r"\b[PLIO1l|]?\s?[UOC][RI]?[CGE]?HA[SC5][EO0]\b|PURCH|URCHAS", re.I)
DIR_SELL = re.compile(r"\bSA[L1I][EO0]\b|\bSALE", re.I)
DATE = re.compile(r"(\d{1,2})\s?[/1lI]\s?(\d{1,2})\s?[/1lI]\s?(20\d\d)")
DATE_TOKEN = re.compile(r"\b([0-9/lI|]{3,7}?)[/1lI|]?(20\d\d)\b")


def read_date(text: str, posted: str) -> str:
    """OCR often turns '/' into '1' ('9/10/2026' -> '911012026'). Try every way of
    splitting the digits and keep a date that falls in the 6 months before posting."""
    try:
        end = dt.date.fromisoformat(posted[:10])
    except ValueError:
        end = dt.date.today()
    start = end - dt.timedelta(days=185)
    for m in DATE_TOKEN.finditer(text):
        body = re.sub(r"[lI|]", "1", m.group(1)).rstrip("/")
        year = int(m.group(2))
        for parts in _splits(body):
            mo, dy = parts
            try:
                d = dt.date(year, mo, dy)
            except ValueError:
                continue
            if start <= d <= end:
                return f"{mo}/{dy}/{year}"
    return ""


def _splits(body: str):
    """Yield (month, day) readings of strings like '9/10', '9110', '91101', '12/3'."""
    seps = "/1"
    for i in range(1, 3):  # month is 1-2 digits
        mo = body[:i]
        rest = body[i:]
        if not mo.isdigit():
            continue
        for skip in (1, 0):  # separator present (often read as '1') or lost
            if skip and (not rest or rest[0] not in seps):
                continue
            r2 = rest[skip:].rstrip("/")
            for j in (2, 1):
                dy, tail = r2[:j], r2[j:]
                if dy.isdigit() and (tail == "" or tail in seps):
                    yield int(mo), int(dy)
NUM = r"(\d{1,3}(?:[,. ]\d{3})+|\d{4,})"
AMOUNT = re.compile(r"[\$S5s]\s?" + NUM + r"[^\d$\n]{1,6}[\$S5s]?\s?" + NUM)


def clean_amount(m) -> str:
    def num(x):
        d = re.sub(r"\D", "", x)
        return int(d) if d else None
    lo, hi = num(m.group(1)), num(m.group(2))
    if not lo or not hi:
        return ""
    short = lambda v: f"${v/1e6:g}M" if v >= 1e6 else f"${round(v/1e3):g}K"
    return f"{short(lo)}–{short(hi)}"


def find_matches(text: str, names: dict, posted: str = "") -> list[dict]:
    terms = [(tk, squash(n)) for tk, ns in names.items() for n in (ns if isinstance(ns, list) else [ns])]
    lines = [ln for ln in text.splitlines() if ln.strip()]
    found = []
    for i, ln in enumerate(lines):
        sq = " " + squash(ln) + " "
        for tk, term in terms:
            if f" {term} " not in sq:
                continue
            nxt = lines[i + 1] if i + 1 < len(lines) else ""

            def pick(rx):  # prefer this line; scans sometimes wrap onto the next
                return rx.search(ln) or rx.search(nxt)
            direction = ("SELL" if DIR_SELL.search(ln) else "BUY" if DIR_BUY.search(ln)
                         else "SELL" if DIR_SELL.search(nxt) else "BUY" if DIR_BUY.search(nxt) else "")
            am = pick(AMOUNT)
            date = read_date(ln, posted) or read_date(nxt, posted)
            found.append({
                "ticker": tk,
                "direction": direction,
                "date": date,
                "amount": clean_amount(am) if am else "",
                "line": re.sub(r"\s+", " ", ln).strip()[:160],
            })
            break
    return found


def count_transactions(text: str) -> int:
    return sum(1 for ln in text.splitlines() if DIR_BUY.search(ln) or DIR_SELL.search(ln))


def summarize(matches: list[dict]) -> list[dict]:
    by = {}
    for m in matches:
        s = by.setdefault(m["ticker"], {"ticker": m["ticker"], "buys": 0, "sells": 0, "other": 0, "amounts": []})
        key = {"BUY": "buys", "SELL": "sells"}.get(m["direction"], "other")
        s[key] += 1
        if m["amount"] and m["amount"] not in s["amounts"]:
            s["amounts"].append(m["amount"])
    return sorted(by.values(), key=lambda s: -(s["buys"] + s["sells"] + s["other"]))


# ---------- Discord ----------

def post_discord(f: dict):
    if not WEBHOOK:
        return
    lines = [f"Posted by OGE {f['posted']} · {f['pages']} pages · about {f['transactions']:,} transaction lines"]
    if f["summary"]:
        lines.append("\n⭐ **Your stocks in this filing:**")
        for s in f["summary"][:12]:
            parts = []
            if s["buys"]:
                parts.append(f"🟢 {s['buys']} buy{'s' if s['buys'] > 1 else ''}")
            if s["sells"]:
                parts.append(f"🔴 {s['sells']} sell{'s' if s['sells'] > 1 else ''}")
            if s["other"]:
                parts.append(f"{s['other']} unclear")
            amt = f" ({', '.join(s['amounts'][:3])})" if s["amounts"] else ""
            lines.append(f"**{s['ticker']}**: {' · '.join(parts)}{amt}")
    else:
        lines.append("\nNone of your stocks showed up in the readable text.")
    lines.append("\n_Read from a scanned PDF, so double-check the filing._")
    payload = {
        "username": "Forkball White House",
        "content": "🇺🇸 **New Trump disclosure**",
        "embeds": [{
            "title": f"Donald J. Trump · {f['kind']}",
            "url": f["url"],
            "description": "\n".join(lines)[:4000],
            "color": 0x0A84FF,
        }],
    }
    try:
        r = requests.post(WEBHOOK, json=payload, timeout=15)
        if r.status_code >= 300:
            print(f"  discord HTTP {r.status_code}: {r.text[:200]}", file=sys.stderr)
    except Exception as e:
        print(f"  discord post failed: {e}", file=sys.stderr)


# ---------- main ----------

def main():
    check_only = "--check" in sys.argv
    try:
        filings = list_filings()
    except Exception as e:
        print(f"OGE API failed: {e}", file=sys.stderr)
        filings = []
    seen = set(load_json(SEEN_PATH, {}).get("ids", []))
    first_run = not SEEN_PATH.exists()
    new = [f for f in filings if f["id"] not in seen]
    reprocess = os.environ.get("REPROCESS_LATEST") == "true"
    if first_run or reprocess:
        new = filings[:1]  # seed or re-read only the latest filing
    print(f"OGE: {len(filings)} Trump filings, {len(new)} to process" + (" (first run)" if first_run else ""))

    if check_only:
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a") as fh:
                fh.write(f"new={'true' if new else 'false'}\n")
        return
    if not filings:
        return

    names = yaml.safe_load(NAMES_PATH.read_text()) if NAMES_PATH.exists() else {}
    data = load_json(OUT_PATH, {"filings": []})
    for f in sorted(new[:MAX_NEW_PER_RUN], key=lambda f: f["posted"]):
        print(f"  reading {f['posted']} {f['url']}")
        try:
            text, pages = pdf_text(f["url"])
        except Exception as e:
            print(f"  couldn't read filing: {e}", file=sys.stderr)
            continue
        matches = find_matches(text, names, f["posted"])
        f.update({"pages": pages, "transactions": count_transactions(text),
                  "matches": matches[:200], "summary": summarize(matches)})
        print(f"  {pages} pages, ~{f['transactions']} transaction lines, {len(matches)} lines on your list")
        data["filings"] = [x for x in data["filings"] if x["id"] != f["id"]] + [f]
        seen.add(f["id"])
        if not reprocess:
            post_discord(f)
    if first_run:
        seen |= {f["id"] for f in filings}  # don't alert on the backlog

    data["filings"] = sorted(data["filings"], key=lambda x: x["posted"], reverse=True)[:KEEP_FILINGS]
    data["generated_at"] = dt.datetime.now(ET).isoformat()
    data["all_filings"] = [{k: f[k] for k in ("posted", "kind", "url")} for f in filings[:30]]
    OUT_PATH.write_text(json.dumps(data, indent=2))
    SEEN_PATH.write_text(json.dumps({"ids": sorted(seen)}, indent=2))
    print("  wrote docs/trump.json")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Scrape CME and ICE product lists (Metals, Agriculture, Energy) into SQLite.

Sources:
  CME: https://www.cmegroup.com/trading/products/  (Product Slate JSON API behind the page)
  ICE: https://www.ice.com/products/Futures-Options (server-rendered category pages)

Output: SQLite DB with tables cme_products, ice_products and view products.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
CME_API = "https://www.cmegroup.com/CmeWS/mvc/ProductSlate/V2/List"
JINA_PREFIX = "https://r.jina.ai/"
CME_GROUPS = {"Metals": 8, "Agriculture": 2, "Energy": 7}
ICE_CATEGORIES = ["Metals", "Agriculture", "Energy"]

CME_EXCHANGES = {
    "CME": "Chicago Mercantile Exchange",
    "CBOT": "Chicago Board of Trade",
    "NYMEX": "New York Mercantile Exchange",
    "COMEX": "Commodity Exchange (COMEX)",
}
ICE_EXCHANGES = {
    "IFEU": "ICE Futures Europe",
    "IFUS": "ICE Futures U.S.",
    "IFED": "ICE Futures U.S. Energy Division",
    "IFAD": "ICE Futures Abu Dhabi",
    "IFSG": "ICE Futures Singapore",
    "IFLX": "ICE Futures Europe",
    "ENDX": "ICE Endex",
    "NDEX": "ICE Endex",
    "NDXS": "ICE Endex Spot",
}


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


def _cme_fetch(session: requests.Session, params: dict, via_jina: bool) -> requests.Response:
    if via_jina:
        url = JINA_PREFIX + CME_API + "?" + "&".join(f"{k}={v}" for k, v in params.items())
        return session.get(
            url,
            headers={"x-return-format": "html", "Accept": "text/html"},
            timeout=120,
        )
    return session.get(CME_API, params=params, timeout=90)


def _cme_json(resp: requests.Response) -> dict:
    text = resp.text
    if text.lstrip().startswith("{"):
        return resp.json()
    m = re.search(r"<pre[^>]*>(.*?)</pre>", text, re.S)
    if not m:
        raise RuntimeError(f"CME: unexpected response: {text[:200]}")
    return json.loads(html.unescape(m.group(1)))


def scrape_cme(
    session: requests.Session, page_size: int = 1000, via_jina: bool = False
) -> list[dict]:
    rows: list[dict] = []
    for category, group_id in CME_GROUPS.items():
        page = 1
        while True:
            params = {
                "sortAsc": "true",
                "pageNumber": page,
                "pageSize": page_size,
                "sortField": "activationDate",
                "group": group_id,
            }
            if not via_jina:
                r = _cme_fetch(session, params, False)
                if r.status_code in (401, 403):
                    log("CME direct access blocked, switching to r.jina.ai reader")
                    via_jina = True
                    r = _cme_fetch(session, params, True)
            else:
                r = _cme_fetch(session, params, True)
            if r.status_code != 200:
                raise RuntimeError(
                    f"CME API {r.status_code} for group={group_id} page={page}: {r.text[:200]}"
                )
            data = _cme_json(r)
            products = data.get("products", [])
            props = data.get("props", {})
            for p in products:
                globex = (p.get("globex") or "").strip()
                clearing = (p.get("clearing") or "").strip()
                ticker = globex if globex and globex != "-" else clearing
                rows.append(
                    {
                        "category": category,
                        "exchange": (p.get("exch") or "").strip(),
                        "ticker": ticker,
                        "clearing_code": clearing,
                        "globex_code": globex,
                        "description": (p.get("name") or "").strip(),
                        "product_group": (p.get("subGroup") or "").strip(),
                        "product_type": (p.get("cleared") or "").strip(),
                        "cme_group": (p.get("group") or "").strip(),
                        "url": (
                            "https://www.cmegroup.com" + p["url"]
                            if p.get("url")
                            else ""
                        ),
                        "source": "CME",
                    }
                )
            total_pages = int(props.get("pageTotal") or 1)
            log(f"CME {category}: page {page}/{total_pages}, {len(products)} rows")
            if page >= total_pages or not products:
                break
            page += 1
            time.sleep(2 if via_jina else 0.4)
        time.sleep(2 if via_jina else 0.5)
    return rows


def scrape_ice(session: requests.Session) -> list[dict]:
    rows: list[dict] = []
    for category in ICE_CATEGORIES:
        page = 1
        max_page = 1
        while page <= max_page:
            url = f"https://www.ice.com/products/Futures-Options/{category}"
            if page > 1:
                url += f"?pageNumber={page}"
            r = session.get(url, timeout=60)
            for attempt in range(5):
                if r.status_code != 429:
                    break
                wait = min(int(r.headers.get("Retry-After") or 15), 30)
                log(f"ICE 429 on {url}, waiting {wait}s (attempt {attempt + 1}/5)")
                time.sleep(wait)
                r = session.get(url, timeout=60)
            if r.status_code != 200:
                raise RuntimeError(f"ICE {r.status_code} for {url}: {r.text[:200]}")
            body = r.text
            pages = [int(x) for x in re.findall(r"pageNumber=(\d+)", body)]
            if pages:
                max_page = max(max_page, max(pages))
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", body, re.S):
                tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
                if len(tds) < 5:
                    continue
                m = re.search(r'href="(/products/\d+/[^"]+)"', tds[2])
                if not m:
                    continue
                desc = strip_tags(tds[2])
                ticker = strip_tags(tds[0])
                product_url = "https://www.ice.com" + m.group(1)
                if not ticker:
                    # ICE spread products have no exchange ticker; use the clearing alias.
                    try:
                        detail = session.get(product_url, timeout=30).text
                        alias = re.search(
                            r'"clearingCode":\{[^}]*"clearedAlias":"([^"]+)"', detail
                        )
                        if alias:
                            ticker = alias.group(1).strip()
                    except requests.RequestException:
                        pass
                rows.append(
                    {
                        "category": category,
                        "exchange": strip_tags(tds[4]),
                        "ticker": ticker,
                        "description": desc,
                        "product_group": strip_tags(tds[3]),
                        "product_type": (
                            "Option" if "option" in desc.lower() else "Future"
                        ),
                        "url": product_url,
                        "source": "ICE",
                    }
                )
            log(f"ICE {category}: page {page}/{max_page}")
            page += 1
            # ICE throttles bursty pagination (~30 req/min); pace requests.
            time.sleep(15 if page % 10 == 1 else 2.0)
    return rows


SCHEMA = """
DROP VIEW IF EXISTS products;
DROP TABLE IF EXISTS cme_products;
DROP TABLE IF EXISTS ice_products;

CREATE TABLE cme_products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    exchange TEXT,
    exchange_name TEXT,
    ticker TEXT NOT NULL,
    clearing_code TEXT,
    globex_code TEXT,
    description TEXT NOT NULL,
    product_group TEXT,
    product_type TEXT,
    cme_group TEXT,
    url TEXT,
    source TEXT NOT NULL DEFAULT 'CME',
    scraped_at TEXT NOT NULL
);

CREATE TABLE ice_products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    exchange TEXT,
    exchange_name TEXT,
    ticker TEXT NOT NULL,
    description TEXT NOT NULL,
    product_group TEXT,
    product_type TEXT,
    url TEXT,
    source TEXT NOT NULL DEFAULT 'ICE',
    scraped_at TEXT NOT NULL
);

CREATE VIEW products AS
SELECT category, source, exchange, exchange_name, ticker, description,
       product_group, product_type, url, scraped_at
FROM cme_products
UNION ALL
SELECT category, source, exchange, exchange_name, ticker, description,
       product_group, product_type, url, scraped_at
FROM ice_products;
"""


def build_db(db_path: Path, cme_rows: list[dict], ice_rows: list[dict]) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    con = sqlite3.connect(db_path)
    try:
        con.executescript(SCHEMA)
        cme_seen = set()
        for r in cme_rows:
            key = (r["exchange"], r["ticker"], r["description"])
            if key in cme_seen:
                continue
            cme_seen.add(key)
            con.execute(
                """INSERT INTO cme_products
                (category, exchange, exchange_name, ticker, clearing_code, globex_code,
                 description, product_group, product_type, cme_group, url, source, scraped_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    r["category"],
                    r["exchange"],
                    r.get("exchange_name")
                    or CME_EXCHANGES.get(r["exchange"], r["exchange"]),
                    r["ticker"],
                    r["clearing_code"],
                    r["globex_code"],
                    r["description"],
                    r["product_group"],
                    r["product_type"],
                    r["cme_group"],
                    r["url"],
                    "CME",
                    now,
                ),
            )
        ice_seen = set()
        for r in ice_rows:
            key = (r["exchange"], r["ticker"], r["description"])
            if key in ice_seen:
                continue
            ice_seen.add(key)
            con.execute(
                """INSERT INTO ice_products
                (category, exchange, exchange_name, ticker, description,
                 product_group, product_type, url, source, scraped_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    r["category"],
                    r["exchange"],
                    r.get("exchange_name")
                    or ICE_EXCHANGES.get(r["exchange"], r["exchange"]),
                    r["ticker"],
                    r["description"],
                    r["product_group"],
                    r["product_type"],
                    r["url"],
                    "ICE",
                    now,
                ),
            )
        con.commit()
    finally:
        con.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="futures_products.db")
    ap.add_argument("--cme-only", action="store_true")
    ap.add_argument("--ice-only", action="store_true")
    ap.add_argument("--cme-via-jina", action="store_true")
    ap.add_argument(
        "--cme-proxy",
        default=os.environ.get("CME_PROXY", ""),
        help="Optional HTTP(S) proxy for CME requests",
    )
    args = ap.parse_args()

    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    cme_session = session
    if args.cme_proxy:
        cme_session = requests.Session()
        cme_session.headers.update(session.headers)
        cme_session.proxies = {"http": args.cme_proxy, "https": args.cme_proxy}

    cme_rows: list[dict] = []
    ice_rows: list[dict] = []
    if not args.ice_only:
        cme_rows = scrape_cme(cme_session, via_jina=args.cme_via_jina)
    if not args.cme_only:
        ice_rows = scrape_ice(session)

    db_path = Path(args.db)
    build_db(db_path, cme_rows, ice_rows)

    con = sqlite3.connect(db_path)
    cur = con.cursor()
    total = cur.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    print(f"Saved {db_path}: {len(cme_rows)} CME rows, {len(ice_rows)} ICE rows, {total} in view products")
    for src, cat, n in cur.execute(
        "SELECT source, category, COUNT(*) FROM products GROUP BY 1,2 ORDER BY 1,2"
    ):
        print(f"  {src} {cat}: {n}")
    con.close()


if __name__ == "__main__":
    main()

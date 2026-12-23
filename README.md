# Futures Products Scraper

Scrapes product tickers, descriptions and exchanges from:

- CME Group — <https://www.cmegroup.com/trading/products/> (Product Slate API behind the page)
- ICE — <https://www.ice.com/products/Futures-Options> (category pages)

Filter: **Metals, Agriculture, Energy**.

## Storage

SQLite database `data/futures_products.db`:

- `cme_products` — raw CME product slate rows
- `ice_products` — raw ICE product guide rows
- `products` — UNION ALL view with unified columns:
  `category, source, exchange, exchange_name, ticker, description, product_group, product_type, url, scraped_at`

CME is protected by Akamai and blocks many datacenter IPs. The scraper therefore runs
in GitHub Actions (workflow `.github/workflows/scrape.yml`), which also commits the DB
snapshot and uploads it as an artifact. Locally, a proxy can be supplied with
`--cme-proxy` or `CME_PROXY`.

## Usage

```bash
pip install -r requirements.txt
python scrape.py --db data/futures_products.db
```

Query example:

```sql
SELECT category, exchange_name, ticker, description FROM products
WHERE category = 'Metals' ORDER BY exchange_name, ticker;
```

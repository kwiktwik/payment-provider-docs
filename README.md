# Payment Provider Docs Downloader

Download docs pages from supported providers and save them as Markdown.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Run PhonePe Downloader

```bash
python download_phonepe_docs.py
```

This writes files under `phonepe-docs-md/`.

## Run Razorpay Downloader

```bash
python download_razorpay_docs.py
```

This writes files under `razorpay-docs-md/`.
- Payments docs are saved at the output root (for example, `payment-gateway/...`).
- API docs are saved under `api/` (for example, `api/payments.md`).

## Helpful options

```bash
# Test crawl with first 10 pages
python download_phonepe_docs.py --max-pages 10

# Custom output folder and delay
python download_phonepe_docs.py --output-dir docs-md --delay 0.8

# Prefer structured Gatsby page-data.json; fallback to HTML automatically
python download_phonepe_docs.py --crawl-source auto

# Force JSON-only mode (skip page if page-data is unavailable)
python download_phonepe_docs.py --crawl-source page-data

# Force classic HTML scraping mode
python download_phonepe_docs.py --crawl-source html
```

## Notes

- Only pages under `developer.phonepe.com` are crawled.
- Markdown files include source URL in a header comment.
- `<pre><code>` blocks are preserved as fenced code blocks so JSON content remains unchanged.
- Internal PhonePe docs links are rewritten to local relative `.md` links so navigation stays inside the downloaded docs.
- Default mode is `--crawl-source auto`, which tries `page-data.json` first for better structure and falls back to HTML.
- In strict `--crawl-source page-data` mode, the root page may not have page content; crawl continues from discovered links when available, but `auto` is usually the safest choice.
- Razorpay downloader crawls `https://razorpay.com/docs/payments` and `https://razorpay.com/docs/api` by default, and applies extra cleanup for docs chrome (TOC/sidebar/footer) to produce cleaner markdown.
- Use `--no-include-api` with the Razorpay downloader to crawl only payments docs.
- Razorpay requests use browser-like headers and retry on HTTP 406, improving fetch reliability for public docs pages.
- API reference code examples preserve line breaks correctly (line-number UI wrappers are stripped before Markdown conversion).

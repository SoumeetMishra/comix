# comic2pdf

Downloads every chapter of a comic from a Madara/WP-Manga based comic site
(e.g. gedecomix.com) and assembles each chapter into its own PDF — no more
saving images one by one by hand.

## Install

```bash
pip install -r requirements.txt
```

## Scripts

### comic2pdf.py — gedecomix.com (Madara, `porncomic` URLs)

```bash
python comic2pdf.py https://gedecomix.com/porncomic/velamma-all-episodes-comics/
python comic2pdf.py <series-url> --chapters 1-10,15,100.1 --out ~/comics
```

### mangadistrict_dl.py — mangadistrict.com (Madara, `series` URLs, progressive image loading)

```bash
python mangadistrict_dl.py https://mangadistrict.com/series/the-national-length-crisis/
python mangadistrict_dl.py <series-url> --chapters 1-5,12 --out ~/comics
```

Both scripts accept `--out`, `--chapters`, `--delay` and `--images-only` and share
the same output layout:

```
output/<series-slug>/001-<chapter-slug>.pdf
output/<series-slug>/002-<chapter-slug>.pdf
...
```

## Features

- **One PDF per chapter** — pages are downloaded in order and stitched losslessly with `img2pdf` (no re-encoding, keeps original image quality).
- **Resume support** — already-completed chapters are skipped, so you can re-run the same command after an interruption and only failed/missing chapters are retried.
- **Chapter selection** — `--chapters 1-10,15,100.1` (supports sub-part numbering like `100.1`).
- **Robust parsing** — reads the server-rendered chapter list and falls back to the Madara `admin-ajax` endpoint when a site lazy-loads it; handles `data-src` lazy-loaded page images and filters out logos/ad placeholders.
- **Polite crawling** — configurable delay between requests (`--delay`, default 1s), retries with backoff, browser User-Agent.

## For personal/archival use only

Bulk-downloading may conflict with a site's terms of service; keep it to
content you're allowed to save and don't redistribute.

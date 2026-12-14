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

### manganato_dl.py — manganato.gg (JS-rendered chapter list via JSON API, Cloudflare via cloudscraper)

```bash
python manganato_dl.py https://www.manganato.gg/manga/one-piece
python manganato_dl.py <series-url> --chapters 1-20,100.5 --out ~/manga
```

The chapter list is fetched from the site's JSON API (28 paginated API calls
for 1388 chapters), so no headless browser is needed. If Cloudflare hard-blocks
your IP, the script retries with backoff and reports it clearly.

Both scripts accept `--out`, `--chapters`, `--delay` and `--images-only` and share
the same output layout:

```
output/<series-slug>/001-<chapter-slug>.pdf
output/<series-slug>/002-<chapter-slug>.pdf
...
```

### mangadistrict-rs — Rust port (mangadistrict.com)

Requires Rust (`cargo build --release`); the binary is
`mangadistrict-rs/target/release/mangadistrict-rs`.

```bash
cargo build --release
./target/release/mangadistrict-rs <series-url> [--out DIR] [--chapters SPEC]
                                [--delay SECS] [--skip-first N] [--single-pdf] [--jobs N]
```

Extra features over the Python scripts:

- **Parallel downloads** — `--jobs N` (default 4) worker threads fetch chapter
  pages and download images concurrently while the PDF writer assembles
  finished chapters in order; downloads and PDF creation overlap. The delay
  (`--delay`) is applied per worker, so keep it at `1` to stay polite, or
  lower it together with a higher `--jobs` for faster runs.
- **Poster-page fix** — the site injects a site-wide poster image before the
  real chapter pages; it is filtered automatically, and `--skip-first N` drops
  any N further leading images if a series has a different layout.
- **`--single-pdf`** — combines every downloaded chapter into one PDF
  (`output/<series-slug>/<series-slug>.pdf`) instead of one PDF per chapter.
  Pages are streamed to disk as they are downloaded (JPEG pass-through,
  no re-encoding), so memory stays flat regardless of series length.
- Chapter list parsing covers both the new `mtp-ch-*` theme and the classic
  Madara markup; pages are matched at exact pixel size (no scaling loss).
- Note: on mangadistrict each chapter is stored by the site as **two
  long-strip images** (e.g. 1440×10000 px) that contain all the panels —
  seeing 2 pages per chapter in the PDF is correct, the CDN returns 404 for
  any further page number.

## Features

- **One PDF per chapter** — pages are downloaded in order and stitched losslessly with `img2pdf` (no re-encoding, keeps original image quality).
- **Resume support** — already-completed chapters are skipped, so you can re-run the same command after an interruption and only failed/missing chapters are retried.
- **Chapter selection** — `--chapters 1-10,15,100.1` (supports sub-part numbering like `100.1`).
- **Robust parsing** — reads the server-rendered chapter list and falls back to the Madara `admin-ajax` endpoint when a site lazy-loads it; handles `data-src` lazy-loaded page images and filters out logos/ad placeholders.
- **Polite crawling** — configurable delay between requests (`--delay`, default 1s), retries with backoff, browser User-Agent.

## For personal/archival use only

Bulk-downloading may conflict with a site's terms of service; keep it to
content you're allowed to save and don't redistribute.

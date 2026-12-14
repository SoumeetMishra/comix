#!/usr/bin/env python3
"""Download all chapters of a manga from manganato.gg and assemble each
chapter into its own PDF.

Built for manganato.gg's JS-rendered chapter list: the site loads chapters
from its JSON API (/api/manga/<slug>/chapters, paginated by offset), so this
script calls the API directly instead of parsing HTML. Cloudflare is handled
via cloudscraper (browser-impersonating client).

Requires: cloudscraper, beautifulsoup4, lxml, img2pdf, Pillow
    pip install cloudscraper beautifulsoup4 lxml img2pdf Pillow

Usage:
    python manganato_dl.py https://www.manganato.gg/manga/one-piece
                           [--out OUTPUT_DIR] [--chapters RANGE]
                           [--delay SECONDS] [--images-only]

Examples:
    python manganato_dl.py https://www.manganato.gg/manga/one-piece
    python manganato_dl.py <series-url> --chapters 1-20 --out ~/manga

For personal/archival use only. Respect the site's terms and rate limits.
"""

import argparse
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import cloudscraper
import img2pdf
from bs4 import BeautifulSoup
from PIL import Image

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
JUNK_PATTERNS = ("loadingimg", "logo", "banner", "ads/", "advert", "icon", "placeholder")
NEEDS_FLATTEN = (".webp", ".gif", ".bmp", ".tif", ".tiff")
CONTENT_TYPE_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
}


def make_scraper():
    return cloudscraper.create_scraper(
        browser={"browser": "chrome", "platform": "windows", "mobile": False}
    )


def fetch(scraper, url, **kwargs):
    last_error = None
    for attempt in range(4):
        try:
            response = scraper.get(url, timeout=30, **kwargs)
            if response.status_code in (403, 503):
                raise RuntimeError(f"Cloudflare block (HTTP {response.status_code})")
            response.raise_for_status()
            return response
        except Exception as error:
            last_error = error
            wait = 3 * (attempt + 1)
            print(f"    ! {error} — retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"failed to fetch {url}: {last_error}")


def parse_chapter_spec(spec):
    """Parse '1-20,100.5' into a set of floats."""
    chapters = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            value = float(start)
            step = 1 if float(end) >= value else -1
            while (float(end) - value) * step >= 0:
                chapters.add(value)
                value += step
        else:
            chapters.add(float(part))
    return chapters


def get_chapter_api_url(series_url, html):
    """Read the API URL and chapter URL template embedded in the series page."""
    api_match = re.search(r'data-api-url="([^"]+)"', html)
    template_match = re.search(r'data-chapter-url-template="([^"]+)"', html)
    slug = Path(urlparse(series_url).path).stem
    if api_match:
        api_url = api_match.group(1).replace("__SLUG__", slug)
    else:
        parsed = urlparse(series_url)
        api_url = f"{parsed.scheme}://{parsed.netloc}/api/manga/{slug}/chapters"
    if template_match:
        chapter_template = template_match.group(1)
    else:
        chapter_template = f"{series_url.rstrip('/')}/__CHAPTER__"
    return api_url, chapter_template


def get_chapters(scraper, series_url):
    """Return chapters as [(sort_number, name, absolute_url), ...] oldest first."""
    html = fetch(scraper, series_url, headers=HEADERS).text
    api_url, chapter_template = get_chapter_api_url(series_url, html)

    chapters = []
    offset = 0
    while True:
        payload = fetch(
            scraper,
            f"{api_url}?offset={offset}",
            headers={**HEADERS, "Referer": series_url, "X-Requested-With": "XMLHttpRequest"},
        ).json()
        data = payload.get("data", {})
        batch = data.get("chapters", [])
        if not batch:
            break
        for chapter in batch:
            name = chapter.get("chapter_name") or chapter.get("chapter_slug", "")
            slug = chapter.get("chapter_slug")
            number = chapter.get("chapter_num")
            if not slug:
                continue
            url = chapter_template.replace("__MANGA__", Path(urlparse(series_url).path).stem).replace("__CHAPTER__", slug)
            chapters.append((float(number) if number is not None else float("inf"), name, url))
        pagination = data.get("pagination", {})
        if not pagination.get("has_more") or len(chapters) > 20000:
            break
        offset = pagination.get("offset", offset) + pagination.get("limit", len(batch))
        time.sleep(0.5)

    if not chapters:
        raise RuntimeError("no chapters returned by the API")
    chapters.sort(key=lambda item: item[0])
    return chapters


def get_page_images(scraper, chapter_url):
    """Extract ordered page-image URLs from a reader page."""
    soup = BeautifulSoup(fetch(scraper, chapter_url, headers=HEADERS).text, "lxml")
    containers = soup.select("div.container-chapter-reader img") or soup.select(
        "div.reading-content img"
    )
    if not containers:
        raise RuntimeError(f"no page images found on {chapter_url}")

    urls = []
    for image in containers:
        src = image.get("data-src") or image.get("src")
        if not src:
            continue
        src = urljoin(chapter_url, src.strip())
        if src.startswith("data:") or not src.startswith("http"):
            continue
        if is_junk(src) or src in urls:
            continue
        urls.append(src)
    if not urls:
        raise RuntimeError(f"no usable image URLs on {chapter_url}")
    return urls


def is_junk(url):
    lowered = url.lower()
    return any(pattern in lowered for pattern in JUNK_PATTERNS)


def download_images(scraper, image_urls, tmp_dir, referer):
    tmp_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for index, url in enumerate(image_urls, start=1):
        response = fetch(scraper, url, headers={**HEADERS, "Referer": referer})
        content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type not in CONTENT_TYPE_EXT:
            print(f"    ! skipping non-image {url}", file=sys.stderr)
            continue
        path = tmp_dir / f"{index:04d}.{CONTENT_TYPE_EXT[content_type]}"
        path.write_bytes(response.content)
        files.append(path)
        time.sleep(0.3)
    if not files:
        raise RuntimeError("all page downloads failed")
    return files


def images_to_pdf(image_files, pdf_path):
    inputs = []
    flattened = []
    for path in image_files:
        if path.suffix.lower() in NEEDS_FLATTEN:
            flat = path.with_suffix(".jpg")
            with Image.open(path) as image:
                image.convert("RGB").save(flat, format="JPEG", quality=92)
            inputs.append(str(flat))
            flattened.append(flat)
        else:
            inputs.append(str(path))
    with open(pdf_path, "wb") as handle:
        handle.write(img2pdf.convert(inputs))
    for flat in flattened:
        flat.unlink(missing_ok=True)


def clean_up(image_files):
    for path in image_files:
        try:
            path.unlink()
        except OSError:
            pass
    try:
        path.parent.rmdir()
    except OSError:
        pass


def main():
    parser = argparse.ArgumentParser(
        description="Download manganato.gg manga chapters as one PDF per chapter."
    )
    parser.add_argument("series_url", help="URL of the manga series page")
    parser.add_argument("--out", default="output", help="output directory (default: ./output)")
    parser.add_argument(
        "--chapters", help="only these chapters, e.g. '1-20,100.5' (default: all)"
    )
    parser.add_argument(
        "--delay", type=float, default=1.0, help="seconds between page requests (default: 1)"
    )
    parser.add_argument(
        "--images-only", action="store_true", help="keep page images instead of building PDFs"
    )
    args = parser.parse_args()

    wanted = parse_chapter_spec(args.chapters) if args.chapters else None

    scraper = make_scraper()

    print(f"Fetching chapter list from {args.series_url} ...")
    all_chapters = get_chapters(scraper, args.series_url)
    print(f"Site reports {len(all_chapters)} chapter(s) total.")
    chapters = all_chapters if wanted is None else [c for c in all_chapters if c[0] in wanted]
    print(f"Downloading {len(chapters)} chapter(s).\n")

    series_slug = Path(urlparse(args.series_url).path).stem
    out_dir = Path(args.out) / series_slug
    out_dir.mkdir(parents=True, exist_ok=True)

    failed = []
    for number, (_, title, url) in enumerate(chapters, start=1):
        slug = Path(urlparse(url).path).stem
        safe_slug = re.sub(r"[^\w.-]+", "-", slug).strip("-")
        stem = f"{number:03d}-{safe_slug}"
        pdf_path = out_dir / f"{stem}.pdf"
        images_dir = out_dir / f"{stem}-images"

        if args.images_only and images_dir.exists() and any(images_dir.iterdir()):
            print(f"[{number}/{len(chapters)}] {title}: already downloaded, skipping")
            continue
        if not args.images_only and pdf_path.exists() and pdf_path.stat().st_size > 1024:
            print(f"[{number}/{len(chapters)}] {title}: PDF already exists, skipping")
            continue

        print(f"[{number}/{len(chapters)}] {title}")
        try:
            image_urls = get_page_images(scraper, url)
            print(f"    {len(image_urls)} pages")
            files = download_images(scraper, image_urls, images_dir, referer=args.series_url)
            if args.images_only:
                print(f"    saved to {images_dir}")
            else:
                images_to_pdf(files, pdf_path)
                clean_up(files)
                print(f"    -> {pdf_path}")
            time.sleep(args.delay)
        except (RuntimeError, img2pdf.ImageOpenError) as error:
            print(f"    FAILED: {error}", file=sys.stderr)
            failed.append(title)

    print()
    if failed:
        print(f"Failed chapters ({len(failed)}): re-run the same command to retry only these")
        for title in failed:
            print(f"  - {title}")
        sys.exit(1)
    print("Done.")


if __name__ == "__main__":
    main()

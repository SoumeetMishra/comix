#!/usr/bin/env python3
"""Download all chapters of a comic from a Madara/WP-Manga based comic site
(e.g. gedecomix.com) and assemble each chapter into its own PDF.

Requires: requests, beautifulsoup4, lxml, img2pdf
    pip install requests beautifulsoup4 lxml img2pdf

Usage:
    python comic2pdf.py <series-url> [--out OUTPUT_DIR] [--chapters RANGE]
                        [--delay SECONDS] [--images-only]

Examples:
    python comic2pdf.py https://gedecomix.com/porncomic/velamma-all-episodes-comics/
    python comic2pdf.py <series-url> --chapters 1-10,15 --out ~/comics
    python comic2pdf.py <series-url> --chapters 100.1,100.2

For personal/archival use only. Respect the site's terms and rate limits.
"""

import argparse
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

import img2pdf
import requests
from bs4 import BeautifulSoup
from PIL import Image

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": USER_AGENT}

JUNK_PATTERNS = (
    "logo", "banner", "ads/", "advert", "icon", "spinner",
    "loading", "placeholder", "discord", "patreon",
)

IMG_EXT_RE = re.compile(r"\.(jpe?g|png|gif|webp|bmp)(\?|$)", re.IGNORECASE)


def fetch(session, url, **kwargs):
    last_error = None
    for attempt in range(3):
        try:
            response = session.get(url, timeout=30, **kwargs)
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            last_error = error
            wait = 2 ** attempt
            print(f"    ! {error} — retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
    raise RuntimeError(f"failed to fetch {url}: {last_error}")


def parse_chapter_spec(spec):
    """Parse '1-10,15,100.1' into a set of floats."""
    chapters = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            chapters.update(frange(float(start), float(end)))
        else:
            chapters.add(float(part))
    return chapters


def frange(start, end):
    step = 1 if end >= start else -1
    value = start
    while (end - value) * step >= 0:
        yield value
        value += step


def get_chapters(session, series_url):
    """Return chapters as [(sort_number, title, absolute_url), ...] oldest first."""
    soup = BeautifulSoup(fetch(session, series_url).text, "lxml")

    chapter_links = (
        soup.select("a.mc-chapter__link")
        or soup.select("li.wp-manga-chapter a")
        or soup.select(".wp-manga-chapter a")
        or soup.select("ul.sub-chap a")
    )

    if not chapter_links:
        try:
            chapter_links = lazy_load_chapters(session, series_url, soup)
        except requests.RequestException as error:
            print(f"    ! chapter-list fallback failed: {error}", file=sys.stderr)
            chapter_links = []

    if not chapter_links:
        raise RuntimeError(
            "no chapters found — the site may load its chapter list via JS; "
            "open the series page in a browser and check its structure"
        )

    chapters = []
    seen = set()
    for link in chapter_links:
        href = link.get("href")
        if not href:
            continue
        url = urljoin(series_url, href)
        if url in seen:
            continue
        seen.add(url)
        text = link.get_text(" ", strip=True) or Path(urlparse(url).path).stem
        chapters.append((chapter_sort_key(text, url), text, url))

    chapters.sort(key=lambda item: item[0])
    return chapters


def lazy_load_chapters(session, series_url, soup):
    """Madara fallback: chapters fetched via admin-ajax when JS-rendered."""
    manga_id = None
    id_field = soup.select_one("input#manga-chapters-holder input#manga_id") or soup.select_one(
        "input rating-post-id, input#rating_post_id"
    )
    holder = soup.select_one("#manga-chapters-holder[data-manga]")
    if holder:
        manga_id = holder["data-manga"]
    if not manga_id and id_field:
        manga_id = id_field.get("value")
    if not manga_id:
        match = re.search(r'"manga"\s*:\s*"?(\d+)"?', soup.decode())
        manga_id = match.group(1) if match else None
    if not manga_id:
        return []

    site_root = f"{urlparse(series_url).scheme}://{urlparse(series_url).netloc}"
    response = session.post(
        f"{site_root}/wp-admin/admin-ajax.php",
        headers={**HEADERS, "Referer": series_url},
        data={"action": "manga_get_chapters", "manga": manga_id},
        timeout=30,
    )
    response.raise_for_status()
    ajax_soup = BeautifulSoup(response.text, "lxml")
    return ajax_soup.select("li.wp-manga-chapter a") or ajax_soup.select("a")


def chapter_sort_key(text, url):
    slug = Path(urlparse(url).path).stem
    match = re.match(r"(\d+(?:-\d+)*(?:\.\d+)?)", slug)
    if match:
        return float(match.group(1).replace("-", "."))
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    return float(match.group(1)) if match else float("inf")


def get_page_images(session, chapter_url):
    """Extract ordered page-image URLs from a reader page."""
    soup = BeautifulSoup(fetch(session, chapter_url).text, "lxml")
    containers = (
        soup.select("img.mc-rpage__img")
        or soup.select("div.reading-content img")
        or soup.select("div.page-break img")
        or soup.select("div.read-container img")
    )
    if not containers:
        raise RuntimeError(f"no page images found on {chapter_url}")

    urls = []
    for image in containers:
        src = image.get("data-src") or image.get("data-lazy-src") or image.get("src")
        if not src:
            continue
        src = src.strip()
        if src.startswith("data:"):
            continue
        src = urljoin(chapter_url, src)
        if is_junk(src) or not IMG_EXT_RE.search(src):
            continue
        if src not in urls:
            urls.append(src)
    if not urls:
        raise RuntimeError(f"no usable image URLs on {chapter_url}")
    return urls


def is_junk(url):
    lowered = url.lower()
    return any(pattern in lowered for pattern in JUNK_PATTERNS)


def download_images(session, image_urls, tmp_dir):
    tmp_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for index, url in enumerate(image_urls, start=1):
        response = fetch(
            session,
            url,
            headers={"Referer": f"{urlparse(url).scheme}://{urlparse(url).netloc}/"},
        )
        content_type = response.headers.get("Content-Type", "")
        if "image" not in content_type and not IMG_EXT_RE.search(url):
            print(f"    ! skipping non-image {url}", file=sys.stderr)
            continue
        ext = IMG_EXT_RE.search(url).group(1).lower()
        path = tmp_dir / f"{index:04d}.{ext}"
        path.write_bytes(response.content)
        files.append(path)
        time.sleep(0.3)
    if not files:
        raise RuntimeError("all page downloads failed")
    return files


NEEDS_FLATTEN = (".webp", ".gif", ".bmp", ".tif", ".tiff")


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
        description="Download comic chapters as one PDF per chapter."
    )
    parser.add_argument("series_url", help="URL of the comic series page")
    parser.add_argument("--out", default="output", help="output directory (default: ./output)")
    parser.add_argument(
        "--chapters",
        help="only these chapters, e.g. '1-10,15,100.1' (default: all)",
    )
    parser.add_argument(
        "--delay", type=float, default=1.0, help="seconds between page requests (default: 1)"
    )
    parser.add_argument(
        "--images-only", action="store_true", help="keep page images instead of building PDFs"
    )
    args = parser.parse_args()

    wanted = parse_chapter_spec(args.chapters) if args.chapters else None

    session = requests.Session()
    session.headers.update(HEADERS)

    print(f"Fetching chapter list from {args.series_url} ...")
    chapters = get_chapters(session, args.series_url)
    if wanted is not None:
        chapters = [chapter for chapter in chapters if chapter[0] in wanted]
    print(f"Found {len(chapters)} chapter(s) to download.\n")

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
            image_urls = get_page_images(session, url)
            print(f"    {len(image_urls)} pages")
            files = download_images(session, image_urls, images_dir)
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

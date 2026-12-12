#!/usr/bin/env python3
"""Download all chapters of a comic from mangadistrict.com (Madara/WP-Manga)
and assemble each chapter into its own PDF.

Independent of comic2pdf.py — written for mangadistrict's URL scheme
(/series/<slug>/chapter-N/) and progressive image loading.

Requires: requests, beautifulsoup4, lxml, img2pdf
    pip install requests beautifulsoup4 lxml img2pdf

Usage:
    python mangadistrict_dl.py <series-url> [--out OUTPUT_DIR] [--chapters RANGE]
                               [--delay SECONDS] [--images-only]

Examples:
    python mangadistrict_dl.py https://mangadistrict.com/series/the-national-length-crisis/
    python mangadistrict_dl.py <series-url> --chapters 1-5 --out ~/comics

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

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
HEADERS = {"User-Agent": USER_AGENT}

JUNK_PATTERNS = (
    "logo", "banner", "ads/", "advert", "icon", "spinner",
    "loading", "placeholder", "discord", "patreon",
)

CONTENT_TYPE_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/bmp": "bmp",
}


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
    """Parse '1-10,15' into a set of floats."""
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


def get_chapters(session, series_url):
    """Return chapters as [(sort_number, title, absolute_url), ...] oldest first."""
    soup = BeautifulSoup(fetch(session, series_url).text, "lxml")

    links = (
        soup.select("li.wp-manga-chapter a")
        or soup.select(".wp-manga-chapter a")
        or soup.select(".eplister a")
        or soup.select("a[href*='/chapter-']")
    )

    chapters = []
    seen = set()
    for link in links:
        href = link.get("href")
        if not href:
            continue
        url = urljoin(series_url, href)
        if url in seen or "/series/" not in urlparse(url).path:
            continue
        seen.add(url)
        text = link.get_text(" ", strip=True) or Path(urlparse(url).path).stem
        chapters.append((chapter_sort_key(text, url), text, url))

    if not chapters:
        raise RuntimeError("no chapters found — check the series page structure")
    chapters.sort(key=lambda item: item[0])
    return chapters


def chapter_sort_key(text, url):
    slug = Path(urlparse(url).path).stem
    match = (
        re.search(r"chapter-(\d+(?:[.-]\d+)?)", slug, re.IGNORECASE)
        or re.match(r"(\d+(?:\.\d+)?)", slug)
        or re.search(r"(\d+(?:\.\d+)?)", text)
    )
    return float(match.group(1).replace("-", ".")) if match else float("inf")


def get_page_images(session, chapter_url):
    """Extract ordered page-image URLs from a reader page."""
    soup = BeautifulSoup(fetch(session, chapter_url).text, "lxml")
    containers = (
        soup.select("div.reading-content img")
        or soup.select("div.page-break img")
        or soup.select("div.rdminimal img")
    )
    if not containers:
        raise RuntimeError(f"no page images found on {chapter_url}")

    urls = []
    for image in containers:
        src = (
            image.get("data-src")
            or image.get("data-lazy-src")
            or image.get("data-cfsrc")
            or image.get("src")
        )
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


def download_images(session, image_urls, tmp_dir):
    tmp_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for index, url in enumerate(image_urls, start=1):
        response = fetch(
            session,
            url,
            headers={"Referer": f"{urlparse(url).scheme}://{urlparse(url).netloc}/"},
        )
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
    with open(pdf_path, "wb") as handle:
        handle.write(img2pdf.convert([str(path) for path in image_files]))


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
        description="Download mangadistrict.com comic chapters as one PDF per chapter."
    )
    parser.add_argument("series_url", help="URL of the comic series page")
    parser.add_argument("--out", default="output", help="output directory (default: ./output)")
    parser.add_argument(
        "--chapters", help="only these chapters, e.g. '1-5,12' (default: all)"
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

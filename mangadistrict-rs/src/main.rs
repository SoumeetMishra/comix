//! Download all chapters of a comic from mangadistrict.com (Madara/WP-Manga)
//! and assemble each chapter into its own PDF — or every chapter combined
//! into a single PDF with `--single-pdf`.
//!
//! Work is pipelined: a pool of `--jobs` worker threads fetches chapter pages
//! and downloads their images concurrently, while the main thread assembles
//! PDFs from finished downloads. Pages are streamed to disk as they arrive,
//! so memory stays flat no matter how many chapters are combined.

use std::collections::BTreeMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use clap::Parser;
use regex::Regex;
use reqwest::blocking::Client;
use scraper::{Html, Selector};

mod pdf;

const USER_AGENT: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36";

const JUNK_PATTERNS: &[&str] = &[
    "logo",
    "banner",
    "ads/",
    "advert",
    "icon",
    "spinner",
    "loading",
    "placeholder",
    // mangadistrict injects a site-wide poster image before the real pages
    "/assets/publication/media/image/",
];

const CHAPTER_SELECTORS: &[&str] = &[
    "a.mc-chapter__link",
    "a.mtp-ch-a",
    "li.wp-manga-chapter a",
    ".wp-manga-chapter a",
    "ul.sub-chap a",
];

const IMAGE_SELECTORS: &[&str] = &[
    "img.mc-rpage__img",
    "div.reading-content img",
    "div.page-break img",
    "div.rdminimal img",
];

#[derive(Parser, Debug)]
#[command(about = "Download mangadistrict.com chapters as per-chapter or combined PDFs")]
struct Args {
    /// URL of the comic series page
    series_url: String,
    /// Output directory
    #[arg(long, default_value = "output")]
    out: String,
    /// Only these chapters, e.g. '1-10,15' (default: all)
    #[arg(long)]
    chapters: Option<String>,
    /// Seconds between chapter requests (per worker)
    #[arg(long, default_value_t = 1.0)]
    delay: f64,
    /// Skip the first N page images of every chapter (e.g. a site poster page)
    #[arg(long, default_value_t = 0)]
    skip_first: usize,
    /// Combine all downloaded chapters into a single PDF
    #[arg(long)]
    single_pdf: bool,
    /// Parallel download workers
    #[arg(long, default_value_t = 4)]
    jobs: usize,
}

#[derive(Clone)]
struct Chapter {
    number: f64,
    title: String,
    url: String,
}

#[derive(Clone)]
struct Task {
    index: usize,
    chapter: Chapter,
    pdf_path: std::path::PathBuf,
}

enum Outcome {
    Done {
        index: usize,
        title: String,
        images: Vec<Vec<u8>>,
    },
    Failed {
        title: String,
        error: String,
    },
}

static PRINT_LOCK: Mutex<()> = Mutex::new(());

fn print_line(message: &str) {
    let _guard = PRINT_LOCK.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    println!("{message}");
}

fn main() -> Result<()> {
    let args = Arc::new(Args::parse());
    let wanted = args
        .chapters
        .as_deref()
        .map(parse_chapter_spec)
        .transpose()?;
    let in_wanted = |number: f64| -> bool {
        wanted
            .as_ref()
            .map(|set| set.binary_search_by(|value| value.partial_cmp(&number).unwrap()).is_ok())
            .unwrap_or(true)
    };

    let client = Client::builder()
        .user_agent(USER_AGENT)
        .timeout(Duration::from_secs(30))
        .build()?;

    println!("Fetching chapter list from {} ...", args.series_url);
    let chapters = get_chapters(&client, &args.series_url)?;
    println!("Found {} chapter(s) in total.", chapters.len());
    let chapters: Vec<Chapter> = chapters.into_iter().filter(|c| in_wanted(c.number)).collect();
    if chapters.is_empty() {
        bail!("no chapters matched the selection");
    }

    let series_slug = slug_of(&args.series_url);
    let out_dir = std::path::Path::new(&args.out).join(&series_slug);
    std::fs::create_dir_all(&out_dir)?;

    let single_path = out_dir.join(format!("{series_slug}.pdf"));
    if args.single_pdf && single_path.exists() && single_path.metadata()?.len() > 1024 {
        println!("Combined PDF already exists at {} — nothing to do.", single_path.display());
        return Ok(());
    }

    let mut tasks = Vec::new();
    for (index, chapter) in chapters.iter().enumerate() {
        let safe_slug = safe_name(&slug_of(&chapter.url));
        let stem = format!("{:03}-{}", index + 1, safe_slug);
        let pdf_path = out_dir.join(format!("{stem}.pdf"));

        if !args.single_pdf
            && pdf_path.exists()
            && pdf_path.metadata().map(|m| m.len()).unwrap_or(0) > 1024
        {
            print_line(&format!("[{}/{}] {}: PDF already exists, skipping", index + 1, chapters.len(), chapter.title));
            continue;
        }
        tasks.push(Task {
            index,
            chapter: chapter.clone(),
            pdf_path,
        });
    }
    if tasks.is_empty() {
        println!("Nothing to do — all PDFs already exist.");
        return Ok(());
    }

    let mut combined = if args.single_pdf {
        Some(pdf::PdfWriter::create(&single_path)?)
    } else {
        None
    };

    println!(
        "Downloading {} chapter(s) with {} worker(s).\n",
        tasks.len(),
        args.jobs
    );
    let total = tasks.len();
    let (sender, receiver) = mpsc::channel::<Outcome>();

    let task_list = Arc::new(Mutex::new(tasks));
    let next_task = Arc::new(AtomicUsize::new(0));
    let mut workers = Vec::new();
    for _ in 0..args.jobs {
        let task_list = Arc::clone(&task_list);
        let cursor = Arc::clone(&next_task);
        let sender = sender.clone();
        let client = client.clone();
        let args = Arc::clone(&args);
        let total = total;
        workers.push(thread::spawn(move || loop {
            let Some(task) = claim_task(&task_list, &cursor) else { break };
            let outcome = download_task(&client, &task, &args, total);
            if sender.send(outcome).is_err() {
                break;
            }
            thread::sleep(Duration::from_secs_f64(args.delay));
        }));
    }
    drop(sender);

    let mut pending: BTreeMap<usize, Vec<Vec<u8>>> = BTreeMap::new();
    let mut next_index = 0;
    let mut failed = Vec::new();
    let mut received = 0usize;

    for outcome in receiver {
        received += 1;
        match outcome {
            Outcome::Done { index, title, images } => {
                print_line(&format!("[{}/{}] {}: {} pages", index + 1, total, title, images.len()));
                if let Some(writer) = combined.as_mut() {
                    pending.insert(index, images);
                    while let Some(ready) = pending.remove(&next_index) {
                        if let Err(error) = append_chapter(writer, &ready) {
                            print_line(&format!("    FAILED: {error:#}"));
                            failed.push(format!("task {}", next_index + 1));
                        }
                        next_index += 1;
                    }
                } else if let Some(task) = find_task(&task_list, index) {
                    let mut writer = match pdf::PdfWriter::create(&task.pdf_path) {
                        Ok(writer) => writer,
                        Err(error) => {
                            print_line(&format!("    FAILED: {error:#}"));
                            failed.push(title);
                            continue;
                        }
                    };
                    match append_chapter(&mut writer, &images).and_then(|()| writer.finish()) {
                        Ok(()) => print_line(&format!("    -> {}", task.pdf_path.display())),
                        Err(error) => {
                            print_line(&format!("    FAILED: {error:#}"));
                            failed.push(title);
                        }
                    }
                }
            }
            Outcome::Failed { title, error, .. } => {
                print_line(&format!("    FAILED: {error}"));
                failed.push(title);
            }
        }
        if received == total {
            break;
        }
    }

    if let Some(writer) = combined {
        writer.finish()?;
        println!("\nCombined PDF -> {}", single_path.display());
    }

    if failed.is_empty() {
        println!("Done.");
        Ok(())
    } else {
        println!(
            "\nFailed chapters ({}): re-run the same command to retry only these",
            failed.len()
        );
        for title in &failed {
            println!("  - {title}");
        }
        std::process::exit(1);
    }
}

fn claim_task(
    task_list: &Mutex<Vec<Task>>,
    cursor: &AtomicUsize,
) -> Option<Task> {
    let guard = task_list.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    let index = cursor.fetch_add(1, Ordering::SeqCst);
    guard.get(index).cloned()
}

fn find_task(task_list: &Mutex<Vec<Task>>, index: usize) -> Option<Task> {
    let guard = task_list.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    guard
        .iter()
        .find(|task| task.index == index)
        .cloned()
}

fn download_task(client: &Client, task: &Task, args: &Args, total: usize) -> Outcome {
    print_line(&format!("[{}/{}] {} — fetching", task.index + 1, total, task.chapter.title));
    match download_chapter(client, &task.chapter, args) {
        Ok(images) => Outcome::Done {
            index: task.index,
            title: task.chapter.title.clone(),
            images,
        },
        Err(error) => Outcome::Failed {
            title: task.chapter.title.clone(),
            error: format!("{error:#}"),
        },
    }
}

fn download_chapter(client: &Client, chapter: &Chapter, args: &Args) -> Result<Vec<Vec<u8>>> {
    let urls = get_page_images(client, &chapter.url)?;
    let urls: Vec<&String> = urls.iter().skip(args.skip_first).collect();
    if urls.is_empty() {
        bail!("every page image was filtered out for {}", chapter.url);
    }
    let mut images = Vec::with_capacity(urls.len());
    for (index, url) in urls.iter().enumerate() {
        let bytes = fetch(client, url, Some(&chapter.url))?;
        if !bytes.starts_with(b"\xff\xd8") && !bytes.starts_with(b"\x89PNG") && !is_webp(&bytes) && !is_gif(&bytes) {
            println!("    ! skipping non-image response from {url}");
            continue;
        }
        images.push(bytes);
        if index + 1 < urls.len() {
            thread::sleep(Duration::from_millis(300));
        }
    }
    if images.is_empty() {
        bail!("all page downloads failed for {}", chapter.url);
    }
    Ok(images)
}

fn append_chapter(writer: &mut pdf::PdfWriter, page_images: &[Vec<u8>]) -> Result<()> {
    for bytes in page_images {
        writer.add_page(bytes)?;
    }
    Ok(())
}

fn fetch(client: &Client, url: &str, referer: Option<&str>) -> Result<Vec<u8>> {
    let mut last_error = None;
    for attempt in 0..3 {
        let mut request = client.get(url);
        if let Some(referer) = referer {
            request = request.header("Referer", referer);
        }
        match request.send() {
            Ok(response) => match response.error_for_status() {
                Ok(response) => {
                    return Ok(response.bytes().context("reading response body")?.to_vec());
                }
                Err(error) => {
                    if error.status().is_some_and(|status| status.as_u16() == 403) {
                        bail!("HTTP 403 for {url} — Cloudflare may be blocking this client");
                    }
                    last_error = Some(error.to_string());
                }
            },
            Err(error) => last_error = Some(error.to_string()),
        }
        let wait = 2u64.pow(attempt);
        println!("    ! retrying {url} in {wait}s", );
        thread::sleep(Duration::from_secs(wait));
    }
    Err(anyhow!(
        "failed to fetch {url}: {}",
        last_error.unwrap_or_else(|| "unknown error".into())
    ))
}

fn get_chapters(client: &Client, series_url: &str) -> Result<Vec<Chapter>> {
    let html = String::from_utf8_lossy(&fetch(client, series_url, None)?.to_vec()).into_owned();
    let document = Html::parse_document(&html);

    let mut links = Vec::new();
    for selector in CHAPTER_SELECTORS {
        if let Ok(selector) = Selector::parse(selector) {
            links = document.select(&selector).collect();
            if !links.is_empty() {
                break;
            }
        }
    }
    if links.is_empty() {
        bail!("no chapter links found on {series_url}");
    }

    let base_url = base_of(series_url);
    let mut chapters = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for link in links {
        let Some(href) = link.value().attr("href") else { continue };
        let url = resolve_url(&base_url, href);
        if !seen.insert(url.clone()) || !url.contains("/series/") {
            continue;
        }
        let slug = slug_of(&url);
        let title = link
            .text()
            .map(|text| text.trim())
            .filter(|text| !text.is_empty())
            .collect::<Vec<_>>()
            .join(" ");
        let title = if title.is_empty() { slug.clone() } else { title };
        chapters.push(Chapter {
            number: chapter_number(&slug, &title),
            title,
            url,
        });
    }

    if chapters.is_empty() {
        bail!("no usable chapter links on {series_url}");
    }
    chapters.sort_by(|a, b| a.number.partial_cmp(&b.number).unwrap_or(std::cmp::Ordering::Equal));
    Ok(chapters)
}

fn get_page_images(client: &Client, chapter_url: &str) -> Result<Vec<String>> {
    let html = String::from_utf8_lossy(&fetch(client, chapter_url, None)?.to_vec()).into_owned();
    let document = Html::parse_document(&html);

    let mut images = Vec::new();
    for selector in IMAGE_SELECTORS {
        if let Ok(selector) = Selector::parse(selector) {
            for element in document.select(&selector) {
                let src = element
                    .value()
                    .attr("data-src")
                    .or_else(|| element.value().attr("data-lazy-src"))
                    .or_else(|| element.value().attr("src"));
                let Some(src) = src else { continue };
                let src = resolve_url(&base_of(chapter_url), src);
                if src.starts_with("data:") || is_junk(&src) {
                    continue;
                }
                if !images.contains(&src) {
                    images.push(src);
                }
            }
            if !images.is_empty() {
                break;
            }
        }
    }
    if images.is_empty() {
        bail!("no page images found on {chapter_url}");
    }
    Ok(images)
}

fn is_junk(url: &str) -> bool {
    let lowered = url.to_lowercase();
    JUNK_PATTERNS.iter().any(|pattern| lowered.contains(pattern))
}

fn parse_chapter_spec(spec: &str) -> Result<Vec<f64>> {
    let mut chapters = Vec::new();
    for part in spec.split(',') {
        let part = part.trim();
        if part.is_empty() {
            continue;
        }
        if let Some((start, end)) = part.split_once('-') {
            let (start, end): (f64, f64) = (start.parse()?, end.parse()?);
            let step = if end >= start { 1.0 } else { -1.0 };
            let mut value = start;
            while (end - value) * step >= 0.0 {
                chapters.push(value);
                value += step;
            }
        } else {
            chapters.push(part.parse()?);
        }
    }
    chapters.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
    chapters.dedup();
    Ok(chapters)
}

fn chapter_number(slug: &str, title: &str) -> f64 {
    let chapter_re = Regex::new(r"(?i)chapter-(\d+(?:[.-]\d+)?)").unwrap();
    let leading_re = Regex::new(r"^(\d+(?:\.\d+)?)").unwrap();
    let anywhere_re = Regex::new(r"(\d+(?:\.\d+)?)").unwrap();
    if let Some(captures) = chapter_re.captures(slug) {
        return captures[1].replace('-', ".").parse().unwrap_or(f64::INFINITY);
    }
    if let Some(captures) = leading_re.captures(slug) {
        return captures[1].parse().unwrap_or(f64::INFINITY);
    }
    if let Some(captures) = anywhere_re.captures(title) {
        return captures[1].parse().unwrap_or(f64::INFINITY);
    }
    f64::INFINITY
}

fn slug_of(url: &str) -> String {
    url.trim_end_matches('/')
        .rsplit('/')
        .next()
        .unwrap_or("chapter")
        .to_string()
}

fn base_of(url: &str) -> String {
    let trimmed = url.trim_end_matches('/');
    match trimmed.find("://") {
        Some(scheme_end) => {
            let rest = &trimmed[scheme_end + 3..];
            let host_end = rest.find('/').map(|index| index).unwrap_or(rest.len());
            format!("{}://{}", &trimmed[..scheme_end], &rest[..host_end])
        }
        None => String::new(),
    }
}

fn resolve_url(base: &str, href: &str) -> String {
    if href.starts_with("http://") || href.starts_with("https://") {
        href.to_string()
    } else if href.starts_with("//") {
        format!("https:{href}")
    } else if href.starts_with('/') {
        format!("{base}{href}")
    } else {
        format!("{base}/{href}")
    }
}

fn safe_name(name: &str) -> String {
    let cleaned: String = name
        .chars()
        .map(|character| {
            if character.is_alphanumeric() || character == '.' || character == '-' || character == '_' {
                character
            } else {
                '-'
            }
        })
        .collect();
    cleaned.trim_matches('-').to_string()
}

fn is_webp(bytes: &[u8]) -> bool {
    bytes.len() > 12 && &bytes[0..4] == b"RIFF" && &bytes[8..12] == b"WEBP"
}

fn is_gif(bytes: &[u8]) -> bool {
    bytes.starts_with(b"GIF8")
}

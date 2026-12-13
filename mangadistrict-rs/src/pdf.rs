//! Minimal streaming PDF writer: every page's objects are written to disk
//! as soon as the page image is available, so memory stays flat no matter
//! how many chapters are combined. JPEG images pass through as DCTDecode
//! streams without re-encoding; other formats are flattened to JPEG one
//! image at a time.

use std::fs::File;
use std::io::{BufWriter, Write};
use std::path::Path;

use anyhow::{bail, Context, Result};

pub struct PdfWriter {
    file: BufWriter<File>,
    offsets: Vec<u64>,
    page_objects: Vec<u32>,
    next_image: u32,
    position: u64,
}

impl PdfWriter {
    pub fn create(path: &Path) -> Result<Self> {
        let file = File::create(path).with_context(|| format!("creating {}", path.display()))?;
        let mut writer = PdfWriter {
            file: BufWriter::new(file),
            offsets: vec![0; 3],
            page_objects: Vec::new(),
            next_image: 0,
            position: 0,
        };
        writer.raw(b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n")?;
        writer.write_object(1, b"<< /Type /Catalog /Pages 2 0 R >>")?;
        writer.write_object(
            3,
            format!(
                "<< /Producer (mangadistrict-rs) /CreationDate (D:{}) >>",
                chrono_pdf_date()
            )
            .as_bytes(),
        )?;
        Ok(writer)
    }

    pub fn add_page(&mut self, image_bytes: &[u8]) -> Result<()> {
        let (jpeg, width, height, colorspace) = prepare_jpeg(image_bytes)?;
        if width == 0 || height == 0 {
            bail!("page image has zero dimensions");
        }

        self.next_image += 1;
        let name = format!("Im{}", self.next_image);
        let content_id = self.reserve();
        let image_id = self.reserve();
        let page_id = self.reserve();

        let content = format!("q\n{width} 0 0 {height} 0 0 cm\n/{name} Do\nQ");
        self.write_stream(
            content_id,
            format!("<< /Length {} >>\nstream\n", content.len()).as_bytes(),
            content.as_bytes(),
        )?;

        let dict = format!(
            "<< /Type /XObject /Subtype /Image /Width {width} /Height {height} \
             /ColorSpace {colorspace} /BitsPerComponent 8 /Filter /DCTDecode /Length {} >>\nstream\n",
            jpeg.len()
        );
        self.write_stream(image_id, dict.as_bytes(), &jpeg)?;

        let page = format!(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] \
             /Resources << /XObject << /{name} {image_id} 0 R >> >> \
             /Contents {content_id} 0 R >>"
        );
        self.write_object(page_id, page.as_bytes())?;
        self.page_objects.push(page_id);
        Ok(())
    }

    pub fn finish(mut self) -> Result<()> {
        let kids = self
            .page_objects
            .iter()
            .map(|id| format!("{id} 0 R"))
            .collect::<Vec<_>>()
            .join(" ");
        let pages = format!(
            "<< /Type /Pages /Count {} /Kids [{}] >>",
            self.page_objects.len(),
            kids
        );
        self.write_object(2, pages.as_bytes())?;

        let xref_offset = self.current_offset();
        let size = self.offsets.len() + 1;
        let mut xref = format!("xref\n0 {size}\n0000000000 65535 f \n");
        for offset in &self.offsets {
            xref.push_str(&format!("{offset:010} 00000 n \n"));
        }
        xref.push_str(&format!(
            "trailer\n<< /Size {size} /Root 1 0 R /Info 3 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n"
        ));
        self.raw(xref.as_bytes())?;
        self.file
            .flush()
            .context("flushing PDF to disk")?;
        Ok(())
    }

    fn reserve(&mut self) -> u32 {
        self.offsets.push(0);
        self.offsets.len() as u32
    }

    fn current_offset(&self) -> u64 {
        self.position
    }

    fn raw(&mut self, bytes: &[u8]) -> Result<()> {
        self.file.write_all(bytes).context("writing PDF bytes")?;
        self.position += bytes.len() as u64;
        Ok(())
    }

    fn write_object(&mut self, id: u32, body: &[u8]) -> Result<()> {
        let offset = self.current_offset();
        self.offsets[(id - 1) as usize] = offset;
        self.raw(format!("{id} 0 obj\n").as_bytes())?;
        self.raw(body)?;
        self.raw(b"\nendobj\n")
    }

    fn write_stream(&mut self, id: u32, dict: &[u8], data: &[u8]) -> Result<()> {
        let offset = self.current_offset();
        self.offsets[(id - 1) as usize] = offset;
        self.raw(format!("{id} 0 obj\n").as_bytes())?;
        self.raw(dict)?;
        self.raw(data)?;
        self.raw(b"\nendstream\nendobj\n")
    }
}

fn prepare_jpeg(bytes: &[u8]) -> Result<(Vec<u8>, u32, u32, &'static str)> {
    if bytes.starts_with(b"\xff\xd8") {
        if let Some((width, height, components)) = jpeg_sof(bytes) {
            let colorspace = match components {
                1 => "/DeviceGray",
                3 => "/DeviceRGB",
                _ => "",
            };
            if !colorspace.is_empty() {
                return Ok((bytes.to_vec(), width, height, colorspace));
            }
        }
    }
    let decoded = image::load_from_memory(bytes).context("decoding page image")?;
    let rgb = decoded.to_rgb8();
    let (width, height) = (rgb.width(), rgb.height());
    let mut jpeg = Vec::new();
    let encoder = image::codecs::jpeg::JpegEncoder::new_with_quality(&mut jpeg, 92);
    image::DynamicImage::ImageRgb8(rgb)
        .write_with_encoder(encoder)
        .context("re-encoding page image")?;
    Ok((jpeg, width, height, "/DeviceRGB"))
}

fn jpeg_sof(bytes: &[u8]) -> Option<(u32, u32, u8)> {
    let mut i = 2usize;
    while i + 4 <= bytes.len() {
        if bytes[i] != 0xFF {
            i += 1;
            continue;
        }
        let marker = bytes[i + 1];
        if marker == 0xFF || marker == 0x01 || (0xD0..=0xD8).contains(&marker) {
            i += 2;
            continue;
        }
        if marker == 0xD9 || marker == 0xDA {
            return None;
        }
        if (0xC0..=0xCF).contains(&marker) && marker != 0xC4 && marker != 0xC8 && marker != 0xCC {
            if i + 9 > bytes.len() {
                return None;
            }
            let height = u16::from_be_bytes([bytes[i + 5], bytes[i + 6]]) as u32;
            let width = u16::from_be_bytes([bytes[i + 7], bytes[i + 8]]) as u32;
            return Some((width, height, bytes[i + 9]));
        }
        let length = u16::from_be_bytes([bytes[i + 2], bytes[i + 3]]) as usize;
        i += 2 + length;
    }
    None
}

fn chrono_pdf_date() -> String {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    let days = now / 86_400;
    let (year, month, day) = civil_from_days(days as i64);
    format!("{year:04}{month:02}{day:02}000000Z")
}

fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let year = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if month <= 2 { year + 1 } else { year }, month, day)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn png_bytes(width: u32, height: u32, r: u8) -> Vec<u8> {
        let mut png = Vec::new();
        let buffer = image::RgbaImage::from_pixel(width, height, image::Rgba([r, 128, 200, 255]));
        image::DynamicImage::ImageRgba8(buffer)
            .write_to(&mut std::io::Cursor::new(&mut png), image::ImageFormat::Png)
            .unwrap();
        png
    }

    #[test]
    fn writes_valid_pdf_with_xref_offsets() {
        let path = std::env::temp_dir().join(format!("mdrs-test-{}.pdf", std::process::id()));
        let mut writer = PdfWriter::create(&path).unwrap();
        writer.add_page(&png_bytes(40, 60, 10)).unwrap();
        writer.add_page(&png_bytes(30, 20, 200)).unwrap();
        writer.finish().unwrap();

        let bytes = std::fs::read(&path).unwrap();
        assert!(bytes.starts_with(b"%PDF-1.5"));
        assert!(bytes.ends_with(b"%%EOF\n"));

        let startxref = bytes
            .windows(10)
            .rfind(|w| w == b"startxref\n")
            .map(|w| {
                let offset = w.as_ptr() as usize - bytes.as_ptr() as usize + 10;
                let tail = &bytes[offset..];
                let end = tail.iter().position(|b| *b == b'\n').unwrap();
                String::from_utf8_lossy(&tail[..end]).parse::<usize>().unwrap()
            })
            .unwrap();
        assert_eq!(&bytes[startxref..startxref + 4], b"xref");

        let xref = &bytes[startxref..];
        let text = String::from_utf8_lossy(xref);
        for (index, line) in text.lines().skip(3).take(9).enumerate() {
            let offset: usize = line[..10].parse().unwrap();
            let id = index + 1;
            assert_eq!(&bytes[offset..offset + 7], format!("{id} 0 obj").as_bytes());
        }

        std::fs::remove_file(&path).unwrap();
    }

    #[test]
    fn parses_jpeg_sof() {
        let jpeg = png_bytes(12, 34, 5);
        let mut jpeg_out = Vec::new();
        let decoded = image::load_from_memory(&jpeg).unwrap();
        image::DynamicImage::ImageRgb8(decoded.to_rgb8())
            .write_with_encoder(image::codecs::jpeg::JpegEncoder::new(&mut jpeg_out))
            .unwrap();
        let (width, height, components) = jpeg_sof(&jpeg_out).unwrap();
        assert_eq!((width, height, components), (12, 34, 3));
    }
}

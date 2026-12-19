use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

pub fn fit(s: &str, width: usize) -> String {
    if width == 0 {
        return String::new();
    }
    let count = s.chars().count();
    if count <= width {
        return s.to_string();
    }
    if width == 1 {
        return "…".to_string();
    }
    let mut out: String = s.chars().take(width - 1).collect();
    out.push('…');
    out
}

pub fn fit_tail(s: &str, width: usize) -> String {
    if width == 0 {
        return String::new();
    }
    let count = s.chars().count();
    if count <= width {
        return s.to_string();
    }
    if width == 1 {
        return "…".to_string();
    }
    let skip = count - (width - 1);
    let mut out = String::from("…");
    out.extend(s.chars().skip(skip));
    out
}

/// Strip BBCode/HTML so Nexus descriptions read cleanly in the terminal.
pub fn clean_markup(src: &str) -> String {
    let mut out = String::with_capacity(src.len());
    let bytes: Vec<char> = src.chars().collect();
    let mut i = 0usize;
    while i < bytes.len() {
        let c = bytes[i];
        if c == '[' {
            let mut j = i + 1;
            let mut ok = false;
            while j < bytes.len() && j - i < 400 {
                if bytes[j] == ']' {
                    ok = true;
                    break;
                }
                if bytes[j] == '\n' {
                    break;
                }
                j += 1;
            }
            if ok {
                i = j + 1;
                continue;
            }
        }
        if c == '<' {
            let mut j = i + 1;
            let mut ok = false;
            while j < bytes.len() && j - i < 80 {
                if bytes[j] == '>' {
                    ok = true;
                    break;
                }
                j += 1;
            }
            if ok {
                let tag: String = bytes[i + 1..j].iter().collect();
                let t = tag.trim().to_lowercase();
                if t == "br" || t == "br/" || t == "br /" || t == "/p" || t == "p" {
                    out.push('\n');
                }
                i = j + 1;
                continue;
            }
        }
        if c == '&' {
            let rest: String = bytes[i..].iter().take(8).collect();
            let lower = rest.to_lowercase();
            let mut consumed = 0usize;
            if lower.starts_with("&nbsp;") {
                out.push(' ');
                consumed = 6;
            } else if lower.starts_with("&amp;") {
                out.push('&');
                consumed = 5;
            } else if lower.starts_with("&lt;") {
                out.push('<');
                consumed = 4;
            } else if lower.starts_with("&gt;") {
                out.push('>');
                consumed = 4;
            } else if lower.starts_with("&quot;") {
                out.push('"');
                consumed = 6;
            } else if lower.starts_with("&#39;") {
                out.push('\'');
                consumed = 5;
            }
            if consumed > 0 {
                i += consumed;
                continue;
            }
        }
        out.push(c);
        i += 1;
    }
    let mut cleaned = String::with_capacity(out.len());
    let mut blank = 0;
    for line in out.lines() {
        let trimmed = line.trim_end();
        if trimmed.trim().is_empty() {
            blank += 1;
            if blank <= 2 {
                cleaned.push('\n');
            }
        } else {
            blank = 0;
            cleaned.push_str(trimmed);
            cleaned.push('\n');
        }
    }
    cleaned.trim().to_string()
}

pub fn wrap(text: &str, width: usize) -> Vec<String> {
    let width = width.max(8);
    let mut out = Vec::new();
    for paragraph in text.split('\n') {
        let trimmed = paragraph.trim_end();
        if trimmed.is_empty() {
            out.push(String::new());
            continue;
        }
        let mut line = String::new();
        for word in trimmed.split_whitespace() {
            let word = fit(word, width);
            let wlen = word.chars().count();
            let llen = line.chars().count();
            if line.is_empty() {
                line = word;
            } else if llen + 1 + wlen <= width {
                line.push(' ');
                line.push_str(&word);
            } else {
                out.push(std::mem::take(&mut line));
                line = word;
            }
        }
        if !line.is_empty() {
            out.push(line);
        }
    }
    if out.is_empty() {
        out.push(String::new());
    }
    out
}

pub fn human_num(n: u64) -> String {
    if n >= 1_000_000_000 {
        format!("{:.1}B", n as f64 / 1_000_000_000.0)
    } else if n >= 1_000_000 {
        format!("{:.1}M", n as f64 / 1_000_000.0)
    } else if n >= 10_000 {
        format!("{:.0}k", n as f64 / 1_000.0)
    } else if n >= 1_000 {
        format!("{:.1}k", n as f64 / 1_000.0)
    } else {
        n.to_string()
    }
}

pub fn shorten_home(path: &str) -> String {
    if let Ok(home) = std::env::var("HOME") {
        if let Some(rest) = path.strip_prefix(&home) {
            return format!("~{rest}");
        }
    }
    path.to_string()
}

pub fn mtime_secs(path: &Path) -> Option<u64> {
    let meta = std::fs::metadata(path).ok()?;
    let modified = meta.modified().ok()?;
    modified.duration_since(UNIX_EPOCH).ok().map(|d| d.as_secs())
}

pub fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub fn ago(secs: u64) -> String {
    let now = now_secs();
    if now <= secs {
        return "now".into();
    }
    let d = now - secs;
    if d < 60 {
        format!("{d}s ago")
    } else if d < 3600 {
        format!("{}m ago", d / 60)
    } else if d < 86_400 {
        format!("{}h ago", d / 3600)
    } else {
        format!("{}d ago", d / 86_400)
    }
}

/// Unix seconds -> "12-18 12:33" in the offset supplied (seconds east of UTC).
pub fn fmt_datetime(secs: u64, tz_offset: i64) -> String {
    let local = secs as i64 + tz_offset;
    let days = local.div_euclid(86_400);
    let rem = local.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let _ = y;
    format!("{m:02}-{d:02} {hh:02}:{mm:02}")
}

pub fn fmt_clock(secs: u64, tz_offset: i64) -> String {
    let local = secs as i64 + tz_offset;
    let rem = local.rem_euclid(86_400);
    format!("{:02}:{:02}", rem / 3600, (rem % 3600) / 60)
}

/// Unix seconds -> "YYYYMMDD-HHMMSS" in the offset supplied (seconds east of
/// UTC), used for per-session launch log names.
pub fn fmt_log_stamp(secs: u64, tz_offset: i64) -> String {
    let local = secs as i64 + tz_offset;
    let days = local.div_euclid(86_400);
    let rem = local.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let ss = rem % 60;
    format!("{y:04}{m:02}{d:02}-{hh:02}{mm:02}{ss:02}")
}

fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (y + if m <= 2 { 1 } else { 0 }, m, d)
}

pub fn tz_offset_secs() -> i64 {
    let out = std::process::Command::new("date")
        .arg("+%z")
        .output()
        .ok();
    let Some(out) = out else { return 0 };
    let text = String::from_utf8_lossy(&out.stdout);
    let s = text.trim();
    if s.len() < 5 {
        return 0;
    }
    let sign = if s.starts_with('-') { -1 } else { 1 };
    let hh: i64 = s[1..3].parse().unwrap_or(0);
    let mm: i64 = s[3..5].parse().unwrap_or(0);
    sign * (hh * 3600 + mm * 60)
}

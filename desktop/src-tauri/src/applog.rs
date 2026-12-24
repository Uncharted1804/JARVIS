//! `%LOCALAPPDATA%\JARVIS\logs\desktop.log`, rotating (ADR-0012). It records what the
//! app did (Bridge started, restarted, why it stopped, hotkey registration), never a
//! token, message content or transcript. The token is a `Secret`, whose Debug and
//! Display print "[redacted]"; any registered secret is also scrubbed from every line.

use std::fmt;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

pub const MAX_BYTES: u64 = 1024 * 1024;
pub const KEEP: usize = 3;

/// A value that must never reach a log line.
#[derive(Clone, PartialEq, Eq)]
pub struct Secret(String);

impl Secret {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }
    /// Only for handing it to the webview through the `bridge_config` command.
    pub fn expose(&self) -> &str {
        &self.0
    }
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[redacted]")
    }
}

impl fmt::Display for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[redacted]")
    }
}

pub struct Log {
    path: PathBuf,
    file: Option<File>,
    secrets: Vec<String>,
}

impl Log {
    pub fn new(path: PathBuf) -> Self {
        Self {
            path,
            file: None,
            secrets: Vec::new(),
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// From now on this value is replaced by "[redacted]" in every line.
    pub fn register_secret(&mut self, s: &Secret) {
        if s.0.len() >= 8 && !self.secrets.contains(&s.0) {
            self.secrets.push(s.0.clone());
        }
    }

    pub fn scrub(&self, line: &str) -> String {
        let mut out = line.to_string();
        for s in &self.secrets {
            out = out.replace(s.as_str(), "[redacted]");
        }
        out
    }

    fn rotate_if_needed(&mut self) {
        let big = fs::metadata(&self.path)
            .map(|m| m.len() >= MAX_BYTES)
            .unwrap_or(false);
        if !big {
            return;
        }
        self.file = None;
        for i in (1..KEEP).rev() {
            let from = rotated(&self.path, i);
            if from.exists() {
                let _ = fs::rename(&from, rotated(&self.path, i + 1));
            }
        }
        let _ = fs::rename(&self.path, rotated(&self.path, 1));
    }

    pub fn write(&mut self, level: &str, msg: &str) {
        self.rotate_if_needed();
        if self.file.is_none() {
            if let Some(dir) = self.path.parent() {
                let _ = fs::create_dir_all(dir);
            }
            self.file = OpenOptions::new()
                .create(true)
                .append(true)
                .open(&self.path)
                .ok();
        }
        let line = format!("{} {level} {}\n", timestamp(), self.scrub(msg));
        if let Some(f) = self.file.as_mut() {
            let _ = f.write_all(line.as_bytes());
            let _ = f.flush();
        }
    }
}

fn rotated(path: &Path, i: usize) -> PathBuf {
    let mut s = path.as_os_str().to_owned();
    s.push(format!(".{i}"));
    PathBuf::from(s)
}

fn timestamp() -> String {
    let d = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let secs = d.as_secs();
    let (h, m, s) = ((secs / 3600) % 24, (secs / 60) % 60, secs % 60);
    format!(
        "{}T{h:02}:{m:02}:{s:02}.{:03}Z",
        civil_date(secs / 86400),
        d.subsec_millis()
    )
}

/// Days since 1970-01-01 as YYYY-MM-DD (Howard Hinnant's algorithm).
fn civil_date(days: u64) -> String {
    let z = days as i64 + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = yoe + era * 400 + i64::from(m <= 2);
    format!("{y:04}-{m:02}-{d:02}")
}

static LOG: OnceLock<Mutex<Log>> = OnceLock::new();

pub fn init(path: PathBuf) {
    let _ = LOG.set(Mutex::new(Log::new(path)));
}

pub fn register_secret(s: &Secret) {
    if let Some(l) = LOG.get() {
        if let Ok(mut l) = l.lock() {
            l.register_secret(s);
        }
    }
}

pub fn write(level: &str, msg: &str) {
    if let Some(l) = LOG.get() {
        if let Ok(mut l) = l.lock() {
            l.write(level, msg);
        }
    }
}

pub fn info(msg: impl AsRef<str>) {
    write("INFO", msg.as_ref());
}

pub fn warn(msg: impl AsRef<str>) {
    write("WARN", msg.as_ref());
}

pub fn error(msg: impl AsRef<str>) {
    write("ERROR", msg.as_ref());
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tmp(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("jarvis-log-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir.join("desktop.log")
    }

    #[test]
    fn a_secret_never_prints() {
        let s = Secret::new("tok-3f9a7c1e5b2d4a6f8e0c");
        assert_eq!(format!("{s}"), "[redacted]");
        assert_eq!(format!("{s:?}"), "[redacted]");
        assert_eq!(format!("{:?}", Some(s.clone())), "Some([redacted])");
        assert_eq!(s.expose(), "tok-3f9a7c1e5b2d4a6f8e0c");
    }

    #[test]
    fn a_registered_secret_is_scrubbed_from_every_line() {
        let path = tmp("scrub");
        let mut log = Log::new(path.clone());
        let s = Secret::new("tok-3f9a7c1e5b2d4a6f8e0c");
        log.register_secret(&s);
        log.write("INFO", "bridge ready; token tok-3f9a7c1e5b2d4a6f8e0c read");
        log.write("INFO", &format!("config {:?}", s));
        let text = fs::read_to_string(&path).unwrap();
        assert!(!text.contains("tok-3f9a7c1e5b2d4a6f8e0c"), "{text}");
        assert_eq!(text.matches("[redacted]").count(), 2);
    }

    #[test]
    fn it_rotates_and_keeps_three() {
        let path = tmp("rotate");
        let mut log = Log::new(path.clone());
        let chunk = "x".repeat(64 * 1024);
        for _ in 0..(4 * 17) {
            log.write("INFO", &chunk);
        }
        assert!(path.exists());
        assert!(rotated(&path, 1).exists() && rotated(&path, 2).exists());
        assert!(rotated(&path, 3).exists());
        assert!(!rotated(&path, 4).exists());
        assert!(fs::metadata(&path).unwrap().len() < MAX_BYTES + 70 * 1024);
    }

    #[test]
    fn dates() {
        assert_eq!(civil_date(0), "1970-01-01");
        assert_eq!(civil_date(20_811), "2026-12-24");
    }
}

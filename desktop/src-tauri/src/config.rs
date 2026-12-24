//! The app's own settings: `%LOCALAPPDATA%\JARVIS\desktop.json` (ADR-0012). Missing
//! fields take their defaults; a missing file is the defaults. The app writes it back
//! only to remember choices (full screen or window, autostart set up), and then only the
//! fields that differ from the defaults, so a later default reaches existing installs.
//! A UTF-8 byte-order mark (Notepad can save one) is accepted.

use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

pub const BRIDGE_PORT: u16 = 8765;
pub const DEFAULT_HOTKEY: &str = "Ctrl+Alt+Shift+J";
/// Tried when the configured summon hotkey can't be registered.
pub const FALLBACK_HOTKEY: &str = "Ctrl+Alt+Shift+Space";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum Corner {
    TopLeft,
    TopRight,
    BottomLeft,
    BottomRight,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct DesktopConfig {
    /// The JARVIS repository (where `uv run python -m jarvis` runs). Default: the folder
    /// this app was built from.
    pub repo_root: PathBuf,
    /// Full path to uv.exe; empty: found on PATH or in the standard install folders.
    pub uv_path: Option<PathBuf>,
    /// Shows and focuses JARVIS from any app (Tauri global-shortcut syntax). If it can't
    /// be registered (another app holds it), Ctrl+Alt+Shift+Space is tried instead.
    pub summon_hotkey: String,
    /// Start in the tray (no window) when launched at sign-in.
    pub start_hidden_at_sign_in: bool,
    /// Full screen (true) or a normal window: remembered from Esc and the tray item.
    pub fullscreen: bool,
    /// Where the orb sits while the main window is hidden.
    pub orb_corner: Corner,
    /// WebView2 GPU acceleration. On by default: off saves ~115 MB of private memory
    /// (the GPU process) but costs CPU while the HUD is visible; the owner chose the CPU
    /// (ADR-0012). Takes effect at the next start.
    pub webview_gpu: bool,
    /// Autostart was switched on after the first launch (the tray can turn it off).
    pub autostart_set_up: bool,
    /// The one-time "still running in the tray" notice was shown.
    pub tray_notice_shown: bool,
}

impl Default for DesktopConfig {
    fn default() -> Self {
        Self {
            repo_root: default_repo_root(),
            uv_path: None,
            summon_hotkey: DEFAULT_HOTKEY.into(),
            start_hidden_at_sign_in: false,
            fullscreen: true,
            orb_corner: Corner::BottomRight,
            webview_gpu: true,
            autostart_set_up: false,
            tray_notice_shown: false,
        }
    }
}

/// `desktop/src-tauri` at build time, two levels up: the repo.
pub fn default_repo_root() -> PathBuf {
    let here = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    here.parent()
        .and_then(Path::parent)
        .map(Path::to_path_buf)
        .unwrap_or(here)
}

/// `%LOCALAPPDATA%\JARVIS`, the per-user folder the Bridge also uses.
pub fn app_data_dir() -> PathBuf {
    let base = std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir);
    base.join("JARVIS")
}

pub fn config_path() -> PathBuf {
    app_data_dir().join("desktop.json")
}

pub fn token_path() -> PathBuf {
    app_data_dir().join("session.token")
}

impl DesktopConfig {
    pub fn parse(text: &str) -> Result<Self, String> {
        let text = text.strip_prefix('\u{feff}').unwrap_or(text);
        let cfg: Self = serde_json::from_str(text).map_err(|e| format!("desktop.json: {e}"))?;
        cfg.validate()?;
        Ok(cfg)
    }

    pub fn validate(&self) -> Result<(), String> {
        if self.summon_hotkey.trim().is_empty() {
            return Err("desktop.json: summon_hotkey is empty".into());
        }
        Ok(())
    }

    /// The config file, or the defaults if it doesn't exist. A broken file is reported
    /// and the defaults are used (the app must still start).
    pub fn load(path: &Path) -> (Self, Option<String>) {
        match std::fs::read_to_string(path) {
            Ok(text) => match Self::parse(&text) {
                Ok(cfg) => (cfg, None),
                Err(e) => (Self::default(), Some(e)),
            },
            Err(_) => (Self::default(), None),
        }
    }

    pub fn save(&self, path: &Path) -> std::io::Result<()> {
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let text =
            serde_json::to_string_pretty(&self.non_defaults()).map_err(std::io::Error::other)?;
        let tmp = path.with_extension("json.tmp");
        std::fs::write(&tmp, text)?;
        std::fs::rename(tmp, path)
    }

    /// The fields that differ from the defaults (what `save` writes).
    pub fn non_defaults(&self) -> serde_json::Map<String, serde_json::Value> {
        let mine = serde_json::to_value(self).unwrap_or_default();
        let base = serde_json::to_value(Self::default()).unwrap_or_default();
        match (mine, base) {
            (serde_json::Value::Object(m), serde_json::Value::Object(b)) => {
                m.into_iter().filter(|(k, v)| b.get(k) != Some(v)).collect()
            }
            _ => serde_json::Map::new(),
        }
    }

    /// The repo looks like JARVIS: `backend/jarvis` and `pyproject.toml` are there.
    pub fn check_repo(&self) -> Result<(), String> {
        let ok = self.repo_root.join("backend").join("jarvis").is_dir()
            && self.repo_root.join("pyproject.toml").is_file();
        if ok {
            Ok(())
        } else {
            Err(format!(
                "The JARVIS folder wasn't found at {}. Set \"repo_root\" in {} and restart JARVIS.",
                self.repo_root.display(),
                config_path().display()
            ))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_object_is_the_defaults() {
        let cfg = DesktopConfig::parse("{}").unwrap();
        assert_eq!(cfg, DesktopConfig::default());
        assert_eq!(cfg.summon_hotkey, "Ctrl+Alt+Shift+J");
        assert!(cfg.fullscreen);
        assert_eq!(cfg.orb_corner, Corner::BottomRight);
        assert!(cfg.webview_gpu);
    }

    #[test]
    fn fields_are_read() {
        let cfg = DesktopConfig::parse(
            r#"{"repo_root": "D:\\code\\JARVIS", "summon_hotkey": "Ctrl+Shift+J",
                "start_hidden_at_sign_in": true, "fullscreen": false, "orb_corner": "top-left"}"#,
        )
        .unwrap();
        assert_eq!(cfg.repo_root, PathBuf::from(r"D:\code\JARVIS"));
        assert_eq!(cfg.summon_hotkey, "Ctrl+Shift+J");
        assert!(cfg.start_hidden_at_sign_in);
        assert!(!cfg.fullscreen);
        assert_eq!(cfg.orb_corner, Corner::TopLeft);
    }

    #[test]
    fn unknown_fields_and_bad_values_are_errors() {
        assert!(DesktopConfig::parse(r#"{"repo_rot": "x"}"#).is_err());
        assert!(DesktopConfig::parse(r#"{"orb_corner": "middle"}"#).is_err());
        assert!(DesktopConfig::parse(r#"{"summon_hotkey": "  "}"#).is_err());
        assert!(DesktopConfig::parse("not json").is_err());
    }

    #[test]
    fn a_broken_file_falls_back_to_the_defaults_with_a_reason() {
        let dir = std::env::temp_dir().join(format!("jarvis-cfg-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("desktop.json");
        std::fs::write(&path, "{ broken").unwrap();
        let (cfg, err) = DesktopConfig::load(&path);
        assert_eq!(cfg, DesktopConfig::default());
        assert!(err.unwrap().starts_with("desktop.json:"));
        let missing = DesktopConfig::load(&dir.join("nope.json"));
        assert!(missing.1.is_none());
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn save_then_load_round_trips() {
        let dir = std::env::temp_dir().join(format!("jarvis-cfg-rt-{}", std::process::id()));
        let path = dir.join("desktop.json");
        let cfg = DesktopConfig {
            fullscreen: false,
            autostart_set_up: true,
            ..Default::default()
        };
        cfg.save(&path).unwrap();
        assert_eq!(DesktopConfig::load(&path), (cfg, None));
        // Only the changed fields are written: a later default reaches this install.
        let text = std::fs::read_to_string(&path).unwrap();
        let v: serde_json::Value = serde_json::from_str(&text).unwrap();
        let keys: Vec<_> = v.as_object().unwrap().keys().cloned().collect();
        assert_eq!(keys, ["autostart_set_up", "fullscreen"]);
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn a_utf8_bom_is_accepted() {
        // Notepad can save UTF-8 with a byte-order mark.
        let dir = std::env::temp_dir().join(format!("jarvis-cfg-bom-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("desktop.json");
        std::fs::write(
            &path,
            b"\xEF\xBB\xBF{\"summon_hotkey\": \"Ctrl+Shift+F12\"}\r\n",
        )
        .unwrap();
        let (cfg, err) = DesktopConfig::load(&path);
        assert!(err.is_none(), "{err:?}");
        assert_eq!(cfg.summon_hotkey, "Ctrl+Shift+F12");
        std::fs::remove_dir_all(dir).ok();
    }

    #[test]
    fn the_default_repo_is_this_checkout() {
        let cfg = DesktopConfig::default();
        assert!(cfg.check_repo().is_ok(), "{}", cfg.repo_root.display());
        let wrong = DesktopConfig {
            repo_root: PathBuf::from(r"C:\definitely\not\here"),
            ..Default::default()
        };
        let msg = wrong.check_repo().unwrap_err();
        assert!(msg.contains("repo_root") && msg.contains(r"C:\definitely\not\here"));
    }
}

//! The summon hotkey (default Ctrl+Alt+Shift+J, then Ctrl+Alt+Shift+Space if another app
//! holds it; global-shortcut plugin). The Bridge's pynput listener owns Ctrl+Alt+J (talk),
//! K and M, so those are refused here. It matches exact modifiers, so Ctrl+Alt+Shift+J
//! doesn't also start push-to-talk.

use tauri_plugin_global_shortcut::Shortcut;

/// Held by the Bridge (backend/jarvis/voice/hotkeys): never the summon key.
pub const BRIDGE_KEYS: [&str; 3] = ["Ctrl+Alt+J", "Ctrl+Alt+K", "Ctrl+Alt+M"];

pub fn parse(spec: &str) -> Result<Shortcut, String> {
    let s: Shortcut = spec
        .parse()
        .map_err(|e| format!("summon_hotkey \"{spec}\" isn't a valid shortcut ({e})"))?;
    for taken in BRIDGE_KEYS {
        let t: Shortcut = taken.parse().map_err(|e| format!("{e}"))?;
        if t == s {
            return Err(format!(
                "summon_hotkey \"{spec}\" is the Bridge's {taken}; choose another"
            ));
        }
    }
    if s.mods.is_empty() {
        return Err(format!(
            "summon_hotkey \"{spec}\" needs a modifier (Ctrl, Alt, Shift or Win)"
        ));
    }
    Ok(s)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_default_parses() {
        assert!(parse(crate::config::DEFAULT_HOTKEY).is_ok());
        assert!(parse(crate::config::FALLBACK_HOTKEY).is_ok());
        assert!(parse("Ctrl+Alt+Space").is_ok());
        assert!(parse("ctrl+shift+j").is_ok());
    }

    #[test]
    fn the_bridges_keys_and_bare_keys_are_refused() {
        for k in ["Ctrl+Alt+J", "alt+ctrl+k", "CONTROL+ALT+M"] {
            assert!(parse(k).unwrap_err().contains("Bridge"), "{k}");
        }
        assert!(parse("Space").unwrap_err().contains("modifier"));
        assert!(parse("Ctrl+Alt+Nope").is_err());
    }
}

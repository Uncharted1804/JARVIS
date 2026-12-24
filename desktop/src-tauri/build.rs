fn main() {
    // Only these app commands can be called from a webview, and only where a capability
    // (capabilities/*.json) allows them (ADR-0012).
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "bridge_status",
            "bridge_config",
            "restart_bridge",
            "face_connected",
            "face_state",
            "toggle_fullscreen",
            "show_main",
        ]),
    ))
    .expect("failed to run the Tauri build script");
}

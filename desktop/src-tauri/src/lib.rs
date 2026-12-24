//! JARVIS on Windows (Phase 5c, ADR-0012): the Face in a native window over Windows (not
//! a shell replacement), the Bridge started and supervised here, a tray, a summon hotkey,
//! an always-on-top orb while hidden, and one instance only.

pub mod applog;
pub mod bridge;
pub mod config;
pub mod hotkey;
pub mod procs;

use bridge::{Status, Supervisor};
use config::DesktopConfig;
use serde::Serialize;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent};
use tauri::webview::NewWindowResponse;
use tauri::{
    AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, RunEvent, Url, WebviewUrl,
    WebviewWindow, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_autostart::ManagerExt as _;
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

const MAIN: &str = "main";
const ORB: &str = "orb";
const TRAY: &str = "jarvis-tray";
const ORB_SIZE: u32 = 88;
const ORB_MARGIN: i32 = 24;
/// The Face's states that show the orb while the main window is hidden.
const ORB_STATES: [&str; 5] = [
    "listening",
    "transcribing",
    "thinking",
    "executing",
    "speaking",
];

#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct Args {
    pub hidden: bool,
    pub autostart: bool,
    pub self_test: bool,
}

pub fn parse_args<I: IntoIterator<Item = String>>(args: I) -> Args {
    let mut a = Args::default();
    for arg in args {
        match arg.as_str() {
            "--hidden" => a.hidden = true,
            "--autostart" => a.autostart = true,
            "--self-test" => a.self_test = true,
            _ => {}
        }
    }
    a
}

struct Face {
    connected: bool,
    state: String,
}

struct AppState {
    sup: Supervisor,
    cfg: Mutex<DesktopConfig>,
    face: Mutex<Face>,
    quitting: AtomicBool,
    /// The summon hotkey that registered (the configured one or the fallback).
    summon: Mutex<Option<String>>,
}

impl AppState {
    fn save_cfg(&self, change: impl FnOnce(&mut DesktopConfig)) {
        if let Ok(mut c) = self.cfg.lock() {
            change(&mut c);
            if let Err(e) = c.save(&config::config_path()) {
                applog::warn(format!("desktop.json not saved: {e}"));
            }
        }
    }
}

#[derive(Serialize)]
struct BridgeConfig {
    url: String,
    token: String,
}

#[tauri::command]
fn bridge_status(st: tauri::State<'_, Arc<AppState>>) -> Status {
    st.sup.status()
}

/// The Bridge's address and this launch's token, for the Face. Never logged, never in a
/// URL: the Face sends it as the WebSocket's first message.
#[tauri::command]
fn bridge_config(st: tauri::State<'_, Arc<AppState>>) -> Result<BridgeConfig, String> {
    let (url, token) = st
        .sup
        .config()
        .ok_or_else(|| "the Bridge isn't ready".to_string())?;
    Ok(BridgeConfig {
        url,
        token: token.expose().to_string(),
    })
}

#[tauri::command]
fn restart_bridge(st: tauri::State<'_, Arc<AppState>>) {
    applog::info("bridge: Restart Bridge pressed");
    st.sup.restart();
}

#[tauri::command]
fn face_connected(st: tauri::State<'_, Arc<AppState>>, connected: bool) {
    if let Ok(mut f) = st.face.lock() {
        if f.connected != connected {
            applog::info(format!(
                "face: {}",
                if connected {
                    "connected"
                } else {
                    "disconnected"
                }
            ));
        }
        f.connected = connected;
    }
}

#[tauri::command]
fn face_state(app: AppHandle, st: tauri::State<'_, Arc<AppState>>, state: String) {
    if !state.chars().all(|c| c.is_ascii_lowercase()) || state.len() > 16 {
        return;
    }
    if let Ok(mut f) = st.face.lock() {
        f.state = state.clone();
    }
    let _ = app.emit_to(ORB, "orb-state", state);
    update_orb(&app);
}

#[tauri::command]
fn toggle_fullscreen(app: AppHandle) {
    toggle_fullscreen_now(&app);
}

#[tauri::command]
fn show_main(app: AppHandle) {
    show_main_now(&app);
}

fn main_window(app: &AppHandle) -> Option<WebviewWindow> {
    app.get_webview_window(MAIN)
}

fn show_main_now(app: &AppHandle) {
    if let Some(w) = main_window(app) {
        set_active(&w, true);
        let _ = w.unminimize();
        let _ = w.show();
        let _ = w.set_focus();
    }
    update_orb(app);
}

fn hide_main(app: &AppHandle) {
    if let Some(w) = main_window(app) {
        let _ = w.hide();
        set_active(&w, false);
    }
    update_orb(app);
}

/// A hidden window's WebView is told so: `IsVisible` false (WebView2 then stops drawing
/// the page: no animation frames, so no CPU for the reactor or the orb's pulse) and the
/// low memory target (Microsoft's documented way to shrink an inactive WebView). A shown
/// one goes back to visible and normal. Nothing is unloaded: the page's script keeps
/// running and its WebSocket stays connected.
fn set_active(w: &WebviewWindow, active: bool) {
    #[cfg(windows)]
    {
        let _ = w.with_webview(move |wv| {
            use webview2_com::Microsoft::Web::WebView2::Win32::{
                ICoreWebView2_19, COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW,
                COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL,
            };
            use windows_core::Interface;
            let level = if active {
                COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL
            } else {
                COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW
            };
            // SAFETY: COM calls on the webview's own controller, on its thread.
            unsafe {
                let controller = wv.controller();
                let _ = controller.SetIsVisible(active);
                if let Ok(core) = controller.CoreWebView2() {
                    if let Ok(v19) = core.cast::<ICoreWebView2_19>() {
                        let _ = v19.SetMemoryUsageTargetLevel(level);
                    }
                }
            }
        });
    }
}

/// The orb shows only while the main window is hidden and JARVIS is busy.
fn update_orb(app: &AppHandle) {
    let Some(orb) = app.get_webview_window(ORB) else {
        return;
    };
    let hidden = main_window(app)
        .map(|w| !w.is_visible().unwrap_or(true))
        .unwrap_or(false);
    let busy = app
        .try_state::<Arc<AppState>>()
        .and_then(|st| {
            st.face
                .lock()
                .ok()
                .map(|f| ORB_STATES.contains(&f.state.as_str()))
        })
        .unwrap_or(false);
    let want = hidden && busy;
    if orb.is_visible().unwrap_or(false) != want {
        set_active(&orb, want);
        let _ = if want { orb.show() } else { orb.hide() };
        applog::info(if want { "orb: shown" } else { "orb: hidden" });
    }
}

fn place_on_primary(w: &WebviewWindow) {
    if let Ok(Some(m)) = w.primary_monitor() {
        let p = m.position();
        let s = m.size();
        let (ww, wh) = (
            (s.width as f64 * 0.75) as u32,
            (s.height as f64 * 0.8) as u32,
        );
        let _ = w.set_size(PhysicalSize::new(ww, wh));
        let _ = w.set_position(PhysicalPosition::new(
            p.x + (s.width - ww) as i32 / 2,
            p.y + (s.height - wh) as i32 / 2,
        ));
    }
}

fn toggle_fullscreen_now(app: &AppHandle) {
    let Some(w) = main_window(app) else { return };
    let full = !w.is_fullscreen().unwrap_or(false);
    if !full {
        let _ = w.set_fullscreen(false);
        place_on_primary(&w);
    } else {
        place_on_primary(&w);
        let _ = w.set_fullscreen(true);
    }
    if let Some(st) = app.try_state::<Arc<AppState>>() {
        st.save_cfg(|c| c.fullscreen = full);
    }
    applog::info(format!(
        "window: {}",
        if full { "full screen" } else { "windowed" }
    ));
}

fn orb_position(app: &AppHandle, corner: config::Corner) -> Option<PhysicalPosition<i32>> {
    let m = app.primary_monitor().ok().flatten()?;
    let area = m.work_area();
    let scale = m.scale_factor();
    let size = (ORB_SIZE as f64 * scale) as i32;
    let margin = (ORB_MARGIN as f64 * scale) as i32;
    let (l, t) = (area.position.x, area.position.y);
    let (r, b) = (l + area.size.width as i32, t + area.size.height as i32);
    Some(match corner {
        config::Corner::TopLeft => PhysicalPosition::new(l + margin, t + margin),
        config::Corner::TopRight => PhysicalPosition::new(r - size - margin, t + margin),
        config::Corner::BottomLeft => PhysicalPosition::new(l + margin, b - size - margin),
        config::Corner::BottomRight => PhysicalPosition::new(r - size - margin, b - size - margin),
    })
}

/// Only the app's own pages load in the webviews; web links open in the default browser.
fn allowed_in_app(url: &Url) -> bool {
    match url.scheme() {
        "tauri" | "ipc" | "about" | "data" => true,
        "http" | "https" => {
            let host = url.host_str().unwrap_or("");
            host == "tauri.localhost"
                || host == "ipc.localhost"
                || (cfg!(debug_assertions) && host == "localhost" && url.port() == Some(5173))
        }
        _ => false,
    }
}

/// Open an http(s) link in the default browser, outside the app's job: a helper copy of
/// this exe (`--open-url <url>`, the URL as one argument, no shell) is started with
/// CREATE_BREAKAWAY_FROM_JOB and opens it, so the browser it starts outlives JARVIS.
fn open_outside(url: &Url) {
    if !matches!(url.scheme(), "http" | "https") {
        return;
    }
    let helper = std::env::current_exe().and_then(|exe| {
        procs::spawn_outside_job(
            std::process::Command::new(exe)
                .arg(OPEN_URL_ARG)
                .arg(url.as_str())
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null()),
        )
    });
    if let Err(e) = helper {
        applog::warn(format!(
            "link helper not started ({e}); opening it from the app"
        ));
        if let Err(e) = tauri_plugin_opener::open_url(url.as_str(), None::<&str>) {
            applog::warn(format!("link not opened: {e}"));
        }
    }
}

const OPEN_URL_ARG: &str = "--open-url";

/// The helper mode: `jarvis-desktop.exe --open-url <http(s) url>` opens it and exits,
/// before any window, plugin or job. Exit code 0 on success, 2 for a refused URL.
fn open_url_helper(url: &str) -> i32 {
    match Url::parse(url) {
        Ok(u) if matches!(u.scheme(), "http" | "https") => {}
        _ => return 2,
    }
    // Debug builds only: a stand-in program instead of the browser, for the
    // "survives quit" test (never the owner's browser).
    if cfg!(debug_assertions) {
        if let Ok(standin) = std::env::var("JARVIS_DESKTOP_DEV_OPENER") {
            // "program|arg|arg": the URL goes last.
            let mut parts = standin.split('|');
            let prog = parts.next().unwrap_or_default();
            return match std::process::Command::new(prog)
                .args(parts)
                .arg(url)
                .spawn()
            {
                Ok(_) => 0,
                Err(_) => 1,
            };
        }
    }
    match tauri_plugin_opener::open_url(url, None::<&str>) {
        Ok(()) => 0,
        Err(_) => 1,
    }
}

/// WebView2's arguments: wry's defaults, plus `--disable-gpu` if `webview_gpu` is off
/// (default on). Every window must get the same ones (they share one WebView2 environment).
pub fn browser_args(gpu: bool) -> String {
    let mut args = String::from("--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection");
    if !gpu {
        args.push_str(" --disable-gpu");
    }
    args
}

fn build_window<'a>(
    app: &'a AppHandle,
    label: &str,
    view: &str,
    gpu: bool,
) -> tauri::WebviewWindowBuilder<'a, tauri::Wry, AppHandle> {
    // The view is a variable set before the page's scripts run (main.tsx reads it).
    let init = format!("window.__JARVIS_VIEW__ = {};", serde_json::json!(view));
    WebviewWindowBuilder::new(app, label, WebviewUrl::App("index.html".into()))
        .initialization_script(init)
        .additional_browser_args(&browser_args(gpu))
        .on_navigation(|url| {
            let ok = allowed_in_app(url);
            if !ok {
                open_outside(url);
            }
            ok
        })
        .on_new_window(|url, _features| {
            open_outside(&url);
            NewWindowResponse::Deny
        })
        .visible(false)
}

fn create_windows(app: &AppHandle, cfg: &DesktopConfig) -> tauri::Result<()> {
    let main = build_window(app, MAIN, "main", cfg.webview_gpu)
        .title("JARVIS")
        .inner_size(1280.0, 800.0)
        .min_inner_size(800.0, 560.0)
        .build()?;
    place_on_primary(&main);
    if cfg.fullscreen {
        let _ = main.set_fullscreen(true);
    }
    let orb = build_window(app, ORB, "orb", cfg.webview_gpu)
        .title("JARVIS orb")
        .inner_size(ORB_SIZE as f64, ORB_SIZE as f64)
        .resizable(false)
        .decorations(false)
        .transparent(true)
        .shadow(false)
        .always_on_top(true)
        .skip_taskbar(true)
        .focused(false)
        .focusable(false)
        .build()?;
    if let Some(p) = orb_position(app, cfg.orb_corner) {
        let _ = orb.set_position(p);
    }
    set_active(&orb, false);
    Ok(())
}

fn notify_once_hidden(app: &AppHandle) {
    let Some(st) = app.try_state::<Arc<AppState>>() else {
        return;
    };
    let shown = st.cfg.lock().map(|c| c.tray_notice_shown).unwrap_or(true);
    if shown {
        return;
    }
    st.save_cfg(|c| c.tray_notice_shown = true);
    use tauri_plugin_notification::NotificationExt;
    let hotkey = st
        .summon
        .lock()
        .map(|k| k.clone())
        .unwrap_or_default()
        .unwrap_or_else(|| "the summon hotkey".into());
    let _ = app
        .notification()
        .builder()
        .title("JARVIS is still running")
        .body(format!(
            "\"Hey JARVIS\" still works. Press {hotkey} or use the tray icon to bring it back."
        ))
        .show();
}

fn quit(app: &AppHandle) {
    let Some(st) = app.try_state::<Arc<AppState>>() else {
        app.exit(0);
        return;
    };
    if st.quitting.swap(true, Ordering::SeqCst) {
        return;
    }
    applog::info("quit: stopping the Bridge");
    st.sup.quit();
    applog::info("quit: done");
    app.exit(0);
}

fn build_tray(app: &AppHandle, tooltip: &str) -> tauri::Result<()> {
    let autostart_on = app.autolaunch().is_enabled().unwrap_or(false);
    let show = MenuItem::with_id(app, "show", "Show JARVIS", true, None::<&str>)?;
    let hide = MenuItem::with_id(app, "hide", "Hide", true, None::<&str>)?;
    let mute = MenuItem::with_id(app, "mute", "Mute mic", true, None::<&str>)?;
    let full = MenuItem::with_id(
        app,
        "fullscreen",
        "Full screen / window",
        true,
        None::<&str>,
    )?;
    let auto = CheckMenuItem::with_id(
        app,
        "autostart",
        "Start at sign-in",
        true,
        autostart_on,
        None::<&str>,
    )?;
    let sep = PredefinedMenuItem::separator(app)?;
    let quit_i = MenuItem::with_id(app, "quit", "Quit", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&show, &hide, &mute, &full, &auto, &sep, &quit_i])?;
    let auto2 = auto.clone();
    let mut tray = TrayIconBuilder::with_id(TRAY)
        .tooltip(tooltip)
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_menu_event(move |app, event| match event.id.as_ref() {
            "show" => show_main_now(app),
            "hide" => hide_main(app),
            "mute" => {
                let _ = app.emit_to(MAIN, "tray-mute", ());
            }
            "fullscreen" => toggle_fullscreen_now(app),
            "autostart" => {
                let want = auto2.is_checked().unwrap_or(false);
                let r = if want {
                    app.autolaunch().enable()
                } else {
                    app.autolaunch().disable()
                };
                match r {
                    Ok(()) => {
                        applog::info(format!("autostart: {}", if want { "on" } else { "off" }))
                    }
                    Err(e) => applog::warn(format!("autostart not changed: {e}")),
                }
                let _ = auto2.set_checked(app.autolaunch().is_enabled().unwrap_or(false));
            }
            "quit" => quit(app),
            _ => {}
        })
        .on_tray_icon_event(|tray, event| {
            if let TrayIconEvent::Click {
                button: MouseButton::Left,
                button_state: MouseButtonState::Up,
                ..
            } = event
            {
                show_main_now(tray.app_handle());
            }
        });
    if let Some(icon) = app.default_window_icon() {
        tray = tray.icon(icon.clone());
    }
    tray.build(app)?;
    Ok(())
}

/// Debug builds only (the breakaway test): `open-url` (a URL inside) opens it as a link
/// click would, `restart` is the Restart Bridge button, `quit` the tray's Quit.
fn dev_triggers(app: AppHandle, dir: std::path::PathBuf) {
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_millis(200));
        if let Ok(u) = std::fs::read_to_string(dir.join("open-url")) {
            let _ = std::fs::remove_file(dir.join("open-url"));
            if let Ok(u) = Url::parse(u.trim()) {
                applog::info("dev: opening a link");
                open_outside(&u);
            }
        }
        if std::fs::remove_file(dir.join("restart")).is_ok() {
            applog::info("dev: restart");
            if let Some(st) = app.try_state::<Arc<AppState>>() {
                st.sup.restart();
            }
        }
        if std::fs::remove_file(dir.join("quit")).is_ok() {
            applog::info("dev: quit");
            quit(&app);
        }
    });
}

/// Register one shortcut.
fn register_one(app: &AppHandle, spec: &str) -> Result<String, String> {
    let shortcut = hotkey::parse(spec)?;
    app.global_shortcut()
        .register(shortcut)
        .map_err(|e| format!("{spec} couldn't be registered ({e}); another app may use it"))?;
    Ok(spec.to_string())
}

/// Register the summon hotkey: the configured one, else the fallback. Both failing goes
/// to the tray tooltip and the log.
fn register_hotkey(app: &AppHandle, spec: &str) -> Result<String, String> {
    match register_one(app, spec) {
        Ok(k) => Ok(k),
        Err(e) if !spec.eq_ignore_ascii_case(config::FALLBACK_HOTKEY) => {
            applog::warn(format!("hotkey: {e}; trying {}", config::FALLBACK_HOTKEY));
            register_one(app, config::FALLBACK_HOTKEY)
                .map_err(|e2| format!("{e}; the fallback {e2}"))
        }
        Err(e) => Err(e),
    }
}

/// The self-test (`--self-test`): the Bridge starts, the Face connects, the window hides
/// and the WebSocket stays up 60 s, then quit; exit 0 only if no child process remains.
fn self_test(app: AppHandle) {
    std::thread::spawn(move || {
        let st = app.state::<Arc<AppState>>().inner().clone();
        let started = Instant::now();
        let connected = || st.face.lock().map(|f| f.connected).unwrap_or(false);
        let fail = |why: String| {
            applog::error(format!("self-test: FAIL: {why}"));
            st.sup.quit();
            app.exit(1);
        };
        while !connected() {
            if started.elapsed() > Duration::from_secs(240) {
                return fail(format!(
                    "the Face didn't connect in 240 s (bridge: {:?})",
                    st.sup.status().state
                ));
            }
            std::thread::sleep(Duration::from_millis(200));
        }
        applog::info(format!(
            "self-test: Bridge healthy + Face connected in {:.1} s",
            started.elapsed().as_secs_f32()
        ));
        hide_main(&app);
        let hidden_at = Instant::now();
        while hidden_at.elapsed() < Duration::from_secs(60) {
            if !connected() {
                return fail("the WebSocket closed while hidden".into());
            }
            std::thread::sleep(Duration::from_millis(250));
        }
        applog::info("self-test: hidden 60 s, WebSocket stayed connected");
        let tree = procs::in_this_job(&st.sup.tree());
        let names: Vec<&str> = tree.iter().map(|p| p.exe.as_str()).collect();
        applog::info(format!("self-test: Bridge processes {names:?}"));
        st.quitting.store(true, Ordering::SeqCst);
        st.sup.quit();
        let left = procs::alive(&tree, &procs::snapshot());
        if !left.is_empty() || tree.is_empty() {
            return fail(format!(
                "processes left after quit: {left:?} (seen {})",
                tree.len()
            ));
        }
        applog::info("self-test: PASS: no Bridge process left");
        app.exit(0);
    });
}

pub fn run() {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    if argv.len() == 2 && argv[0] == OPEN_URL_ARG {
        std::process::exit(open_url_helper(&argv[1]));
    }
    let args = parse_args(argv);
    applog::init(config::app_data_dir().join("logs").join("desktop.log"));
    applog::info(format!(
        "start: v{} pid {} {:?}",
        env!("CARGO_PKG_VERSION"),
        std::process::id(),
        args
    ));
    // Everything started from here on is in this job, and dies with the app.
    let job = match procs::job_for_this_app() {
        Ok(j) => Some(j),
        Err(e) => {
            applog::error(format!("job object: {e}; children may outlive a crash"));
            None
        }
    };
    let (cfg, cfg_err) = DesktopConfig::load(&config::config_path());
    if let Some(e) = &cfg_err {
        applog::warn(format!("{e}; using the defaults"));
    }
    let start_hidden = args.hidden || (args.autostart && cfg.start_hidden_at_sign_in);

    let state = Arc::new(AppState {
        sup: Supervisor::new(),
        cfg: Mutex::new(cfg.clone()),
        face: Mutex::new(Face {
            connected: false,
            state: "idle".into(),
        }),
        quitting: AtomicBool::new(false),
        summon: Mutex::new(None),
    });

    let app = tauri::Builder::default()
        // First, as its docs require: a second launch focuses this one and exits.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            applog::info("second launch: focusing this instance (the new one exits)");
            show_main_now(app);
        }))
        .plugin(
            tauri_plugin_autostart::Builder::new()
                .app_name("JARVIS")
                .arg("--autostart")
                .build(),
        )
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _shortcut, event| {
                    if event.state() == ShortcutState::Pressed {
                        show_main_now(app);
                    }
                })
                .build(),
        )
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_notification::init())
        .manage(state.clone())
        .invoke_handler(tauri::generate_handler![
            bridge_status,
            bridge_config,
            restart_bridge,
            face_connected,
            face_state,
            toggle_fullscreen,
            show_main
        ])
        .setup(move |app| {
            let handle = app.handle().clone();
            let cfg = state.cfg.lock().map(|c| c.clone()).unwrap_or_default();
            create_windows(&handle, &cfg)?;

            let tooltip = match register_hotkey(&handle, &cfg.summon_hotkey) {
                Ok(k) => {
                    if let Ok(mut s) = state.summon.lock() {
                        *s = Some(k.clone());
                    }
                    applog::info(format!(
                        "hotkey: summon {k} registered (global-shortcut plugin); \
                         Ctrl+Alt+J/K/M stay with the Bridge (pynput)"
                    ));
                    format!("JARVIS ({k} to show)")
                }
                Err(e) => {
                    applog::error(format!("hotkey: {e}"));
                    format!("JARVIS (summon hotkey failed: {e})")
                }
            };
            build_tray(&handle, &tooltip)?;

            // Debug builds only: the breakaway test drives the app through files.
            if cfg!(debug_assertions) {
                if let Some(dir) = std::env::var_os("JARVIS_DESKTOP_DEV_TRIGGER_DIR") {
                    dev_triggers(handle.clone(), std::path::PathBuf::from(dir));
                }
            }

            // Autostart: switched on once, after the first launch of an installed copy
            // (never for a build run from the source tree, nor the self-test).
            let from_tree = std::env::current_exe()
                .map(|p| p.starts_with(cfg.repo_root.join("desktop")))
                .unwrap_or(true);
            if !cfg.autostart_set_up && !args.self_test && !from_tree && !cfg!(debug_assertions) {
                match handle.autolaunch().enable() {
                    Ok(()) => applog::info("autostart: on (first launch)"),
                    Err(e) => applog::warn(format!("autostart not set: {e}")),
                }
                state.save_cfg(|c| c.autostart_set_up = true);
            }

            state.sup.start(cfg.clone());
            if !start_hidden {
                show_main_now(&handle);
            } else {
                hide_main(&handle);
                applog::info("start: hidden (tray)");
            }
            if args.self_test {
                self_test(handle.clone());
            }
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() == MAIN {
                if let WindowEvent::CloseRequested { api, .. } = event {
                    // Close hides to the tray; the Bridge and "Hey JARVIS" keep running.
                    api.prevent_close();
                    let app = window.app_handle().clone();
                    hide_main(&app);
                    notify_once_hidden(&app);
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building JARVIS");

    app.run(move |handle, event| {
        if let RunEvent::ExitRequested { code, .. } = &event {
            let st = handle.state::<Arc<AppState>>();
            if code.is_none() && !st.quitting.load(Ordering::SeqCst) {
                // The last window closing isn't a quit: the tray keeps the app alive.
                if let RunEvent::ExitRequested { api, .. } = event {
                    api.prevent_exit();
                }
                return;
            }
        }
        if let RunEvent::Exit = event {
            let st = handle.state::<Arc<AppState>>();
            if !st.quitting.swap(true, Ordering::SeqCst) {
                st.sup.quit();
            }
            applog::info("exit");
        }
    });
    drop(job);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn args() {
        let a = parse_args(["--hidden".to_string(), "--other".to_string()]);
        assert!(a.hidden && !a.self_test && !a.autostart);
        let a = parse_args(["--autostart".to_string(), "--self-test".to_string()]);
        assert!(a.autostart && a.self_test && !a.hidden);
    }

    #[test]
    fn gpu_on_by_default_keeps_wrys_defaults() {
        let gpu = DesktopConfig::default().webview_gpu;
        assert!(gpu);
        assert_eq!(
            browser_args(gpu),
            "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection"
        );
        assert!(browser_args(false).ends_with(" --disable-gpu"));
    }

    #[test]
    fn only_the_apps_own_pages_load() {
        let ok = |s: &str| allowed_in_app(&Url::parse(s).unwrap());
        assert!(ok("http://tauri.localhost/index.html"));
        assert!(ok("http://ipc.localhost/bridge_status"));
        assert!(!ok("https://example.com/"));
        assert!(!ok("http://127.0.0.1:8765/health"));
        assert!(!ok("http://tauri.localhost.evil.example/"));
        assert!(!ok("file:///C:/Windows/win.ini"));
    }
}

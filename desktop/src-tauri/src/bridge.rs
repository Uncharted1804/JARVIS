//! Starting and supervising the Bridge (ADR-0012).
//!
//! - The same command as `scripts\start-dev.ps1`: `uv run --quiet python -m jarvis` in
//!   the repo, with uv resolved to a full path (PATH at sign-in may not have it).
//! - The app process itself is in a Job Object with KILL_ON_JOB_CLOSE (`procs.rs`), so
//!   the Bridge and everything it starts (the MCP filesystem server) die with the app,
//!   even if it crashes or is killed. A restart kills only the Bridge's own process tree.
//! - `/health` answering means the Bridge is up; `llm.reachable: false` means it waits
//!   for Ollama ("Waiting for Ollama", polled, never started or configured by the app).
//! - Then the per-launch token file is read and handed to the webview by `bridge_config`.
//! - An unexpected exit restarts it with backoff: at most 3 restarts in 2 minutes, then
//!   the error screen with "Restart Bridge".
//! - Port 8765 already in use (start-dev running): a clear message, no second Bridge.

use crate::applog::{self, Secret};
use crate::config::{token_path, DesktopConfig, BRIDGE_PORT};
use crate::procs;
use serde::Serialize;
use std::fs::OpenOptions;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, RecvTimeoutError, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

pub const RESTART_WINDOW: Duration = Duration::from_secs(120);
pub const MAX_RESTARTS: usize = 3;
const START_TIMEOUT: Duration = Duration::from_secs(180);
const POLL: Duration = Duration::from_millis(500);
const OLLAMA_POLL: Duration = Duration::from_secs(2);
const READY_POLL: Duration = Duration::from_secs(5);
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum State {
    Starting,
    WaitingOllama,
    Ready,
    PortBusy,
    Failed,
}

#[derive(Debug, Clone, Serialize)]
pub struct Status {
    pub state: State,
    pub message: String,
    /// Changes on every Bridge start (each one has a new token).
    pub generation: u64,
}

/// Restarts allowed after unexpected exits: 3 within any 2 minutes, with growing delays.
#[derive(Debug, Default)]
pub struct Backoff {
    exits: Vec<Instant>,
}

impl Backoff {
    /// Record an unexpected exit at `now`. Some(delay) to wait before restarting, or None
    /// when the restarts in the last two minutes are used up.
    pub fn on_exit(&mut self, now: Instant) -> Option<Duration> {
        self.exits
            .retain(|t| now.saturating_duration_since(*t) < RESTART_WINDOW);
        self.exits.push(now);
        let n = self.exits.len();
        if n > MAX_RESTARTS {
            None
        } else {
            Some(Duration::from_secs(1 << (n - 1))) // 1 s, 2 s, 4 s
        }
    }

    pub fn reset(&mut self) {
        self.exits.clear();
    }
}

/// uv.exe: the configured path, else PATH, else the standard install folders
/// (the official installer's `%USERPROFILE%\.local\bin`, cargo, WinGet links).
pub fn find_uv(
    configured: Option<&Path>,
    path_var: Option<&str>,
    home: Option<&Path>,
    local_app_data: Option<&Path>,
) -> Result<PathBuf, String> {
    if let Some(p) = configured {
        return if p.is_file() {
            Ok(p.to_path_buf())
        } else {
            Err(format!(
                "uv wasn't found at {} (\"uv_path\" in desktop.json).",
                p.display()
            ))
        };
    }
    let mut candidates: Vec<PathBuf> = path_var
        .map(|v| std::env::split_paths(v).map(|d| d.join("uv.exe")).collect())
        .unwrap_or_default();
    if let Some(h) = home {
        candidates.push(h.join(".local").join("bin").join("uv.exe"));
        candidates.push(h.join(".cargo").join("bin").join("uv.exe"));
    }
    if let Some(l) = local_app_data {
        candidates.push(
            l.join("Microsoft")
                .join("WinGet")
                .join("Links")
                .join("uv.exe"),
        );
        candidates.push(l.join("Programs").join("uv").join("uv.exe"));
    }
    candidates.into_iter().find(|p| p.is_file()).ok_or_else(|| {
        "uv wasn't found (not on PATH, nor in %USERPROFILE%\\.local\\bin). Install uv \
         (https://docs.astral.sh/uv/), or set \"uv_path\" in desktop.json, then press \
         Restart Bridge."
            .to_string()
    })
}

pub fn find_uv_here(cfg: &DesktopConfig) -> Result<PathBuf, String> {
    let path = std::env::var("PATH").ok();
    let home = std::env::var_os("USERPROFILE").map(PathBuf::from);
    let local = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    find_uv(
        cfg.uv_path.as_deref(),
        path.as_deref(),
        home.as_deref(),
        local.as_deref(),
    )
}

#[derive(Debug, PartialEq, Eq)]
pub struct Health {
    pub ollama_reachable: bool,
}

/// The Bridge's /health body: `{"status": "ok", "llm": {"reachable": ...}, ...}`.
pub fn parse_health(body: &str) -> Option<Health> {
    let v: serde_json::Value = serde_json::from_str(body).ok()?;
    if v.get("status")?.as_str()? != "ok" {
        return None;
    }
    // reachable is null for a cloud provider (not checked): don't wait for Ollama then.
    let reachable = v
        .get("llm")
        .and_then(|l| l.get("reachable"))
        .map(|r| r.as_bool().unwrap_or(true))
        .unwrap_or(true);
    Some(Health {
        ollama_reachable: reachable,
    })
}

fn addr(port: u16) -> SocketAddr {
    SocketAddr::from(([127, 0, 0, 1], port))
}

pub fn port_in_use(port: u16) -> bool {
    TcpStream::connect_timeout(&addr(port), Duration::from_millis(300)).is_ok()
}

/// GET http://127.0.0.1:<port><path> (loopback only, no dependency): the body on 200.
pub fn http_get(port: u16, path: &str) -> Option<String> {
    let mut s = TcpStream::connect_timeout(&addr(port), Duration::from_secs(2)).ok()?;
    s.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
    let req = format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n");
    s.write_all(req.as_bytes()).ok()?;
    let mut raw = Vec::new();
    s.read_to_end(&mut raw).ok()?;
    let text = String::from_utf8_lossy(&raw);
    let (head, body) = text.split_once("\r\n\r\n")?;
    if !head.starts_with("HTTP/1.1 200") {
        return None;
    }
    Some(body.to_string())
}

enum Cmd {
    Restart,
    Quit,
}

struct Shared {
    status: Status,
    token: Option<Secret>,
    tree: Vec<procs::Proc>, // the running Bridge's processes (uv, python, node)
}

#[derive(Clone)]
pub struct Supervisor {
    shared: Arc<Mutex<Shared>>,
    tx: Sender<Cmd>,
    rx: Arc<Mutex<Option<Receiver<Cmd>>>>,
}

impl Default for Supervisor {
    fn default() -> Self {
        Self::new()
    }
}

impl Supervisor {
    pub fn new() -> Self {
        let (tx, rx) = channel();
        Self {
            shared: Arc::new(Mutex::new(Shared {
                status: Status {
                    state: State::Starting,
                    message: "Starting JARVIS…".into(),
                    generation: 0,
                },
                token: None,
                tree: Vec::new(),
            })),
            tx,
            rx: Arc::new(Mutex::new(Some(rx))),
        }
    }

    pub fn status(&self) -> Status {
        self.shared
            .lock()
            .map(|s| s.status.clone())
            .unwrap_or(Status {
                state: State::Failed,
                message: "internal error".into(),
                generation: 0,
            })
    }

    /// Url and token, only once the Bridge is ready.
    pub fn config(&self) -> Option<(String, Secret)> {
        let s = self.shared.lock().ok()?;
        if s.status.state != State::Ready {
            return None;
        }
        Some((format!("http://127.0.0.1:{BRIDGE_PORT}"), s.token.clone()?))
    }

    /// The Bridge's processes as last seen (for the self-test's leftover check).
    pub fn tree(&self) -> Vec<procs::Proc> {
        self.shared
            .lock()
            .map(|s| s.tree.clone())
            .unwrap_or_default()
    }

    pub fn restart(&self) {
        let _ = self.tx.send(Cmd::Restart);
    }

    /// Stop the Bridge and its children, and wait (up to 10 s) until they're gone.
    pub fn quit(&self) {
        let _ = self.tx.send(Cmd::Quit);
        let tree = procs::kill_tree(&self.tree()); // not a program that broke away
        let until = Instant::now() + Duration::from_secs(10);
        while Instant::now() < until && procs::any_alive(&tree) {
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    fn set(&self, state: State, message: impl Into<String>) {
        let message = message.into();
        if let Ok(mut s) = self.shared.lock() {
            if s.status.state != state || s.status.message != message {
                applog::info(format!("bridge: {state:?}: {message}"));
            }
            s.status.state = state;
            s.status.message = message;
        }
    }

    /// Run the supervision loop on its own thread.
    pub fn start(&self, cfg: DesktopConfig) {
        let rx = self.rx.lock().ok().and_then(|mut r| r.take());
        let Some(rx) = rx else { return };
        let me = self.clone();
        std::thread::spawn(move || me.run(cfg, rx));
    }

    fn run(&self, cfg: DesktopConfig, rx: Receiver<Cmd>) {
        let mut backoff = Backoff::default();
        loop {
            match self.run_once(&cfg, &rx) {
                Outcome::Quit => return,
                Outcome::Restart => {
                    backoff.reset();
                    continue;
                }
                Outcome::Blocked => {} // wait for the button
                Outcome::Exited(code) => {
                    let reason = match code {
                        Some(c) => format!("exit code {c}"),
                        None => "killed".into(),
                    };
                    applog::warn(format!("bridge: stopped unexpectedly ({reason})"));
                    if let Some(delay) = backoff.on_exit(Instant::now()) {
                        self.set(
                            State::Starting,
                            format!(
                                "The Bridge stopped ({reason}). Restarting in {} s…",
                                delay.as_secs()
                            ),
                        );
                        match rx.recv_timeout(delay) {
                            Ok(Cmd::Quit) | Err(RecvTimeoutError::Disconnected) => return,
                            Ok(Cmd::Restart) => backoff.reset(),
                            Err(RecvTimeoutError::Timeout) => {}
                        }
                        continue;
                    }
                    self.set(
                        State::Failed,
                        format!(
                            "The Bridge stopped {} times in 2 minutes (last: {reason}). \
                             Its log is %LOCALAPPDATA%\\JARVIS\\logs\\bridge.log.",
                            MAX_RESTARTS + 1
                        ),
                    );
                }
            }
            // Failed or blocked: wait for "Restart Bridge" (or Quit).
            match rx.recv() {
                Ok(Cmd::Restart) => backoff.reset(),
                Ok(Cmd::Quit) | Err(_) => return,
            }
        }
    }

    fn run_once(&self, cfg: &DesktopConfig, rx: &Receiver<Cmd>) -> Outcome {
        if let Err(e) = cfg.check_repo() {
            self.set(State::Failed, e);
            return Outcome::Blocked;
        }
        let uv = match find_uv_here(cfg) {
            Ok(p) => p,
            Err(e) => {
                self.set(State::Failed, e);
                return Outcome::Blocked;
            }
        };
        if port_in_use(BRIDGE_PORT) {
            self.set(
                State::PortBusy,
                format!(
                    "Something is already using port {BRIDGE_PORT} (probably \
                     scripts\\start-dev.ps1). Stop it, then press Restart Bridge."
                ),
            );
            return Outcome::Blocked;
        }
        let _ = std::fs::remove_file(token_path()); // never reuse a stale token
        self.set(State::Starting, "Starting the Bridge…");
        let mut child = match spawn(&uv, &cfg.repo_root) {
            Ok(c) => c,
            Err(e) => {
                self.set(
                    State::Failed,
                    format!("The Bridge couldn't start: {e} ({}).", uv.display()),
                );
                return Outcome::Blocked;
            }
        };
        applog::info(format!(
            "bridge: started pid {} ({} run --quiet python -m jarvis)",
            child.id(),
            uv.display()
        ));
        let root = child.id();
        let started = Instant::now();
        let mut healthy = false;
        let mut last_tree = Instant::now() - Duration::from_secs(60);
        let mut next_health = Instant::now();
        loop {
            // commands first: quit and restart kill this Bridge
            match rx.try_recv() {
                Ok(Cmd::Quit) => {
                    self.kill(&mut child);
                    return Outcome::Quit;
                }
                Ok(Cmd::Restart) => {
                    applog::info("bridge: restart requested");
                    self.kill(&mut child);
                    return Outcome::Restart;
                }
                Err(_) => {}
            }
            if let Ok(Some(st)) = child.try_wait() {
                self.kill_leftovers();
                self.clear_ready();
                return Outcome::Exited(st.code());
            }
            if last_tree.elapsed() >= Duration::from_secs(3) {
                let tree = procs::tree_of(root);
                if let Ok(mut s) = self.shared.lock() {
                    s.tree = tree;
                }
                last_tree = Instant::now();
            }
            if Instant::now() < next_health {
                std::thread::sleep(POLL);
                continue;
            }
            let health = http_get(BRIDGE_PORT, "/health").and_then(|b| parse_health(&b));
            match (healthy, health) {
                (false, Some(h)) => {
                    let Some(token) = read_token() else {
                        std::thread::sleep(POLL);
                        continue;
                    };
                    applog::register_secret(&token);
                    healthy = true;
                    if let Ok(mut s) = self.shared.lock() {
                        s.token = Some(token);
                        s.status.generation += 1;
                    }
                    applog::info(format!(
                        "bridge: healthy in {:.1} s",
                        started.elapsed().as_secs_f32()
                    ));
                    self.ready_or_waiting(h.ollama_reachable);
                }
                (true, Some(h)) => self.ready_or_waiting(h.ollama_reachable),
                (false, None) if started.elapsed() > START_TIMEOUT => {
                    applog::warn("bridge: no /health after 180 s");
                    self.kill(&mut child);
                    return Outcome::Exited(None);
                }
                _ => {}
            }
            // The exit check stays at POLL; /health is asked less often once it answers.
            next_health = Instant::now()
                + match self.status().state {
                    State::Ready => READY_POLL,
                    State::WaitingOllama => OLLAMA_POLL,
                    _ => POLL,
                };
            std::thread::sleep(POLL);
        }
    }

    fn ready_or_waiting(&self, ollama: bool) {
        let now = self.status().state;
        if ollama {
            if now != State::Ready {
                self.set(State::Ready, "JARVIS is ready.");
            }
        } else if now != State::WaitingOllama && now != State::Ready {
            // Ollama may still be starting at sign-in: wait, never start or configure it.
            self.set(
                State::WaitingOllama,
                "Waiting for Ollama… JARVIS connects as soon as it's running.",
            );
        }
    }

    fn clear_ready(&self) {
        if let Ok(mut s) = self.shared.lock() {
            s.token = None;
        }
    }

    fn kill(&self, child: &mut Child) {
        let mut tree = procs::tree_of(child.id());
        tree.extend(self.tree());
        let tree = procs::kill_tree(&tree); // not a program that broke away
        let _ = child.kill();
        let _ = child.wait();
        self.clear_ready();
        let until = Instant::now() + Duration::from_secs(5);
        while Instant::now() < until && procs::any_alive(&tree) {
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    /// uv exited: its python and node children may still run (holding the port).
    fn kill_leftovers(&self) {
        let tree = procs::in_this_job(&procs::alive(&self.tree(), &procs::snapshot()));
        if !tree.is_empty() {
            applog::warn("bridge: killing processes left behind by the Bridge");
            procs::kill_tree(&tree);
        }
    }
}

enum Outcome {
    Quit,
    Restart,
    Blocked,
    Exited(Option<i32>),
}

fn read_token() -> Option<Secret> {
    let t = std::fs::read_to_string(token_path()).ok()?;
    let t = t.trim();
    (!t.is_empty()).then(|| Secret::new(t))
}

/// `uv run --quiet python -m jarvis`, as scripts\start-dev.ps1. Debug builds only: a
/// measurement harness may name another entry script (JARVIS_DESKTOP_DEV_BRIDGE_SCRIPT);
/// release builds always run the Bridge itself.
fn bridge_args() -> Vec<String> {
    let mut args: Vec<String> = ["run", "--quiet", "python"].map(String::from).to_vec();
    match std::env::var("JARVIS_DESKTOP_DEV_BRIDGE_SCRIPT") {
        Ok(script) if cfg!(debug_assertions) && !script.is_empty() => {
            applog::warn(format!("bridge: debug build, entry script {script}"));
            args.push(script);
        }
        _ => args.extend(["-m", "jarvis"].map(String::from)),
    }
    args
}

fn spawn(uv: &Path, repo: &Path) -> std::io::Result<Child> {
    let logs = crate::config::app_data_dir().join("logs");
    std::fs::create_dir_all(&logs)?;
    let out = OpenOptions::new()
        .create(true)
        .append(true)
        .open(logs.join("bridge.log"))?;
    let err = out.try_clone()?;
    let mut cmd = Command::new(uv);
    cmd.args(bridge_args())
        .current_dir(repo)
        .stdin(Stdio::null())
        .stdout(out)
        .stderr(err);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd.spawn()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn three_restarts_in_two_minutes_then_stop() {
        let mut b = Backoff::default();
        let t0 = Instant::now();
        assert_eq!(b.on_exit(t0), Some(Duration::from_secs(1)));
        assert_eq!(
            b.on_exit(t0 + Duration::from_secs(10)),
            Some(Duration::from_secs(2))
        );
        assert_eq!(
            b.on_exit(t0 + Duration::from_secs(20)),
            Some(Duration::from_secs(4))
        );
        assert_eq!(b.on_exit(t0 + Duration::from_secs(30)), None);
    }

    #[test]
    fn exits_older_than_two_minutes_dont_count() {
        let mut b = Backoff::default();
        let t0 = Instant::now();
        b.on_exit(t0);
        b.on_exit(t0 + Duration::from_secs(1));
        b.on_exit(t0 + Duration::from_secs(2));
        // the first three are more than 2 minutes old by now
        assert_eq!(
            b.on_exit(t0 + Duration::from_secs(125)),
            Some(Duration::from_secs(1))
        );
    }

    #[test]
    fn the_restart_button_resets_the_count() {
        let mut b = Backoff::default();
        let t0 = Instant::now();
        for i in 0..4 {
            b.on_exit(t0 + Duration::from_secs(i));
        }
        b.reset();
        assert_eq!(
            b.on_exit(t0 + Duration::from_secs(5)),
            Some(Duration::from_secs(1))
        );
    }

    #[test]
    fn health_ok_and_waiting_for_ollama() {
        let up = r#"{"status":"ok","llm":{"provider":"ollama","reachable":true}}"#;
        let down = r#"{"status":"ok","llm":{"provider":"ollama","reachable":false}}"#;
        let cloud = r#"{"status":"ok","llm":{"provider":"claude","reachable":null}}"#;
        assert_eq!(
            parse_health(up),
            Some(Health {
                ollama_reachable: true
            })
        );
        assert_eq!(
            parse_health(down),
            Some(Health {
                ollama_reachable: false
            })
        );
        assert_eq!(
            parse_health(cloud),
            Some(Health {
                ollama_reachable: true
            })
        );
        assert_eq!(parse_health(r#"{"status":"starting"}"#), None);
        assert_eq!(parse_health("<html>"), None);
    }

    fn scratch(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("jarvis-uv-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn uv_from_path_then_the_install_folders() {
        let home = scratch("home");
        let bin = home.join(".local").join("bin");
        std::fs::create_dir_all(&bin).unwrap();
        std::fs::write(bin.join("uv.exe"), b"").unwrap();
        // not on PATH: found in %USERPROFILE%\.local\bin (where sign-in PATH may not reach)
        let empty = scratch("empty");
        let path_var = empty.to_string_lossy().to_string();
        assert_eq!(
            find_uv(None, Some(&path_var), Some(&home), None).unwrap(),
            bin.join("uv.exe")
        );
        // on PATH wins
        let on_path = scratch("onpath");
        std::fs::write(on_path.join("uv.exe"), b"").unwrap();
        let pv = std::env::join_paths([&on_path, &empty])
            .unwrap()
            .to_string_lossy()
            .to_string();
        assert_eq!(
            find_uv(None, Some(&pv), Some(&home), None).unwrap(),
            on_path.join("uv.exe")
        );
    }

    #[test]
    fn uv_missing_is_a_clear_error() {
        let empty = scratch("none");
        let err = find_uv(
            None,
            Some(&empty.to_string_lossy()),
            Some(&empty),
            Some(&empty),
        )
        .unwrap_err();
        assert!(
            err.contains("uv wasn't found") && err.contains("uv_path"),
            "{err}"
        );
        let configured = empty.join("nope").join("uv.exe");
        let err = find_uv(Some(&configured), None, None, None).unwrap_err();
        assert!(err.contains("uv_path"));
    }

    #[test]
    fn the_token_is_redacted_in_status_and_debug() {
        let sup = Supervisor::new();
        if let Ok(mut s) = sup.shared.lock() {
            s.token = Some(Secret::new("tok-0123456789abcdef"));
            s.status.state = State::Ready;
        }
        let (url, token) = sup.config().unwrap();
        assert_eq!(url, "http://127.0.0.1:8765");
        assert_eq!(token.expose(), "tok-0123456789abcdef");
        assert!(!format!("{:?}", sup.status()).contains("tok-"));
        assert!(!format!("{token:?} {token}").contains("tok-"));
        // and no token before the Bridge is ready
        if let Ok(mut s) = sup.shared.lock() {
            s.status.state = State::WaitingOllama;
        }
        assert!(sup.config().is_none());
    }
}

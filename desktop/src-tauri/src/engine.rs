//! Starts, watches and stops the bundled Python engine (FastAPI + the task
//! worker, frozen with PyInstaller as `engine/cognitrix-engine.exe`).

use serde::Serialize;
use std::collections::HashSet;
use std::ffi::OsString;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};
use tauri::{AppHandle, Emitter, Manager};

use crate::settings;

#[cfg(windows)]
use std::os::windows::process::CommandExt;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// First start unpacks ONNX models and creates the database, so be generous.
const STARTUP_TIMEOUT: Duration = Duration::from_secs(120);

/// How often a starting engine is asked whether it is up. Asking costs one
/// refused local connection, so a short wait adds no load, and the window
/// opens that much sooner after the engine is ready (on average half of this).
const STARTUP_POLL: Duration = Duration::from_millis(50);

/// A crashed or stuck engine is restarted on its own this many times within
/// RESTART_WINDOW. Past that something is wrong (a bad install, the port
/// taken), so it stays stopped and the person is told.
const MAX_AUTO_RESTARTS: usize = 3;
const RESTART_WINDOW: Duration = Duration::from_secs(10 * 60);

/// How often the running engine is asked for /health, and how many misses
/// in a row count as stuck (about a minute and a half, so a slow request
/// never trips it).
const HEALTH_EVERY: Duration = Duration::from_secs(15);
const HEALTH_MISSES: u32 = 6;

/// How long we wait for the user's login shell to report its PATH before
/// falling back to inherited + common user bin directories.
#[cfg(unix)]
const LOGIN_SHELL_PATH_TIMEOUT: Duration = Duration::from_secs(3);

/// Deduplicate and merge PATH values in priority order without ever failing.
fn merge_path_entries(sources: Vec<OsString>) -> Option<OsString> {
    let mut seen: HashSet<String> = HashSet::new();
    let mut merged: Vec<PathBuf> = Vec::new();

    for source in sources {
        if source.is_empty() {
            continue;
        }
        for path in std::env::split_paths(&source) {
            if path.as_os_str().is_empty() {
                continue;
            }
            let raw = path.to_string_lossy();
            let trimmed = raw.trim();
            if trimmed.is_empty() {
                continue;
            }
            #[cfg(windows)]
            let key = trimmed.trim_end_matches(['\\', '/']).to_ascii_lowercase();
            #[cfg(not(windows))]
            let key = if trimmed == "/" {
                "/".to_string()
            } else {
                trimmed.trim_end_matches('/').to_string()
            };
            if key.is_empty() || !seen.insert(key) {
                continue;
            }
            merged.push(PathBuf::from(trimmed));
        }
    }

    if merged.is_empty() {
        return None;
    }
    if let Ok(joined) = std::env::join_paths(&merged) {
        return Some(joined);
    }
    let sep = if cfg!(windows) { ";" } else { ":" };
    let fallback = merged
        .iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect::<Vec<_>>()
        .join(sep);
    Some(OsString::from(fallback))
}

#[cfg(unix)]
fn login_shell_probe_cmd(shell_env: Option<&str>) -> (String, &'static str) {
    let chosen = shell_env
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("/bin/sh");
    let name = std::path::Path::new(chosen)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    match name.as_str() {
        "fish" => (chosen.to_string(), "string join : -- $PATH"),
        "csh" | "tcsh" | "nu" | "nushell" | "elvish" | "xonsh" | "pwsh" => {
            ("/bin/sh".to_string(), r#"printf %s "$PATH""#)
        }
        _ => (chosen.to_string(), r#"printf %s "$PATH""#),
    }
}

#[cfg(unix)]
fn probe_login_shell_path() -> Option<OsString> {
    let shell_env = std::env::var("SHELL").ok();
    let (shell, script) = login_shell_probe_cmd(shell_env.as_deref());

    let mut child = Command::new(&shell)
        .args(["-lc", script])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;

    let stdout = child.stdout.take();
    let reader = thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut out) = stdout {
            let _ = out.read_to_end(&mut buf);
        }
        buf
    });

    let deadline = Instant::now() + LOGIN_SHELL_PATH_TIMEOUT;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    break None;
                }
                thread::sleep(Duration::from_millis(25));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                break None;
            }
        }
    };

    let status = status?;
    if !status.success() {
        return None;
    }
    let bytes = reader.join().ok()?;
    let text = String::from_utf8_lossy(&bytes);
    // Take the last non-empty line in case login scripts printed extra output.
    let line = text.lines().rev().map(str::trim).find(|l| !l.is_empty())?;
    Some(OsString::from(line))
}

#[cfg(unix)]
fn enriched_path() -> Option<OsString> {
    let mut sources: Vec<OsString> = Vec::new();
    if let Some(shell_path) = probe_login_shell_path() {
        sources.push(shell_path);
    }
    if let Some(inherited) = std::env::var_os("PATH") {
        sources.push(inherited);
    }
    if let Some(home) = std::env::var_os("HOME").map(PathBuf::from) {
        for rel in [".local/bin", ".npm-global/bin", ".bun/bin", ".antigravity/bin"] {
            sources.push(home.join(rel).into_os_string());
        }
    }
    for sys_dir in ["/opt/homebrew/bin", "/usr/local/bin"] {
        sources.push(OsString::from(sys_dir));
    }
    merge_path_entries(sources)
}

#[cfg(windows)]
fn expand_windows_env_vars(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut rest = input;
    while let Some(start) = rest.find('%') {
        out.push_str(&rest[..start]);
        let after = &rest[start + 1..];
        if let Some(end) = after.find('%') {
            let name = &after[..end];
            if !name.is_empty() {
                if let Ok(val) = std::env::var(name) {
                    out.push_str(&val);
                } else {
                    out.push('%');
                    out.push_str(name);
                    out.push('%');
                }
            } else {
                out.push_str("%%");
            }
            rest = &after[end + 1..];
        } else {
            out.push_str(&rest[start..]);
            return out;
        }
    }
    out.push_str(rest);
    out
}

#[cfg(windows)]
fn read_windows_registry_path(root: winreg::RegKey, subkey: &str) -> Option<OsString> {
    let key = root.open_subkey(subkey).ok()?;
    let raw: String = key.get_value("Path").ok()?;
    let expanded = expand_windows_env_vars(&raw);
    if expanded.trim().is_empty() {
        return None;
    }
    Some(OsString::from(expanded))
}

#[cfg(windows)]
fn enriched_path() -> Option<OsString> {
    let mut sources: Vec<OsString> = Vec::new();
    if let Some(inherited) = std::env::var_os("PATH") {
        sources.push(inherited);
    }
    if let Some(user_path) = read_windows_registry_path(
        winreg::RegKey::predef(winreg::enums::HKEY_CURRENT_USER),
        "Environment",
    ) {
        sources.push(user_path);
    }
    if let Some(machine_path) = read_windows_registry_path(
        winreg::RegKey::predef(winreg::enums::HKEY_LOCAL_MACHINE),
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
    ) {
        sources.push(machine_path);
    }
    if let Some(profile) = std::env::var_os("USERPROFILE").map(PathBuf::from) {
        for rel in [r".local\bin", r".bun\bin", r".antigravity\bin"] {
            sources.push(profile.join(rel).into_os_string());
        }
    }
    if let Some(appdata) = std::env::var_os("APPDATA").map(PathBuf::from) {
        sources.push(appdata.join("npm").into_os_string());
    }
    merge_path_entries(sources)
}

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum Status {
    Starting,
    Running,
    Stopped,
    Failed,
}

#[derive(Clone, Debug, Serialize)]
pub struct EngineStatus {
    pub status: Status,
    pub url: Option<String>,
    pub port: u16,
    pub error: Option<String>,
    pub log_path: String,
    /// True when the app talks to an engine it didn't start
    /// (COGNITRIX_ENGINE_URL, used while developing the UI).
    pub external: bool,
}

pub struct Engine {
    child: Mutex<Option<Child>>,
    /// Random per app run: the engine only serves the agent cursor feed
    /// (overlay.rs) to a caller that sends it.
    token: String,
    status: Mutex<EngineStatus>,
    /// Bumped on every start/stop so stale watcher threads exit.
    generation: AtomicU64,
    /// When the engine was last restarted on its own.
    auto_restarts: Mutex<Vec<Instant>>,
}

impl Engine {
    pub fn new() -> Self {
        Self {
            child: Mutex::new(None),
            token: random_token(),
            status: Mutex::new(EngineStatus {
                status: Status::Starting,
                url: None,
                port: 0,
                error: None,
                log_path: String::new(),
                external: false,
            }),
            generation: AtomicU64::new(0),
            auto_restarts: Mutex::new(Vec::new()),
        }
    }

    pub fn status(&self) -> EngineStatus {
        self.status.lock().unwrap().clone()
    }
}

fn random_token() -> String {
    use std::collections::hash_map::RandomState;
    use std::hash::{BuildHasher, Hasher};
    // RandomState is seeded from the OS's random source.
    (0..2u64)
        .map(|i| {
            let mut hasher = RandomState::new().build_hasher();
            hasher.write_u64(i);
            hasher.write_u128(
                std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_nanos())
                    .unwrap_or(0),
            );
            format!("{:016x}", hasher.finish())
        })
        .collect()
}

/// The token for the agent cursor feed. An engine the app didn't start
/// (COGNITRIX_ENGINE_URL) needs the same COGNITRIX_DESKTOP_TOKEN set for both.
pub fn desktop_token(app: &AppHandle) -> Option<String> {
    let engine = app.state::<Engine>();
    if engine.status().external {
        return std::env::var("COGNITRIX_DESKTOP_TOKEN").ok().filter(|t| !t.is_empty());
    }
    Some(engine.token.clone())
}

pub fn log_path(app: &AppHandle) -> PathBuf {
    app.path()
        .app_log_dir()
        .unwrap_or_else(|_| settings::data_folder(app).join("logs"))
        .join("engine.log")
}

fn set_status(app: &AppHandle, update: impl FnOnce(&mut EngineStatus)) {
    let engine = app.state::<Engine>();
    let snapshot = {
        let mut status = engine.status.lock().unwrap();
        update(&mut status);
        status.clone()
    };
    let _ = app.emit("engine-status", &snapshot);
    crate::tray::refresh(app, &snapshot);
}

/// The preferred port if it's free, otherwise any free port.
fn pick_port(preferred: u16) -> u16 {
    if preferred != 0 && TcpListener::bind(("127.0.0.1", preferred)).is_ok() {
        return preferred;
    }
    TcpListener::bind(("127.0.0.1", 0))
        .and_then(|listener| listener.local_addr())
        .map(|addr| addr.port())
        .unwrap_or(preferred)
}

/// The engine answers any HTTP request once uvicorn is serving. /health can
/// still be a 503 (task queue not ready yet); that counts as up.
fn responds(port: u16) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(500)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let request = "GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n";
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut head = [0u8; 5];
    stream.read_exact(&mut head).is_ok() && &head == b"HTTP/"
}

fn engine_command(app: &AppHandle) -> Result<Command, String> {
    // Developer override: run the engine from a Python checkout instead of
    // the bundled build, e.g. COGNITRIX_ENGINE_CMD="python -m cognitrix.desktop".
    if let Ok(custom) = std::env::var("COGNITRIX_ENGINE_CMD") {
        let mut parts = custom.split_whitespace();
        let program = parts.next().ok_or("COGNITRIX_ENGINE_CMD is empty")?;
        let mut cmd = Command::new(program);
        cmd.args(parts);
        return Ok(cmd);
    }
    let exe = if cfg!(windows) { "cognitrix-engine.exe" } else { "cognitrix-engine" };
    let resource_dir = app.path().resource_dir().map_err(|e| e.to_string())?;
    let path = resource_dir.join("engine").join(exe);
    if !path.is_file() {
        return Err(format!(
            "The engine isn't installed at {}. Reinstall Cognitrix, or build it with `python desktop/scripts/build_engine.py`.",
            path.display()
        ));
    }
    Ok(Command::new(path))
}

pub fn start(app: &AppHandle) {
    let app = app.clone();
    thread::spawn(move || start_blocking(&app));
}

fn start_blocking(app: &AppHandle) {
    let engine = app.state::<Engine>();
    let generation = engine.generation.fetch_add(1, Ordering::SeqCst) + 1;
    let log = log_path(app);
    let prefs = settings::load(app);

    // Talk to an engine that's already running (UI development).
    if let Ok(url) = std::env::var("COGNITRIX_ENGINE_URL") {
        let url = url.trim_end_matches('/').to_string();
        set_status(app, |s| {
            *s = EngineStatus {
                status: Status::Running,
                url: Some(url.clone()),
                port: 0,
                error: None,
                log_path: log.display().to_string(),
                external: true,
            }
        });
        crate::on_engine_ready(app, &url);
        return;
    }

    let port = pick_port(prefs.preferred_port);
    set_status(app, |s| {
        s.status = Status::Starting;
        s.port = port;
        s.url = None;
        s.error = None;
        s.log_path = log.display().to_string();
    });

    let fail = |message: String| {
        set_status(app, |s| {
            s.status = Status::Failed;
            s.error = Some(message.clone());
        });
        crate::notify(app, "Cognitrix engine couldn't start", &message, Some("/settings"));
    };

    let mut cmd = match engine_command(app) {
        Ok(cmd) => cmd,
        Err(message) => return fail(message),
    };
    let working_folder = settings::working_folder(app, &prefs);
    let _ = fs::create_dir_all(&working_folder);
    if let Some(dir) = log.parent() {
        let _ = fs::create_dir_all(dir);
    }
    let log_file = match OpenOptions::new().create(true).append(true).open(&log) {
        Ok(file) => file,
        Err(e) => return fail(format!("Could not open the engine log {}: {e}", log.display())),
    };
    let log_err = log_file.try_clone().ok();

    cmd.arg("engine")
        .arg("--port")
        .arg(port.to_string())
        .arg("--parent-pid")
        .arg(std::process::id().to_string())
        .arg("--working-folder")
        .arg(&working_folder)
        .env("COGNITRIX_DESKTOP_TOKEN", &engine.token)
        .stdin(Stdio::null())
        .stdout(Stdio::from(log_file))
        .stderr(log_err.map(Stdio::from).unwrap_or_else(Stdio::null));
    if let Some(path) = enriched_path() {
        cmd.env("PATH", path);
        cmd.env("COGNITRIX_PATH_ENRICHED", "1");
    }
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    let child = match cmd.spawn() {
        Ok(child) => child,
        Err(e) => return fail(format!("Could not start the engine: {e}")),
    };
    *engine.child.lock().unwrap() = Some(child);

    let started = Instant::now();
    loop {
        if engine.generation.load(Ordering::SeqCst) != generation {
            return;
        }
        if let Some(code) = exited(app) {
            return fail(format!(
                "The engine stopped while starting (exit code {code}). Port {port} may be in use, or see the engine log."
            ));
        }
        if responds(port) {
            break;
        }
        if started.elapsed() > STARTUP_TIMEOUT {
            stop(app);
            return fail("The engine took too long to start. See the engine log.".into());
        }
        thread::sleep(STARTUP_POLL);
    }

    let url = format!("http://127.0.0.1:{port}");
    set_status(app, |s| {
        s.status = Status::Running;
        s.url = Some(url.clone());
    });
    crate::on_engine_ready(app, &url);
    watch(app, generation, port);
}

/// Exit code if the engine process has exited.
fn exited(app: &AppHandle) -> Option<String> {
    let engine = app.state::<Engine>();
    let mut guard = engine.child.lock().unwrap();
    match guard.as_mut().map(|child| child.try_wait()) {
        Some(Ok(Some(status))) => {
            *guard = None;
            Some(status.code().map(|c| c.to_string()).unwrap_or_else(|| "none".into()))
        }
        None => Some("none".into()),
        _ => None,
    }
}

/// Room for another automatic restart right now?
fn may_auto_restart(app: &AppHandle) -> bool {
    let engine = app.state::<Engine>();
    let mut recent = engine.auto_restarts.lock().unwrap();
    recent.retain(|at| at.elapsed() < RESTART_WINDOW);
    if recent.len() >= MAX_AUTO_RESTARTS {
        return false;
    }
    recent.push(Instant::now());
    true
}

/// Notice the engine dying or hanging after a good start. It's restarted on
/// its own (the UI reconnects when it's back); only repeated failures are
/// left for the person, with a notification.
fn watch(app: &AppHandle, generation: u64, port: u16) {
    let engine = app.state::<Engine>();
    let mut last_probe = Instant::now();
    let mut misses = 0u32;
    loop {
        thread::sleep(Duration::from_secs(2));
        if engine.generation.load(Ordering::SeqCst) != generation {
            return;
        }
        let problem = if let Some(code) = exited(app) {
            Some(format!("The engine stopped unexpectedly (exit code {code})."))
        } else if last_probe.elapsed() >= HEALTH_EVERY {
            last_probe = Instant::now();
            if responds(port) {
                misses = 0;
                None
            } else {
                misses += 1;
                (misses >= HEALTH_MISSES).then(|| "The engine stopped responding.".to_string())
            }
        } else {
            None
        };
        let Some(problem) = problem else { continue };
        if engine.generation.load(Ordering::SeqCst) != generation {
            return;
        }
        if may_auto_restart(app) {
            log::warn!("{problem} Restarting it.");
            set_status(app, |s| {
                s.status = Status::Starting;
                s.error = Some(format!("{problem} Restarting…"));
            });
            stop(app);
            start(app);
            return;
        }
        stop(app);
        set_status(app, |s| {
            s.status = Status::Stopped;
            s.error = Some(problem.clone());
        });
        crate::notify(app, "Cognitrix engine stopped", "Restart it from the tray or the app window.", Some("/settings"));
        return;
    }
}

/// Stop the engine and the task worker it started.
pub fn stop(app: &AppHandle) {
    let engine = app.state::<Engine>();
    engine.generation.fetch_add(1, Ordering::SeqCst);
    let Some(mut child) = engine.child.lock().unwrap().take() else {
        return;
    };
    #[cfg(windows)]
    {
        // /T takes the worker (a child of the engine) down with it.
        let _ = Command::new("taskkill")
            .args(["/PID", &child.id().to_string(), "/T", "/F"])
            .creation_flags(CREATE_NO_WINDOW)
            .status();
    }
    // Elsewhere the worker watches the engine's pid and exits on its own.
    let _ = child.kill();
    let _ = child.wait();
}

/// Restart on request (Settings, the tray, the banner, Reconnect). Clears
/// the automatic-restart count, so a manual restart always gets a fresh try.
pub fn restart(app: &AppHandle) {
    app.state::<Engine>().auto_restarts.lock().unwrap().clear();
    let app = app.clone();
    thread::spawn(move || {
        stop(&app);
        set_status(&app, |s| {
            s.status = Status::Starting;
            s.error = None;
        });
        start_blocking(&app);
    });
}

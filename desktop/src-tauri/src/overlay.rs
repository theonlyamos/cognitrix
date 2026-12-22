//! On-screen agent cursor, "show me" annotations, and safety countdowns:
//! shows where an agent clicks and types in other apps (background computer
//! use, cognitrix/computer), lets it point on screen without acting, and
//! presents a Stop / Cancel pill.
//!
//! The engine streams overlay events on /api/v1/computer/overlay/events,
//! guarded by the token the app gave it (see engine.rs). Two windows draw them:
//! - "agent-cursor": transparent, click-through, never focused, over every
//!   monitor; draws a pointer that glides to each action, a click ripple,
//!   labels like "Researcher · Clicking Save in Notepad", and temporary
//!   "show me" highlights, circles, and floating notes.
//! - "agent-stop": a small pill at the top of the main monitor that can be
//!   clicked without taking focus; Stop keeps the agent off the computer and
//!   stops its chat turn, and Cancel aborts an active safety countdown.
//! Both hide after idle seconds and are left out of screenshots, so the agent
//! never sees its own overlay. Settings → "Show the agent cursor" turns off
//! non-safety visuals (safety countdowns still appear so they can be cancelled).

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::sync::Mutex;
use std::thread;
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};
use tauri::{
    webview::PageLoadEvent, AppHandle, Manager, PhysicalPosition, PhysicalSize, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder,
};

use crate::engine::{self, Status};
use crate::settings;

const CURSOR: &str = "agent-cursor";
const STOP: &str = "agent-stop";
const FEED_PATH: &str = "/api/v1/computer/overlay/events";
const STOP_PATH: &str = "/api/v1/computer/overlay/stop";
const CANCEL_COUNTDOWN_PATH: &str = "/api/v1/computer/overlay/countdown/cancel";
/// Hide the cursor and the Stop pill this long after the last action.
const IDLE_HIDE: Duration = Duration::from_secs(4);
/// Keep live status updates visible on the Stop pill this long between updates.
const STATUS_HIDE: Duration = Duration::from_secs(15);
/// The engine pings every 15 s; no data for this long means the feed died.
const FEED_TIMEOUT: Duration = Duration::from_secs(45);
const STOP_WIDTH: f64 = 400.0;
const STOP_HEIGHT: f64 = 48.0;

#[derive(Deserialize, Clone, Debug)]
struct Action {
    #[serde(default)]
    action: String,
    #[serde(default)]
    kind: Option<String>,
    #[serde(default)]
    x: Option<i32>,
    #[serde(default)]
    y: Option<i32>,
    #[serde(default)]
    width: Option<i32>,
    #[serde(default)]
    height: Option<i32>,
    #[serde(default)]
    radius: Option<i32>,
    #[serde(default)]
    duration_ms: Option<u64>,
    #[serde(default)]
    countdown_id: Option<String>,
    #[serde(default)]
    seconds: Option<f64>,
    #[serde(default)]
    step: Option<u32>,
    #[serde(default)]
    max_steps: Option<u32>,
    #[serde(default)]
    label: String,
    #[serde(default)]
    agent: String,
    #[serde(default)]
    agent_id: String,
}

/// What the overlay pages draw, in CSS pixels.
#[derive(Serialize)]
struct Draw<'a> {
    #[serde(skip_serializing_if = "Option::is_none")]
    kind: Option<&'a str>,
    x: Option<f64>,
    y: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    width: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    height: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    radius: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    duration_ms: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    countdown_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    seconds: Option<f64>,
    click: bool,
    label: &'a str,
    agent: &'a str,
    agent_id: &'a str,
}

/// Live status payload shown inside the Stop pill (stop.html).
#[derive(Serialize)]
struct StatusDraw<'a> {
    label: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    step: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    max_steps: Option<u32>,
    agent: &'a str,
    agent_id: &'a str,
    clear: bool,
}

#[derive(Default)]
struct DeliveryState {
    cursor_ready: bool,
    stop_ready: bool,
    pending_cursor_js: Vec<String>,
    pending_stop_js: Vec<String>,
}

impl DeliveryState {
    const MAX_PENDING: usize = 16;

    fn reset_cursor(&mut self) {
        self.cursor_ready = false;
        self.pending_cursor_js.clear();
    }

    fn reset_stop(&mut self) {
        self.stop_ready = false;
        self.pending_stop_js.clear();
    }

    fn queue_or_ready_cursor(&mut self, script: String) -> Option<String> {
        if self.cursor_ready {
            return Some(script);
        }
        if self.pending_cursor_js.len() >= Self::MAX_PENDING {
            self.pending_cursor_js.remove(0);
        }
        self.pending_cursor_js.push(script);
        None
    }

    fn queue_or_ready_stop(&mut self, script: String) -> Option<String> {
        if self.stop_ready {
            return Some(script);
        }
        if self.pending_stop_js.len() >= Self::MAX_PENDING {
            self.pending_stop_js.remove(0);
        }
        self.pending_stop_js.push(script);
        None
    }

    fn mark_cursor_ready(&mut self) -> Vec<String> {
        self.cursor_ready = true;
        std::mem::take(&mut self.pending_cursor_js)
    }

    fn mark_stop_ready(&mut self) -> Vec<String> {
        self.stop_ready = true;
        std::mem::take(&mut self.pending_stop_js)
    }

    fn clear_pending(&mut self) {
        self.pending_cursor_js.clear();
        self.pending_stop_js.clear();
    }
}

#[derive(Default)]
pub struct OverlayState {
    cursor_hide_after: Mutex<Option<Instant>>,
    stop_hide_after: Mutex<Option<Instant>>,
    delivery: Mutex<DeliveryState>,
    /// The agent acting most recently: (id, name), for the Stop pill.
    agent: Mutex<Option<(String, String)>>,
}

pub fn watch(app: &AppHandle) {
    app.manage(OverlayState::default());
    let feed_app = app.clone();
    thread::spawn(move || loop {
        if let Err(e) = follow_feed(&feed_app) {
            log::debug!("agent cursor feed: {e}");
        }
        thread::sleep(Duration::from_secs(3));
    });
    let idle_app = app.clone();
    thread::spawn(move || loop {
        thread::sleep(Duration::from_millis(500));
        let now = Instant::now();
        let state = idle_app.state::<OverlayState>();
        let hide_cursor = {
            let mut guard = state.cursor_hide_after.lock().unwrap();
            if guard.is_some_and(|deadline| now >= deadline) {
                *guard = None;
                true
            } else {
                false
            }
        };
        let hide_stop = {
            let mut guard = state.stop_hide_after.lock().unwrap();
            if guard.is_some_and(|deadline| now >= deadline) {
                *guard = None;
                true
            } else {
                false
            }
        };
        if hide_cursor || hide_stop {
            hide_windows(&idle_app, hide_cursor, hide_stop);
        }
    });
}

/// (port, token) once the engine this app started is running.
fn engine_endpoint(app: &AppHandle) -> Option<(u16, String)> {
    let status = app.state::<engine::Engine>().status();
    if status.status != Status::Running {
        return None;
    }
    let token = engine::desktop_token(app)?;
    let url = status.url?;
    let port = url.rsplit(':').next()?.trim_end_matches('/').parse().ok()?;
    Some((port, token))
}

fn connect(port: u16) -> std::io::Result<TcpStream> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    TcpStream::connect_timeout(&addr, Duration::from_secs(2))
}

/// Read the engine's event stream until it ends; returns to reconnect.
fn follow_feed(app: &AppHandle) -> Result<(), String> {
    let Some((port, token)) = engine_endpoint(app) else {
        return Ok(());
    };
    let mut stream = connect(port).map_err(|e| e.to_string())?;
    stream.set_read_timeout(Some(FEED_TIMEOUT)).map_err(|e| e.to_string())?;
    let request = format!(
        "GET {FEED_PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\nAccept: text/event-stream\r\n\
         X-Cognitrix-Desktop-Token: {token}\r\nConnection: keep-alive\r\n\r\n"
    );
    stream.write_all(request.as_bytes()).map_err(|e| e.to_string())?;
    let mut reader = BufReader::new(stream);

    let mut status_line = String::new();
    reader.read_line(&mut status_line).map_err(|e| e.to_string())?;
    if !status_line.contains(" 200") {
        thread::sleep(Duration::from_secs(10)); // feed off (no token) or engine not ready
        return Err(format!("feed refused: {}", status_line.trim()));
    }
    let mut chunked = false;
    loop {
        let mut header = String::new();
        reader.read_line(&mut header).map_err(|e| e.to_string())?;
        let header = header.trim();
        if header.is_empty() {
            break;
        }
        let lower = header.to_ascii_lowercase();
        if lower.starts_with("transfer-encoding:") && lower.contains("chunked") {
            chunked = true;
        }
    }

    let mut pending = Vec::new();
    let mut event = String::new();
    loop {
        let bytes = if chunked { read_chunk(&mut reader)? } else { read_some(&mut reader)? };
        if bytes.is_empty() {
            return Ok(()); // the engine closed the stream
        }
        pending.extend_from_slice(&bytes);
        while let Some(end) = pending.iter().position(|b| *b == b'\n') {
            let line: Vec<u8> = pending.drain(..=end).collect();
            let line = String::from_utf8_lossy(&line).trim_end_matches(['\r', '\n']).to_string();
            if let Some(name) = line.strip_prefix("event:") {
                event = name.trim().to_string();
            } else if let Some(data) = line.strip_prefix("data:") {
                if event == "action" {
                    if let Ok(action) = serde_json::from_str::<Action>(data.trim()) {
                        show_action(app, action);
                    }
                }
            } else if line.is_empty() {
                event.clear();
            }
        }
    }
}

fn read_chunk(reader: &mut BufReader<TcpStream>) -> Result<Vec<u8>, String> {
    let mut size_line = String::new();
    if reader.read_line(&mut size_line).map_err(|e| e.to_string())? == 0 {
        return Ok(Vec::new());
    }
    let size = usize::from_str_radix(size_line.trim().split(';').next().unwrap_or("0"), 16)
        .map_err(|e| format!("bad chunk size: {e}"))?;
    if size == 0 {
        return Ok(Vec::new());
    }
    let mut data = vec![0u8; size];
    reader.read_exact(&mut data).map_err(|e| e.to_string())?;
    let mut crlf = [0u8; 2];
    reader.read_exact(&mut crlf).map_err(|e| e.to_string())?;
    Ok(data)
}

fn read_some(reader: &mut BufReader<TcpStream>) -> Result<Vec<u8>, String> {
    let mut buf = [0u8; 4096];
    let read = reader.read(&mut buf).map_err(|e| e.to_string())?;
    Ok(buf[..read].to_vec())
}

fn effective_kind(action: &Action) -> Option<&str> {
    action.kind.as_deref().or_else(|| match action.action.as_str() {
        "overlay:status" => Some("status"),
        "overlay:status_clear" => Some("status_clear"),
        _ => None,
    })
}

fn should_process_action(action: &Action, cursor_enabled: bool) -> bool {
    cursor_enabled
        || matches!(
            effective_kind(action),
            Some("countdown" | "countdown_end" | "status" | "status_clear")
        )
}

fn action_hold_duration(action: &Action) -> Duration {
    match effective_kind(action) {
        Some("highlight" | "circle" | "note") => {
            let ms = action.duration_ms.unwrap_or(5_000).clamp(250, 60_000);
            Duration::from_millis(ms.saturating_add(500))
        }
        Some("countdown") => {
            let secs = action.seconds.unwrap_or(3.0);
            let clamped = if secs.is_finite() { secs.clamp(0.1, 60.0) } else { 3.0 };
            Duration::from_secs_f64(clamped) + Duration::from_secs(2)
        }
        Some("status") => STATUS_HIDE,
        _ => IDLE_HIDE,
    }
}

fn build_status_draw<'a>(action: &'a Action, clear: bool) -> StatusDraw<'a> {
    StatusDraw {
        label: &action.label,
        step: action.step,
        max_steps: action.max_steps,
        agent: &action.agent,
        agent_id: &action.agent_id,
        clear,
    }
}

fn build_draw<'a>(action: &'a Action, origin: PhysicalPosition<i32>, scale: f64) -> Draw<'a> {
    let scale = if scale.is_finite() && scale > 0.0 { scale } else { 1.0 };
    let to_css = |v: i32, o: i32| v.saturating_sub(o) as f64 / scale;
    let len_css = |v: i32| v.max(0) as f64 / scale;
    Draw {
        kind: action.kind.as_deref(),
        x: action.x.map(|x| to_css(x, origin.x)),
        y: action.y.map(|y| to_css(y, origin.y)),
        width: action.width.map(len_css),
        height: action.height.map(len_css),
        radius: action.radius.map(len_css),
        duration_ms: action.duration_ms,
        countdown_id: action.countdown_id.as_deref(),
        seconds: action.seconds,
        click: action.action.contains("click")
            || action.action.starts_with("element")
            || action.action.starts_with("screen"),
        label: &action.label,
        agent: &action.agent,
        agent_id: &action.agent_id,
    }
}

fn update_hide_deadlines(
    cursor_hide_after: &mut Option<Instant>,
    stop_hide_after: &mut Option<Instant>,
    action: &Action,
    cursor_enabled: bool,
    now: Instant,
) {
    let candidate = now + action_hold_duration(action);
    match effective_kind(action) {
        Some("highlight" | "circle" | "note") => {
            *cursor_hide_after = Some(cursor_hide_after.map_or(candidate, |prev| prev.max(candidate)));
        }
        Some("clear") => {
            *cursor_hide_after = cursor_hide_after.map(|prev| prev.min(candidate));
        }
        Some("countdown") => {
            *stop_hide_after = Some(stop_hide_after.map_or(candidate, |prev| prev.max(candidate)));
            if action.x.is_some() && action.y.is_some() {
                *cursor_hide_after = Some(cursor_hide_after.map_or(candidate, |prev| prev.max(candidate)));
            }
        }
        Some("countdown_end") => {
            if cursor_enabled {
                *stop_hide_after = Some(now + IDLE_HIDE);
            } else {
                *stop_hide_after = None;
                *cursor_hide_after = None;
            }
        }
        Some("status") => {
            *stop_hide_after = Some(stop_hide_after.map_or(candidate, |prev| prev.max(candidate)));
        }
        Some("status_clear") => {
            if cursor_enabled {
                *stop_hide_after = Some(now + IDLE_HIDE);
            } else {
                *stop_hide_after = None;
            }
        }
        _ => {
            *cursor_hide_after = Some(cursor_hide_after.map_or(candidate, |prev| prev.max(candidate)));
            *stop_hide_after = Some(stop_hide_after.map_or(candidate, |prev| prev.max(candidate)));
        }
    }
}

fn eval_cursor(app: &AppHandle, window: &WebviewWindow, script: String) {
    let ready_script = {
        let state = app.state::<OverlayState>();
        let mut guard = state.delivery.lock().unwrap();
        guard.queue_or_ready_cursor(script)
    };
    if let Some(js) = ready_script {
        let _ = window.eval(&js);
    }
}

fn eval_stop(app: &AppHandle, window: &WebviewWindow, script: String) {
    let ready_script = {
        let state = app.state::<OverlayState>();
        let mut guard = state.delivery.lock().unwrap();
        guard.queue_or_ready_stop(script)
    };
    if let Some(js) = ready_script {
        let _ = window.eval(&js);
    }
}

fn flush_cursor(window: &WebviewWindow) {
    let pending = {
        let Some(state) = window.app_handle().try_state::<OverlayState>() else {
            return;
        };
        let mut guard = state.delivery.lock().unwrap();
        guard.mark_cursor_ready()
    };
    for script in pending {
        let _ = window.eval(&script);
    }
}

fn flush_stop(window: &WebviewWindow) {
    let pending = {
        let Some(state) = window.app_handle().try_state::<OverlayState>() else {
            return;
        };
        let mut guard = state.delivery.lock().unwrap();
        guard.mark_stop_ready()
    };
    for script in pending {
        let _ = window.eval(&script);
    }
}

fn show_action(app: &AppHandle, action: Action) {
    let cursor_enabled = settings::load(app).agent_cursor;
    if !should_process_action(&action, cursor_enabled) {
        return;
    }
    let state = app.state::<OverlayState>();
    let now = Instant::now();
    {
        let mut cursor_guard = state.cursor_hide_after.lock().unwrap();
        let mut stop_guard = state.stop_hide_after.lock().unwrap();
        update_hide_deadlines(&mut cursor_guard, &mut stop_guard, &action, cursor_enabled, now);
    }
    if !action.agent_id.is_empty() {
        *state.agent.lock().unwrap() = Some((action.agent_id.clone(), action.agent.clone()));
    }
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Err(e) = draw(&handle, &action, cursor_enabled) {
            log::warn!("agent cursor: {e}");
        }
    });
}

fn draw(app: &AppHandle, action: &Action, cursor_enabled: bool) -> tauri::Result<()> {
    match effective_kind(action) {
        Some("clear") => {
            if let Some(cursor) = app.get_webview_window(CURSOR) {
                let origin = cursor.outer_position().unwrap_or(PhysicalPosition::new(0, 0));
                let scale = cursor.scale_factor().unwrap_or(1.0);
                let draw = build_draw(action, origin, scale);
                let json = serde_json::to_string(&draw).unwrap_or_else(|_| "{}".into());
                eval_cursor(app, &cursor, format!("window.agentAction && window.agentAction({json})"));
            }
            return Ok(());
        }
        Some("highlight" | "circle" | "note") => {
            let cursor = cursor_window(app)?;
            let origin = cursor.outer_position()?;
            let scale = cursor.scale_factor()?;
            let draw = build_draw(action, origin, scale);
            let json = serde_json::to_string(&draw).unwrap_or_else(|_| "{}".into());
            show_quietly(&cursor);
            eval_cursor(app, &cursor, format!("window.agentAction && window.agentAction({json})"));
            return Ok(());
        }
        Some("countdown") => {
            let stop = stop_window(app)?;
            let cursor = if action.x.is_some() && action.y.is_some() {
                Some(cursor_window(app)?)
            } else {
                app.get_webview_window(CURSOR)
            };
            let (origin, scale) = match cursor.as_ref() {
                Some(win) => (
                    win.outer_position().unwrap_or(PhysicalPosition::new(0, 0)),
                    win.scale_factor().unwrap_or(1.0),
                ),
                None => (PhysicalPosition::new(0, 0), 1.0),
            };
            let draw = build_draw(action, origin, scale);
            let json = serde_json::to_string(&draw).unwrap_or_else(|_| "{}".into());
            show_quietly(&stop);
            eval_stop(app, &stop, format!("window.agentCountdown && window.agentCountdown({json})"));
            if action.x.is_some() && action.y.is_some() {
                if let Some(win) = cursor {
                    show_quietly(&win);
                    eval_cursor(app, &win, format!("window.agentAction && window.agentAction({json})"));
                }
            }
            return Ok(());
        }
        Some("countdown_end") => {
            let draw = build_draw(action, PhysicalPosition::new(0, 0), 1.0);
            let json = serde_json::to_string(&draw).unwrap_or_else(|_| "{}".into());
            if let Some(stop) = app.get_webview_window(STOP) {
                eval_stop(app, &stop, format!("window.agentCountdown && window.agentCountdown({json})"));
                if !cursor_enabled {
                    hide_window(&stop);
                }
            }
            if let Some(cursor) = app.get_webview_window(CURSOR) {
                eval_cursor(app, &cursor, format!("window.agentAction && window.agentAction({json})"));
                if !cursor_enabled {
                    hide_window(&cursor);
                }
            }
            return Ok(());
        }
        Some("status") => {
            let stop = stop_window(app)?;
            let status = build_status_draw(action, false);
            let json = serde_json::to_string(&status).unwrap_or_else(|_| "{}".into());
            show_quietly(&stop);
            eval_stop(app, &stop, format!("window.agentStatus && window.agentStatus({json})"));
            return Ok(());
        }
        Some("status_clear") => {
            if let Some(stop) = app.get_webview_window(STOP) {
                let status = build_status_draw(action, true);
                let json = serde_json::to_string(&status).unwrap_or_else(|_| "{}".into());
                eval_stop(app, &stop, format!("window.agentStatus && window.agentStatus({json})"));
                if !cursor_enabled {
                    hide_window(&stop);
                }
            }
            return Ok(());
        }
        _ => {}
    }

    let cursor = cursor_window(app)?;
    let stop = stop_window(app)?;

    // The cursor window spans every monitor; screen pixels -> its CSS pixels.
    let origin = cursor.outer_position()?;
    let scale = cursor.scale_factor()?;
    let draw = build_draw(action, origin, scale);
    let json = serde_json::to_string(&draw).unwrap_or_else(|_| "{}".into());
    show_quietly(&cursor);
    eval_cursor(app, &cursor, format!("window.agentAction && window.agentAction({json})"));
    show_quietly(&stop);
    eval_stop(app, &stop, format!("window.agentActive && window.agentActive({json})"));
    Ok(())
}

fn hide_windows(app: &AppHandle, hide_cursor: bool, hide_stop: bool) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if hide_cursor {
            if let Some(window) = handle.get_webview_window(CURSOR) {
                hide_window(&window);
            }
        }
        if hide_stop {
            if let Some(window) = handle.get_webview_window(STOP) {
                hide_window(&window);
            }
        }
    });
}

fn hide(app: &AppHandle) {
    hide_windows(app, true, true);
}

/// Hide a window shown by show_quietly. On Windows that showed it behind the
/// windowing library's back, which still thinks it's hidden, so its hide()
/// does nothing; hide it the same native way.
fn hide_window(window: &WebviewWindow) {
    if !native::hide(window) {
        let _ = window.hide();
    }
}

/// The bounding box of every monitor, in physical pixels.
fn virtual_screen(app: &AppHandle) -> (PhysicalPosition<i32>, PhysicalSize<u32>) {
    let monitors = app.available_monitors().unwrap_or_default();
    if monitors.is_empty() {
        return (PhysicalPosition::new(0, 0), PhysicalSize::new(1920, 1080));
    }
    let (mut left, mut top, mut right, mut bottom) = (i32::MAX, i32::MAX, i32::MIN, i32::MIN);
    for m in &monitors {
        let (p, s) = (m.position(), m.size());
        left = left.min(p.x);
        top = top.min(p.y);
        right = right.max(p.x + s.width as i32);
        bottom = bottom.max(p.y + s.height as i32);
    }
    (PhysicalPosition::new(left, top), PhysicalSize::new((right - left) as u32, (bottom - top) as u32))
}

fn cursor_window(app: &AppHandle) -> tauri::Result<WebviewWindow> {
    let window = match app.get_webview_window(CURSOR) {
        Some(window) => window,
        None => {
            app.state::<OverlayState>().delivery.lock().unwrap().reset_cursor();
            let builder = WebviewWindowBuilder::new(app, CURSOR, WebviewUrl::App("overlay.html".into()));
            let window = see_through(builder)
                .title("Cognitrix agent cursor")
                .decorations(false)
                .shadow(false)
                .always_on_top(true)
                .skip_taskbar(true)
                .resizable(false)
                .focused(false)
                .visible(false)
                .additional_browser_args(crate::BROWSER_ARGS)
                .on_page_load(|window, payload| {
                    if matches!(payload.event(), PageLoadEvent::Finished) && payload.url().scheme() != "about" {
                        flush_cursor(&window);
                    }
                })
                .build()?;
            window.set_ignore_cursor_events(true)?;
            native::make_overlay(&window, true);
            window
        }
    };
    // Follow monitor changes (plugged in, resolution, scaling).
    let (position, size) = virtual_screen(app);
    let _ = window.set_position(position);
    let _ = window.set_size(size);
    Ok(window)
}

fn stop_window(app: &AppHandle) -> tauri::Result<WebviewWindow> {
    if let Some(window) = app.get_webview_window(STOP) {
        return Ok(window);
    }
    app.state::<OverlayState>().delivery.lock().unwrap().reset_stop();
    let builder = WebviewWindowBuilder::new(app, STOP, WebviewUrl::App("stop.html".into()));
    let window = see_through(builder)
        .title("Cognitrix agent")
        .inner_size(STOP_WIDTH, STOP_HEIGHT)
        .decorations(false)
        .shadow(false)
        .always_on_top(true)
        .skip_taskbar(true)
        .resizable(false)
        .focused(false)
        .visible(false)
        .additional_browser_args(crate::BROWSER_ARGS)
        .on_page_load(|window, payload| {
            if matches!(payload.event(), PageLoadEvent::Finished) && payload.url().scheme() != "about" {
                flush_stop(&window);
            }
        })
        .build()?;
    // Top centre of the main monitor, below its top edge.
    if let Ok(Some(monitor)) = window.primary_monitor() {
        let scale = monitor.scale_factor();
        let width = (STOP_WIDTH * scale) as i32;
        let x = monitor.position().x + (monitor.size().width as i32 - width) / 2;
        let y = monitor.position().y + (12.0 * scale) as i32;
        let _ = window.set_position(PhysicalPosition::new(x, y));
    }
    native::make_overlay(&window, false);
    Ok(window)
}

/// A see-through window. macOS needs Tauri's private-API feature for that,
/// which this app doesn't enable, so there the windows stay opaque.
pub(crate) fn see_through<'a>(
    builder: WebviewWindowBuilder<'a, tauri::Wry, AppHandle>,
) -> WebviewWindowBuilder<'a, tauri::Wry, AppHandle> {
    #[cfg(not(target_os = "macos"))]
    let builder = builder.transparent(true);
    builder
}

/// Show a window without activating it (the person keeps their focus).
fn show_quietly(window: &WebviewWindow) {
    if !native::show_no_activate(window) {
        let _ = window.show();
    }
}

fn post_engine(app: &AppHandle, path: &str, body: &str, refusal_msg: &str) -> Result<(), String> {
    let (port, token) = engine_endpoint(app).ok_or("The engine isn't running")?;
    let request = format!(
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n\
         X-Cognitrix-Desktop-Token: {token}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let mut stream = connect(port).map_err(|e| e.to_string())?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    stream.write_all(request.as_bytes()).map_err(|e| e.to_string())?;
    let mut head = [0u8; 12];
    stream.read_exact(&mut head).map_err(|e| e.to_string())?;
    if !String::from_utf8_lossy(&head).contains(" 200") {
        return Err(refusal_msg.into());
    }
    Ok(())
}

/// Stop the agent shown on the pill (or every agent using the computer).
/// The cursor and the pill go away at once, whatever the engine answers, so a
/// slow or finished run can never leave them on screen. Blocks for up to a few
/// seconds on the engine: don't call it on the main thread.
pub fn stop(app: &AppHandle, agent_id: Option<String>) -> Result<(), String> {
    {
        let state = app.state::<OverlayState>();
        *state.cursor_hide_after.lock().unwrap() = None;
        *state.stop_hide_after.lock().unwrap() = None;
        state.delivery.lock().unwrap().clear_pending();
    }
    hide(app);
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(pill) = handle.get_webview_window(STOP) {
            eval_stop(&handle, &pill, "window.agentStopped && window.agentStopped()".into());
        }
    });
    let body = serde_json::json!({ "agent_id": agent_id }).to_string();
    post_engine(app, STOP_PATH, &body, "The engine refused the stop request")
}

/// Cancel an active safety countdown on the engine (or every active countdown
/// when `countdown_id` is None). Only emits `countdown_end` to the overlay
/// windows after the engine confirms cancellation so transient failures can be
/// retried. Blocks briefly on the local engine call: don't call it on the main
/// thread.
pub fn cancel_countdown(app: &AppHandle, countdown_id: Option<String>) -> Result<(), String> {
    let body = serde_json::json!({ "countdown_id": countdown_id }).to_string();
    post_engine(app, CANCEL_COUNTDOWN_PATH, &body, "The engine refused the cancel request")?;

    let cursor_enabled = settings::load(app).agent_cursor;
    {
        let state = app.state::<OverlayState>();
        let mut cursor_guard = state.cursor_hide_after.lock().unwrap();
        let mut stop_guard = state.stop_hide_after.lock().unwrap();
        if cursor_enabled {
            *stop_guard = Some(Instant::now() + IDLE_HIDE);
        } else {
            *stop_guard = None;
            *cursor_guard = None;
        }
    }

    let handle = app.clone();
    let ui_cid = countdown_id;
    let _ = app.run_on_main_thread(move || {
        let payload = serde_json::json!({
            "kind": "countdown_end",
            "countdown_id": ui_cid,
            "label": "Cancelled",
        })
        .to_string();
        if let Some(pill) = handle.get_webview_window(STOP) {
            eval_stop(&handle, &pill, format!("window.agentCountdown && window.agentCountdown({payload})"));
            if !cursor_enabled {
                hide_window(&pill);
            }
        }
        if let Some(cursor) = handle.get_webview_window(CURSOR) {
            eval_cursor(&handle, &cursor, format!("window.agentAction && window.agentAction({payload})"));
            if !cursor_enabled {
                hide_window(&cursor);
            }
        }
    });
    Ok(())
}

/// The agent currently shown on the Stop pill.
pub fn current_agent(app: &AppHandle) -> Option<String> {
    app.try_state::<OverlayState>()?.agent.lock().unwrap().as_ref().map(|(id, _)| id.clone())
}

#[cfg(windows)]
mod native {
    use tauri::WebviewWindow;

    const GWL_EXSTYLE: i32 = -20;
    const WS_EX_TRANSPARENT: isize = 0x0000_0020;
    const WS_EX_TOOLWINDOW: isize = 0x0000_0080;
    const WS_EX_TOPMOST: isize = 0x0000_0008;
    const WS_EX_LAYERED: isize = 0x0008_0000;
    const WS_EX_NOACTIVATE: isize = 0x0800_0000;
    const WDA_EXCLUDEFROMCAPTURE: u32 = 0x0000_0011;
    const SW_HIDE: i32 = 0;
    const SW_SHOWNOACTIVATE: i32 = 4;
    const HWND_TOPMOST: isize = -1;
    const SWP_NOMOVE: u32 = 0x0002;
    const SWP_NOSIZE: u32 = 0x0001;
    const SWP_NOACTIVATE: u32 = 0x0010;

    #[link(name = "user32")]
    extern "system" {
        fn GetWindowLongPtrW(hwnd: isize, index: i32) -> isize;
        fn SetWindowLongPtrW(hwnd: isize, index: i32, value: isize) -> isize;
        fn SetWindowDisplayAffinity(hwnd: isize, affinity: u32) -> i32;
        fn ShowWindow(hwnd: isize, cmd: i32) -> i32;
        fn SetWindowPos(hwnd: isize, after: isize, x: i32, y: i32, cx: i32, cy: i32, flags: u32) -> i32;
    }

    fn handle(window: &WebviewWindow) -> Option<isize> {
        window.hwnd().ok().map(|hwnd| hwnd.0 as isize)
    }

    /// Never activated, kept out of screen captures; the cursor window also
    /// lets every click through.
    pub fn make_overlay(window: &WebviewWindow, click_through: bool) {
        let Some(hwnd) = handle(window) else { return };
        unsafe {
            let mut style = GetWindowLongPtrW(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST;
            if click_through {
                style |= WS_EX_TRANSPARENT | WS_EX_LAYERED;
            }
            SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style);
            SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE);
        }
    }

    pub fn show_no_activate(window: &WebviewWindow) -> bool {
        let Some(hwnd) = handle(window) else { return false };
        unsafe {
            ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
        }
        true
    }

    pub fn hide(window: &WebviewWindow) -> bool {
        let Some(hwnd) = handle(window) else { return false };
        unsafe {
            ShowWindow(hwnd, SW_HIDE);
        }
        true
    }
}

#[cfg(not(windows))]
mod native {
    use tauri::WebviewWindow;

    pub fn make_overlay(_window: &WebviewWindow, _click_through: bool) {}

    pub fn show_no_activate(_window: &WebviewWindow) -> bool {
        false
    }

    pub fn hide(_window: &WebviewWindow) -> bool {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deserializes_legacy_cursor_payload() {
        let raw = r#"{"window_id":1,"action":"click","x":300,"y":450,"label":"Clicking Save","agent":"Bot","agent_id":"a1"}"#;
        let parsed: Action = serde_json::from_str(raw).expect("legacy action json");
        assert_eq!(parsed.action, "click");
        assert!(parsed.kind.is_none());
        assert_eq!(parsed.x, Some(300));
        assert_eq!(parsed.y, Some(450));
        assert!(parsed.width.is_none());
        assert!(parsed.countdown_id.is_none());
    }

    #[test]
    fn deserializes_showme_and_countdown_payloads_and_scales_css_pixels() {
        let raw = r#"{"kind":"highlight","action":"overlay:highlight","x":-1720,"y":300,"width":240,"height":88,"duration_ms":6000,"label":"Click Save","agent":"Guide","agent_id":"a2"}"#;
        let parsed: Action = serde_json::from_str(raw).expect("highlight json");
        let draw = build_draw(&parsed, PhysicalPosition::new(-1920, 100), 2.0);
        assert_eq!(draw.kind, Some("highlight"));
        assert!((draw.x.unwrap() - 100.0).abs() < 1e-6);
        assert!((draw.y.unwrap() - 100.0).abs() < 1e-6);
        assert!((draw.width.unwrap() - 120.0).abs() < 1e-6);
        assert!((draw.height.unwrap() - 44.0).abs() < 1e-6);
        assert_eq!(draw.duration_ms, Some(6000));

        let cd_raw = r#"{"kind":"countdown","action":"overlay:countdown","countdown_id":"cd-1","seconds":3.0,"label":"Sending email"}"#;
        let cd: Action = serde_json::from_str(cd_raw).expect("countdown json");
        assert_eq!(cd.kind.as_deref(), Some("countdown"));
        assert_eq!(cd.countdown_id.as_deref(), Some("cd-1"));
        assert_eq!(cd.seconds, Some(3.0));
        assert!(cd.x.is_none());
    }

    #[test]
    fn buffers_pending_scripts_until_webview_ready() {
        let mut delivery = DeliveryState::default();
        assert!(delivery.queue_or_ready_stop("cd1".into()).is_none());
        assert!(delivery.queue_or_ready_cursor("note1".into()).is_none());
        assert_eq!(delivery.mark_stop_ready(), vec!["cd1".to_string()]);
        assert_eq!(delivery.mark_cursor_ready(), vec!["note1".to_string()]);
        assert_eq!(delivery.queue_or_ready_stop("cd2".into()), Some("cd2".to_string()));
        assert_eq!(delivery.queue_or_ready_cursor("note2".into()), Some("note2".to_string()));
    }

    #[test]
    fn independent_hide_deadlines_preserve_notes_and_hide_stop_when_cursor_off() {
        let now = Instant::now();
        let mut cursor_hide = None;
        let mut stop_hide = None;
        let note: Action = serde_json::from_str(
            r#"{"kind":"note","x":100,"y":100,"duration_ms":15000,"label":"Keep watching"}"#,
        )
        .unwrap();
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &note, true, now);
        let note_deadline = cursor_hide.expect("cursor deadline set");
        assert!(stop_hide.is_none());

        let cd_end: Action = serde_json::from_str(r#"{"kind":"countdown_end","countdown_id":"c1"}"#).unwrap();
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &cd_end, true, now + Duration::from_secs(1));
        assert_eq!(cursor_hide, Some(note_deadline), "countdown_end must not clip active show_on_screen note");
        assert!(stop_hide.is_some());

        // When agent_cursor is OFF, countdown_end clears both deadlines so stop hides immediately.
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &cd_end, false, now + Duration::from_secs(2));
        assert!(stop_hide.is_none());
        assert!(cursor_hide.is_none());
    }

    #[test]
    fn deserializes_status_and_status_clear_payloads() {
        let raw = r#"{"kind":"status","action":"overlay:status","step":2,"max_steps":12,"label":"Clicking Export…","agent":"Fast Hands","agent_id":"a1"}"#;
        let parsed: Action = serde_json::from_str(raw).expect("status json");
        assert_eq!(effective_kind(&parsed), Some("status"));
        assert_eq!(parsed.step, Some(2));
        assert_eq!(parsed.max_steps, Some(12));
        assert!(should_process_action(&parsed, false));

        let draw = serde_json::to_value(build_status_draw(&parsed, false)).expect("status draw json");
        assert_eq!(
            draw,
            serde_json::json!({
                "label": "Clicking Export…",
                "step": 2,
                "max_steps": 12,
                "agent": "Fast Hands",
                "agent_id": "a1",
                "clear": false,
            })
        );

        let clear_raw = r#"{"kind":"status_clear","action":"overlay:status_clear","agent_id":"a1"}"#;
        let clear: Action = serde_json::from_str(clear_raw).expect("status_clear json");
        assert_eq!(effective_kind(&clear), Some("status_clear"));
        assert!(clear.step.is_none());
        assert!(clear.max_steps.is_none());
        assert!(should_process_action(&clear, false));
        let clear_draw = serde_json::to_value(build_status_draw(&clear, true)).expect("status_clear draw json");
        assert_eq!(
            clear_draw,
            serde_json::json!({
                "label": "",
                "agent": "",
                "agent_id": "a1",
                "clear": true,
            })
        );

        // Action-only status payload (missing `kind`) still resolves to status.
        let action_only: Action =
            serde_json::from_str(r#"{"action":"overlay:status","label":"Starting…"}"#).unwrap();
        assert_eq!(effective_kind(&action_only), Some("status"));
        assert!(should_process_action(&action_only, false));

        // Regular cursor action stays gated behind agent_cursor.
        let click: Action = serde_json::from_str(r#"{"action":"click","x":10,"y":20}"#).unwrap();
        assert!(!should_process_action(&click, false));
        assert!(should_process_action(&click, true));
    }

    #[test]
    fn status_and_status_clear_update_stop_deadline_without_touching_cursor() {
        let now = Instant::now();
        let mut cursor_hide = None;
        let mut stop_hide = None;

        let note: Action = serde_json::from_str(
            r#"{"kind":"note","x":100,"y":100,"duration_ms":20000,"label":"Watch here"}"#,
        )
        .unwrap();
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &note, true, now);
        let note_deadline = cursor_hide.expect("cursor deadline set");
        assert!(stop_hide.is_none());

        let status: Action = serde_json::from_str(
            r#"{"kind":"status","action":"overlay:status","step":1,"max_steps":10,"label":"Inspecting"}"#,
        )
        .unwrap();
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &status, true, now);
        assert_eq!(stop_hide, Some(now + STATUS_HIDE));
        assert_eq!(cursor_hide, Some(note_deadline));

        let clear: Action =
            serde_json::from_str(r#"{"kind":"status_clear","action":"overlay:status_clear"}"#).unwrap();
        let t1 = now + Duration::from_secs(1);
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &clear, true, t1);
        assert_eq!(stop_hide, Some(t1 + IDLE_HIDE));
        assert_eq!(cursor_hide, Some(note_deadline));

        // When agent_cursor is OFF, status still keeps stop alive for 15s and status_clear clears it.
        let t2 = now + Duration::from_secs(2);
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &status, false, t2);
        assert_eq!(stop_hide, Some(t2 + STATUS_HIDE));

        let t3 = now + Duration::from_secs(3);
        update_hide_deadlines(&mut cursor_hide, &mut stop_hide, &clear, false, t3);
        assert!(stop_hide.is_none());
        assert_eq!(cursor_hide, Some(note_deadline));
    }
}

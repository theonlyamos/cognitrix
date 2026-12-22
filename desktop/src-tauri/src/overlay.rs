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
use tauri::{AppHandle, Manager, PhysicalPosition, PhysicalSize, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

use crate::engine::{self, Status};
use crate::settings;

const CURSOR: &str = "agent-cursor";
const STOP: &str = "agent-stop";
const FEED_PATH: &str = "/api/v1/computer/overlay/events";
const STOP_PATH: &str = "/api/v1/computer/overlay/stop";
const CANCEL_COUNTDOWN_PATH: &str = "/api/v1/computer/overlay/countdown/cancel";
/// Hide the cursor and the Stop pill this long after the last action.
const IDLE_HIDE: Duration = Duration::from_secs(4);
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

#[derive(Default)]
pub struct OverlayState {
    hide_after: Mutex<Option<Instant>>,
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
        let state = idle_app.state::<OverlayState>();
        let expired = state
            .hide_after
            .lock()
            .unwrap()
            .map(|deadline| Instant::now() >= deadline)
            .unwrap_or(false);
        if expired {
            *state.hide_after.lock().unwrap() = None;
            hide(&idle_app);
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

fn action_hold_duration(action: &Action) -> Duration {
    match action.kind.as_deref() {
        Some("highlight" | "circle" | "note") => {
            let ms = action.duration_ms.unwrap_or(5_000).clamp(250, 60_000);
            Duration::from_millis(ms.saturating_add(500))
        }
        Some("countdown") => {
            let secs = action.seconds.unwrap_or(3.0);
            let clamped = if secs.is_finite() { secs.clamp(0.1, 60.0) } else { 3.0 };
            Duration::from_secs_f64(clamped) + Duration::from_secs(2)
        }
        _ => IDLE_HIDE,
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

fn show_action(app: &AppHandle, action: Action) {
    let is_countdown = matches!(action.kind.as_deref(), Some("countdown" | "countdown_end"));
    if !is_countdown && !settings::load(app).agent_cursor {
        return;
    }
    let state = app.state::<OverlayState>();
    let candidate = Instant::now() + action_hold_duration(&action);
    {
        let mut guard = state.hide_after.lock().unwrap();
        *guard = match action.kind.as_deref() {
            Some("countdown_end") => Some(candidate),
            Some("clear") => guard.map(|prev| prev.min(candidate)),
            _ => Some(guard.map_or(candidate, |prev| prev.max(candidate))),
        };
    }
    if !action.agent_id.is_empty() {
        *state.agent.lock().unwrap() = Some((action.agent_id.clone(), action.agent.clone()));
    }
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Err(e) = draw(&handle, &action) {
            log::warn!("agent cursor: {e}");
        }
    });
}

fn draw(app: &AppHandle, action: &Action) -> tauri::Result<()> {
    match action.kind.as_deref() {
        Some("clear") => {
            if let Some(cursor) = app.get_webview_window(CURSOR) {
                let origin = cursor.outer_position().unwrap_or(PhysicalPosition::new(0, 0));
                let scale = cursor.scale_factor().unwrap_or(1.0);
                let draw = build_draw(action, origin, scale);
                let json = serde_json::to_string(&draw).unwrap_or_else(|_| "{}".into());
                let _ = cursor.eval(&format!("window.agentAction && window.agentAction({json})"));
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
            let _ = cursor.eval(&format!("window.agentAction && window.agentAction({json})"));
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
            let _ = stop.eval(&format!("window.agentCountdown && window.agentCountdown({json})"));
            if action.x.is_some() && action.y.is_some() {
                if let Some(win) = cursor {
                    show_quietly(&win);
                    let _ = win.eval(&format!("window.agentAction && window.agentAction({json})"));
                }
            }
            return Ok(());
        }
        Some("countdown_end") => {
            let draw = build_draw(action, PhysicalPosition::new(0, 0), 1.0);
            let json = serde_json::to_string(&draw).unwrap_or_else(|_| "{}".into());
            if let Some(stop) = app.get_webview_window(STOP) {
                let _ = stop.eval(&format!("window.agentCountdown && window.agentCountdown({json})"));
            }
            if let Some(cursor) = app.get_webview_window(CURSOR) {
                let _ = cursor.eval(&format!("window.agentAction && window.agentAction({json})"));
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
    let _ = cursor.eval(&format!("window.agentAction && window.agentAction({json})"));
    show_quietly(&stop);
    let _ = stop.eval(&format!("window.agentActive && window.agentActive({json})"));
    Ok(())
}

fn hide(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        for label in [CURSOR, STOP] {
            if let Some(window) = handle.get_webview_window(label) {
                hide_window(&window);
            }
        }
    });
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
    *app.state::<OverlayState>().hide_after.lock().unwrap() = None;
    hide(app);
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(pill) = handle.get_webview_window(STOP) {
            let _ = pill.eval("window.agentStopped && window.agentStopped()");
        }
    });
    let body = serde_json::json!({ "agent_id": agent_id }).to_string();
    post_engine(app, STOP_PATH, &body, "The engine refused the stop request")
}

/// Cancel an active safety countdown on the engine (or every active countdown
/// when `countdown_id` is None). Blocks briefly on the local engine call:
/// don't call it on the main thread.
pub fn cancel_countdown(app: &AppHandle, countdown_id: Option<String>) -> Result<(), String> {
    let handle = app.clone();
    let ui_cid = countdown_id.clone();
    let _ = app.run_on_main_thread(move || {
        let payload = serde_json::json!({
            "kind": "countdown_end",
            "countdown_id": ui_cid,
            "label": "Cancelled",
        })
        .to_string();
        if let Some(pill) = handle.get_webview_window(STOP) {
            let _ = pill.eval(&format!("window.agentCountdown && window.agentCountdown({payload})"));
        }
        if let Some(cursor) = handle.get_webview_window(CURSOR) {
            let _ = cursor.eval(&format!("window.agentAction && window.agentAction({payload})"));
        }
    });
    let body = serde_json::json!({ "countdown_id": countdown_id }).to_string();
    post_engine(app, CANCEL_COUNTDOWN_PATH, &body, "The engine refused the cancel request")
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
}

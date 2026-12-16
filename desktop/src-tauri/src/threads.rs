//! Pop-out thread windows: open any conversation in its own native desktop
//! window (one window per thread, deterministic label `thread-<session_id>`).
//!
//! Window bounds are persisted in `thread-windows.json` in the app's config
//! folder (matching `desktop.json` and `installed-apps.json`) and clamped to
//! available monitors on restore so a disconnected display never strands a
//! window off-screen.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};
use tauri::{AppHandle, Manager, PhysicalPosition, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

pub const WINDOW_PREFIX: &str = "thread-";

const DEFAULT_WIDTH: f64 = 960.0;
const DEFAULT_HEIGHT: f64 = 760.0;
const MIN_WIDTH: f64 = 520.0;
const MIN_HEIGHT: f64 = 440.0;
const MAX_WIDTH: f64 = 3840.0;
const MAX_HEIGHT: f64 = 2160.0;
const MAX_SAVED_THREADS: usize = 100;
const MIN_VISIBLE_PX: i32 = 80;

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct WindowBounds {
    pub width: f64,
    pub height: f64,
    pub x: Option<i32>,
    pub y: Option<i32>,
    pub updated_at: u64,
}

impl Default for WindowBounds {
    fn default() -> Self {
        Self {
            width: DEFAULT_WIDTH,
            height: DEFAULT_HEIGHT,
            x: None,
            y: None,
            updated_at: 0,
        }
    }
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct ThreadWindowsState {
    /// Most recently saved pop-out bounds, used as a size fallback for new threads.
    last: Option<WindowBounds>,
    /// Per-thread saved bounds keyed by validated session id.
    threads: HashMap<String, WindowBounds>,
}

static DISK_LOCK: Mutex<()> = Mutex::new(());
static LIVE_BOUNDS: OnceLock<Mutex<HashMap<String, WindowBounds>>> = OnceLock::new();

fn live_bounds() -> &'static Mutex<HashMap<String, WindowBounds>> {
    LIVE_BOUNDS.get_or_init(|| Mutex::new(HashMap::new()))
}

fn now_secs() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Strictly validate a thread (session) or team id before using it in a window
/// label or URL query parameter: ASCII alphanumeric, `-` and `_`, 1..=128 chars.
pub fn valid_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

/// Deterministic per-thread window label (`one window per thread`).
pub fn window_label(session_id: &str) -> String {
    format!("{WINDOW_PREFIX}{session_id}")
}

pub fn is_thread_window(label: &str) -> bool {
    session_id_from_label(label).is_some()
}

pub fn session_id_from_label(label: &str) -> Option<&str> {
    label.strip_prefix(WINDOW_PREFIX).filter(|id| valid_id(id))
}

fn clean_title(title: Option<&str>) -> String {
    let cleaned: String = title
        .unwrap_or("")
        .chars()
        .filter(|c| !c.is_control())
        .take(100)
        .collect::<String>()
        .trim()
        .to_string();
    if cleaned.is_empty() {
        "Cognitrix".to_string()
    } else {
        format!("{cleaned} · Cognitrix")
    }
}

/// Build the pop-out thread URL on `base`, strictly validating `session_id`
/// and optional `team_id` so no path or query injection is possible.
pub fn build_thread_url(base: &Url, session_id: &str, team_id: Option<&str>) -> Result<Url, String> {
    if !valid_id(session_id) {
        return Err("Invalid thread id".into());
    }
    if let Some(tid) = team_id {
        if !valid_id(tid) {
            return Err("Invalid team id".into());
        }
    }
    let mut url = base.clone();
    url.set_path("/home");
    let query = match team_id {
        Some(tid) => format!("team={tid}&chat={session_id}&popout=1"),
        None => format!("chat={session_id}&popout=1"),
    };
    url.set_query(Some(&query));
    url.set_fragment(None);
    if !crate::same_origin(&url, base) {
        return Err("Refusing to open a thread window outside the app origin".into());
    }
    Ok(url)
}

fn clamp_bounds(mut bounds: WindowBounds) -> WindowBounds {
    bounds.width = if bounds.width.is_finite() {
        bounds.width.clamp(MIN_WIDTH, MAX_WIDTH)
    } else {
        DEFAULT_WIDTH
    };
    bounds.height = if bounds.height.is_finite() {
        bounds.height.clamp(MIN_HEIGHT, MAX_HEIGHT)
    } else {
        DEFAULT_HEIGHT
    };
    bounds
}

fn state_path(app: &AppHandle) -> Option<PathBuf> {
    app.path().app_config_dir().ok().map(|dir| dir.join("thread-windows.json"))
}

fn load_state(app: &AppHandle) -> ThreadWindowsState {
    let mut state = state_path(app)
        .and_then(|path| fs::read_to_string(path).ok())
        .and_then(|text| serde_json::from_str::<ThreadWindowsState>(&text).ok())
        .unwrap_or_default();
    state.threads.retain(|id, _| valid_id(id));
    state
}

fn save_state(app: &AppHandle, state: &ThreadWindowsState) -> Result<(), String> {
    let path = state_path(app).ok_or("No config folder for this app")?;
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    }
    let text = serde_json::to_string_pretty(state).map_err(|e| e.to_string())?;
    fs::write(path, text).map_err(|e| e.to_string())
}

fn saved_bounds_for(app: &AppHandle, session_id: &str) -> WindowBounds {
    let state = load_state(app);
    if let Some(found) = state.threads.get(session_id) {
        return clamp_bounds(found.clone());
    }
    if let Some(last) = state.last {
        // Reuse the last preferred size for a brand-new thread pop-out, but
        // let it centre instead of stacking directly on top of another window.
        let mut sized = clamp_bounds(last);
        sized.x = None;
        sized.y = None;
        return sized;
    }
    WindowBounds::default()
}

fn persist_entries(app: &AppHandle, entries: Vec<(String, WindowBounds)>) {
    if entries.is_empty() {
        return;
    }
    let Ok(_guard) = DISK_LOCK.lock() else {
        return;
    };
    let mut state = load_state(app);
    for (session_id, bounds) in entries {
        if !valid_id(&session_id) {
            continue;
        }
        let cleaned = clamp_bounds(bounds);
        state.last = Some(cleaned.clone());
        state.threads.insert(session_id, cleaned);
    }
    if state.threads.len() > MAX_SAVED_THREADS {
        let mut by_age: Vec<(String, u64)> = state
            .threads
            .iter()
            .map(|(id, b)| (id.clone(), b.updated_at))
            .collect();
        by_age.sort_by_key(|(_, ts)| *ts);
        let drop_count = state.threads.len().saturating_sub(MAX_SAVED_THREADS);
        for (old_id, _) in by_age.into_iter().take(drop_count) {
            state.threads.remove(&old_id);
        }
    }
    if let Err(e) = save_state(app, &state) {
        log::debug!("could not save thread window state: {e}");
    }
}

fn snapshot_window_bounds(window: &WebviewWindow) -> Option<WindowBounds> {
    if window.is_minimized().unwrap_or(false) || window.is_maximized().unwrap_or(false) {
        return None;
    }
    let size = window.inner_size().ok()?;
    if size.width == 0 || size.height == 0 {
        return None;
    }
    let scale = window.scale_factor().unwrap_or(1.0).max(0.5);
    let width = size.width as f64 / scale;
    let height = size.height as f64 / scale;
    if width < MIN_WIDTH * 0.5 || height < MIN_HEIGHT * 0.5 {
        return None;
    }
    let (x, y) = match window.outer_position().ok() {
        // Ignore Windows' minimized off-screen sentinel (-32000, -32000).
        Some(pos) if pos.x > -10_000 && pos.y > -10_000 => (Some(pos.x), Some(pos.y)),
        _ => (None, None),
    };
    Some(clamp_bounds(WindowBounds {
        width,
        height,
        x,
        y,
        updated_at: now_secs(),
    }))
}

/// Clamp saved `(x, y)` onto an available monitor's work area, or return `None`
/// (to centre instead) if no monitor currently covers that position.
fn resolve_visible_position(app: &AppHandle, bounds: &WindowBounds) -> Option<PhysicalPosition<i32>> {
    let (Some(x), Some(y)) = (bounds.x, bounds.y) else {
        return None;
    };
    let monitors = app.available_monitors().ok()?;
    for monitor in monitors {
        let area = monitor.work_area();
        let left = area.position.x;
        let top = area.position.y;
        let right = left + area.size.width as i32;
        let bottom = top + area.size.height as i32;
        if x >= left - MIN_VISIBLE_PX
            && x <= right - MIN_VISIBLE_PX
            && y >= top
            && y <= bottom - MIN_VISIBLE_PX
        {
            let clamped_x = x.clamp(left, (right - MIN_VISIBLE_PX).max(left));
            let clamped_y = y.clamp(top, (bottom - MIN_VISIBLE_PX).max(top));
            return Some(PhysicalPosition::new(clamped_x, clamped_y));
        }
    }
    None
}

/// Fit saved size within the target monitor's work area when available so a
/// window saved on a 4K display doesn't overflow a smaller laptop screen.
fn clamp_to_screen(app: &AppHandle, mut bounds: WindowBounds) -> WindowBounds {
    bounds = clamp_bounds(bounds);
    if let Ok(monitors) = app.available_monitors() {
        let matched = match (bounds.x, bounds.y) {
            (Some(x), Some(y)) => monitors.iter().find(|monitor| {
                let area = monitor.work_area();
                let left = area.position.x;
                let top = area.position.y;
                let right = left + area.size.width as i32;
                let bottom = top + area.size.height as i32;
                x >= left - MIN_VISIBLE_PX
                    && x <= right - MIN_VISIBLE_PX
                    && y >= top
                    && y <= bottom - MIN_VISIBLE_PX
            }),
            _ => None,
        };
        if let Some(monitor) = matched.or_else(|| monitors.first()) {
            let scale = monitor.scale_factor().max(0.5);
            let area = monitor.work_area();
            let max_w = (area.size.width as f64 / scale).max(MIN_WIDTH);
            let max_h = (area.size.height as f64 / scale).max(MIN_HEIGHT);
            bounds.width = bounds.width.clamp(MIN_WIDTH, max_w);
            bounds.height = bounds.height.clamp(MIN_HEIGHT, max_h);
        }
    }
    bounds
}

/// Open a conversation in its own native window, or unminimize & focus it if
/// already open. Must be called from an async command/task (creating a WebView2
/// window inside a synchronous command deadlocks on Windows).
pub fn open_thread_now(
    app: &AppHandle,
    session_id: String,
    title: Option<String>,
    team_id: Option<String>,
) -> Result<(), String> {
    if !valid_id(&session_id) {
        return Err("Invalid thread id".into());
    }
    let clean_team = team_id.filter(|t| !t.is_empty());
    if let Some(ref tid) = clean_team {
        if !valid_id(tid) {
            return Err("Invalid team id".into());
        }
    }
    let label = window_label(&session_id);
    if let Some(existing) = app.get_webview_window(&label) {
        let _ = existing.unminimize();
        let _ = existing.show();
        let _ = existing.set_focus();
        if title.is_some() {
            let _ = existing.set_title(&clean_title(title.as_deref()));
        }
        return Ok(());
    }
    let base = crate::ui_base(app).ok_or("The engine isn't running yet")?;
    let url = build_thread_url(&base, &session_id, clean_team.as_deref())?;
    let bounds = clamp_to_screen(app, saved_bounds_for(app, &session_id));
    let handle = app.clone();
    let window = WebviewWindowBuilder::new(app, label, WebviewUrl::External(url))
        .title(clean_title(title.as_deref()))
        .inner_size(bounds.width, bounds.height)
        .min_inner_size(MIN_WIDTH, MIN_HEIGHT)
        .decorations(false)
        .shadow(true)
        .visible(false)
        .background_color(tauri::window::Color(11, 12, 14, 255))
        .additional_browser_args(crate::BROWSER_ARGS)
        .on_navigation({
            let handle = handle.clone();
            move |url| crate::allow_navigation(&handle, url)
        })
        .on_new_window(move |url, _| crate::open_new_window(&handle, &url))
        .on_permission_request(|_, kind| crate::permission_for(kind))
        .build()
        .map_err(|e| e.to_string())?;
    if let Some(pos) = resolve_visible_position(app, &bounds) {
        let _ = window.set_position(pos);
    } else {
        let _ = window.center();
    }
    let _ = window.show();
    let _ = window.set_focus();
    Ok(())
}

/// Track live window geometry in memory as the user moves or resizes a pop-out.
pub fn on_window_geometry_change(app: &AppHandle, label: &str) {
    let Some(session_id) = session_id_from_label(label) else {
        return;
    };
    let Some(window) = app.get_webview_window(label) else {
        return;
    };
    let Some(bounds) = snapshot_window_bounds(&window) else {
        return;
    };
    if let Ok(mut map) = live_bounds().lock() {
        map.insert(session_id.to_string(), bounds);
    }
}

/// Persist the window's final geometry when a pop-out window closes.
pub fn on_window_close(app: &AppHandle, label: &str) {
    let Some(session_id) = session_id_from_label(label) else {
        return;
    };
    let snapshot = app
        .get_webview_window(label)
        .and_then(|w| snapshot_window_bounds(&w));
    let cached = live_bounds()
        .lock()
        .ok()
        .and_then(|mut map| map.remove(session_id));
    if let Some(bounds) = snapshot.or(cached) {
        persist_entries(app, vec![(session_id.to_string(), bounds)]);
    }
}

/// Persist geometry for any pop-out windows still open when the app exits.
pub fn flush_bounds(app: &AppHandle) {
    let mut entries: HashMap<String, WindowBounds> = live_bounds()
        .lock()
        .ok()
        .map(|mut map| std::mem::take(&mut *map))
        .unwrap_or_default();
    for (label, window) in app.webview_windows() {
        if let Some(session_id) = session_id_from_label(&label) {
            if let Some(bounds) = snapshot_window_bounds(&window) {
                entries.insert(session_id.to_string(), bounds);
            }
        }
    }
    persist_entries(app, entries.into_iter().collect());
}

/// If the engine restarted on a different port, point open pop-out thread
/// windows at the new base URL while keeping their thread query intact.
pub fn on_engine_ready(app: &AppHandle, base: &str) {
    let Ok(target_base) = Url::parse(base) else {
        return;
    };
    for (label, window) in app.webview_windows() {
        if !is_thread_window(&label) {
            continue;
        }
        let Ok(current) = window.url() else {
            continue;
        };
        if crate::same_origin(&current, &target_base) {
            continue;
        }
        let mut next = target_base.clone();
        next.set_path(current.path());
        next.set_query(current.query());
        next.set_fragment(None);
        let _ = window.navigate(next);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_thread_and_team_ids_strictly() {
        assert!(valid_id("abc123"));
        assert!(valid_id("550e8400-e29b-41d4-a716-446655440000"));
        assert!(valid_id("chat_1-2"));
        assert!(!valid_id(""));
        assert!(!valid_id("../etc/passwd"));
        assert!(!valid_id("abc&admin=1"));
        assert!(!valid_id("abc?foo=bar"));
        assert!(!valid_id("abc#frag"));
        assert!(!valid_id("abc/def"));
        assert!(!valid_id("abc def"));
        assert!(!valid_id(&"a".repeat(129)));
    }

    #[test]
    fn builds_deterministic_labels_and_clean_urls() {
        let base = Url::parse("http://127.0.0.1:48210").unwrap();
        assert_eq!(window_label("sess-1"), "thread-sess-1");
        assert_eq!(session_id_from_label("thread-sess-1"), Some("sess-1"));
        assert_eq!(session_id_from_label("main"), None);
        assert_eq!(session_id_from_label("thread-../bad"), None);

        let url = build_thread_url(&base, "sess-1", None).unwrap();
        assert_eq!(url.as_str(), "http://127.0.0.1:48210/home?chat=sess-1&popout=1");

        let team_url = build_thread_url(&base, "sess-1", Some("team_2")).unwrap();
        assert_eq!(team_url.as_str(), "http://127.0.0.1:48210/home?team=team_2&chat=sess-1&popout=1");

        assert!(build_thread_url(&base, "bad&x=1", None).is_err());
        assert!(build_thread_url(&base, "sess-1", Some("bad/team")).is_err());
    }

    #[test]
    fn clamps_window_bounds_sensibly() {
        let tiny = clamp_bounds(WindowBounds {
            width: 50.0,
            height: 20.0,
            x: Some(100),
            y: Some(200),
            updated_at: 1,
        });
        assert_eq!(tiny.width, MIN_WIDTH);
        assert_eq!(tiny.height, MIN_HEIGHT);

        let invalid = clamp_bounds(WindowBounds {
            width: f64::NAN,
            height: f64::INFINITY,
            x: None,
            y: None,
            updated_at: 0,
        });
        assert_eq!(invalid.width, DEFAULT_WIDTH);
        assert_eq!(invalid.height, DEFAULT_HEIGHT);
    }
}

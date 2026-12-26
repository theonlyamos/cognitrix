//! Cognitrix desktop shell.
//!
//! The window first shows a small bundled start screen (desktop/splash) while
//! the Python engine boots, then navigates to the UI the engine serves on
//! http://127.0.0.1:<port>. The same React app runs on the web; it detects the
//! desktop shell and turns on the title bar, tray and notification features.

mod engine;
mod foreground;
mod installed;
mod notify;
mod overlay;
mod session;
mod settings;
mod threads;
mod tray;
mod update;

use serde::{Deserialize, Serialize};
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::{
    webview::{NewWindowResponse, PermissionKind, PermissionResponse},
    AppHandle, Emitter, Manager, RunEvent, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
    WindowEvent,
};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt};
use tauri_plugin_dialog::DialogExt;
use tauri_plugin_global_shortcut::{Code, GlobalShortcutExt, Modifiers, Shortcut, ShortcutState};
use tauri_plugin_opener::OpenerExt;

const MAIN: &str = "main";
const QUICK: &str = "quick";
const MINIMIZED_FLAG: &str = "--minimized";

/// WebView2 arguments for every window (they must match, or the second
/// window fails to open). The first part is wry's default. The rest stops
/// Chromium from slowing timers in a hidden window: the app usually sits in
/// the tray, and the UI's polling is what notices approvals, questions and
/// finished tasks and raises their notifications.
pub(crate) const BROWSER_ARGS: &str = "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection \
    --disable-background-timer-throttling --disable-renderer-backgrounding \
    --disable-backgrounding-occluded-windows";

fn quick_ask_shortcut() -> Shortcut {
    Shortcut::new(Some(Modifiers::ALT), Code::Space)
}

fn quick_ask_computer_shortcut() -> Shortcut {
    Shortcut::new(Some(Modifiers::ALT | Modifiers::SHIFT), Code::Space)
}

fn is_loopback_host(host: &str) -> bool {
    if host.eq_ignore_ascii_case("localhost") {
        return true;
    }
    if let Ok(ip) = host.parse::<std::net::Ipv4Addr>() {
        return ip.is_loopback();
    }
    let trimmed = host
        .strip_prefix('[')
        .and_then(|h| h.strip_suffix(']'))
        .unwrap_or(host);
    if let Ok(ip) = trimmed.parse::<std::net::Ipv6Addr>() {
        return ip.is_loopback();
    }
    false
}

/// Validate a `COGNITRIX_FRONTEND_DEV_URL` override (e.g. `http://127.0.0.1:5173`).
/// Only loopback `http`/`https` origins with no credentials, path, query, or
/// fragment are accepted. Returns `None` when unset or invalid.
pub(crate) fn parse_frontend_dev_url(raw: &str) -> Option<Url> {
    let cleaned = raw.trim();
    if cleaned.is_empty()
        || cleaned.chars().any(|c| c.is_control() || c.is_whitespace() || c == '\\')
    {
        return None;
    }
    let parsed = Url::parse(cleaned).ok()?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return None;
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return None;
    }
    if parsed.query().is_some() || parsed.fragment().is_some() {
        return None;
    }
    if !matches!(parsed.path(), "" | "/") {
        return None;
    }
    let host = parsed.host_str()?;
    if !is_loopback_host(host) {
        return None;
    }
    Some(parsed)
}

static WARNED_INVALID_DEV_URL: AtomicBool = AtomicBool::new(false);

fn parse_frontend_dev_url_warn_once(raw: &str, warned: &AtomicBool) -> Option<Url> {
    if raw.trim().is_empty() {
        return None;
    }
    let parsed = parse_frontend_dev_url(raw);
    if parsed.is_none() && !warned.swap(true, Ordering::Relaxed) {
        log::warn!(
            "ignoring invalid COGNITRIX_FRONTEND_DEV_URL (must be a loopback http/https origin)"
        );
    }
    parsed
}

/// Read and validate `COGNITRIX_FRONTEND_DEV_URL` in debug builds only.
/// Release builds ignore this override so shipped binaries only ever load the
/// local engine's UI on `http://127.0.0.1:*`.
pub(crate) fn frontend_dev_url() -> Option<Url> {
    if !cfg!(debug_assertions) {
        return None;
    }
    let raw = std::env::var("COGNITRIX_FRONTEND_DEV_URL").ok()?;
    parse_frontend_dev_url_warn_once(&raw, &WARNED_INVALID_DEV_URL)
}

/// In debug builds, if `COGNITRIX_FRONTEND_DEV_URL` points at a loopback origin
/// other than `http://127.0.0.1:*` (e.g. `http://localhost:5173`,
/// `https://127.0.0.1:5173`, `https://localhost:5173`, or `http://[::1]:5173`),
/// grant that exact origin the `capabilities/engine.json` IPC permissions at
/// runtime while keeping release capabilities restricted to `http://127.0.0.1:*`.
#[cfg(debug_assertions)]
fn register_dev_frontend_capability(app: &AppHandle) {
    let Some(dev_origin) = frontend_dev_url() else {
        return;
    };
    if dev_origin.scheme() == "http" && dev_origin.host_str() == Some("127.0.0.1") {
        return;
    }
    #[derive(Deserialize)]
    struct EngineCapability {
        windows: Vec<String>,
        permissions: Vec<String>,
    }
    let base: EngineCapability =
        match serde_json::from_str(include_str!("../capabilities/engine.json")) {
            Ok(cap) => cap,
            Err(e) => {
                log::warn!("could not parse engine.json for dev capability: {e}");
                return;
            }
        };
    let mut capability = tauri::ipc::CapabilityBuilder::new("engine-pages-dev")
        .local(false)
        .remote(dev_origin.as_str().trim_end_matches('/').to_string())
        .windows(base.windows);
    for permission in base.permissions {
        capability = capability.permission(permission);
    }
    if let Err(e) = app.add_capability(capability) {
        log::warn!("could not register dev IPC capability for {dev_origin}: {e}");
    }
}

pub(crate) fn same_origin(a: &Url, b: &Url) -> bool {
    a.scheme() == b.scheme()
        && a.host_str() == b.host_str()
        && a.port_or_known_default() == b.port_or_known_default()
}

/// The UI origin the desktop windows should load: `COGNITRIX_FRONTEND_DEV_URL`
/// when configured and valid, otherwise the engine's own `http://127.0.0.1:<port>`.
pub(crate) fn ui_base_from(engine_base: &str) -> String {
    if let Some(dev) = frontend_dev_url() {
        return dev.as_str().trim_end_matches('/').to_string();
    }
    engine_base.trim_end_matches('/').to_string()
}

pub(crate) fn ui_base(app: &AppHandle) -> Option<Url> {
    let status = app.state::<engine::Engine>().status();
    if !matches!(status.status, engine::Status::Running) {
        return None;
    }
    if let Some(dev) = frontend_dev_url() {
        return Some(dev);
    }
    status.url.and_then(|u| Url::parse(&u).ok())
}

/// Only the engine's own pages (the bundled start screen, or a validated
/// loopback `COGNITRIX_FRONTEND_DEV_URL`) open inside the app. Anything else
/// goes to the default browser.
pub(crate) fn allow_navigation(app: &AppHandle, url: &Url) -> bool {
    let local_app = matches!(url.scheme(), "tauri" | "asset")
        || (url.scheme() == "http" && url.host_str() == Some("tauri.localhost"))
        || (url.scheme() == "https" && url.host_str() == Some("tauri.localhost"));
    let engine = url.scheme() == "http" && url.host_str() == Some("127.0.0.1");
    let dev_ui = frontend_dev_url().is_some_and(|dev| same_origin(&dev, url));
    if local_app || engine || dev_ui || url.scheme() == "about" || url.scheme() == "blob" || url.scheme() == "data" {
        return true;
    }
    open_in_browser(app, url);
    false
}

/// Web and mail links leave the app for the default browser or mail app.
/// Every other scheme (file:, javascript:, custom protocols) is dropped.
fn is_browser_link(url: &Url) -> bool {
    matches!(url.scheme(), "http" | "https" | "mailto")
}

fn open_in_browser(app: &AppHandle, url: &Url) {
    if is_browser_link(url) {
        let _ = app.opener().open_url(url.as_str(), None::<&str>);
    }
}

/// A page asked for a new window: a `target="_blank"` link in a chat reply,
/// an artifact or an app, or `window.open`. The webview would otherwise drop
/// it silently, so the link opens in the default browser instead and no bare
/// webview window appears.
pub(crate) fn open_new_window(app: &AppHandle, url: &Url) -> NewWindowResponse<tauri::Wry> {
    open_in_browser(app, url);
    NewWindowResponse::Deny
}

/// Voice input in the chat box records the microphone. These windows only
/// ever show the bundled start screen or the engine's pages (see
/// `allow_navigation`), so the microphone is allowed without a prompt;
/// everything else keeps the webview's default behaviour.
pub(crate) fn permission_for(kind: PermissionKind) -> PermissionResponse {
    match kind {
        PermissionKind::Microphone => PermissionResponse::Allow,
        _ => PermissionResponse::Default,
    }
}

fn build_main_window(app: &AppHandle) -> tauri::Result<WebviewWindow> {
    let handle = app.clone();
    WebviewWindowBuilder::new(app, MAIN, WebviewUrl::App("index.html".into()))
        .title("Cognitrix")
        .inner_size(1440.0, 900.0)
        .min_inner_size(960.0, 620.0)
        .center()
        .decorations(false)
        .shadow(true)
        .visible(false)
        .background_color(tauri::window::Color(11, 12, 14, 255))
        .additional_browser_args(BROWSER_ARGS)
        .on_navigation({
            let handle = handle.clone();
            move |url| allow_navigation(&handle, url)
        })
        .on_new_window(move |url, _| open_new_window(&handle, &url))
        .on_permission_request(|_, kind| permission_for(kind))
        .build()
}

fn build_quick_window(app: &AppHandle, base: &str) -> tauri::Result<WebviewWindow> {
    let url = Url::parse(&format!("{base}/quick")).expect("engine url");
    let handle = app.clone();
    // See-through so the voice pill and its answer cards float on their own
    // (macOS stays opaque, see overlay::see_through). The page draws its own
    // shadows, so the window has none.
    let builder = WebviewWindowBuilder::new(app, QUICK, WebviewUrl::External(url))
        .title("Quick ask")
        .inner_size(QUICK_WIDTH, QUICK_MIN_HEIGHT)
        .decorations(false)
        .resizable(false)
        .always_on_top(true)
        .skip_taskbar(true)
        .shadow(cfg!(target_os = "macos"))
        .visible(false);
    #[cfg(target_os = "macos")]
    let builder = builder.background_color(tauri::window::Color(17, 19, 21, 255));
    #[cfg(not(target_os = "macos"))]
    let builder = builder.background_color(tauri::window::Color(0, 0, 0, 0));
    overlay::see_through(builder)
        .additional_browser_args(BROWSER_ARGS)
        .on_navigation({
            let handle = handle.clone();
            move |url| allow_navigation(&handle, url)
        })
        .on_new_window(move |url, _| open_new_window(&handle, &url))
        .on_permission_request(|_, kind| permission_for(kind))
        .build()
}

const QUICK_WIDTH: f64 = 720.0;
const QUICK_MIN_HEIGHT: f64 = 88.0;
/// Gap between the pill and the taskbar (or the bottom of the screen).
const QUICK_BOTTOM_GAP: f64 = 12.0;

/// The monitor the mouse is on, so quick ask opens on the screen in use.
fn quick_monitor(window: &WebviewWindow) -> Option<tauri::Monitor> {
    window
        .cursor_position()
        .ok()
        .and_then(|p| window.monitor_from_point(p.x, p.y).ok().flatten())
        .or_else(|| window.current_monitor().ok().flatten())
        .or_else(|| window.primary_monitor().ok().flatten())
}

/// Size the quick ask window to `height` (CSS pixels) and dock it at the
/// bottom centre of the work area, just above the taskbar, so it grows
/// upward as answers come in.
fn dock_quick(window: &WebviewWindow, height: Option<f64>, monitor: Option<tauri::Monitor>) {
    let Some(monitor) = monitor.or_else(|| quick_monitor(window)) else {
        let _ = window.center();
        return;
    };
    let scale = monitor.scale_factor();
    let area = monitor.work_area();
    let max_height = (area.size.height as f64 / scale) - QUICK_BOTTOM_GAP * 2.0;
    let css_height = match height {
        Some(h) => h,
        None => window
            .inner_size()
            .map(|s| s.height as f64 / window.scale_factor().unwrap_or(scale))
            .unwrap_or(QUICK_MIN_HEIGHT),
    }
    .clamp(QUICK_MIN_HEIGHT, max_height.max(QUICK_MIN_HEIGHT));
    let width = (QUICK_WIDTH * scale).round() as i32;
    let height = (css_height * scale).round() as i32;
    let x = area.position.x + (area.size.width as i32 - width) / 2;
    let y = area.position.y + area.size.height as i32 - height - (QUICK_BOTTOM_GAP * scale).round() as i32;
    let _ = window.set_size(tauri::PhysicalSize::new(width as u32, height as u32));
    let _ = window.set_position(tauri::PhysicalPosition::new(x, y));
}

/// The page reports how tall its pill and cards are; the window follows,
/// keeping its bottom edge where it is.
#[tauri::command]
fn fit_quick_ask(window: WebviewWindow, height: f64) {
    if window.label() != QUICK {
        return;
    }
    let monitor = window.current_monitor().ok().flatten();
    dock_quick(&window, Some(height), monitor);
}

/// Called by the engine module once the engine answers on its port.
pub(crate) fn on_engine_ready(app: &AppHandle, base: &str) {
    let ui_origin = ui_base_from(base);
    let target_origin = Url::parse(&ui_origin).ok();
    if let Some(main) = app.get_webview_window(MAIN) {
        let on_ui = match (main.url().ok(), target_origin.as_ref()) {
            (Some(current), Some(target)) => same_origin(&current, target),
            _ => false,
        };
        if !on_ui {
            if let Ok(url) = Url::parse(&format!("{ui_origin}/home")) {
                let _ = main.navigate(url);
            }
        }
    }
    match app.get_webview_window(QUICK) {
        Some(quick) => {
            let stale = match (quick.url().ok(), target_origin.as_ref()) {
                (Some(current), Some(target)) => !same_origin(&current, target),
                _ => true,
            };
            if stale {
                if let Ok(url) = Url::parse(&format!("{ui_origin}/quick")) {
                    let _ = quick.navigate(url);
                }
            }
        }
        None => {
            if let Err(e) = build_quick_window(app, &ui_origin) {
                log::warn!("could not create the quick ask window: {e}");
            }
        }
    }
    installed::on_engine_ready(app);
    threads::on_engine_ready(app, &ui_origin);
}

pub(crate) fn show_main(app: &AppHandle, path: Option<String>) {
    if let Some(main) = app.get_webview_window(MAIN) {
        let _ = main.unminimize();
        let _ = main.show();
        let _ = main.set_focus();
        if let Some(path) = path {
            let _ = main.emit("navigate", path);
        }
    }
}

/// The in-app route for a `cognitrix://` link, or None for links we don't know.
/// `cognitrix://pair` opens Settings › Devices, where devices are paired now.
/// (It used to carry a web account's address and pairing code for the old PC
/// link; whatever follows it is ignored.)
fn link_route(url: &str) -> Option<String> {
    let rest = url.strip_prefix("cognitrix://")?;
    let (target, _) = rest.split_once('?').unwrap_or((rest, ""));
    match target.trim_end_matches('/') {
        "pair" => Some("/settings/devices".to_string()),
        _ => None,
    }
}

// A link that arrived before the engine's page was up; the page asks for it.
static PENDING_LINK: std::sync::Mutex<Option<String>> = std::sync::Mutex::new(None);

fn open_link(app: &AppHandle, url: &str) {
    // cognitrix://app/<slug>: an installed app's launcher (macOS).
    if let Some(slug) = installed::slug_from_link(url) {
        installed::open_app(app, slug, None, None);
        return;
    }
    if let Some(route) = link_route(url) {
        if let Ok(mut pending) = PENDING_LINK.lock() {
            *pending = Some(route.clone());
        }
        show_main(app, Some(route));
    }
}

fn watch_links(app: &AppHandle) {
    use tauri_plugin_deep_link::DeepLinkExt;
    #[cfg(any(windows, target_os = "linux"))]
    if let Err(e) = app.deep_link().register_all() {
        log::warn!("could not register cognitrix:// links: {e}");
    }
    if let Ok(Some(urls)) = app.deep_link().get_current() {
        for url in urls {
            open_link(app, url.as_str());
        }
    }
    let handle = app.clone();
    app.deep_link().on_open_url(move |event| {
        for url in event.urls() {
            open_link(&handle, url.as_str());
        }
    });
}

/// The page asks once it's up: a link that opened the app before it was ready.
#[tauri::command]
fn take_pending_link() -> Option<String> {
    PENDING_LINK.lock().ok().and_then(|mut pending| pending.take())
}

const QUICK_ASK_MODE_DEFAULT: &str = "default";
const QUICK_ASK_MODE_COMPUTER: &str = "computer";

#[derive(Serialize, Clone, Debug, PartialEq, Eq)]
struct QuickAskOpenPayload {
    mode: &'static str,
    target: Option<foreground::ForegroundWindow>,
}

#[derive(Default)]
struct QuickAskState {
    computer_mode: bool,
    target: Option<foreground::ForegroundWindow>,
    pending_open: Option<QuickAskOpenPayload>,
    hiding: bool,
    hide_seq: u64,
}

static QUICK_ASK_STATE: std::sync::Mutex<QuickAskState> = std::sync::Mutex::new(QuickAskState {
    computer_mode: false,
    target: None,
    pending_open: None,
    hiding: false,
    hide_seq: 0,
});

struct QuickAskHideGuard {
    seq: u64,
}

impl QuickAskHideGuard {
    fn is_current(&self) -> bool {
        let state = QUICK_ASK_STATE.lock().unwrap_or_else(|e| e.into_inner());
        state.hiding && state.hide_seq == self.seq
    }
}

impl Drop for QuickAskHideGuard {
    fn drop(&mut self) {
        let mut state = QUICK_ASK_STATE.lock().unwrap_or_else(|e| e.into_inner());
        if state.hide_seq == self.seq {
            state.hiding = false;
        }
    }
}

fn clear_quick_ask_state_locked(state: &mut QuickAskState) {
    state.computer_mode = false;
    state.target = None;
    state.pending_open = None;
}

fn begin_quick_ask_hide() -> QuickAskHideGuard {
    let mut state = QUICK_ASK_STATE.lock().unwrap_or_else(|e| e.into_inner());
    clear_quick_ask_state_locked(&mut state);
    state.hiding = true;
    state.hide_seq = state.hide_seq.wrapping_add(1);
    QuickAskHideGuard { seq: state.hide_seq }
}

fn set_quick_ask_mode_in_state(state: &mut QuickAskState, computer_mode: bool) {
    state.computer_mode = computer_mode;
    if let Some(pending) = state.pending_open.as_mut() {
        pending.mode = if computer_mode {
            QUICK_ASK_MODE_COMPUTER
        } else {
            QUICK_ASK_MODE_DEFAULT
        };
    }
}

#[derive(Debug, PartialEq, Eq)]
enum QuickAskAction {
    Hide,
    Open(QuickAskOpenPayload),
}

fn next_quick_ask_action(
    visible: bool,
    computer_mode: bool,
    state: &mut QuickAskState,
    capture: impl FnOnce() -> Option<foreground::ForegroundWindow>,
) -> QuickAskAction {
    if visible {
        if computer_mode && !state.computer_mode {
            state.computer_mode = true;
            let payload = QuickAskOpenPayload {
                mode: QUICK_ASK_MODE_COMPUTER,
                target: state.target.clone(),
            };
            state.pending_open = Some(payload.clone());
            state.hiding = false;
            state.hide_seq = state.hide_seq.wrapping_add(1);
            return QuickAskAction::Open(payload);
        }
        clear_quick_ask_state_locked(state);
        return QuickAskAction::Hide;
    }
    let target = capture();
    state.computer_mode = computer_mode;
    state.target = target.clone();
    let payload = QuickAskOpenPayload {
        mode: if computer_mode {
            QUICK_ASK_MODE_COMPUTER
        } else {
            QUICK_ASK_MODE_DEFAULT
        },
        target,
    };
    state.pending_open = Some(payload.clone());
    state.hiding = false;
    state.hide_seq = state.hide_seq.wrapping_add(1);
    QuickAskAction::Open(payload)
}

fn hide_quick_window(quick: &WebviewWindow) {
    let _guard = begin_quick_ask_hide();
    let was_visible = quick.is_visible().unwrap_or(true);
    let _ = quick.hide();
    if was_visible {
        let _ = quick.emit("quick-ask-hide", ());
    }
}

pub(crate) fn toggle_quick_ask(app: &AppHandle) {
    toggle_quick_ask_mode(app, false);
}

pub(crate) fn toggle_quick_ask_mode(app: &AppHandle, computer_mode: bool) {
    let Some(quick) = app.get_webview_window(QUICK) else {
        // Engine not ready yet: open the main window, which shows progress.
        show_main(app, None);
        return;
    };
    let window_visible = quick.is_visible().unwrap_or(false);
    let is_hiding = QUICK_ASK_STATE
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .hiding;
    let visible = window_visible && !is_hiding;
    // CRITICAL: capture the foreground window BEFORE quick.show()/set_focus() steals OS focus.
    let captured = if !visible {
        foreground::capture_foreground_window()
    } else {
        None
    };
    let action = {
        let mut state = QUICK_ASK_STATE.lock().unwrap_or_else(|e| e.into_inner());
        next_quick_ask_action(visible, computer_mode, &mut state, || captured)
    };
    match action {
        QuickAskAction::Hide => {
            hide_quick_window(&quick);
        }
        QuickAskAction::Open(payload) => {
            if !quick.is_visible().unwrap_or(false) {
                // It may have been sent to the sign-in page (or on to /home after
                // signing in there); always open on quick ask.
                if let Ok(mut url) = quick.url() {
                    if url.path() != "/quick" {
                        url.set_path("/quick");
                        url.set_query(None);
                        let _ = quick.navigate(url);
                    }
                }
                dock_quick(&quick, None, None);
                let _ = quick.show();
            }
            let _ = quick.set_focus();
            let _ = quick.emit("quick-ask-open", payload);
        }
    }
}

/// Show a system notification; clicking it opens `path` in the main window.
pub(crate) fn notify(app: &AppHandle, title: &str, body: &str, path: Option<&str>) -> bool {
    notify::show(
        app,
        notify::Notice { title, body, path: notify::clean_path(path.map(str::to_owned)), urgent: false, approval: None, app: None },
    )
}

pub(crate) fn autostart_enabled(app: &AppHandle) -> bool {
    app.autolaunch().is_enabled().unwrap_or(false)
}

/// Add the app to (or remove it from) the apps the OS opens when you sign
/// in: the Run key on Windows, a LaunchAgent on macOS, an autostart entry on
/// Linux. It opens minimized to the tray, and the engine starts with it.
pub(crate) fn set_autostart(app: &AppHandle, enable: bool) -> Result<(), String> {
    let launcher = app.autolaunch();
    let result = if enable { launcher.enable() } else { launcher.disable() };
    result.map_err(|e| e.to_string())?;
    tray::set_autostart_tick(app, autostart_enabled(app));
    Ok(())
}

/// Turn "Launch at startup" on the first time the app runs, and re-register
/// it on later runs so the entry follows the app after an update or a move.
/// Development builds are left alone.
fn init_autostart(app: &AppHandle) {
    if cfg!(debug_assertions) {
        return;
    }
    let mut prefs = settings::load(app);
    let enable = if prefs.autostart_initialized { autostart_enabled(app) } else { true };
    if enable {
        if let Err(e) = set_autostart(app, true) {
            log::warn!("could not turn on launch at startup: {e}");
            return;
        }
    }
    if !prefs.autostart_initialized {
        prefs.autostart_initialized = true;
        let _ = settings::save(app, &prefs);
    }
}

pub(crate) fn open_engine_log(app: &AppHandle) {
    let path = engine::log_path(app);
    let _ = app.opener().reveal_item_in_dir(path);
}

// ---------- Commands the UI calls (window.__TAURI_INTERNALS__.invoke) ----------

/// Open a link in the default browser (or mail app): Google/GitHub sign-in,
/// and links clicked in chat replies. Only http, https and mailto links.
#[tauri::command]
fn open_external(app: AppHandle, url: String) -> Result<(), String> {
    let parsed = Url::parse(&url).map_err(|e| e.to_string())?;
    if !is_browser_link(&parsed) {
        return Err("Only web and mail links can be opened".into());
    }
    app.opener()
        .open_url(parsed.as_str(), None::<&str>)
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn engine_status(app: AppHandle) -> engine::EngineStatus {
    app.state::<engine::Engine>().status()
}

#[tauri::command]
fn restart_engine(app: AppHandle) {
    engine::restart(&app);
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum FolderKind {
    Logs,
    Data,
    Working,
}

#[tauri::command]
fn open_folder(app: AppHandle, kind: FolderKind) -> Result<(), String> {
    let path = match kind {
        FolderKind::Logs => return Ok(open_engine_log(&app)),
        FolderKind::Data => settings::data_folder(&app),
        FolderKind::Working => settings::working_folder(&app, &settings::load(&app)),
    };
    app.opener()
        .open_path(path.display().to_string(), None::<&str>)
        .map_err(|e| e.to_string())
}

#[derive(Serialize)]
struct DesktopSettingsView {
    close_to_tray: bool,
    notify_desktop: bool,
    start_with_windows: bool,
    working_folder: String,
    data_folder: String,
    quick_ask_shortcut: String,
    quick_ask_computer_shortcut: String,
    version: String,
    agent_cursor: bool,
}

fn settings_view(app: &AppHandle) -> DesktopSettingsView {
    let prefs = settings::load(app);
    DesktopSettingsView {
        close_to_tray: prefs.close_to_tray,
        notify_desktop: prefs.notify_desktop,
        start_with_windows: autostart_enabled(app),
        working_folder: settings::working_folder(app, &prefs).display().to_string(),
        data_folder: settings::data_folder(app).display().to_string(),
        quick_ask_shortcut: "Alt+Space".into(),
        quick_ask_computer_shortcut: "Alt+Shift+Space".into(),
        version: app.package_info().version.to_string(),
        agent_cursor: prefs.agent_cursor,
    }
}

#[tauri::command]
fn get_desktop_settings(app: AppHandle) -> DesktopSettingsView {
    settings_view(&app)
}

#[derive(Deserialize)]
struct DesktopSettingsPatch {
    close_to_tray: Option<bool>,
    notify_desktop: Option<bool>,
    start_with_windows: Option<bool>,
    agent_cursor: Option<bool>,
}

#[tauri::command]
fn set_desktop_settings(app: AppHandle, patch: DesktopSettingsPatch) -> Result<DesktopSettingsView, String> {
    let mut prefs = settings::load(&app);
    if let Some(value) = patch.close_to_tray {
        prefs.close_to_tray = value;
    }
    if let Some(value) = patch.notify_desktop {
        prefs.notify_desktop = value;
    }
    if let Some(value) = patch.agent_cursor {
        prefs.agent_cursor = value;
    }
    settings::save(&app, &prefs)?;
    if let Some(enable) = patch.start_with_windows {
        set_autostart(&app, enable)?;
    }
    Ok(settings_view(&app))
}

/// Let the person pick the folder the agent's shell and file tools are
/// limited to, then restart the engine so it takes effect.
#[tauri::command]
async fn pick_working_folder(app: AppHandle) -> Result<Option<String>, String> {
    let Some(picked) = app.dialog().file().set_title("Choose the agents' working folder").blocking_pick_folder() else {
        return Ok(None);
    };
    let path = picked.into_path().map_err(|e| e.to_string())?;
    let mut prefs = settings::load(&app);
    prefs.working_folder = Some(path.display().to_string());
    settings::save(&app, &prefs)?;
    engine::restart(&app);
    Ok(Some(path.display().to_string()))
}

/// Native folder picker for adding a working folder to a chat or an agent.
/// Only returns the path; the engine checks it before anything uses it.
#[tauri::command]
async fn pick_folder(app: AppHandle, title: Option<String>) -> Result<Option<String>, String> {
    let title = title.unwrap_or_else(|| "Add a folder".to_string());
    let Some(picked) = app.dialog().file().set_title(&title).blocking_pick_folder() else {
        return Ok(None);
    };
    let path = picked.into_path().map_err(|e| e.to_string())?;
    Ok(Some(path.display().to_string()))
}

/// Returns whether a notification was shown, so the UI can fall back to its
/// own toast when they're off or Windows refused it. Async so the toast call
/// never blocks the window's thread.
#[tauri::command]
async fn desktop_notify(
    app: AppHandle,
    title: String,
    body: String,
    path: Option<String>,
    urgent: Option<bool>,
    approval: Option<String>,
) -> bool {
    notify::show(
        &app,
        notify::Notice {
            title: &title,
            body: &body,
            path: notify::clean_path(path),
            urgent: urgent.unwrap_or(false),
            approval: notify::clean_approval(approval),
            app: None,
        },
    )
}

/// The sign-in the app saved last time (see session.rs).
#[tauri::command]
fn get_saved_session(app: AppHandle) -> Option<String> {
    session::load(&app)
}

#[tauri::command]
fn save_session(app: AppHandle, token: String) -> Result<(), String> {
    session::save(&app, &token)
}

#[tauri::command]
fn clear_session(app: AppHandle) {
    session::clear(&app);
}

#[tauri::command]
async fn test_notification(app: AppHandle) -> Result<(), String> {
    notify::test(&app)
}

/// An app agents built (Apps page), in a window of its own: the engine's
/// /apps/open/<slug> page, which shows the app under a bar with Close.
/// Opening the same app again brings its window to the front. Async: on
/// Windows, creating a WebView2 window inside a synchronous command deadlocks.
#[tauri::command]
async fn open_app_window(app: AppHandle, slug: String, title: Option<String>) -> Result<(), String> {
    if !installed::valid_slug(&slug) {
        return Err("Not an app name".into());
    }
    if app.state::<engine::Engine>().status().url.is_none() {
        return Err("The engine isn't running yet".into());
    }
    installed::open_app_now(&app, slug, title, None)
}

/// Pop a chat thread out into its own native window (deterministic label
/// `thread-<session_id>`; unminimizes and focuses if already open). Async: on
/// Windows, creating a WebView2 window inside a synchronous command deadlocks.
#[tauri::command]
async fn open_thread_window(
    app: AppHandle,
    session_id: String,
    title: Option<String>,
    team_id: Option<String>,
) -> Result<(), String> {
    threads::open_thread_now(&app, session_id, title, team_id)
}

#[tauri::command]
fn show_main_window(app: AppHandle, path: Option<String>) {
    show_main(&app, path);
}

/// The token the app started the engine with, for the app's own windows:
/// terminals on this PC answer only requests that carry it, so a browser
/// signed in on the same PC can't open a shell here (the engine pages'
/// capability grants this; other pages can't call it).
#[tauri::command]
fn terminal_token(app: AppHandle) -> Option<String> {
    engine::desktop_token(&app)
}

/// The Stop button on the agent cursor's pill (stop.html).
#[tauri::command]
async fn overlay_stop(app: AppHandle, agent_id: Option<String>) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || overlay::stop(&app, agent_id))
        .await
        .map_err(|e| e.to_string())?
}

/// The Cancel button on the safety countdown pill (stop.html).
#[tauri::command]
async fn overlay_cancel_countdown(app: AppHandle, countdown_id: Option<String>) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || overlay::cancel_countdown(&app, countdown_id))
        .await
        .map_err(|e| e.to_string())?
}

/// The Quick Ask page asks once it mounts for an open payload (`mode`, `target`)
/// that may have been emitted while `quick.navigate(url)` was reloading `/quick`.
#[tauri::command]
fn take_quick_ask_open(window: WebviewWindow) -> Option<QuickAskOpenPayload> {
    if window.label() != QUICK {
        return None;
    }
    QUICK_ASK_STATE
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .pending_open
        .take()
}

/// Syncs in-window Computer Mode toggles (`Alt+S` / chip) back to Rust so the
/// global `Alt+Shift+Space` shortcut knows whether Quick Ask is in Computer Mode.
#[tauri::command]
fn set_quick_ask_mode(window: WebviewWindow, computer_mode: bool) {
    if window.label() != QUICK {
        return;
    }
    let mut state = QUICK_ASK_STATE.lock().unwrap_or_else(|e| e.into_inner());
    set_quick_ask_mode_in_state(&mut state, computer_mode);
}

#[tauri::command]
fn hide_quick_ask(window: WebviewWindow) {
    if window.label() != QUICK {
        return;
    }
    hide_quick_window(&window);
}

#[tauri::command]
async fn hide_quick_ask_and_focus(window: WebviewWindow, window_id: Option<i64>) -> bool {
    if window.label() != QUICK {
        return false;
    }
    let was_visible = window.is_visible().unwrap_or(true);
    let guard = begin_quick_ask_hide();

    // Restore OS focus BEFORE hiding Quick Ask while Cognitrix still holds
    // foreground ownership (required on Windows and macOS 14+ cooperative activation).
    #[cfg(target_os = "linux")]
    let focused = match window_id {
        Some(wid) if wid > 0 => {
            tauri::async_runtime::spawn_blocking(move || foreground::restore_focus(wid))
                .await
                .unwrap_or(false)
        }
        _ => false,
    };
    #[cfg(not(target_os = "linux"))]
    let focused = match window_id {
        Some(wid) if wid > 0 => foreground::restore_focus(wid),
        _ => false,
    };

    if guard.is_current() {
        let _ = window.hide();
        if was_visible {
            let _ = window.emit("quick-ask-hide", ());
        }
    }
    drop(guard);
    focused
}

pub fn run() {
    let app = tauri::Builder::default()
        // Must be first: a second launch focuses the running app instead.
        .plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
            // An installed app's shortcut opens that app, not the main window.
            match installed::slug_from_args(&argv) {
                Some(slug) => installed::open_app(app, slug, None, None),
                None => show_main(app, None),
            }
        }))
        // After single-instance: a cognitrix:// link opened while the app
        // runs reaches this instance through it.
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_dialog::init())
        // The plugin's own link script swallows target=_blank clicks and calls
        // a command no capability grants (and that artifact frames can't
        // reach), so links did nothing. Links go through `on_new_window` and
        // `open_external` instead.
        .plugin(
            tauri_plugin_opener::Builder::new()
                .open_js_links_on_click(false)
                .build(),
        )
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec![MINIMIZED_FLAG]),
        ))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, shortcut, event| {
                    if event.state() != ShortcutState::Pressed {
                        return;
                    }
                    if *shortcut == quick_ask_shortcut() {
                        toggle_quick_ask_mode(app, false);
                    } else if *shortcut == quick_ask_computer_shortcut() {
                        toggle_quick_ask_mode(app, true);
                    }
                })
                .build(),
        )
        .manage(engine::Engine::new())
        .setup(|app| {
            let handle = app.handle().clone();
            #[cfg(debug_assertions)]
            register_dev_frontend_capability(&handle);
            let main = build_main_window(&handle)?;
            // Started by an installed app's shortcut: only that app's window
            // opens (once the engine is up); Cognitrix stays in the tray.
            let launched_app = installed::slug_from_args(std::env::args());
            let app_link = {
                use tauri_plugin_deep_link::DeepLinkExt;
                handle.deep_link().get_current().ok().flatten().is_some_and(|urls| {
                    urls.iter().any(|u| installed::slug_from_link(u.as_str()).is_some())
                })
            };
            if !std::env::args().any(|arg| arg == MINIMIZED_FLAG) && launched_app.is_none() && !app_link {
                main.show()?;
            }
            tray::create(&handle)?;
            installed::init(&handle);
            if let Some(slug) = launched_app {
                installed::open_app(&handle, slug, None, None);
            }
            // (A cognitrix://app/ link opens its app in watch_links below.)
            init_autostart(&handle);
            notify::init(&handle);
            if let Err(e) = handle.global_shortcut().register(quick_ask_shortcut()) {
                log::warn!("Alt+Space is taken by another app, quick ask has no hotkey: {e}");
            }
            if let Err(e) = handle.global_shortcut().register(quick_ask_computer_shortcut()) {
                log::warn!(
                    "Alt+Shift+Space is taken by another app, quick ask computer mode has no hotkey: {e}"
                );
            }
            watch_links(&handle);
            engine::start(&handle);
            overlay::watch(&handle);
            update::watch(&handle);
            Ok(())
        })
        .on_window_event(|window, event| match event {
            WindowEvent::CloseRequested { api, .. } if window.label() == MAIN => {
                if settings::load(window.app_handle()).close_to_tray {
                    api.prevent_close();
                    let _ = window.hide();
                } else {
                    window.app_handle().exit(0);
                }
            }
            WindowEvent::CloseRequested { .. } if threads::is_thread_window(window.label()) => {
                threads::on_window_close(window.app_handle(), window.label());
            }
            WindowEvent::Moved(_) | WindowEvent::Resized(_) if threads::is_thread_window(window.label()) => {
                threads::on_window_geometry_change(window.app_handle(), window.label());
            }
            WindowEvent::Focused(false) if window.label() == QUICK => {
                let hiding = QUICK_ASK_STATE
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .hiding;
                if !hiding && window.is_visible().unwrap_or(false) {
                    let _guard = begin_quick_ask_hide();
                    let _ = window.hide();
                    // The page closes the microphone on this.
                    let _ = window.emit("quick-ask-hide", ());
                }
            }
            _ => {}
        })
        .invoke_handler(tauri::generate_handler![
            take_pending_link,
            engine_status,
            restart_engine,
            open_folder,
            open_external,
            get_desktop_settings,
            set_desktop_settings,
            pick_working_folder,
            pick_folder,
            desktop_notify,
            show_main_window,
            open_app_window,
            open_thread_window,
            installed::install_app,
            installed::uninstall_app,
            installed::list_installed_apps,
            installed::set_app_tray_allowed,
            installed::set_app_tray,
            installed::app_notify,
            hide_quick_ask,
            hide_quick_ask_and_focus,
            take_quick_ask_open,
            set_quick_ask_mode,
            fit_quick_ask,
            overlay_stop,
            overlay_cancel_countdown,
            terminal_token,
            get_saved_session,
            save_session,
            clear_session,
            test_notification,
            update::check_for_update,
            update::install_update,
            update::update_progress,
            update::update_status,
            update::dismiss_update_error,
        ])
        .build(tauri::generate_context!())
        .expect("error while building the Cognitrix desktop app");

    app.run(|app, event| {
        if let RunEvent::Exit = event {
            threads::flush_bounds(app);
            engine::stop(app);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_frontend_dev_url_strictly() {
        assert!(parse_frontend_dev_url("http://127.0.0.1:5173").is_some());
        assert!(parse_frontend_dev_url("http://127.0.0.1:5173/").is_some());
        assert!(parse_frontend_dev_url("https://localhost:5173").is_some());
        assert!(parse_frontend_dev_url("http://[::1]:5173").is_some());

        assert!(parse_frontend_dev_url("").is_none());
        assert!(parse_frontend_dev_url("javascript:alert(1)").is_none());
        assert!(parse_frontend_dev_url("file:///etc/passwd").is_none());
        assert!(parse_frontend_dev_url("https://evil.example").is_none());
        assert!(parse_frontend_dev_url("http://169.254.169.254").is_none());
        assert!(parse_frontend_dev_url("http://user:pass@127.0.0.1:5173").is_none());
        assert!(parse_frontend_dev_url("http://127.0.0.1:5173/path").is_none());
        assert!(parse_frontend_dev_url("http://127.0.0.1:5173?x=1").is_none());
        assert!(parse_frontend_dev_url("http://127.0.0.1:5173#hash").is_none());
    }

    #[test]
    fn warns_at_most_once_on_invalid_frontend_dev_url() {
        let warned = AtomicBool::new(false);
        assert!(parse_frontend_dev_url_warn_once("", &warned).is_none());
        assert!(!warned.load(Ordering::Relaxed));

        assert!(parse_frontend_dev_url_warn_once("http://127.0.0.1:5173", &warned).is_some());
        assert!(!warned.load(Ordering::Relaxed));

        assert!(parse_frontend_dev_url_warn_once("https://evil.example", &warned).is_none());
        assert!(warned.load(Ordering::Relaxed));

        assert!(parse_frontend_dev_url_warn_once("https://evil.example", &warned).is_none());
        assert!(warned.load(Ordering::Relaxed));
    }

    #[test]
    fn quick_ask_shortcuts_are_distinct_and_match_spec() {
        let default_sc = quick_ask_shortcut();
        let computer_sc = quick_ask_computer_shortcut();
        assert_eq!(default_sc, Shortcut::new(Some(Modifiers::ALT), Code::Space));
        assert_eq!(
            computer_sc,
            Shortcut::new(Some(Modifiers::ALT | Modifiers::SHIFT), Code::Space)
        );
        assert_ne!(default_sc, computer_sc);
    }

    #[test]
    fn serializes_quick_ask_open_payload() {
        let default_payload = QuickAskOpenPayload {
            mode: QUICK_ASK_MODE_DEFAULT,
            target: None,
        };
        assert_eq!(
            serde_json::to_value(&default_payload).expect("default payload json"),
            serde_json::json!({
                "mode": "default",
                "target": null,
            })
        );

        let computer_payload = QuickAskOpenPayload {
            mode: QUICK_ASK_MODE_COMPUTER,
            target: Some(foreground::ForegroundWindow {
                window_id: 98765,
                app: "chrome.exe".into(),
                title: "GitHub — Pull Request #366".into(),
            }),
        };
        assert_eq!(
            serde_json::to_value(&computer_payload).expect("computer payload json"),
            serde_json::json!({
                "mode": "computer",
                "target": {
                    "window_id": 98765,
                    "app": "chrome.exe",
                    "title": "GitHub — Pull Request #366",
                },
            })
        );
    }

    #[test]
    fn toggle_quick_ask_switches_to_computer_mode_keeping_target() {
        let mut state = QuickAskState::default();
        let win = foreground::ForegroundWindow {
            window_id: 42,
            app: "Chrome".into(),
            title: "Docs".into(),
        };

        // Hidden + Alt+Space -> capture foreground and open default mode.
        let open_default = next_quick_ask_action(false, false, &mut state, || Some(win.clone()));
        assert_eq!(
            open_default,
            QuickAskAction::Open(QuickAskOpenPayload {
                mode: QUICK_ASK_MODE_DEFAULT,
                target: Some(win.clone()),
            })
        );
        assert_eq!(
            state.pending_open,
            Some(QuickAskOpenPayload {
                mode: QUICK_ASK_MODE_DEFAULT,
                target: Some(win.clone()),
            })
        );

        // Visible in default mode + Alt+Shift+Space -> switch to computer mode, keeping captured target.
        let switch_computer = next_quick_ask_action(true, true, &mut state, || {
            panic!("must not re-capture while quick ask is visible")
        });
        assert_eq!(
            switch_computer,
            QuickAskAction::Open(QuickAskOpenPayload {
                mode: QUICK_ASK_MODE_COMPUTER,
                target: Some(win.clone()),
            })
        );
        assert_eq!(
            state.pending_open,
            Some(QuickAskOpenPayload {
                mode: QUICK_ASK_MODE_COMPUTER,
                target: Some(win.clone()),
            })
        );

        // Visible in computer mode + Alt+Shift+Space -> hide and reset state (including pending_open).
        let hide_from_computer = next_quick_ask_action(true, true, &mut state, || None);
        assert_eq!(hide_from_computer, QuickAskAction::Hide);
        assert!(!state.computer_mode);
        assert!(state.target.is_none());
        assert!(state.pending_open.is_none());

        // Hidden + Alt+Shift+Space -> capture foreground and open computer mode directly.
        let open_computer = next_quick_ask_action(false, true, &mut state, || Some(win.clone()));
        assert_eq!(
            open_computer,
            QuickAskAction::Open(QuickAskOpenPayload {
                mode: QUICK_ASK_MODE_COMPUTER,
                target: Some(win.clone()),
            })
        );

        // In-window toggle turns computer mode off -> Alt+Shift+Space switches back to computer mode.
        set_quick_ask_mode_in_state(&mut state, false);
        assert!(!state.computer_mode);
        assert_eq!(
            state.pending_open.as_ref().map(|p| p.mode),
            Some(QUICK_ASK_MODE_DEFAULT)
        );
        let re_enable = next_quick_ask_action(true, true, &mut state, || {
            panic!("must not re-capture when re-enabling computer mode")
        });
        assert_eq!(
            re_enable,
            QuickAskAction::Open(QuickAskOpenPayload {
                mode: QUICK_ASK_MODE_COMPUTER,
                target: Some(win),
            })
        );

        // Visible in computer mode + Alt+Space -> hide and reset state.
        let hide_with_default = next_quick_ask_action(true, false, &mut state, || None);
        assert_eq!(hide_with_default, QuickAskAction::Hide);
        assert!(!state.computer_mode);
        assert!(state.target.is_none());
        assert!(state.pending_open.is_none());
    }

    #[test]
    fn quick_ask_hide_guard_tracks_in_flight_hide_and_resets_on_drop() {
        let guard = begin_quick_ask_hide();
        assert!(guard.is_current());
        assert!(QUICK_ASK_STATE.lock().unwrap().hiding);

        // Re-opening while a hide is in flight invalidates the guard so the
        // completing hide won't close the newly opened window.
        {
            let mut state = QUICK_ASK_STATE.lock().unwrap();
            let action = next_quick_ask_action(false, true, &mut state, || None);
            assert_eq!(
                action,
                QuickAskAction::Open(QuickAskOpenPayload {
                    mode: QUICK_ASK_MODE_COMPUTER,
                    target: None,
                })
            );
            assert!(!state.hiding);
        }
        assert!(!guard.is_current());
        drop(guard);

        // Normal guard sets hiding = true and clears it on drop.
        let guard2 = begin_quick_ask_hide();
        assert!(guard2.is_current());
        assert!(QUICK_ASK_STATE.lock().unwrap().pending_open.is_none());
        drop(guard2);
        assert!(!QUICK_ASK_STATE.lock().unwrap().hiding);
    }
}

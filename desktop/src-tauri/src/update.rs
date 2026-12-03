//! Self-update.
//!
//! The app asks GitHub for the newest release, downloads it, checks its
//! signature against the public key the build was given, and installs it.
//! A build made without that key (a local build, or a release made before
//! signing was set up) can't verify anything, so it never updates itself.
//! On Linux only the AppImage can replace itself; .deb and .rpm installs are
//! updated by downloading the new package.

use std::{
    sync::Mutex,
    thread,
    time::{Duration, Instant},
};

use serde::Serialize;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_updater::UpdaterExt;

use crate::engine;

const FIRST_CHECK_AFTER: Duration = Duration::from_secs(90);
const CHECK_EVERY: Duration = Duration::from_secs(12 * 60 * 60);
/// How often the download's progress is sent to the window at most.
const PROGRESS_EVERY: Duration = Duration::from_millis(150);

/// Where an update being installed has got to, sent to the window as the
/// `update-progress` event and kept so a page opened mid-download can show it.
#[derive(Clone, Serialize)]
pub struct UpdateProgress {
    /// "downloading", then "installing" once the file is checked.
    phase: &'static str,
    version: String,
    /// Bytes downloaded so far.
    downloaded: u64,
    /// The download's size, when the server says it.
    total: Option<u64>,
}

static PROGRESS: Mutex<Option<UpdateProgress>> = Mutex::new(None);

fn set_progress(app: &AppHandle, progress: Option<UpdateProgress>) {
    if let Ok(mut slot) = PROGRESS.lock() {
        *slot = progress.clone();
    }
    let _ = app.emit("update-progress", progress);
}

/// Clears the progress when the install ends any way other than a restart.
struct ProgressGuard(AppHandle);

impl Drop for ProgressGuard {
    fn drop(&mut self) {
        set_progress(&self.0, None);
    }
}

#[derive(Serialize)]
pub struct UpdateInfo {
    /// This build can update itself.
    enabled: bool,
    current: String,
    /// The newer version, when there is one.
    available: Option<String>,
    notes: Option<String>,
}

fn enabled(app: &AppHandle) -> bool {
    let has_key = app
        .config()
        .plugins
        .0
        .get("updater")
        .and_then(|updater| updater.get("pubkey"))
        .and_then(|key| key.as_str())
        .is_some_and(|key| !key.trim().is_empty());
    #[cfg(target_os = "linux")]
    {
        has_key && app.env().appimage.is_some()
    }
    #[cfg(not(target_os = "linux"))]
    {
        has_key
    }
}

async fn newer(app: &AppHandle) -> Result<Option<tauri_plugin_updater::Update>, String> {
    let updater = app.updater().map_err(|e| format!("The updater couldn't start: {e}"))?;
    updater.check().await.map_err(|e| format!("Couldn't check for updates: {e}"))
}

#[tauri::command]
pub async fn check_for_update(app: AppHandle) -> Result<UpdateInfo, String> {
    let current = app.package_info().version.to_string();
    if !enabled(&app) {
        return Ok(UpdateInfo { enabled: false, current, available: None, notes: None });
    }
    let update = newer(&app).await?;
    Ok(UpdateInfo {
        enabled: true,
        current,
        available: update.as_ref().map(|u| u.version.clone()),
        notes: update.and_then(|u| u.body),
    })
}

/// The update being downloaded or installed right now, if any.
#[tauri::command]
pub fn update_progress() -> Option<UpdateProgress> {
    PROGRESS.lock().ok().and_then(|slot| slot.clone())
}

/// Download the newest version, stop the engine, install and restart.
/// Progress goes to the window as `update-progress` events.
#[tauri::command]
pub async fn install_update(app: AppHandle) -> Result<(), String> {
    if !enabled(&app) {
        return Err("This build can't update itself. Download the new version instead.".into());
    }
    {
        let mut slot = PROGRESS.lock().map_err(|_| "The updater couldn't start.".to_string())?;
        if slot.is_some() {
            return Err("The update is already downloading.".into());
        }
        // Claim the slot before the check so a second click can't start a second download.
        *slot = Some(UpdateProgress { phase: "downloading", version: String::new(), downloaded: 0, total: None });
    }
    let _guard = ProgressGuard(app.clone());
    let Some(update) = newer(&app).await? else {
        return Err("Cognitrix is already up to date.".into());
    };
    let version = update.version.clone();
    set_progress(
        &app,
        Some(UpdateProgress { phase: "downloading", version: version.clone(), downloaded: 0, total: None }),
    );
    let mut downloaded: u64 = 0;
    let mut last_sent = Instant::now();
    let bytes = update
        .download(
            |chunk, total| {
                downloaded += chunk as u64;
                let done = total.is_some_and(|t| downloaded >= t);
                if done || last_sent.elapsed() >= PROGRESS_EVERY {
                    last_sent = Instant::now();
                    set_progress(
                        &app,
                        Some(UpdateProgress { phase: "downloading", version: version.clone(), downloaded, total }),
                    );
                }
            },
            || {},
        )
        .await
        .map_err(|e| format!("The download failed: {e}"))?;
    set_progress(
        &app,
        Some(UpdateProgress {
            phase: "installing",
            version: version.clone(),
            downloaded: bytes.len() as u64,
            total: Some(bytes.len() as u64),
        }),
    );
    // The installer replaces the engine's files, so nothing may be using them.
    engine::stop(&app);
    if let Err(e) = update.install(bytes) {
        engine::restart(&app);
        return Err(format!("The update couldn't be installed: {e}"));
    }
    // On Windows the installer has already taken over by now.
    app.restart();
}

/// Look for a new version a little after startup and twice a day after that,
/// and say so once per version.
pub fn watch(app: &AppHandle) {
    if !enabled(app) {
        return;
    }
    let app = app.clone();
    thread::spawn(move || {
        let mut told: Option<String> = None;
        thread::sleep(FIRST_CHECK_AFTER);
        loop {
            match tauri::async_runtime::block_on(newer(&app)) {
                Ok(Some(update)) if told.as_deref() != Some(update.version.as_str()) => {
                    crate::notify(
                        &app,
                        "A Cognitrix update is ready",
                        &format!("Version {} can be installed from Settings, Desktop app.", update.version),
                        Some("/settings/desktop"),
                    );
                    told = Some(update.version);
                }
                Ok(_) => {}
                Err(e) => log::warn!("{e}"),
            }
            thread::sleep(CHECK_EVERY);
        }
    });
}

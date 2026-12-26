//! Self-update.
//!
//! The app asks GitHub for the newest release, automatically downloads it and
//! checks its signature against the public key the build was given, then holds
//! the verified installer ready in memory until the user confirms restarting
//! to install it. A build made without that key (a local build, or a release
//! made before signing was set up) can't verify anything, so it never updates
//! itself. On Linux only the AppImage can replace itself; .deb and .rpm
//! installs are updated by downloading the new package.

use std::{
    sync::{Mutex, MutexGuard},
    thread,
    time::{Duration, Instant},
};

use serde::Serialize;
use tauri::{AppHandle, Emitter, Manager};
use tauri_plugin_updater::UpdaterExt;

use crate::engine;

const FIRST_CHECK_AFTER: Duration = Duration::from_secs(90);
const CHECK_EVERY: Duration = Duration::from_secs(12 * 60 * 60);
/// How often download progress is sent to windows at most.
const PROGRESS_EVERY: Duration = Duration::from_millis(150);

pub const PHASE_IDLE: &str = "idle";
pub const PHASE_CHECKING: &str = "checking";
pub const PHASE_DOWNLOADING: &str = "downloading";
pub const PHASE_READY: &str = "ready";
pub const PHASE_INSTALLING: &str = "installing";
pub const PHASE_ERROR: &str = "error";

/// Full updater state broadcast as `update-status` and returned by `update_status`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct UpdateStatus {
    pub enabled: bool,
    pub current: String,
    /// "idle" | "checking" | "downloading" | "ready" | "installing" | "error"
    pub phase: &'static str,
    pub version: Option<String>,
    pub notes: Option<String>,
    pub downloaded: u64,
    pub total: Option<u64>,
    pub error: Option<String>,
}

/// Legacy progress payload kept backwards-compatible for `update-progress` / `update_progress`.
/// `Some(...)` during `"downloading"` and `"installing"`, `None` otherwise.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct UpdateProgress {
    /// "downloading", then "installing" once the file is checked.
    phase: &'static str,
    version: String,
    /// Bytes downloaded so far.
    downloaded: u64,
    /// The download's size, when the server says it.
    total: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct UpdateInfo {
    /// This build can update itself.
    pub enabled: bool,
    pub current: String,
    /// The newer version, when there is one.
    pub available: Option<String>,
    pub notes: Option<String>,
    /// True when `available` is already downloaded and staged in memory.
    pub downloaded: bool,
}

struct ReadyUpdate {
    update: tauri_plugin_updater::Update,
    bytes: Vec<u8>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct StagedMeta {
    version: String,
    notes: Option<String>,
    size: u64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum BeginDownload {
    Started,
    AlreadyStaged,
    Busy,
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum InstallPlan {
    FastPath {
        version: String,
        notes: Option<String>,
    },
    Fallback,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct UpdaterState {
    phase: &'static str,
    version: Option<String>,
    notes: Option<String>,
    downloaded: u64,
    total: Option<u64>,
    error: Option<String>,
    staged: Option<StagedMeta>,
    notified_version: Option<String>,
    checking_count: u32,
}

impl Default for UpdaterState {
    fn default() -> Self {
        Self::new()
    }
}

impl UpdaterState {
    const fn new() -> Self {
        Self {
            phase: PHASE_IDLE,
            version: None,
            notes: None,
            downloaded: 0,
            total: None,
            error: None,
            staged: None,
            notified_version: None,
            checking_count: 0,
        }
    }

    fn is_busy(&self) -> bool {
        matches!(self.phase, PHASE_DOWNLOADING | PHASE_INSTALLING)
    }

    fn is_staged_version(&self, version: &str) -> bool {
        self.staged.as_ref().is_some_and(|s| s.version == version)
    }

    fn snapshot(&self, enabled: bool, current: String) -> UpdateStatus {
        UpdateStatus {
            enabled,
            current,
            phase: self.phase,
            version: self.version.clone(),
            notes: self.notes.clone(),
            downloaded: self.downloaded,
            total: self.total,
            error: self.error.clone(),
        }
    }

    fn to_progress(&self) -> Option<UpdateProgress> {
        match self.phase {
            PHASE_DOWNLOADING | PHASE_INSTALLING => Some(UpdateProgress {
                phase: self.phase,
                version: self.version.clone().unwrap_or_default(),
                downloaded: self.downloaded,
                total: self.total,
            }),
            _ => None,
        }
    }

    fn reset_idle(&mut self) {
        self.phase = PHASE_IDLE;
        self.version = None;
        self.notes = None;
        self.downloaded = 0;
        self.total = None;
        self.error = None;
    }

    fn restore_idle_or_ready(&mut self) {
        if let Some(staged) = self.staged.clone() {
            self.phase = PHASE_READY;
            self.version = Some(staged.version);
            self.notes = staged.notes;
            self.downloaded = staged.size;
            self.total = Some(staged.size);
            self.error = None;
        } else {
            self.reset_idle();
        }
    }

    fn begin_check(&mut self) -> bool {
        self.checking_count = self.checking_count.saturating_add(1);
        if self.is_busy() || self.phase == PHASE_CHECKING {
            return false;
        }
        self.phase = PHASE_CHECKING;
        self.error = None;
        true
    }

    fn end_check_counter(&mut self) {
        self.checking_count = self.checking_count.saturating_sub(1);
    }

    fn end_check(&mut self) -> bool {
        self.end_check_counter();
        if self.checking_count == 0 && self.phase == PHASE_CHECKING {
            self.restore_idle_or_ready();
            return true;
        }
        false
    }

    fn begin_download(&mut self, version: String, notes: Option<String>) -> BeginDownload {
        if self.is_busy() {
            return BeginDownload::Busy;
        }
        if self.is_staged_version(&version) {
            if self.checking_count == 0 && self.phase != PHASE_READY {
                self.restore_idle_or_ready();
            }
            return BeginDownload::AlreadyStaged;
        }
        self.phase = PHASE_DOWNLOADING;
        self.version = Some(version);
        self.notes = notes;
        self.downloaded = 0;
        self.total = None;
        self.error = None;
        BeginDownload::Started
    }

    fn set_download_progress(&mut self, downloaded: u64, total: Option<u64>) {
        if self.phase == PHASE_DOWNLOADING {
            self.downloaded = downloaded;
            self.total = total;
        }
    }

    /// Transitions into `"ready"` and returns `true` when an OS notification
    /// should be emitted (silent background download and not yet notified for
    /// this version).
    fn finish_download(
        &mut self,
        version: String,
        notes: Option<String>,
        size: u64,
        silent: bool,
    ) -> bool {
        self.staged = Some(StagedMeta {
            version: version.clone(),
            notes: notes.clone(),
            size,
        });
        self.phase = PHASE_READY;
        self.version = Some(version.clone());
        self.notes = notes;
        self.downloaded = size;
        self.total = Some(size);
        self.error = None;
        if silent && self.notified_version.as_deref() != Some(version.as_str()) {
            self.notified_version = Some(version);
            true
        } else {
            false
        }
    }

    fn fail_download(&mut self, silent: bool, message: String) {
        if silent {
            self.restore_idle_or_ready();
            return;
        }
        self.staged = None;
        self.phase = PHASE_ERROR;
        self.downloaded = 0;
        self.total = None;
        self.error = Some(message);
    }

    fn begin_install(&mut self) -> Result<InstallPlan, String> {
        if self.phase == PHASE_DOWNLOADING {
            return Err("The update is currently downloading.".into());
        }
        if self.phase == PHASE_INSTALLING {
            return Err("The update is already installing.".into());
        }
        if self.phase != PHASE_ERROR {
            if let Some(staged) = self.staged.take() {
                self.phase = PHASE_INSTALLING;
                self.version = Some(staged.version.clone());
                self.notes = staged.notes.clone();
                self.downloaded = staged.size;
                self.total = Some(staged.size);
                self.error = None;
                return Ok(InstallPlan::FastPath {
                    version: staged.version,
                    notes: staged.notes,
                });
            }
        }
        self.staged = None;
        self.phase = PHASE_DOWNLOADING;
        self.downloaded = 0;
        self.total = None;
        self.error = None;
        Ok(InstallPlan::Fallback)
    }

    fn switch_install_to_fallback(&mut self) {
        self.staged = None;
        self.phase = PHASE_DOWNLOADING;
        self.downloaded = 0;
        self.total = None;
        self.error = None;
    }

    fn set_downloading_metadata(&mut self, version: String, notes: Option<String>) {
        self.phase = PHASE_DOWNLOADING;
        self.version = Some(version);
        self.notes = notes;
        self.downloaded = 0;
        self.total = None;
        self.error = None;
    }

    fn enter_installing(&mut self, version: String, notes: Option<String>, size: u64) {
        self.phase = PHASE_INSTALLING;
        self.version = Some(version);
        self.notes = notes;
        self.downloaded = size;
        self.total = Some(size);
        self.error = None;
    }

    fn fail_install(&mut self, version: Option<String>, notes: Option<String>, message: String) {
        self.staged = None;
        self.phase = PHASE_ERROR;
        self.version = version;
        self.notes = notes;
        self.downloaded = 0;
        self.total = None;
        self.error = Some(message);
    }
}

/// Lock invariant: `STATE` and `READY` are never held simultaneously, and no
/// `MutexGuard` is ever held across `.await`. Only the sole owner of a busy
/// phase (`"downloading"` or `"installing"`) in `STATE` mutates `READY`.
static STATE: Mutex<UpdaterState> = Mutex::new(UpdaterState::new());
static READY: Mutex<Option<ReadyUpdate>> = Mutex::new(None);

fn lock_state() -> MutexGuard<'static, UpdaterState> {
    STATE.lock().unwrap_or_else(|e| e.into_inner())
}

fn lock_ready() -> MutexGuard<'static, Option<ReadyUpdate>> {
    READY.lock().unwrap_or_else(|e| e.into_inner())
}

fn current_version(app: &AppHandle) -> String {
    app.package_info().version.to_string()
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

fn emit_update(
    app: &AppHandle,
    status: UpdateStatus,
    prev_progress: Option<UpdateProgress>,
    next_progress: Option<UpdateProgress>,
) {
    let _ = app.emit("update-status", status);
    if prev_progress != next_progress {
        let _ = app.emit("update-progress", next_progress);
    }
}

/// Restores the updater out of a busy phase if an async task is cancelled or panics.
struct BusyGuard {
    app: AppHandle,
    armed: bool,
}

impl BusyGuard {
    fn new(app: AppHandle) -> Self {
        Self { app, armed: true }
    }

    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for BusyGuard {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        let (changed, status, prev_progress, next_progress) = {
            let mut state = lock_state();
            if !state.is_busy() {
                (
                    false,
                    state.snapshot(enabled(&self.app), current_version(&self.app)),
                    None,
                    None,
                )
            } else {
                let prev = state.to_progress();
                state.restore_idle_or_ready();
                let next = state.to_progress();
                let snap = state.snapshot(enabled(&self.app), current_version(&self.app));
                (true, snap, prev, next)
            }
        };
        if changed {
            emit_update(&self.app, status, prev_progress, next_progress);
        }
    }
}

/// Restores `"checking"` if `check_for_update` returns early or is cancelled.
struct CheckGuard {
    app: AppHandle,
    armed: bool,
}

impl CheckGuard {
    fn new(app: AppHandle) -> Self {
        Self { app, armed: true }
    }

    fn disarm(mut self) {
        self.armed = false;
    }
}

impl Drop for CheckGuard {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        let (changed, status, prev_progress, next_progress) = {
            let mut state = lock_state();
            let prev = state.to_progress();
            let changed = state.end_check();
            let next = state.to_progress();
            let snap = state.snapshot(enabled(&self.app), current_version(&self.app));
            (changed, snap, prev, next)
        };
        if changed {
            emit_update(&self.app, status, prev_progress, next_progress);
        }
    }
}

fn begin_check(app: &AppHandle) -> CheckGuard {
    let (changed, status, prev_progress, next_progress) = {
        let mut state = lock_state();
        let prev = state.to_progress();
        let changed = state.begin_check();
        let next = state.to_progress();
        let snap = state.snapshot(enabled(app), current_version(app));
        (changed, snap, prev, next)
    };
    if changed {
        emit_update(app, status, prev_progress, next_progress);
    }
    CheckGuard::new(app.clone())
}

async fn newer(app: &AppHandle) -> Result<Option<tauri_plugin_updater::Update>, String> {
    let updater = app
        .updater()
        .map_err(|e| format!("The updater couldn't start: {e}"))?;
    updater
        .check()
        .await
        .map_err(|e| format!("Couldn't check for updates: {e}"))
}

async fn download_update(
    app: &AppHandle,
    update: tauri_plugin_updater::Update,
) -> Result<(tauri_plugin_updater::Update, Vec<u8>), String> {
    let mut downloaded: u64 = 0;
    let mut last_sent = Instant::now();
    let bytes = update
        .download(
            |chunk, total| {
                downloaded += chunk as u64;
                let done = total.is_some_and(|t| downloaded >= t);
                if done || last_sent.elapsed() >= PROGRESS_EVERY {
                    last_sent = Instant::now();
                    let (status, prev_progress, next_progress) = {
                        let mut state = lock_state();
                        let prev = state.to_progress();
                        state.set_download_progress(downloaded, total);
                        let next = state.to_progress();
                        let snap = state.snapshot(enabled(app), current_version(app));
                        (snap, prev, next)
                    };
                    emit_update(app, status, prev_progress, next_progress);
                }
            },
            || {},
        )
        .await
        .map_err(|e| format!("The download failed: {e}"))?;
    Ok((update, bytes))
}

async fn run_claimed_download(
    app: &AppHandle,
    update: tauri_plugin_updater::Update,
    silent: bool,
    mut guard: BusyGuard,
) -> Result<(), String> {
    let version = update.version.clone();
    let notes = update.body.clone();
    match download_update(app, update).await {
        Ok((update, bytes)) => {
            let size = bytes.len() as u64;
            *lock_ready() = Some(ReadyUpdate { update, bytes });
            let (status, prev_progress, next_progress, should_notify) = {
                let mut state = lock_state();
                let prev = state.to_progress();
                let should_notify = state.finish_download(version.clone(), notes, size, silent);
                let next = state.to_progress();
                let snap = state.snapshot(enabled(app), current_version(app));
                (snap, prev, next, should_notify)
            };
            guard.disarm();
            emit_update(app, status, prev_progress, next_progress);
            if should_notify {
                crate::notify(
                    app,
                    "Cognitrix update ready",
                    &format!("Version {version} is downloaded and ready to review and restart."),
                    Some("/"),
                );
            }
            Ok(())
        }
        Err(msg) => {
            if !silent {
                *lock_ready() = None;
            }
            let (status, prev_progress, next_progress) = {
                let mut state = lock_state();
                let prev = state.to_progress();
                state.fail_download(silent, msg.clone());
                let next = state.to_progress();
                let snap = state.snapshot(enabled(app), current_version(app));
                (snap, prev, next)
            };
            guard.disarm();
            if silent {
                log::warn!("{msg}");
            }
            emit_update(app, status, prev_progress, next_progress);
            Err(msg)
        }
    }
}

async fn download_and_stage(
    app: &AppHandle,
    update: tauri_plugin_updater::Update,
    silent: bool,
) -> Result<bool, String> {
    let version = update.version.clone();
    let notes = update.body.clone();
    let (outcome, status, prev_progress, next_progress) = {
        let mut state = lock_state();
        let prev = state.to_progress();
        let outcome = state.begin_download(version, notes);
        let next = state.to_progress();
        let snap = state.snapshot(enabled(app), current_version(app));
        (outcome, snap, prev, next)
    };
    match outcome {
        BeginDownload::AlreadyStaged | BeginDownload::Busy => Ok(false),
        BeginDownload::Started => {
            emit_update(app, status, prev_progress, next_progress);
            let guard = BusyGuard::new(app.clone());
            run_claimed_download(app, update, silent, guard).await?;
            Ok(true)
        }
    }
}

async fn download_for_install(
    app: &AppHandle,
    guard: &mut BusyGuard,
) -> Result<(tauri_plugin_updater::Update, Vec<u8>, String, Option<String>), String> {
    let update = match newer(app).await {
        Ok(Some(update)) => update,
        Ok(None) => {
            let (status, prev_progress, next_progress) = {
                let mut state = lock_state();
                let prev = state.to_progress();
                state.reset_idle();
                let next = state.to_progress();
                let snap = state.snapshot(enabled(app), current_version(app));
                (snap, prev, next)
            };
            guard.disarm();
            emit_update(app, status, prev_progress, next_progress);
            return Err("Cognitrix is already up to date.".into());
        }
        Err(msg) => {
            let (status, prev_progress, next_progress) = {
                let mut state = lock_state();
                let prev = state.to_progress();
                let version = state.version.clone();
                let notes = state.notes.clone();
                state.fail_install(version, notes, msg.clone());
                let next = state.to_progress();
                let snap = state.snapshot(enabled(app), current_version(app));
                (snap, prev, next)
            };
            guard.disarm();
            emit_update(app, status, prev_progress, next_progress);
            return Err(msg);
        }
    };

    let version = update.version.clone();
    let notes = update.body.clone();
    let (status, prev_progress, next_progress) = {
        let mut state = lock_state();
        let prev = state.to_progress();
        state.set_downloading_metadata(version.clone(), notes.clone());
        let next = state.to_progress();
        let snap = state.snapshot(enabled(app), current_version(app));
        (snap, prev, next)
    };
    emit_update(app, status, prev_progress, next_progress);

    let (update, bytes) = match download_update(app, update).await {
        Ok(pair) => pair,
        Err(msg) => {
            let (status, prev_progress, next_progress) = {
                let mut state = lock_state();
                let prev = state.to_progress();
                state.fail_install(Some(version), notes, msg.clone());
                let next = state.to_progress();
                let snap = state.snapshot(enabled(app), current_version(app));
                (snap, prev, next)
            };
            guard.disarm();
            emit_update(app, status, prev_progress, next_progress);
            return Err(msg);
        }
    };

    let size = bytes.len() as u64;
    let (status, prev_progress, next_progress) = {
        let mut state = lock_state();
        let prev = state.to_progress();
        state.enter_installing(version.clone(), notes.clone(), size);
        let next = state.to_progress();
        let snap = state.snapshot(enabled(app), current_version(app));
        (snap, prev, next)
    };
    emit_update(app, status, prev_progress, next_progress);

    Ok((update, bytes, version, notes))
}

/// Current updater status, including `current` version and `enabled` flag
/// even on unsigned/dev builds.
#[tauri::command]
pub fn update_status(app: AppHandle) -> UpdateStatus {
    let state = lock_state();
    state.snapshot(enabled(&app), current_version(&app))
}

/// The update being downloaded or installed right now, if any.
#[tauri::command]
pub fn update_progress() -> Option<UpdateProgress> {
    lock_state().to_progress()
}

/// Check for a newer release. When one is found and not already staged or
/// downloading, starts downloading & staging it in the background.
#[tauri::command]
pub async fn check_for_update(app: AppHandle) -> Result<UpdateInfo, String> {
    let current = current_version(&app);
    if !enabled(&app) {
        return Ok(UpdateInfo {
            enabled: false,
            current,
            available: None,
            notes: None,
            downloaded: false,
        });
    }

    let check_guard = begin_check(&app);
    let update = newer(&app).await?;
    let Some(update) = update else {
        drop(check_guard);
        return Ok(UpdateInfo {
            enabled: true,
            current,
            available: None,
            notes: None,
            downloaded: false,
        });
    };

    let available = update.version.clone();
    let notes = update.body.clone();

    let (outcome, status, prev_progress, next_progress) = {
        let mut state = lock_state();
        let prev = state.to_progress();
        state.end_check_counter();
        let outcome = state.begin_download(available.clone(), notes.clone());
        let next = state.to_progress();
        let snap = state.snapshot(enabled(&app), current.clone());
        (outcome, snap, prev, next)
    };
    check_guard.disarm();

    let downloaded = match outcome {
        BeginDownload::AlreadyStaged => {
            emit_update(&app, status, prev_progress, next_progress);
            true
        }
        BeginDownload::Busy => false,
        BeginDownload::Started => {
            emit_update(&app, status, prev_progress, next_progress);
            let app_bg = app.clone();
            let busy_guard = BusyGuard::new(app.clone());
            tauri::async_runtime::spawn(async move {
                let _ = run_claimed_download(&app_bg, update, false, busy_guard).await;
            });
            false
        }
    };

    Ok(UpdateInfo {
        enabled: true,
        current,
        available: Some(available),
        notes,
        downloaded,
    })
}

/// Install the staged update (fast path, no re-download), or fetch and install
/// the newest release on fallback. Stops the engine before installing, restarts
/// the engine on error, and restarts the app on success.
#[tauri::command]
pub async fn install_update(app: AppHandle) -> Result<(), String> {
    if !enabled(&app) {
        return Err("This build can't update itself. Download the new version instead.".into());
    }

    let (plan, status, prev_progress, next_progress) = {
        let mut state = lock_state();
        let prev = state.to_progress();
        let plan = state.begin_install()?;
        let next = state.to_progress();
        let snap = state.snapshot(enabled(&app), current_version(&app));
        (plan, snap, prev, next)
    };
    let mut guard = BusyGuard::new(app.clone());
    emit_update(&app, status, prev_progress, next_progress);

    let (update, bytes, version, notes) = match plan {
        InstallPlan::FastPath { version, notes } => {
            let staged = lock_ready().take();
            if let Some(ready) = staged {
                (ready.update, ready.bytes, version, notes)
            } else {
                let (status, prev_progress, next_progress) = {
                    let mut state = lock_state();
                    let prev = state.to_progress();
                    state.switch_install_to_fallback();
                    let next = state.to_progress();
                    let snap = state.snapshot(enabled(&app), current_version(&app));
                    (snap, prev, next)
                };
                emit_update(&app, status, prev_progress, next_progress);
                download_for_install(&app, &mut guard).await?
            }
        }
        InstallPlan::Fallback => {
            *lock_ready() = None;
            download_for_install(&app, &mut guard).await?
        }
    };

    // The installer replaces the engine's files, so nothing may be using them.
    engine::stop(&app);
    if let Err(e) = update.install(bytes) {
        engine::restart(&app);
        let msg = format!("The update couldn't be installed: {e}");
        let (status, prev_progress, next_progress) = {
            let mut state = lock_state();
            let prev = state.to_progress();
            state.fail_install(Some(version), notes, msg.clone());
            let next = state.to_progress();
            let snap = state.snapshot(enabled(&app), current_version(&app));
            (snap, prev, next)
        };
        guard.disarm();
        emit_update(&app, status, prev_progress, next_progress);
        return Err(msg);
    }
    guard.disarm();
    // On Windows the installer has already taken over by now.
    app.restart();
}

async fn watch_once(app: &AppHandle) {
    if lock_state().is_busy() {
        return;
    }
    match newer(app).await {
        Ok(Some(update)) => {
            let _ = download_and_stage(app, update, true).await;
        }
        Ok(None) => {}
        Err(e) => log::warn!("{e}"),
    }
}

/// Look for a new version a little after startup and twice a day after that,
/// download and verify it in the background, and hold it ready until the user
/// confirms restarting to install.
pub fn watch(app: &AppHandle) {
    if !enabled(app) {
        return;
    }
    let app = app.clone();
    thread::spawn(move || {
        thread::sleep(FIRST_CHECK_AFTER);
        loop {
            tauri::async_runtime::block_on(watch_once(&app));
            thread::sleep(CHECK_EVERY);
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn serializes_update_status_and_update_info_matching_ipc_contract() {
        let state = UpdaterState::new();
        let dev_status = state.snapshot(false, "0.7.36".into());
        assert_eq!(
            serde_json::to_value(&dev_status).expect("dev UpdateStatus json"),
            serde_json::json!({
                "enabled": false,
                "current": "0.7.36",
                "phase": "idle",
                "version": null,
                "notes": null,
                "downloaded": 0,
                "total": null,
                "error": null,
            })
        );
        assert!(state.to_progress().is_none());

        let ready_status = UpdateStatus {
            enabled: true,
            current: "0.7.36".into(),
            phase: PHASE_READY,
            version: Some("0.7.37".into()),
            notes: Some("Bug fixes".into()),
            downloaded: 42_000,
            total: Some(42_000),
            error: None,
        };
        assert_eq!(
            serde_json::to_value(&ready_status).expect("ready UpdateStatus json"),
            serde_json::json!({
                "enabled": true,
                "current": "0.7.36",
                "phase": "ready",
                "version": "0.7.37",
                "notes": "Bug fixes",
                "downloaded": 42000,
                "total": 42000,
                "error": null,
            })
        );

        let info = UpdateInfo {
            enabled: true,
            current: "0.7.36".into(),
            available: Some("0.7.37".into()),
            notes: Some("Bug fixes".into()),
            downloaded: true,
        };
        assert_eq!(
            serde_json::to_value(&info).expect("UpdateInfo json"),
            serde_json::json!({
                "enabled": true,
                "current": "0.7.36",
                "available": "0.7.37",
                "notes": "Bug fixes",
                "downloaded": true,
            })
        );
    }

    #[test]
    fn auto_download_transitions_dedupes_same_version_and_notifies_once_per_version() {
        let mut state = UpdaterState::new();

        // Start downloading v0.7.37.
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Release notes".into())),
            BeginDownload::Started
        );
        assert_eq!(state.phase, PHASE_DOWNLOADING);
        assert_eq!(
            state.to_progress(),
            Some(UpdateProgress {
                phase: PHASE_DOWNLOADING,
                version: "0.7.37".into(),
                downloaded: 0,
                total: None,
            })
        );

        // Progress tick preserves version and notes.
        state.set_download_progress(512, Some(1024));
        assert_eq!(state.downloaded, 512);
        assert_eq!(state.total, Some(1024));
        assert_eq!(state.notes.as_deref(), Some("Release notes"));

        // Finish download -> ready, emits one notification for 0.7.37, clears UpdateProgress.
        assert!(state.finish_download(
            "0.7.37".into(),
            Some("Release notes".into()),
            1024,
            true
        ));
        assert_eq!(state.phase, PHASE_READY);
        assert_eq!(state.downloaded, 1024);
        assert_eq!(state.total, Some(1024));
        assert!(state.to_progress().is_none());

        // Same-version dedup skips re-downloading and stays ready.
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Release notes".into())),
            BeginDownload::AlreadyStaged
        );
        assert_eq!(state.phase, PHASE_READY);

        // A newer version replaces the staged one and notifies once for the new version.
        assert_eq!(
            state.begin_download("0.7.38".into(), Some("Next release".into())),
            BeginDownload::Started
        );
        assert!(state.finish_download(
            "0.7.38".into(),
            Some("Next release".into()),
            2048,
            true
        ));
        assert_eq!(state.version.as_deref(), Some("0.7.38"));
        assert_eq!(state.phase, PHASE_READY);

        // If 0.7.38 were somehow finalized again, it does not notify twice.
        assert!(!state.finish_download(
            "0.7.38".into(),
            Some("Next release".into()),
            2048,
            true
        ));
    }

    #[test]
    fn concurrency_guards_prevent_overlapping_downloads_and_installs() {
        let mut state = UpdaterState::new();
        assert_eq!(
            state.begin_download("0.7.37".into(), None),
            BeginDownload::Started
        );

        // While downloading: second download, install, and check cannot clobber state.
        assert_eq!(
            state.begin_download("0.7.38".into(), None),
            BeginDownload::Busy
        );
        assert!(state.begin_install().is_err());
        assert!(!state.begin_check());
        assert_eq!(state.phase, PHASE_DOWNLOADING);
        assert!(!state.end_check());
        assert_eq!(state.phase, PHASE_DOWNLOADING);

        // Stage and enter installing.
        state.finish_download("0.7.37".into(), Some("Notes".into()), 4096, false);
        assert_eq!(
            state.begin_install(),
            Ok(InstallPlan::FastPath {
                version: "0.7.37".into(),
                notes: Some("Notes".into()),
            })
        );
        assert_eq!(state.phase, PHASE_INSTALLING);
        assert_eq!(
            state.to_progress(),
            Some(UpdateProgress {
                phase: PHASE_INSTALLING,
                version: "0.7.37".into(),
                downloaded: 4096,
                total: Some(4096),
            })
        );

        // While installing: download, second install, and check are all blocked/non-destructive.
        assert_eq!(
            state.begin_download("0.7.38".into(), None),
            BeginDownload::Busy
        );
        assert!(state.begin_install().is_err());
        assert!(!state.begin_check());
        assert_eq!(state.phase, PHASE_INSTALLING);
        assert!(!state.end_check());
        assert_eq!(state.phase, PHASE_INSTALLING);
    }

    #[test]
    fn silent_download_failure_restores_idle_or_previous_ready() {
        // From idle -> silent failure restores idle without nagging error.
        let mut state = UpdaterState::new();
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("v37".into())),
            BeginDownload::Started
        );
        state.fail_download(true, "offline".into());
        assert_eq!(state.phase, PHASE_IDLE);
        assert!(state.version.is_none());
        assert!(state.notes.is_none());
        assert!(state.error.is_none());
        assert!(state.to_progress().is_none());

        // From staged v0.7.37 -> silent failure downloading v0.7.38 preserves v0.7.37 ready.
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("v37".into())),
            BeginDownload::Started
        );
        state.finish_download("0.7.37".into(), Some("v37".into()), 1000, true);
        assert_eq!(
            state.begin_download("0.7.38".into(), Some("v38".into())),
            BeginDownload::Started
        );
        state.fail_download(true, "transient blip".into());
        assert_eq!(state.phase, PHASE_READY);
        assert_eq!(state.version.as_deref(), Some("0.7.37"));
        assert_eq!(state.notes.as_deref(), Some("v37"));
        assert_eq!(state.downloaded, 1000);
        assert_eq!(state.total, Some(1000));
        assert!(state.error.is_none());

        // Non-silent failure sets error keeping the failed version/notes and clears stale staged.
        assert_eq!(
            state.begin_download("0.7.38".into(), Some("v38".into())),
            BeginDownload::Started
        );
        state.fail_download(false, "The download failed: timeout".into());
        assert_eq!(state.phase, PHASE_ERROR);
        assert_eq!(state.version.as_deref(), Some("0.7.38"));
        assert_eq!(state.notes.as_deref(), Some("v38"));
        assert_eq!(state.error.as_deref(), Some("The download failed: timeout"));
        assert!(state.staged.is_none());
        assert!(state.to_progress().is_none());
    }

    #[test]
    fn install_error_recovery_and_fallback_retry() {
        let mut state = UpdaterState::new();
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Fixes".into())),
            BeginDownload::Started
        );
        state.finish_download("0.7.37".into(), Some("Fixes".into()), 2048, false);

        // Fast path takes staged update and enters installing.
        assert_eq!(
            state.begin_install(),
            Ok(InstallPlan::FastPath {
                version: "0.7.37".into(),
                notes: Some("Fixes".into()),
            })
        );
        assert_eq!(state.phase, PHASE_INSTALLING);
        assert!(state.staged.is_none());

        // Install error keeps version & notes, sets error, clears UpdateProgress.
        state.fail_install(
            Some("0.7.37".into()),
            Some("Fixes".into()),
            "The update couldn't be installed: access denied".into(),
        );
        assert_eq!(state.phase, PHASE_ERROR);
        assert_eq!(state.version.as_deref(), Some("0.7.37"));
        assert_eq!(state.notes.as_deref(), Some("Fixes"));
        assert_eq!(
            state.error.as_deref(),
            Some("The update couldn't be installed: access denied")
        );
        assert!(state.to_progress().is_none());

        // Retry after install error uses fallback download -> installing flow.
        assert_eq!(state.begin_install(), Ok(InstallPlan::Fallback));
        assert_eq!(state.phase, PHASE_DOWNLOADING);
        assert!(state.error.is_none());
        state.set_downloading_metadata("0.7.37".into(), Some("Fixes".into()));
        state.set_download_progress(1024, Some(2048));
        assert_eq!(
            state.to_progress(),
            Some(UpdateProgress {
                phase: PHASE_DOWNLOADING,
                version: "0.7.37".into(),
                downloaded: 1024,
                total: Some(2048),
            })
        );
        state.enter_installing("0.7.37".into(), Some("Fixes".into()), 2048);
        assert_eq!(state.phase, PHASE_INSTALLING);
        assert_eq!(
            state.to_progress(),
            Some(UpdateProgress {
                phase: PHASE_INSTALLING,
                version: "0.7.37".into(),
                downloaded: 2048,
                total: Some(2048),
            })
        );
    }

    #[test]
    fn check_transitions_restore_ready_for_staged_version() {
        let mut state = UpdaterState::new();
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Notes".into())),
            BeginDownload::Started
        );
        state.finish_download("0.7.37".into(), Some("Notes".into()), 500, true);

        // Manual check enters checking, then sees same version is already staged -> back to ready.
        assert!(state.begin_check());
        assert_eq!(state.phase, PHASE_CHECKING);
        state.end_check_counter();
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Notes".into())),
            BeginDownload::AlreadyStaged
        );
        assert_eq!(state.phase, PHASE_READY);
        assert_eq!(state.version.as_deref(), Some("0.7.37"));

        // Failed/no-update check also restores staged ready state.
        assert!(state.begin_check());
        assert_eq!(state.phase, PHASE_CHECKING);
        assert!(state.end_check());
        assert_eq!(state.phase, PHASE_READY);
    }
}

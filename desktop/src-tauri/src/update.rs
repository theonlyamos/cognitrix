//! Self-update.
//!
//! The app asks GitHub for the newest release, automatically downloads it and
//! checks its signature against the public key the build was given, then stages
//! the verified installer in the app cache directory (with a SHA-256 digest in
//! memory) until the user confirms restarting to install it. Before installing,
//! the staged file is read back off disk and re-verified against its SHA-256
//! digest (falling back to a fresh download + signature check on mismatch).
//! A build made without that key (a local build, or a release made before
//! signing was set up) can't verify anything, so it never updates itself.
//! On Linux only the AppImage can replace itself; .deb and .rpm installs are
//! updated by downloading the new package.

use std::{
    ffi::OsStr,
    fs,
    io::Write,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, Ordering},
        Mutex, MutexGuard, Once, OnceLock,
    },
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
const STAGED_DIR_NAME: &str = "staged-updates";

pub const PHASE_IDLE: &str = "idle";
pub const PHASE_CHECKING: &str = "checking";
pub const PHASE_DOWNLOADING: &str = "downloading";
pub const PHASE_READY: &str = "ready";
pub const PHASE_INSTALLING: &str = "installing";
pub const PHASE_ERROR: &str = "error";

const SHA256_INIT: [u32; 8] = [
    0x6a09_e667,
    0xbb67_ae85,
    0x3c6e_f372,
    0xa54f_f53a,
    0x510e_527f,
    0x9b05_688c,
    0x1f83_d9ab,
    0x5be0_cd19,
];

const SHA256_K: [u32; 64] = [
    0x428a_2f98, 0x7137_4491, 0xb5c0_fbcf, 0xe9b5_dba5,
    0x3956_c25b, 0x59f1_11f1, 0x923f_82a4, 0xab1c_5ed5,
    0xd807_aa98, 0x1283_5b01, 0x2431_85be, 0x550c_7dc3,
    0x72be_5d74, 0x80de_b1fe, 0x9bdc_06a7, 0xc19b_f174,
    0xe49b_69c1, 0xefbe_4786, 0x0fc1_9dc6, 0x240c_a1cc,
    0x2de9_2c6f, 0x4a74_84aa, 0x5cb0_a9dc, 0x76f9_88da,
    0x983e_5152, 0xa831_c66d, 0xb003_27c8, 0xbf59_7fc7,
    0xc6e0_0bf3, 0xd5a7_9147, 0x06ca_6351, 0x1429_2967,
    0x27b7_0a85, 0x2e1b_2138, 0x4d2c_6dfc, 0x5338_0d13,
    0x650a_7354, 0x766a_0abb, 0x81c2_c92e, 0x9272_2c85,
    0xa2bf_e8a1, 0xa81a_664b, 0xc24b_8b70, 0xc76c_51a3,
    0xd192_e819, 0xd699_0624, 0xf40e_3585, 0x106a_a070,
    0x19a4_c116, 0x1e37_6c08, 0x2748_774c, 0x34b0_bcb5,
    0x391c_0cb3, 0x4ed8_aa4a, 0x5b9c_ca4f, 0x682e_6ff3,
    0x748f_82ee, 0x78a5_636f, 0x84c8_7814, 0x8cc7_0208,
    0x90be_fffa, 0xa450_6ceb, 0xbef9_a3f7, 0xc671_78f2,
];

fn sha256_compress(state: &mut [u32; 8], block: &[u8; 64]) {
    let mut w = [0u32; 64];
    for (i, word) in w.iter_mut().take(16).enumerate() {
        let j = i * 4;
        *word = u32::from_be_bytes([block[j], block[j + 1], block[j + 2], block[j + 3]]);
    }
    for i in 16..64 {
        let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
        let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16]
            .wrapping_add(s0)
            .wrapping_add(w[i - 7])
            .wrapping_add(s1);
    }

    let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
    for i in 0..64 {
        let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
        let ch = (e & f) ^ ((!e) & g);
        let temp1 = h
            .wrapping_add(s1)
            .wrapping_add(ch)
            .wrapping_add(SHA256_K[i])
            .wrapping_add(w[i]);
        let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
        let maj = (a & b) ^ (a & c) ^ (b & c);
        let temp2 = s0.wrapping_add(maj);

        h = g;
        g = f;
        f = e;
        e = d.wrapping_add(temp1);
        d = c;
        c = b;
        b = a;
        a = temp1.wrapping_add(temp2);
    }

    state[0] = state[0].wrapping_add(a);
    state[1] = state[1].wrapping_add(b);
    state[2] = state[2].wrapping_add(c);
    state[3] = state[3].wrapping_add(d);
    state[4] = state[4].wrapping_add(e);
    state[5] = state[5].wrapping_add(f);
    state[6] = state[6].wrapping_add(g);
    state[7] = state[7].wrapping_add(h);
}

/// Pure-Rust FIPS 180-4 SHA-256 digest used to verify staged update files read
/// back from disk before installation without adding an external crate.
fn sha256(data: &[u8]) -> [u8; 32] {
    let mut state = SHA256_INIT;
    let mut chunks = data.chunks_exact(64);
    for chunk in &mut chunks {
        let block: &[u8; 64] = chunk.try_into().expect("64-byte chunk");
        sha256_compress(&mut state, block);
    }

    let rem = chunks.remainder();
    let mut tail = [0u8; 64];
    tail[..rem.len()].copy_from_slice(rem);
    tail[rem.len()] = 0x80;
    if rem.len() >= 56 {
        sha256_compress(&mut state, &tail);
        tail = [0u8; 64];
    }
    let bit_len = (data.len() as u64).wrapping_mul(8);
    tail[56..64].copy_from_slice(&bit_len.to_be_bytes());
    sha256_compress(&mut state, &tail);

    let mut out = [0u8; 32];
    for (i, word) in state.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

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
    /// True when `available` is already downloaded and staged for install.
    pub downloaded: bool,
}

struct ReadyUpdate {
    update: tauri_plugin_updater::Update,
    path: PathBuf,
    sha256: [u8; 32],
    size: u64,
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

    fn should_skip_background_check(&self) -> bool {
        self.is_busy() || self.checking_count > 0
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

    fn dismiss_error(&mut self, has_ready: bool) -> bool {
        if self.phase != PHASE_ERROR {
            return false;
        }
        if has_ready && self.staged.is_some() {
            self.restore_idle_or_ready();
        } else {
            self.staged = None;
            self.reset_idle();
        }
        true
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
static STAGE_SEQ: AtomicU64 = AtomicU64::new(0);
static CLEANED_ORPHANS: Once = Once::new();
static ENABLED_CACHE: OnceLock<bool> = OnceLock::new();
static CURRENT_VERSION_CACHE: OnceLock<String> = OnceLock::new();

fn lock_state() -> MutexGuard<'static, UpdaterState> {
    STATE.lock().unwrap_or_else(|e| e.into_inner())
}

fn lock_ready() -> MutexGuard<'static, Option<ReadyUpdate>> {
    READY.lock().unwrap_or_else(|e| e.into_inner())
}

fn current_version(app: &AppHandle) -> String {
    CURRENT_VERSION_CACHE
        .get_or_init(|| app.package_info().version.to_string())
        .clone()
}

fn enabled(app: &AppHandle) -> bool {
    *ENABLED_CACHE.get_or_init(|| {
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
    })
}

fn sanitize_version(version: &str) -> String {
    let cleaned: String = version
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_') {
                c
            } else {
                '_'
            }
        })
        .take(64)
        .collect();
    if cleaned.is_empty() {
        "unknown".into()
    } else {
        cleaned
    }
}

fn is_staged_update_filename(name: &OsStr) -> bool {
    name.to_str()
        .is_some_and(|s| s.starts_with("update-") && s.ends_with(".bin"))
}

fn staged_updates_dir(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_cache_dir()
        .map(|dir| dir.join(STAGED_DIR_NAME))
        .map_err(|e| format!("Couldn't resolve update cache directory: {e}"))
}

fn remove_staged_file(path: &Path) {
    if let Err(e) = fs::remove_file(path) {
        if e.kind() != std::io::ErrorKind::NotFound {
            log::warn!("could not remove staged update {}: {e}", path.display());
        }
    }
}

fn cleanup_staged_dir(dir: &Path, keep: Option<&Path>) {
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return,
        Err(e) => {
            log::warn!("could not read staged updates dir {}: {e}", dir.display());
            return;
        }
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if keep.is_some_and(|k| k == path.as_path()) {
            continue;
        }
        if !is_staged_update_filename(&entry.file_name()) {
            continue;
        }
        remove_staged_file(&path);
    }
}

/// Cleans up orphaned staged installer files from previous runs once per
/// process, serialized via `Once` so startup cleanup cannot race with early
/// manual update staging.
fn cleanup_orphans_once(app: &AppHandle) {
    CLEANED_ORPHANS.call_once(|| {
        if let Ok(dir) = staged_updates_dir(app) {
            cleanup_staged_dir(&dir, None);
        }
    });
}

const MAX_STAGE_OPEN_ATTEMPTS: usize = 64;

fn open_new_staged_file(path: &Path) -> std::io::Result<fs::File> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(path)
    }
    #[cfg(not(unix))]
    {
        fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
    }
}

fn write_staged_file_with_seq(
    dir: &Path,
    version: &str,
    bytes: &[u8],
    mut next_seq: impl FnMut() -> u64,
) -> Result<(PathBuf, [u8; 32]), String> {
    let digest = sha256(bytes);
    fs::create_dir_all(dir)
        .map_err(|e| format!("Couldn't create update staging directory: {e}"))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = fs::set_permissions(dir, fs::Permissions::from_mode(0o700));
    }

    let safe_version = sanitize_version(version);
    let pid = std::process::id();

    let mut opened: Option<(PathBuf, fs::File)> = None;
    for _ in 0..MAX_STAGE_OPEN_ATTEMPTS {
        let seq = next_seq();
        let candidate = dir.join(format!("update-{safe_version}-{pid}-{seq}.bin"));
        match open_new_staged_file(&candidate) {
            Ok(file) => {
                opened = Some((candidate, file));
                break;
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(format!("Couldn't stage update on disk: {e}")),
        }
    }

    let (path, mut file) = opened.ok_or_else(|| {
        format!(
            "Couldn't stage update on disk: could not allocate unique staged filename after {MAX_STAGE_OPEN_ATTEMPTS} attempts"
        )
    })?;

    let write_result = (|| -> std::io::Result<()> {
        file.write_all(bytes)?;
        file.flush()?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = file.set_permissions(fs::Permissions::from_mode(0o600));
        }
        Ok(())
    })();
    drop(file);

    if let Err(e) = write_result {
        remove_staged_file(&path);
        return Err(format!("Couldn't stage update on disk: {e}"));
    }

    Ok((path, digest))
}

fn write_staged_file(
    dir: &Path,
    version: &str,
    bytes: &[u8],
) -> Result<(PathBuf, [u8; 32]), String> {
    write_staged_file_with_seq(dir, version, bytes, || {
        STAGE_SEQ.fetch_add(1, Ordering::Relaxed)
    })
}

fn read_and_verify_staged_file(
    path: &Path,
    expected_sha256: &[u8; 32],
    expected_size: u64,
) -> Result<Vec<u8>, String> {
    let read_res = fs::read(path);
    remove_staged_file(path);
    let bytes =
        read_res.map_err(|e| format!("staged update file unreadable ({}): {e}", path.display()))?;
    if bytes.len() as u64 != expected_size {
        return Err(format!(
            "staged update size mismatch (expected {expected_size} bytes, got {})",
            bytes.len()
        ));
    }
    if sha256(&bytes) != *expected_sha256 {
        return Err("staged update SHA-256 verification failed".into());
    }
    Ok(bytes)
}

fn clear_ready() {
    let prev = lock_ready().take();
    if let Some(old) = prev {
        remove_staged_file(&old.path);
    }
}

fn replace_ready(next: ReadyUpdate) {
    let prev = lock_ready().replace(next);
    if let Some(old) = prev {
        remove_staged_file(&old.path);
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

/// Mutates `STATE` under lock, captures progress/status snapshots, unlocks,
/// and emits `update-status` (plus `update-progress` on change) when `should_emit` is true.
fn update_state<R>(
    app: &AppHandle,
    mutate: impl FnOnce(&mut UpdaterState) -> (bool, R),
) -> (R, UpdateStatus) {
    let (should_emit, result, status, prev_progress, next_progress) = {
        let mut state = lock_state();
        let prev = state.to_progress();
        let (should_emit, result) = mutate(&mut state);
        let next = state.to_progress();
        let snap = state.snapshot(enabled(app), current_version(app));
        (should_emit, result, snap, prev, next)
    };
    if should_emit {
        emit_update(app, status.clone(), prev_progress, next_progress);
    }
    (result, status)
}

/// Unconditionally mutates `STATE`, unlocks, and emits the updated status.
fn mutate_and_emit<R>(app: &AppHandle, mutate: impl FnOnce(&mut UpdaterState) -> R) -> R {
    update_state(app, |state| (true, mutate(state))).0
}

fn should_emit_progress(
    downloaded: u64,
    total: Option<u64>,
    elapsed: Duration,
    sent_done: &mut bool,
) -> bool {
    let done = !*sent_done && total.is_some_and(|t| t > 0 && downloaded >= t);
    if done {
        *sent_done = true;
        return true;
    }
    elapsed >= PROGRESS_EVERY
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
        update_state(&self.app, |state| {
            if !state.is_busy() {
                (false, ())
            } else {
                state.restore_idle_or_ready();
                (true, ())
            }
        });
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
        update_state(&self.app, |state| (state.end_check(), ()));
    }
}

fn begin_check(app: &AppHandle) -> CheckGuard {
    update_state(app, |state| (state.begin_check(), ()));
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
    let mut sent_done = false;
    let bytes = update
        .download(
            |chunk, total| {
                downloaded += chunk as u64;
                if should_emit_progress(downloaded, total, last_sent.elapsed(), &mut sent_done) {
                    last_sent = Instant::now();
                    mutate_and_emit(app, |state| {
                        state.set_download_progress(downloaded, total);
                    });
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
    let staged_res = match download_update(app, update).await {
        Ok((update, bytes)) => {
            let size = bytes.len() as u64;
            match staged_updates_dir(app) {
                Ok(dir) => {
                    let version_for_stage = version.clone();
                    let app_for_cleanup = app.clone();
                    let disk_res = tauri::async_runtime::spawn_blocking(move || {
                        cleanup_orphans_once(&app_for_cleanup);
                        let res = write_staged_file(&dir, &version_for_stage, &bytes);
                        drop(bytes);
                        res
                    })
                    .await
                    .map_err(|e| format!("Couldn't stage update on disk: {e}"))
                    .and_then(|r| r);
                    disk_res.map(|(path, digest)| ReadyUpdate {
                        update,
                        path,
                        sha256: digest,
                        size,
                    })
                }
                Err(e) => {
                    drop(bytes);
                    Err(e)
                }
            }
        }
        Err(msg) => Err(msg),
    };

    match staged_res {
        Ok(ready) => {
            let size = ready.size;
            replace_ready(ready);
            let should_notify = mutate_and_emit(app, |state| {
                state.finish_download(version.clone(), notes, size, silent)
            });
            guard.disarm();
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
                clear_ready();
            }
            mutate_and_emit(app, |state| {
                state.fail_download(silent, msg.clone());
            });
            guard.disarm();
            if silent {
                log::warn!("{msg}");
            }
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
    let (outcome, _) = update_state(app, |state| {
        let outcome = state.begin_download(version, notes);
        (outcome == BeginDownload::Started, outcome)
    });
    match outcome {
        BeginDownload::AlreadyStaged | BeginDownload::Busy => Ok(false),
        BeginDownload::Started => {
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
            mutate_and_emit(app, |state| {
                state.reset_idle();
            });
            guard.disarm();
            return Err("Cognitrix is already up to date.".into());
        }
        Err(msg) => {
            mutate_and_emit(app, |state| {
                let version = state.version.clone();
                let notes = state.notes.clone();
                state.fail_install(version, notes, msg.clone());
            });
            guard.disarm();
            return Err(msg);
        }
    };

    let version = update.version.clone();
    let notes = update.body.clone();
    mutate_and_emit(app, |state| {
        state.set_downloading_metadata(version.clone(), notes.clone());
    });

    let (update, bytes) = match download_update(app, update).await {
        Ok(pair) => pair,
        Err(msg) => {
            mutate_and_emit(app, |state| {
                state.fail_install(Some(version), notes, msg.clone());
            });
            guard.disarm();
            return Err(msg);
        }
    };

    let size = bytes.len() as u64;
    mutate_and_emit(app, |state| {
        state.enter_installing(version.clone(), notes.clone(), size);
    });

    Ok((update, bytes, version, notes))
}

/// Current updater status, including `current` version and `enabled` flag
/// even on unsigned/dev builds.
#[tauri::command]
pub fn update_status(app: AppHandle) -> UpdateStatus {
    let state = lock_state();
    state.snapshot(enabled(&app), current_version(&app))
}

/// Dismisses a displayed update error, resetting to `"idle"` (or restoring
/// `"ready"` if a staged update is still available) and broadcasting the new
/// status to all windows. No-op when not in `"error"`.
#[tauri::command]
pub fn dismiss_update_error(app: AppHandle) -> UpdateStatus {
    let has_ready = lock_ready().is_some();
    let (_, status) = update_state(&app, |state| (state.dismiss_error(has_ready), ()));
    status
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

    let (outcome, _) = update_state(&app, |state| {
        state.end_check_counter();
        let outcome = state.begin_download(available.clone(), notes.clone());
        (outcome != BeginDownload::Busy, outcome)
    });
    check_guard.disarm();

    let downloaded = match outcome {
        BeginDownload::AlreadyStaged => true,
        BeginDownload::Busy => false,
        BeginDownload::Started => {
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

/// Install the staged update (fast path, no re-download after SHA-256
/// verification), or fetch and install the newest release on fallback.
/// Offloads blocking disk/engine/installer operations onto `spawn_blocking`,
/// restarts the engine on error, and restarts the app on success.
#[tauri::command]
pub async fn install_update(app: AppHandle) -> Result<(), String> {
    if !enabled(&app) {
        return Err("This build can't update itself. Download the new version instead.".into());
    }

    let (plan_res, _) = update_state(&app, |state| {
        let res = state.begin_install();
        (res.is_ok(), res)
    });
    let plan = plan_res?;
    let mut guard = BusyGuard::new(app.clone());

    let (update, bytes, version, notes) = match plan {
        InstallPlan::FastPath { version, notes } => {
            let staged = lock_ready().take();
            if let Some(ReadyUpdate {
                update,
                path,
                sha256: expected_sha256,
                size: expected_size,
            }) = staged
            {
                let read_res = tauri::async_runtime::spawn_blocking(move || {
                    read_and_verify_staged_file(&path, &expected_sha256, expected_size)
                })
                .await
                .map_err(|e| format!("staged update verification task failed: {e}"))
                .and_then(|r| r);

                match read_res {
                    Ok(bytes) => (update, bytes, version, notes),
                    Err(reason) => {
                        log::warn!(
                            "Staged update verification failed ({reason}); falling back to fresh download."
                        );
                        mutate_and_emit(&app, |state| {
                            state.switch_install_to_fallback();
                        });
                        download_for_install(&app, &mut guard).await?
                    }
                }
            } else {
                mutate_and_emit(&app, |state| {
                    state.switch_install_to_fallback();
                });
                download_for_install(&app, &mut guard).await?
            }
        }
        InstallPlan::Fallback => {
            clear_ready();
            download_for_install(&app, &mut guard).await?
        }
    };

    // The installer replaces the engine's files, so nothing may be using them.
    // Run blocking engine shutdown and installer execution off the async pool.
    let install_app = app.clone();
    let install_res = tauri::async_runtime::spawn_blocking(move || {
        engine::stop(&install_app);
        update.install(bytes).map_err(|e| e.to_string())
    })
    .await;

    let install_err = match install_res {
        Ok(Ok(())) => None,
        Ok(Err(e)) => Some(format!("The update couldn't be installed: {e}")),
        Err(e) => Some(format!("The update installer task failed: {e}")),
    };

    if let Some(msg) = install_err {
        let restart_app = app.clone();
        let _ = tauri::async_runtime::spawn_blocking(move || {
            engine::restart(&restart_app);
        })
        .await;
        mutate_and_emit(&app, |state| {
            state.fail_install(Some(version), notes, msg.clone());
        });
        guard.disarm();
        return Err(msg);
    }
    guard.disarm();
    // On Windows the installer has already taken over by now.
    app.restart();
}

async fn watch_once(app: &AppHandle) {
    let skip = {
        let state = lock_state();
        state.should_skip_background_check()
    };
    if skip {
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
/// download and verify it in the background, and stage it on disk until the
/// user confirms restarting to install.
///
/// Uses a sleeping OS thread (with `tauri::async_runtime::block_on` per check)
/// to avoid adding a direct `tokio` dependency to `Cargo.toml`.
pub fn watch(app: &AppHandle) {
    if !enabled(app) {
        return;
    }
    let app = app.clone();
    thread::spawn(move || {
        cleanup_orphans_once(&app);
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

    fn hex_digest(bytes: &[u8; 32]) -> String {
        use std::fmt::Write as _;
        let mut s = String::with_capacity(64);
        for b in bytes {
            let _ = write!(&mut s, "{b:02x}");
        }
        s
    }

    #[test]
    fn sha256_matches_nist_fips_180_4_vectors() {
        assert_eq!(
            hex_digest(&sha256(b"")),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            hex_digest(&sha256(b"abc")),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            hex_digest(&sha256(
                b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
            )),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
        assert_eq!(
            hex_digest(&sha256(
                b"abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu"
            )),
            "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1"
        );
        // Padding boundary lengths (55, 56, 63, 64, 65 bytes).
        assert_eq!(
            hex_digest(&sha256(&vec![b'a'; 55])),
            "9f4390f8d30c2dd92ec9f095b65e2b9ae9b0a925a5258e241c9f1e910f734318"
        );
        assert_eq!(
            hex_digest(&sha256(&vec![b'a'; 56])),
            "b35439a4ac6f0948b6d6f9e3c6af0f5f590ce20f1bde7090ef7970686ec6738a"
        );
        assert_eq!(
            hex_digest(&sha256(&vec![b'a'; 63])),
            "7d3e74a05d7db15bce4ad9ec0658ea98e3f06eeecf16b4c6fff2da457ddc2f34"
        );
        assert_eq!(
            hex_digest(&sha256(&vec![b'a'; 64])),
            "ffe054fe7ae0cb6dc65c3af9b61d5209f439851db43d0ba5997337df154668eb"
        );
        assert_eq!(
            hex_digest(&sha256(&vec![b'a'; 65])),
            "635361c48bb9eab14198e76ea8ab7f1a41685d6ad62aa9146d301d4f17eb0ae0"
        );
    }

    #[test]
    fn staged_file_write_read_verify_tamper_and_cleanup() {
        let seq = STAGE_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "cognitrix-update-stage-test-{}-{}",
            std::process::id(),
            seq
        ));
        let _ = fs::remove_dir_all(&dir);

        // Write & verify round-trip (file is removed after reading).
        let payload = b"verified-installer-binary-payload-0123456789";
        let (path, digest) =
            write_staged_file(&dir, "0.7.37+rc/1", payload).expect("write staged file");
        assert!(path.exists());
        let fname = path
            .file_name()
            .and_then(|n| n.to_str())
            .expect("utf8 filename");
        assert!(fname.starts_with("update-0.7.37_rc_1-"));
        assert!(fname.ends_with(".bin"));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(&path).expect("metadata").permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }

        let read_back = read_and_verify_staged_file(&path, &digest, payload.len() as u64)
            .expect("verify staged file");
        assert_eq!(read_back, payload);
        assert!(!path.exists(), "staged file should be deleted after reading");

        // Missing file returns Err cleanly.
        assert!(read_and_verify_staged_file(&path, &digest, payload.len() as u64).is_err());

        // Tampered content (same size, flipped byte) fails SHA-256 and deletes file.
        let (tampered_path, tampered_digest) =
            write_staged_file(&dir, "0.7.38", payload).expect("write staged file for tamper test");
        let mut modified = payload.to_vec();
        modified[0] ^= 0xff;
        fs::write(&tampered_path, &modified).expect("tamper staged file");
        let err = read_and_verify_staged_file(&tampered_path, &tampered_digest, payload.len() as u64)
            .expect_err("tampered file must fail verification");
        assert!(err.contains("SHA-256"));
        assert!(!tampered_path.exists());

        // Size mismatch fails verification and deletes file.
        let (truncated_path, truncated_digest) =
            write_staged_file(&dir, "0.7.39", payload).expect("write staged file for size test");
        fs::write(&truncated_path, &payload[..payload.len() - 1]).expect("truncate staged file");
        let err =
            read_and_verify_staged_file(&truncated_path, &truncated_digest, payload.len() as u64)
                .expect_err("truncated file must fail verification");
        assert!(err.contains("size mismatch"));
        assert!(!truncated_path.exists());

        // Orphan cleanup deletes update-*.bin files while respecting `keep` and non-update files.
        let (orphan1, _) = write_staged_file(&dir, "0.7.35", b"old1").expect("orphan1");
        let (keep_file, _) = write_staged_file(&dir, "0.7.36", b"keep").expect("keep");
        let unrelated = dir.join("notes.txt");
        fs::write(&unrelated, b"keep me").expect("unrelated file");

        cleanup_staged_dir(&dir, Some(&keep_file));
        assert!(!orphan1.exists());
        assert!(keep_file.exists());
        assert!(unrelated.exists());

        cleanup_staged_dir(&dir, None);
        assert!(!keep_file.exists());
        assert!(unrelated.exists());

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn dismiss_error_resets_error_and_ignores_non_error_phases() {
        // Non-error phases are untouched.
        let mut state = UpdaterState::new();
        assert!(!state.dismiss_error(false));
        assert_eq!(state.phase, PHASE_IDLE);

        assert!(state.begin_check());
        assert!(!state.dismiss_error(false));
        assert_eq!(state.phase, PHASE_CHECKING);
        assert!(state.end_check());

        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Notes".into())),
            BeginDownload::Started
        );
        assert!(!state.dismiss_error(false));
        assert_eq!(state.phase, PHASE_DOWNLOADING);

        state.finish_download("0.7.37".into(), Some("Notes".into()), 1024, false);
        assert!(!state.dismiss_error(true));
        assert_eq!(state.phase, PHASE_READY);

        assert!(state.begin_install().is_ok());
        assert!(!state.dismiss_error(false));
        assert_eq!(state.phase, PHASE_INSTALLING);

        // Error without staged ready -> resets cleanly to idle.
        state.fail_install(
            Some("0.7.37".into()),
            Some("Notes".into()),
            "The update couldn't be installed: failed".into(),
        );
        assert_eq!(state.phase, PHASE_ERROR);
        assert!(state.dismiss_error(false));
        assert_eq!(state.phase, PHASE_IDLE);
        assert!(state.version.is_none());
        assert!(state.notes.is_none());
        assert!(state.error.is_none());

        // Error when a staged entry still exists -> restores ready if READY has entry.
        state.staged = Some(StagedMeta {
            version: "0.7.37".into(),
            notes: Some("Notes".into()),
            size: 2048,
        });
        state.phase = PHASE_ERROR;
        state.error = Some("transient".into());
        assert!(state.dismiss_error(true));
        assert_eq!(state.phase, PHASE_READY);
        assert_eq!(state.version.as_deref(), Some("0.7.37"));
        assert_eq!(state.downloaded, 2048);
        assert_eq!(state.total, Some(2048));
        assert!(state.error.is_none());

        // Error with stale staged metadata but empty READY -> clears staged and resets to idle.
        state.phase = PHASE_ERROR;
        state.error = Some("gone".into());
        assert!(state.dismiss_error(false));
        assert_eq!(state.phase, PHASE_IDLE);
        assert!(state.staged.is_none());
        assert!(state.error.is_none());
    }

    #[test]
    fn watch_skips_checking_or_busy_and_progress_throttle_fires_done_once() {
        let mut state = UpdaterState::new();
        assert!(!state.should_skip_background_check());

        assert!(state.begin_check());
        assert!(state.should_skip_background_check());
        assert!(state.end_check());
        assert!(!state.should_skip_background_check());

        assert_eq!(
            state.begin_download("0.7.37".into(), None),
            BeginDownload::Started
        );
        assert!(state.should_skip_background_check());
        state.finish_download("0.7.37".into(), None, 512, true);
        assert!(!state.should_skip_background_check());

        // L2: total == Some(0) never bypasses PROGRESS_EVERY; done fires at most once.
        let mut sent_done = false;
        assert!(!should_emit_progress(
            64,
            Some(0),
            Duration::from_millis(10),
            &mut sent_done
        ));
        assert!(!sent_done);
        assert!(should_emit_progress(
            64,
            Some(0),
            PROGRESS_EVERY,
            &mut sent_done
        ));
        assert!(!sent_done);

        assert!(!should_emit_progress(
            50,
            Some(100),
            Duration::from_millis(10),
            &mut sent_done
        ));
        assert!(should_emit_progress(
            100,
            Some(100),
            Duration::from_millis(10),
            &mut sent_done
        ));
        assert!(sent_done);
        // Extra chunk past a misreported Content-Length does NOT bypass throttle again.
        assert!(!should_emit_progress(
            120,
            Some(100),
            Duration::from_millis(10),
            &mut sent_done
        ));
        assert!(should_emit_progress(
            120,
            Some(100),
            PROGRESS_EVERY,
            &mut sent_done
        ));
    }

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

    #[test]
    fn write_staged_file_includes_pid_and_skips_collisions_without_unlinking() {
        let seq = STAGE_SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "cognitrix-update-collision-test-{}-{}",
            std::process::id(),
            seq
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("create temp test dir");

        let pid = std::process::id();

        // `write_staged_file` includes the process ID and matches `is_staged_update_filename`.
        let (path, _) = write_staged_file(&dir, "0.7.40", b"first").expect("write staged file");
        let fname = path
            .file_name()
            .and_then(|n| n.to_str())
            .expect("utf8 filename");
        assert!(
            fname.starts_with(&format!("update-0.7.40-{pid}-")),
            "expected filename to include pid {pid}, got {fname}"
        );
        assert!(fname.ends_with(".bin"));
        assert!(is_staged_update_filename(
            path.file_name().expect("file_name")
        ));

        // Pre-create colliding files at sequence numbers 0 and 1.
        let collider0 = dir.join(format!("update-0.7.41-{pid}-0.bin"));
        let collider1 = dir.join(format!("update-0.7.41-{pid}-1.bin"));
        fs::write(&collider0, b"existing-owner-0").expect("seed collider0");
        fs::write(&collider1, b"existing-owner-1").expect("seed collider1");

        let local_seq = AtomicU64::new(0);
        let payload = b"fresh-staged-payload";
        let (staged_path, digest) = write_staged_file_with_seq(&dir, "0.7.41", payload, || {
            local_seq.fetch_add(1, Ordering::Relaxed)
        })
        .expect("should skip collisions and succeed on seq 2");

        assert_eq!(staged_path, dir.join(format!("update-0.7.41-{pid}-2.bin")));
        assert_eq!(digest, sha256(payload));
        assert_eq!(fs::read(&staged_path).expect("read staged"), payload);

        // Pre-existing colliding files must never be unlinked or modified.
        assert_eq!(
            fs::read(&collider0).expect("collider0 must survive"),
            b"existing-owner-0"
        );
        assert_eq!(
            fs::read(&collider1).expect("collider1 must survive"),
            b"existing-owner-1"
        );

        // Exhausting all retry attempts returns Err without removing the existing file.
        let err = write_staged_file_with_seq(&dir, "0.7.41", b"blocked", || 0)
            .expect_err("exhausted collision retries must return Err");
        assert!(err.contains("Couldn't stage update on disk"));
        assert_eq!(
            fs::read(&collider0).expect("collider0 must survive after exhaustion"),
            b"existing-owner-0"
        );

        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn switch_install_to_fallback_resets_progress_and_preserves_metadata() {
        let mut state = UpdaterState::new();
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Fallback notes".into())),
            BeginDownload::Started
        );
        state.finish_download("0.7.37".into(), Some("Fallback notes".into()), 4096, false);
        assert_eq!(
            state.begin_install(),
            Ok(InstallPlan::FastPath {
                version: "0.7.37".into(),
                notes: Some("Fallback notes".into()),
            })
        );
        assert_eq!(state.phase, PHASE_INSTALLING);

        // Populate staged and error to prove `switch_install_to_fallback` clears both.
        state.staged = Some(StagedMeta {
            version: "0.7.37".into(),
            notes: Some("Fallback notes".into()),
            size: 4096,
        });
        state.error = Some("stale error".into());

        state.switch_install_to_fallback();

        assert_eq!(state.phase, PHASE_DOWNLOADING);
        assert!(state.staged.is_none());
        assert_eq!(state.downloaded, 0);
        assert_eq!(state.total, None);
        assert!(state.error.is_none());
        assert_eq!(state.version.as_deref(), Some("0.7.37"));
        assert_eq!(state.notes.as_deref(), Some("Fallback notes"));
        assert_eq!(
            state.to_progress(),
            Some(UpdateProgress {
                phase: PHASE_DOWNLOADING,
                version: "0.7.37".into(),
                downloaded: 0,
                total: None,
            })
        );
    }

    #[test]
    fn overlapping_checks_track_counter_and_preserve_checking_for_already_staged() {
        // Two overlapping checks from idle: first end_check keeps checking, second restores idle.
        let mut state = UpdaterState::new();
        assert!(state.begin_check());
        assert_eq!(state.checking_count, 1);
        assert_eq!(state.phase, PHASE_CHECKING);

        assert!(!state.begin_check());
        assert_eq!(state.checking_count, 2);
        assert_eq!(state.phase, PHASE_CHECKING);
        assert!(state.should_skip_background_check());

        assert!(!state.end_check());
        assert_eq!(state.checking_count, 1);
        assert_eq!(state.phase, PHASE_CHECKING);
        assert!(state.should_skip_background_check());

        assert!(state.end_check());
        assert_eq!(state.checking_count, 0);
        assert_eq!(state.phase, PHASE_IDLE);
        assert!(!state.should_skip_background_check());

        // Stage a version, then overlap two checks.
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Notes".into())),
            BeginDownload::Started
        );
        state.finish_download("0.7.37".into(), Some("Notes".into()), 1024, false);
        assert_eq!(state.phase, PHASE_READY);

        assert!(state.begin_check());
        assert!(!state.begin_check());
        assert_eq!(state.checking_count, 2);
        assert_eq!(state.phase, PHASE_CHECKING);

        // First check finishes with the already-staged version while second check is still active:
        // checking_count remains > 0, so phase stays PHASE_CHECKING.
        state.end_check_counter();
        assert_eq!(state.checking_count, 1);
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Notes".into())),
            BeginDownload::AlreadyStaged
        );
        assert_eq!(state.phase, PHASE_CHECKING);

        // Second check ends and restores PHASE_READY.
        assert!(state.end_check());
        assert_eq!(state.checking_count, 0);
        assert_eq!(state.phase, PHASE_READY);
        assert_eq!(state.version.as_deref(), Some("0.7.37"));
        assert_eq!(state.notes.as_deref(), Some("Notes"));
        assert_eq!(state.downloaded, 1024);
        assert_eq!(state.total, Some(1024));

        // Overlapping checks from ready both ending via end_check().
        assert!(state.begin_check());
        assert!(!state.begin_check());
        assert!(!state.end_check());
        assert_eq!(state.phase, PHASE_CHECKING);
        assert!(state.end_check());
        assert_eq!(state.phase, PHASE_READY);
    }

    #[test]
    fn sanitize_version_handles_empty_long_and_path_traversal_inputs() {
        assert_eq!(sanitize_version(""), "unknown");

        let exact_64 = "a".repeat(64);
        assert_eq!(sanitize_version(&exact_64), exact_64);

        let over_64 = "b".repeat(100);
        let truncated = sanitize_version(&over_64);
        assert_eq!(truncated.len(), 64);
        assert_eq!(truncated, "b".repeat(64));

        let unicode_over_64 = "é".repeat(80);
        let unicode_sanitized = sanitize_version(&unicode_over_64);
        assert_eq!(unicode_sanitized.len(), 64);
        assert_eq!(unicode_sanitized, "_".repeat(64));

        assert_eq!(sanitize_version("../evil"), ".._evil");
        assert_eq!(sanitize_version("..\\evil/sub"), ".._evil_sub");
        assert_eq!(sanitize_version("a/b\\c:d"), "a_b_c_d");

        for raw in ["../evil", "..\\evil", "../../etc/passwd", "a/b\\c:d", ".."] {
            let sanitized = sanitize_version(raw);
            assert!(!sanitized.contains('/'), "unexpected '/' in {sanitized}");
            assert!(
                !sanitized.contains('\\'),
                "unexpected backslash in {sanitized}"
            );
            assert!(!sanitized.contains(':'), "unexpected ':' in {sanitized}");
            assert!(!sanitized.contains('\0'), "unexpected NUL in {sanitized}");
            let staged_name = format!("update-{sanitized}-{}-0.bin", std::process::id());
            let components: Vec<_> = Path::new(&staged_name).components().collect();
            assert_eq!(
                components,
                vec![std::path::Component::Normal(OsStr::new(&staged_name))]
            );
            assert!(is_staged_update_filename(OsStr::new(&staged_name)));
        }
    }

    #[test]
    fn serializes_update_progress_matching_ipc_contract() {
        let mut state = UpdaterState::new();
        assert_eq!(
            state.begin_download("0.7.37".into(), Some("Notes".into())),
            BeginDownload::Started
        );
        let downloading_unknown_total = state
            .to_progress()
            .expect("downloading phase produces UpdateProgress");
        assert_eq!(
            serde_json::to_value(&downloading_unknown_total).expect("downloading progress json"),
            serde_json::json!({
                "phase": "downloading",
                "version": "0.7.37",
                "downloaded": 0,
                "total": null,
            })
        );

        state.set_download_progress(1024, Some(2048));
        let downloading_known_total = state
            .to_progress()
            .expect("downloading phase with total produces UpdateProgress");
        assert_eq!(
            serde_json::to_value(&downloading_known_total).expect("downloading total json"),
            serde_json::json!({
                "phase": "downloading",
                "version": "0.7.37",
                "downloaded": 1024,
                "total": 2048,
            })
        );

        state.enter_installing("0.7.37".into(), Some("Notes".into()), 2048);
        let installing = state
            .to_progress()
            .expect("installing phase produces UpdateProgress");
        assert_eq!(
            serde_json::to_value(&installing).expect("installing progress json"),
            serde_json::json!({
                "phase": "installing",
                "version": "0.7.37",
                "downloaded": 2048,
                "total": 2048,
            })
        );
    }
}

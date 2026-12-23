//! Synchronous foreground-window capture and focus restoration for Quick Ask.
//!
//! Captures the active OS window *before* the Quick Ask pill steals focus so
//! Skydive computer-use turns know which native window (`HWND` on Windows,
//! `CGWindowID` on macOS, X11 `XID` on Linux) the person was working in, and
//! can hand OS focus back to it once Quick Ask hides.

use serde::{Deserialize, Serialize};

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
pub struct ForegroundWindow {
    pub window_id: i64,
    pub app: String,
    pub title: String,
}

/// Returns `true` when `pid` is a valid non-zero process other than our own.
#[allow(dead_code)]
pub(crate) fn is_external_pid(pid: u32, own_pid: u32) -> bool {
    pid != 0 && pid != own_pid
}

/// Extract the executable filename from a Windows or POSIX full path.
#[allow(dead_code)]
pub(crate) fn exe_basename_from_path(path: &str) -> String {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    trimmed
        .rsplit(['\\', '/'])
        .next()
        .unwrap_or("")
        .trim()
        .to_string()
}

/// Belt-and-suspenders check for Cognitrix app names when a window omits PID.
#[allow(dead_code)]
fn is_own_app_name(app: &str) -> bool {
    let lower = app.trim().to_ascii_lowercase();
    lower == "cognitrix"
        || lower == "cognitrix-desktop"
        || lower == "cognitrix-desktop.exe"
        || lower == "cognitrix.exe"
        || lower.starts_with("cognitrix ")
}

#[allow(dead_code)]
#[derive(Debug, Default, PartialEq, Eq)]
pub(crate) struct X11WindowProps {
    pub pid: Option<u32>,
    pub net_wm_name: Option<String>,
    pub wm_name: Option<String>,
    pub wm_class: Option<String>,
}

/// Parse `xprop -root _NET_ACTIVE_WINDOW` output into a positive X11 window ID.
#[allow(dead_code)]
pub(crate) fn parse_x11_active_window(stdout: &str) -> Option<i64> {
    for line in stdout.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.contains("not found") || trimmed.contains("no such atom") {
            continue;
        }
        let Some(tail) = trimmed
            .split_once('#')
            .map(|(_, rhs)| rhs)
            .or_else(|| trimmed.split_once('=').map(|(_, rhs)| rhs))
            .or_else(|| trimmed.split_once(':').map(|(_, rhs)| rhs))
        else {
            continue;
        };
        let Some(token) = tail
            .split(|c: char| c.is_whitespace() || c == ',')
            .find(|s| !s.is_empty())
        else {
            continue;
        };
        let parsed = if let Some(hex) = token.strip_prefix("0x").or_else(|| token.strip_prefix("0X"))
        {
            i64::from_str_radix(hex, 16).ok()
        } else {
            token.parse::<i64>().ok()
        };
        if let Some(id) = parsed {
            if id > 0 {
                return Some(id);
            }
        }
    }
    None
}

/// Parse one or more C-style double-quoted strings from an `xprop` value.
#[allow(dead_code)]
pub(crate) fn parse_xprop_quoted_strings(rhs: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut chars = rhs.chars();
    while let Some(c) = chars.next() {
        if c != '"' {
            continue;
        }
        let mut s = String::new();
        let mut closed = false;
        while let Some(ch) = chars.next() {
            match ch {
                '"' => {
                    closed = true;
                    break;
                }
                '\\' => match chars.next() {
                    Some('"') => s.push('"'),
                    Some('\\') => s.push('\\'),
                    Some('n') => s.push('\n'),
                    Some('r') => s.push('\r'),
                    Some('t') => s.push('\t'),
                    Some(other) => s.push(other),
                    None => break,
                },
                other => s.push(other),
            }
        }
        if closed {
            out.push(s);
        }
    }
    out
}

/// Parse combined `xprop -id <wid> _NET_WM_PID _NET_WM_NAME WM_NAME WM_CLASS` output.
#[allow(dead_code)]
pub(crate) fn parse_x11_window_props(stdout: &str) -> X11WindowProps {
    let mut props = X11WindowProps::default();
    for line in stdout.lines() {
        let trimmed = line.trim();
        let Some((lhs, rhs)) = trimmed.split_once('=') else {
            continue;
        };
        let prop_name = lhs.split('(').next().unwrap_or("").trim();
        let rhs = rhs.trim();
        match prop_name {
            "_NET_WM_PID" => {
                if let Ok(pid) = rhs.parse::<u32>() {
                    props.pid = Some(pid);
                }
            }
            "_NET_WM_NAME" => {
                if let Some(first) = parse_xprop_quoted_strings(rhs).into_iter().next() {
                    if !first.is_empty() {
                        props.net_wm_name = Some(first);
                    }
                }
            }
            "WM_NAME" => {
                if let Some(first) = parse_xprop_quoted_strings(rhs).into_iter().next() {
                    if !first.is_empty() {
                        props.wm_name = Some(first);
                    }
                }
            }
            "WM_CLASS" => {
                let strings = parse_xprop_quoted_strings(rhs);
                // X11 WM_CLASS is ("instance", "Class"); prefer Class when non-empty.
                let chosen = strings
                    .get(1)
                    .filter(|s| !s.trim().is_empty())
                    .or_else(|| strings.first().filter(|s| !s.trim().is_empty()))
                    .map(|s| s.trim().to_string());
                if chosen.is_some() {
                    props.wm_class = chosen;
                }
            }
            _ => {}
        }
    }
    props
}

/// Build a `ForegroundWindow` from an X11 window ID and its `xprop` properties,
/// returning `None` if the window belongs to `own_pid` or Cognitrix itself.
#[allow(dead_code)]
pub(crate) fn build_x11_foreground(
    window_id: i64,
    props_stdout: &str,
    own_pid: u32,
) -> Option<ForegroundWindow> {
    if window_id <= 0 {
        return None;
    }
    let props = parse_x11_window_props(props_stdout);
    if let Some(pid) = props.pid {
        if !is_external_pid(pid, own_pid) {
            return None;
        }
    }
    let app = props.wm_class.unwrap_or_default();
    if is_own_app_name(&app) {
        return None;
    }
    let title = props
        .net_wm_name
        .or(props.wm_name)
        .unwrap_or_default()
        .trim()
        .to_string();
    if app.is_empty() && title.is_empty() {
        return None;
    }
    Some(ForegroundWindow {
        window_id,
        app,
        title,
    })
}

/// Capture the currently focused OS window synchronously, excluding Cognitrix's
/// own process. Returns `None` on Wayland, when no external window is active,
/// or if the platform query is unavailable.
pub fn capture_foreground_window() -> Option<ForegroundWindow> {
    platform::capture_foreground_window()
}

/// Best-effort OS focus restoration for a previously captured `window_id`.
/// Returns `false` when `window_id <= 0` or focus could not be restored.
pub fn restore_focus(window_id: i64) -> bool {
    if window_id <= 0 {
        return false;
    }
    platform::restore_focus(window_id)
}

#[cfg(target_os = "windows")]
mod platform {
    use super::{exe_basename_from_path, is_external_pid, ForegroundWindow};

    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const SW_RESTORE: i32 = 9;

    const SHELL_CLASSES: &[&str] = &[
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "Progman",
        "WorkerW",
        "Windows.UI.Core.CoreWindow",
        "Xaml_WindowedPopupClass",
    ];

    #[link(name = "user32")]
    extern "system" {
        fn GetForegroundWindow() -> usize;
        fn GetWindowThreadProcessId(hwnd: usize, lpdw_process_id: *mut u32) -> u32;
        fn GetWindowTextW(hwnd: usize, lp_string: *mut u16, n_max_count: i32) -> i32;
        fn GetClassNameW(hwnd: usize, lp_class_name: *mut u16, n_max_count: i32) -> i32;
        fn IsWindow(hwnd: usize) -> i32;
        fn IsIconic(hwnd: usize) -> i32;
        fn ShowWindow(hwnd: usize, n_cmd_show: i32) -> i32;
        fn BringWindowToTop(hwnd: usize) -> i32;
        fn SetForegroundWindow(hwnd: usize) -> i32;
        fn AttachThreadInput(id_attach: u32, id_attach_to: u32, f_attach: i32) -> i32;
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetCurrentThreadId() -> u32;
        fn OpenProcess(dw_desired_access: u32, b_inherit_handle: i32, dw_process_id: u32) -> usize;
        fn QueryFullProcessImageNameW(
            h_process: usize,
            dw_flags: u32,
            lp_exe_name: *mut u16,
            lpdw_size: *mut u32,
        ) -> i32;
        fn CloseHandle(h_object: usize) -> i32;
    }

    fn window_text(hwnd: usize) -> String {
        let mut buf = [0u16; 512];
        let len = unsafe { GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32) };
        if len <= 0 {
            return String::new();
        }
        let n = (len as usize).min(buf.len());
        String::from_utf16_lossy(&buf[..n]).trim().to_string()
    }

    fn window_class(hwnd: usize) -> String {
        let mut buf = [0u16; 256];
        let len = unsafe { GetClassNameW(hwnd, buf.as_mut_ptr(), buf.len() as i32) };
        if len <= 0 {
            return String::new();
        }
        let n = (len as usize).min(buf.len());
        String::from_utf16_lossy(&buf[..n])
    }

    fn process_exe_name(pid: u32) -> String {
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) };
        if handle == 0 {
            return String::new();
        }
        let mut buf = [0u16; 1024];
        let mut size: u32 = buf.len() as u32;
        let ok = unsafe { QueryFullProcessImageNameW(handle, 0, buf.as_mut_ptr(), &mut size) };
        unsafe {
            CloseHandle(handle);
        }
        if ok == 0 || size == 0 {
            return String::new();
        }
        let path = String::from_utf16_lossy(&buf[..(size as usize).min(buf.len())]);
        exe_basename_from_path(&path)
    }

    pub fn capture_foreground_window() -> Option<ForegroundWindow> {
        let hwnd = unsafe { GetForegroundWindow() };
        if hwnd == 0 {
            return None;
        }
        let Ok(window_id) = i64::try_from(hwnd) else {
            return None;
        };
        let mut pid: u32 = 0;
        unsafe {
            GetWindowThreadProcessId(hwnd, &mut pid);
        }
        if !is_external_pid(pid, std::process::id()) {
            return None;
        }
        let cls = window_class(hwnd);
        if SHELL_CLASSES.contains(&cls.as_str()) {
            return None;
        }
        let title = window_text(hwnd);
        let app = process_exe_name(pid);
        if app.is_empty() && title.is_empty() {
            return None;
        }
        Some(ForegroundWindow {
            window_id,
            app,
            title,
        })
    }

    pub fn restore_focus(window_id: i64) -> bool {
        let Ok(hwnd) = usize::try_from(window_id) else {
            return false;
        };
        if hwnd == 0 {
            return false;
        }
        unsafe {
            if IsWindow(hwnd) == 0 {
                return false;
            }
            let mut pid: u32 = 0;
            GetWindowThreadProcessId(hwnd, &mut pid);
            if !is_external_pid(pid, std::process::id()) {
                return false;
            }
            if IsIconic(hwnd) != 0 {
                ShowWindow(hwnd, SW_RESTORE);
            }
            if SetForegroundWindow(hwnd) != 0 {
                return true;
            }
            // Fallback: attach to the foreground thread's input queue so Windows
            // grants foreground activation, then always detach.
            let fg = GetForegroundWindow();
            if fg == 0 {
                return false;
            }
            let fg_tid = GetWindowThreadProcessId(fg, std::ptr::null_mut());
            let cur_tid = GetCurrentThreadId();
            if fg_tid == 0 || fg_tid == cur_tid {
                return false;
            }
            if AttachThreadInput(cur_tid, fg_tid, 1) == 0 {
                return false;
            }
            let _ = BringWindowToTop(hwnd);
            let focused = SetForegroundWindow(hwnd) != 0;
            let _ = AttachThreadInput(cur_tid, fg_tid, 0);
            focused
        }
    }
}

#[cfg(target_os = "macos")]
mod platform {
    use std::ffi::{c_char, c_void};

    use super::{is_external_pid, ForegroundWindow};

    const K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY: u32 = 1 << 0;
    const K_CG_WINDOW_LIST_OPTION_INCLUDING_WINDOW: u32 = 1 << 3;
    const K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS: u32 = 1 << 4;
    const K_CG_NULL_WINDOW_ID: u32 = 0;

    const K_CF_STRING_ENCODING_UTF8: u32 = 0x0800_0100;
    const K_CF_NUMBER_SINT64_TYPE: isize = 4;

    #[link(name = "CoreGraphics", kind = "framework")]
    extern "C" {
        fn CGWindowListCopyWindowInfo(option: u32, relative_to_window: u32) -> *const c_void;
    }

    #[link(name = "CoreFoundation", kind = "framework")]
    extern "C" {
        fn CFRelease(cf: *const c_void);
        fn CFArrayGetCount(the_array: *const c_void) -> isize;
        fn CFArrayGetValueAtIndex(the_array: *const c_void, idx: isize) -> *const c_void;
        fn CFDictionaryGetValue(the_dict: *const c_void, key: *const c_void) -> *const c_void;
        fn CFStringCreateWithBytes(
            alloc: *const c_void,
            bytes: *const u8,
            num_bytes: isize,
            encoding: u32,
            is_external_representation: u8,
        ) -> *const c_void;
        fn CFStringGetLength(the_string: *const c_void) -> isize;
        fn CFStringGetMaximumSizeForEncoding(length: isize, encoding: u32) -> isize;
        fn CFStringGetCString(
            the_string: *const c_void,
            buffer: *mut c_char,
            buffer_size: isize,
            encoding: u32,
        ) -> u8;
        fn CFNumberGetValue(
            number: *const c_void,
            the_type: isize,
            value_ptr: *mut c_void,
        ) -> u8;
        fn CFGetTypeID(cf: *const c_void) -> usize;
        fn CFStringGetTypeID() -> usize;
        fn CFNumberGetTypeID() -> usize;
        fn CFDictionaryGetTypeID() -> usize;
    }

    #[link(name = "AppKit", kind = "framework")]
    extern "C" {}

    #[link(name = "objc")]
    extern "C" {
        fn objc_getClass(name: *const c_char) -> *mut c_void;
        fn sel_registerName(name: *const c_char) -> *mut c_void;
        fn objc_msgSend();
        fn objc_autoreleasePoolPush() -> *mut c_void;
        fn objc_autoreleasePoolPop(pool: *mut c_void);
    }

    struct CfRef(*const c_void);

    impl CfRef {
        fn new(ptr: *const c_void) -> Option<Self> {
            if ptr.is_null() {
                None
            } else {
                Some(Self(ptr))
            }
        }
    }

    impl Drop for CfRef {
        fn drop(&mut self) {
            if !self.0.is_null() {
                unsafe {
                    CFRelease(self.0);
                }
            }
        }
    }

    fn cf_string(s: &str) -> Option<CfRef> {
        let ptr = unsafe {
            CFStringCreateWithBytes(
                std::ptr::null(),
                s.as_ptr(),
                s.len() as isize,
                K_CF_STRING_ENCODING_UTF8,
                0,
            )
        };
        CfRef::new(ptr)
    }

    unsafe fn cf_to_i64(val: *const c_void) -> Option<i64> {
        if val.is_null() || CFGetTypeID(val) != CFNumberGetTypeID() {
            return None;
        }
        let mut out: i64 = 0;
        if CFNumberGetValue(
            val,
            K_CF_NUMBER_SINT64_TYPE,
            (&mut out as *mut i64).cast::<c_void>(),
        ) == 0
        {
            return None;
        }
        Some(out)
    }

    unsafe fn cf_to_string(val: *const c_void) -> Option<String> {
        if val.is_null() || CFGetTypeID(val) != CFStringGetTypeID() {
            return None;
        }
        let len = CFStringGetLength(val);
        if len <= 0 {
            return Some(String::new());
        }
        let max_size = CFStringGetMaximumSizeForEncoding(len, K_CF_STRING_ENCODING_UTF8);
        if max_size < 0 {
            return None;
        }
        let buf_len = (max_size as usize).saturating_add(1);
        let mut buf = vec![0u8; buf_len];
        if CFStringGetCString(
            val,
            buf.as_mut_ptr().cast::<c_char>(),
            buf_len as isize,
            K_CF_STRING_ENCODING_UTF8,
        ) == 0
        {
            return None;
        }
        let nul = buf.iter().position(|&b| b == 0).unwrap_or(buf.len());
        Some(String::from_utf8_lossy(&buf[..nul]).into_owned())
    }

    unsafe fn dict_i64(dict: *const c_void, key: &CfRef) -> Option<i64> {
        cf_to_i64(CFDictionaryGetValue(dict, key.0))
    }

    unsafe fn dict_string(dict: *const c_void, key: &CfRef) -> Option<String> {
        cf_to_string(CFDictionaryGetValue(dict, key.0))
    }

    pub fn capture_foreground_window() -> Option<ForegroundWindow> {
        let list = CfRef::new(unsafe {
            CGWindowListCopyWindowInfo(
                K_CG_WINDOW_LIST_OPTION_ON_SCREEN_ONLY | K_CG_WINDOW_LIST_EXCLUDE_DESKTOP_ELEMENTS,
                K_CG_NULL_WINDOW_ID,
            )
        })?;
        let k_number = cf_string("kCGWindowNumber")?;
        let k_layer = cf_string("kCGWindowLayer")?;
        let k_owner_pid = cf_string("kCGWindowOwnerPID")?;
        let k_owner_name = cf_string("kCGWindowOwnerName")?;
        let k_name = cf_string("kCGWindowName")?;

        let own_pid = std::process::id();
        let count = unsafe { CFArrayGetCount(list.0) };
        let dict_type = unsafe { CFDictionaryGetTypeID() };

        for idx in 0..count {
            let dict = unsafe { CFArrayGetValueAtIndex(list.0, idx) };
            if dict.is_null() || unsafe { CFGetTypeID(dict) } != dict_type {
                continue;
            }
            let layer = unsafe { dict_i64(dict, &k_layer) }.unwrap_or(-1);
            if layer != 0 {
                continue;
            }
            let owner_pid = unsafe { dict_i64(dict, &k_owner_pid) }.unwrap_or(0);
            let Ok(pid) = u32::try_from(owner_pid) else {
                continue;
            };
            if !is_external_pid(pid, own_pid) {
                continue;
            }
            let window_id = unsafe { dict_i64(dict, &k_number) }.unwrap_or(0);
            if window_id <= 0 {
                continue;
            }
            let app = unsafe { dict_string(dict, &k_owner_name) }
                .unwrap_or_default()
                .trim()
                .to_string();
            if app.is_empty() || app == "Window Server" || app == "Dock" {
                continue;
            }
            let title = unsafe { dict_string(dict, &k_name) }
                .unwrap_or_default()
                .trim()
                .to_string();
            return Some(ForegroundWindow {
                window_id,
                app,
                title,
            });
        }
        None
    }

    pub fn restore_focus(window_id: i64) -> bool {
        let Ok(cg_wid) = u32::try_from(window_id) else {
            return false;
        };
        let Some(list) = CfRef::new(unsafe {
            CGWindowListCopyWindowInfo(K_CG_WINDOW_LIST_OPTION_INCLUDING_WINDOW, cg_wid)
        }) else {
            return false;
        };
        let Some(k_owner_pid) = cf_string("kCGWindowOwnerPID") else {
            return false;
        };
        let count = unsafe { CFArrayGetCount(list.0) };
        if count <= 0 {
            return false;
        }
        let dict = unsafe { CFArrayGetValueAtIndex(list.0, 0) };
        if dict.is_null() || unsafe { CFGetTypeID(dict) != CFDictionaryGetTypeID() } {
            return false;
        }
        let Some(owner_pid) = (unsafe { dict_i64(dict, &k_owner_pid) }) else {
            return false;
        };
        let (Ok(pid_u32), Ok(pid_i32)) = (u32::try_from(owner_pid), i32::try_from(owner_pid))
        else {
            return false;
        };
        if !is_external_pid(pid_u32, std::process::id()) {
            return false;
        }

        unsafe {
            let pool = objc_autoreleasePoolPush();
            let activated = (|| -> bool {
                let cls = objc_getClass(b"NSRunningApplication\0".as_ptr().cast::<c_char>());
                if cls.is_null() {
                    return false;
                }
                let sel_for_pid = sel_registerName(
                    b"runningApplicationWithProcessIdentifier:\0"
                        .as_ptr()
                        .cast::<c_char>(),
                );
                let sel_activate =
                    sel_registerName(b"activateWithOptions:\0".as_ptr().cast::<c_char>());
                if sel_for_pid.is_null() || sel_activate.is_null() {
                    return false;
                }
                let msg_send = objc_msgSend as unsafe extern "C" fn() as *const ();
                let send_for_pid: unsafe extern "C" fn(*mut c_void, *mut c_void, i32) -> *mut c_void =
                    std::mem::transmute::<
                        *const (),
                        unsafe extern "C" fn(*mut c_void, *mut c_void, i32) -> *mut c_void,
                    >(msg_send);
                let app = send_for_pid(cls, sel_for_pid, pid_i32);
                if app.is_null() {
                    return false;
                }
                let send_activate: unsafe extern "C" fn(*mut c_void, *mut c_void, usize) -> u8 =
                    std::mem::transmute::<
                        *const (),
                        unsafe extern "C" fn(*mut c_void, *mut c_void, usize) -> u8,
                    >(msg_send);
                // NSApplicationActivateIgnoringOtherApps = 1 << 1
                send_activate(app, sel_activate, 1usize << 1) != 0
            })();
            objc_autoreleasePoolPop(pool);
            activated
        }
    }
}

#[cfg(target_os = "linux")]
mod platform {
    use std::io::Read;
    use std::process::{Command, Output, Stdio};
    use std::thread;
    use std::time::{Duration, Instant};

    use super::{build_x11_foreground, parse_x11_active_window, ForegroundWindow};

    const X11_CMD_TIMEOUT: Duration = Duration::from_millis(400);
    const POLL_INTERVAL: Duration = Duration::from_millis(10);

    pub(super) fn run_command_with_timeout(mut cmd: Command, timeout: Duration) -> Option<Output> {
        cmd.stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        let mut child = cmd.spawn().ok()?;
        let stdout_handle = child.stdout.take().map(|mut pipe| {
            thread::spawn(move || {
                let mut buf = Vec::new();
                let _ = pipe.read_to_end(&mut buf);
                buf
            })
        });

        let deadline = Instant::now() + timeout;
        let status = loop {
            match child.try_wait() {
                Ok(Some(status)) => break Some(status),
                Ok(None) => {
                    let now = Instant::now();
                    if now >= deadline {
                        break None;
                    }
                    let remaining = deadline.saturating_duration_since(now);
                    thread::sleep(remaining.min(POLL_INTERVAL));
                }
                Err(_) => break None,
            }
        };

        let Some(status) = status else {
            let _ = child.kill();
            let _ = child.wait();
            return None;
        };

        let stdout = match stdout_handle {
            Some(handle) => handle.join().unwrap_or_default(),
            None => Vec::new(),
        };
        Some(Output {
            status,
            stdout,
            stderr: Vec::new(),
        })
    }

    fn has_x11_display() -> bool {
        let session = std::env::var("XDG_SESSION_TYPE").unwrap_or_default();
        if session.eq_ignore_ascii_case("wayland") {
            return false;
        }
        let has_wayland = std::env::var("WAYLAND_DISPLAY")
            .ok()
            .is_some_and(|v| !v.trim().is_empty());
        if has_wayland && !session.eq_ignore_ascii_case("x11") {
            return false;
        }
        std::env::var("DISPLAY")
            .ok()
            .is_some_and(|v| !v.trim().is_empty())
    }

    pub fn capture_foreground_window() -> Option<ForegroundWindow> {
        if !has_x11_display() {
            return None;
        }
        let mut active_cmd = Command::new("xprop");
        active_cmd.args(["-root", "_NET_ACTIVE_WINDOW"]);
        let active = run_command_with_timeout(active_cmd, X11_CMD_TIMEOUT)?;
        if !active.status.success() {
            return None;
        }
        let window_id = parse_x11_active_window(&String::from_utf8_lossy(&active.stdout))?;
        let hex_id = format!("0x{window_id:x}");
        let mut props_cmd = Command::new("xprop");
        props_cmd.args([
            "-id",
            &hex_id,
            "_NET_WM_PID",
            "_NET_WM_NAME",
            "WM_NAME",
            "WM_CLASS",
        ]);
        let props = run_command_with_timeout(props_cmd, X11_CMD_TIMEOUT)?;
        if !props.status.success() {
            return None;
        }
        build_x11_foreground(
            window_id,
            &String::from_utf8_lossy(&props.stdout),
            std::process::id(),
        )
    }

    pub fn restore_focus(window_id: i64) -> bool {
        let Ok(xid) = u32::try_from(window_id) else {
            return false;
        };
        if xid == 0 || !has_x11_display() {
            return false;
        }
        let dec_id = xid.to_string();
        let mut xdotool_cmd = Command::new("xdotool");
        xdotool_cmd.args(["windowactivate", &dec_id]);
        if let Some(output) = run_command_with_timeout(xdotool_cmd, X11_CMD_TIMEOUT) {
            if output.status.success() {
                return true;
            }
        }
        let hex_id = format!("0x{xid:x}");
        let mut wmctrl_cmd = Command::new("wmctrl");
        wmctrl_cmd.args(["-i", "-a", &hex_id]);
        if let Some(output) = run_command_with_timeout(wmctrl_cmd, X11_CMD_TIMEOUT) {
            if output.status.success() {
                return true;
            }
        }
        false
    }
}

#[cfg(not(any(target_os = "windows", target_os = "macos", target_os = "linux")))]
mod platform {
    use super::ForegroundWindow;

    pub fn capture_foreground_window() -> Option<ForegroundWindow> {
        None
    }

    pub fn restore_focus(_window_id: i64) -> bool {
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn serializes_and_deserializes_foreground_window() {
        let win = ForegroundWindow {
            window_id: 123_456,
            app: "chrome.exe".into(),
            title: "GitHub — Pull Request #366".into(),
        };
        let value = serde_json::to_value(&win).expect("serialize ForegroundWindow");
        assert_eq!(
            value,
            serde_json::json!({
                "window_id": 123_456,
                "app": "chrome.exe",
                "title": "GitHub — Pull Request #366",
            })
        );
        let decoded: ForegroundWindow =
            serde_json::from_value(value).expect("deserialize ForegroundWindow");
        assert_eq!(decoded, win);
    }

    #[test]
    fn excludes_zero_and_own_pid() {
        assert!(!is_external_pid(0, 4242));
        assert!(!is_external_pid(4242, 4242));
        assert!(is_external_pid(9001, 4242));
    }

    #[test]
    fn extracts_exe_basename_across_separators() {
        assert_eq!(
            exe_basename_from_path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
            "chrome.exe"
        );
        assert_eq!(exe_basename_from_path("/usr/bin/firefox"), "firefox");
        assert_eq!(exe_basename_from_path("notepad.exe"), "notepad.exe");
        assert_eq!(exe_basename_from_path("   "), "");
    }

    #[test]
    fn parses_x11_active_window_outputs() {
        assert_eq!(
            parse_x11_active_window("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x3a00007\n"),
            Some(0x3a0_0007)
        );
        assert_eq!(
            parse_x11_active_window("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x2c00003, 0x0\n"),
            Some(0x2c0_0003)
        );
        assert_eq!(
            parse_x11_active_window("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x0\n"),
            None
        );
        assert_eq!(
            parse_x11_active_window("_NET_ACTIVE_WINDOW:  not found.\n"),
            None
        );
        assert_eq!(
            parse_x11_active_window("_NET_ACTIVE_WINDOW:  no such atom on any window.\n"),
            None
        );
        assert_eq!(parse_x11_active_window(""), None);
    }

    #[test]
    fn parses_x11_window_props_and_prefers_utf8_name_and_wm_class() {
        let stdout = r#"
_NET_WM_PID(CARDINAL) = 54321
_NET_WM_NAME(UTF8_STRING) = "Docs — \"Export\" \\ CSV"
WM_NAME(STRING) = "Fallback Title"
WM_CLASS(STRING) = "google-chrome", "Google-chrome"
"#;
        let props = parse_x11_window_props(stdout);
        assert_eq!(props.pid, Some(54321));
        assert_eq!(
            props.net_wm_name.as_deref(),
            Some("Docs — \"Export\" \\ CSV")
        );
        assert_eq!(props.wm_name.as_deref(), Some("Fallback Title"));
        assert_eq!(props.wm_class.as_deref(), Some("Google-chrome"));

        let fallback = r#"
_NET_WM_PID:  not found.
_NET_WM_NAME:  not found.
WM_NAME(STRING) = "Legacy App"
WM_CLASS(STRING) = "xterm", ""
"#;
        let parsed_fallback = parse_x11_window_props(fallback);
        assert_eq!(parsed_fallback.pid, None);
        assert_eq!(parsed_fallback.net_wm_name, None);
        assert_eq!(parsed_fallback.wm_name.as_deref(), Some("Legacy App"));
        assert_eq!(parsed_fallback.wm_class.as_deref(), Some("xterm"));
    }

    #[test]
    fn build_x11_foreground_excludes_own_pid_and_own_app() {
        let props = r#"
_NET_WM_PID(CARDINAL) = 4242
_NET_WM_NAME(UTF8_STRING) = "GitHub — Pull Request #366"
WM_CLASS(STRING) = "google-chrome", "Google-chrome"
"#;
        // Own PID excluded.
        assert_eq!(build_x11_foreground(0x1234, props, 4242), None);
        // External PID succeeds.
        assert_eq!(
            build_x11_foreground(0x1234, props, 9999),
            Some(ForegroundWindow {
                window_id: 0x1234,
                app: "Google-chrome".into(),
                title: "GitHub — Pull Request #366".into(),
            })
        );
        // Non-positive window id rejected.
        assert_eq!(build_x11_foreground(0, props, 9999), None);

        // Missing PID but Cognitrix WM_CLASS still excluded.
        let own_props = r#"
_NET_WM_NAME(UTF8_STRING) = "Quick ask"
WM_CLASS(STRING) = "cognitrix-desktop", "Cognitrix-desktop"
"#;
        assert_eq!(build_x11_foreground(0x5678, own_props, 9999), None);
    }

    #[test]
    fn restore_focus_rejects_non_positive_ids() {
        assert!(!restore_focus(0));
        assert!(!restore_focus(-42));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn restore_focus_rejects_out_of_range_xid() {
        assert!(!restore_focus(i64::from(u32::MAX) + 1));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn run_command_with_timeout_captures_output_and_bounds_slow_process() {
        use std::process::Command;
        use std::time::{Duration, Instant};

        let mut fast = Command::new("sh");
        fast.args(["-c", "printf hello"]);
        let out = platform::run_command_with_timeout(fast, Duration::from_millis(400))
            .expect("fast command completes");
        assert!(out.status.success());
        assert_eq!(out.stdout, b"hello");

        let mut slow = Command::new("sleep");
        slow.arg("5");
        let started = Instant::now();
        let timed_out = platform::run_command_with_timeout(slow, Duration::from_millis(80));
        assert!(timed_out.is_none());
        assert!(started.elapsed() < Duration::from_secs(2));

        let missing = Command::new("cognitrix-nonexistent-x11-helper-binary");
        assert!(platform::run_command_with_timeout(missing, Duration::from_millis(100)).is_none());
    }
}

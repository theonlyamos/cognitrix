// Declaring the app's own commands turns them into permissions
// (allow-<command>), which capabilities/ grants to the app's windows.
// Without this, Tauri refuses every one of them when called from the
// engine's pages on http://127.0.0.1, a remote origin to Tauri: the
// settings page, notifications, Restart engine and the rest failed silently.
const COMMANDS: &[&str] = &[
    "engine_status",
    "restart_engine",
    "open_folder",
    "open_external",
    "get_desktop_settings",
    "set_desktop_settings",
    "pick_working_folder",
    "pick_folder",
    "desktop_notify",
    "show_main_window",
    "open_app_window",
    "open_thread_window",
    "install_app",
    "uninstall_app",
    "list_installed_apps",
    "set_app_tray_allowed",
    "set_app_tray",
    "app_notify",
    "hide_quick_ask",
    "hide_quick_ask_and_focus",
    "take_quick_ask_open",
    "set_quick_ask_mode",
    "fit_quick_ask",
    "overlay_stop",
    "overlay_cancel_countdown",
    "terminal_token",
    "get_saved_session",
    "save_session",
    "clear_session",
    "test_notification",
    "check_for_update",
    "install_update",
    "update_progress",
    "update_status",
    "dismiss_update_error",
    "take_pending_link",
];

fn main() {
    tauri_build::try_build(
        tauri_build::Attributes::new()
            .app_manifest(tauri_build::AppManifest::new().commands(COMMANDS)),
    )
    .expect("failed to run tauri-build");
}

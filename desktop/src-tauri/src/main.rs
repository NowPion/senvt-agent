#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod connection;
mod monitor;

use connection::{CONSOLE, LAUNCHER};
use monitor::{Monitor, Status};
use std::{sync::mpsc::{self, Receiver, RecvTimeoutError, SyncSender}, time::Duration};
use tauri::{
    menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    webview::NewWindowResponse,
    AppHandle, Manager, WebviewUrl, WebviewWindowBuilder, WindowEvent,
};
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_window_state::StateFlags;

fn show(app: &AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.show();
        let _ = window.unminimize();
        let _ = window.set_focus();
    }
}

fn notify(app: &AppHandle, message: &str) {
    let _ = app.notification().builder().title("senvt-agent").body(message).show();
}

fn tray(app: &AppHandle, retry: SyncSender<()>) -> tauri::Result<()> {
    let open = MenuItem::with_id(app, "open", "打开工作台", true, None::<&str>)?;
    let reconnect = MenuItem::with_id(app, "retry", "重新连接并刷新", true, None::<&str>)?;
    let enabled = app.autolaunch().is_enabled();
    let autostart = CheckMenuItem::with_id(app, "autostart", "开机自启", enabled.is_ok(), enabled.unwrap_or(false), None::<&str>)?;
    let separator = PredefinedMenuItem::separator(app)?;
    let exit = MenuItem::with_id(app, "exit", "退出桌面端", true, None::<&str>)?;
    let menu = Menu::with_items(app, &[&open, &reconnect, &autostart, &separator, &exit])?;
    TrayIconBuilder::with_id("console")
        .icon(app.default_window_icon().expect("missing application icon").clone())
        .tooltip("senvt-agent · 正在连接")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|icon, event| {
            if let TrayIconEvent::Click { button: MouseButton::Left, button_state: MouseButtonState::Up, .. } = event {
                show(icon.app_handle());
            }
        })
        .on_menu_event(move |app, event| match event.id().as_ref() {
            "open" => show(app),
            "retry" => {
                show(app);
                let _ = retry.try_send(());
            }
            "autostart" => {
                let manager = app.autolaunch();
                let Ok(checked) = autostart.is_checked() else { return };
                let result = if checked { manager.enable() } else { manager.disable() };
                if result.is_err() {
                    let _ = autostart.set_checked(manager.is_enabled().unwrap_or(!checked));
                    notify(app, "无法修改开机自启，请检查 Windows 启动应用设置。");
                }
            }
            "exit" => app.exit(0),
            _ => {}
        })
        .build(app)?;
    Ok(())
}

fn watch_backend(app: AppHandle, requests: Receiver<()>) {
    let client = connection::client();
    let mut monitor = Monitor::default();
    let mut retry = false;
    loop {
        let status = connection::probe(&client, CONSOLE);
        let changed = status != monitor.status;
        let (open, announce) = monitor.update(status, retry);
        let Some(window) = app.get_webview_window("main") else { break };
        let (label, fragment) = match status {
            Status::Offline => ("后端连接中断", "offline"),
            Status::Unready => ("后端尚未就绪", "unready"),
            Status::MissingUi => ("工作台页面不可用", "missing"),
            Status::Ready => ("系统就绪", ""),
            Status::Checking => unreachable!(),
        };
        if changed || retry {
            if let Some(tray) = app.tray_by_id("console") {
                let _ = tray.set_tooltip(Some(format!("senvt-agent · {label}")));
            }
        }
        if open {
            if window.navigate(CONSOLE.parse().unwrap()).is_err() {
                monitor.opened = false;
            }
        } else if !monitor.opened && (changed || retry) {
            let _ = window.navigate(format!("{LAUNCHER}/#{fragment}").parse().unwrap());
        }
        if announce || (retry && monitor.opened && status != Status::Ready) {
            notify(&app, label);
        }
        if status == Status::Ready {
            if let Some(active) = connection::active_alerts(&client) {
                let count = monitor.count_new(active);
                if count > 0 {
                    notify(&app, &format!("新增 {count} 条未静默告警，请打开告警中心查看。"));
                }
            }
        }
        let seconds = if status == Status::Ready { 30 } else { 10 };
        retry = match requests.recv_timeout(Duration::from_secs(seconds)) {
            Ok(()) => true,
            Err(RecvTimeoutError::Timeout) => false,
            Err(RecvTimeoutError::Disconnected) => break,
        };
    }
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app)))
        .plugin(tauri_plugin_autostart::Builder::new().build())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_window_state::Builder::default()
            .with_state_flags(StateFlags::SIZE | StateFlags::POSITION | StateFlags::MAXIMIZED)
            .build())
        .setup(|app| {
            let (retry, requests) = mpsc::sync_channel(1);
            tray(app.handle(), retry.clone())?;
            WebviewWindowBuilder::new(app, "main", WebviewUrl::App("index.html".into()))
                .title("senvt-agent · 连接工作台")
                .inner_size(1280.0, 800.0)
                .min_inner_size(800.0, 540.0)
                .center()
                .disable_drag_drop_handler()
                .on_navigation(move |url| {
                    if !connection::allowed(url) { return false; }
                    if url.host_str() == Some("tauri.localhost") && url.path() == "/retry" {
                        let _ = retry.try_send(());
                        return false;
                    }
                    true
                })
                .on_new_window(|_, _| NewWindowResponse::Deny)
                .on_document_title_changed(|window, title| {
                    if title.contains("senvt-agent") { let _ = window.set_title(&title); }
                })
                .build()?;
            let handle = app.handle().clone();
            std::thread::spawn(move || watch_backend(handle, requests));
            Ok(())
        })
        .on_window_event(|window, event| match event {
            WindowEvent::CloseRequested { api, .. } => {
                if window.hide().is_ok() { api.prevent_close(); }
            }
            WindowEvent::Resized(_) if window.is_minimized().unwrap_or(false) => {
                let _ = window.hide();
            }
            _ => {}
        })
        .run(tauri::generate_context!())
        .expect("无法启动 senvt-agent 桌面端");
}

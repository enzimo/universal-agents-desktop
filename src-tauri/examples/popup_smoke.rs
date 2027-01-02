//! Native desktop integration check: cargo run -p universal-agents-desktop --example popup_smoke
//! Uses only temporary loopback servers; never starts Docker or reads desktop settings.
//! External links go to a recording hook instead of the system browser.
use std::{
    io::{Read, Write},
    net::TcpListener,
    sync::{
        OnceLock,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};
use tauri::{Manager, Url};
use universal_agents_desktop_lib::download_probe::{
    ProbeDownloadTargets, ProbeSaveDecision, ProbeSession,
};

/// Result bits: same-origin `_blank` link, deferred `about:blank` window,
/// broker form in its own app window, external link sent to the browser.
const SAME_ORIGIN: usize = 1;
const DEFERRED: usize = 2;
const BROKER: usize = 4;
const EXTERNAL: usize = 8;
const HTTP_DOWNLOAD: usize = 16;
const BLOB_DOWNLOAD: usize = 32;
const CANCEL_DOWNLOAD: usize = 64;
const ALL: usize =
    SAME_ORIGIN | DEFERRED | BROKER | EXTERNAL | HTTP_DOWNLOAD | BLOB_DOWNLOAD | CANCEL_DOWNLOAD;
static DOWNLOAD_TARGETS: OnceLock<ProbeDownloadTargets> = OnceLock::new();

fn save_download(name: &str) -> Option<std::path::PathBuf> {
    println!("Popup event: save requested for {name}");
    match DOWNLOAD_TARGETS.get().unwrap().resolve_destination(name) {
        ProbeSaveDecision::Cancel => {
            PASSED.fetch_or(CANCEL_DOWNLOAD, Ordering::SeqCst);
            None
        }
        ProbeSaveDecision::Save(path) => Some(path),
        ProbeSaveDecision::Unexpected(unexpected) => {
            eprintln!("FAIL: unexpected download filename: {unexpected}");
            None
        }
    }
}

/// The three links that load inside the app; the external one must not leave
/// an empty window behind.
const EXPECTED_PAGES: usize = 3;
const EXTERNAL_URL: &str = "https://example.invalid/external";

static PASSED: AtomicUsize = AtomicUsize::new(0);

/// Point WebView2's default download folder at an isolated empty per-run
/// directory so pre-existing files in the Windows account's `Downloads` folder
/// never cause Chromium to rename downloads before `DownloadStarting` runs.
#[cfg(windows)]
fn configure_download_dir(window: &tauri::WebviewWindow, dir: &std::path::Path) {
    let normalized = dir.to_string_lossy();
    let normalized = normalized
        .strip_prefix(r"\\?\")
        .unwrap_or(&normalized)
        .to_owned();
    window
        .with_webview(move |view| unsafe {
            use webview2_com::Microsoft::Web::WebView2::Win32::ICoreWebView2_13;
            use windows::core::{HSTRING, Interface};
            let core = view
                .controller()
                .CoreWebView2()
                .expect("probe CoreWebView2");
            let profile = core
                .cast::<ICoreWebView2_13>()
                .expect("probe CoreWebView2_13")
                .Profile()
                .expect("probe CoreWebView2Profile");
            profile
                .SetDefaultDownloadFolderPath(&HSTRING::from(normalized.as_str()))
                .expect("set isolated probe default download folder");
        })
        .expect("configure isolated probe download folder");
}

/// WebView2 limits successive automatic downloads without a user gesture.
/// Send mouse input to each visible button, as a person does in setup. Merely
/// setting Runtime.evaluate's userGesture flag does not reset that limit.
/// This stays in the probe; the shipping app retains the browser's policy.
#[cfg(windows)]
fn click_download(window: &tauri::WebviewWindow, kind: &str) {
    let parameters = serde_json::json!({
        "expression": format!("(() => {{ const r = document.getElementById({}).getBoundingClientRect(); return {{x: r.x + r.width / 2, y: r.y + r.height / 2}}; }})()", serde_json::to_string(&format!("probe-{kind}")).unwrap()),
        "returnByValue": true,
    }).to_string();
    window
        .with_webview(move |view| unsafe {
            use windows::core::HSTRING;
            let core = view.controller().CoreWebView2().unwrap();
            let click_core = core.clone();
            let positioned = webview2_com::CallDevToolsProtocolMethodCompletedHandler::create(
                Box::new(move |status, result| {
                    status?;
                    let result: serde_json::Value =
                        serde_json::from_str(&result).expect("probe button bounds result");
                    let point = &result["result"]["value"];
                    let x = point["x"].as_f64().expect("probe button x");
                    let y = point["y"].as_f64().expect("probe button y");
                    let event = |kind| {
                        serde_json::json!({"type":kind,"x":x,"y":y,"button":"left","clickCount":1})
                            .to_string()
                    };
                    let release_core = click_core.clone();
                    let release = event("mouseReleased");
                    let pressed = webview2_com::CallDevToolsProtocolMethodCompletedHandler::create(
                        Box::new(move |status, _| {
                            status?;
                            release_core.CallDevToolsProtocolMethod(
                                &HSTRING::from("Input.dispatchMouseEvent"),
                                &HSTRING::from(release),
                                None,
                            )?;
                            Ok(())
                        }),
                    );
                    click_core.CallDevToolsProtocolMethod(
                        &HSTRING::from("Input.dispatchMouseEvent"),
                        &HSTRING::from(event("mousePressed")),
                        &pressed,
                    )?;
                    Ok(())
                }),
            );
            core.CallDevToolsProtocolMethod(
                &HSTRING::from("Runtime.evaluate"),
                &HSTRING::from(parameters),
                &positioned,
            )
            .expect("locate the probe download button");
        })
        .expect("access the probe webview");
}

#[tauri::command]
fn runtime_status() -> String {
    "UNEXPECTED PRIVILEGE".into()
}

fn record_external(url: &Url) {
    if url.as_str() == EXTERNAL_URL {
        println!("Popup event: external link sent to the browser hook");
        PASSED.fetch_or(EXTERNAL, Ordering::SeqCst);
    } else {
        eprintln!("Popup check failed: unexpected external URL {url}");
    }
}

/// Answer each request on `listener` with the body `respond` returns for its path.
fn serve(
    listener: TcpListener,
    download_filename: Option<String>,
    respond: impl Fn(&str) -> String + Send + 'static,
) {
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut bytes = [0; 8192];
            let size = stream.read(&mut bytes).unwrap();
            let request = String::from_utf8_lossy(&bytes[..size]);
            let path = request.split_whitespace().nth(1).unwrap_or("/");
            let body = respond(path);
            let content_type = match (path, &download_filename) {
                ("/download", Some(filename)) => {
                    format!(
                        "application/octet-stream\r\nContent-Disposition: attachment; filename={filename}"
                    )
                }
                _ => "text/html".to_owned(),
            };
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = stream.write_all(response.as_bytes());
        }
    });
}

fn exit_with_failsafe(handle: &tauri::AppHandle, code: i32) {
    handle.exit(code);
    // If the native event loop fails to unwind promptly, exit after a short
    // grace period so CI never hangs waiting for a stuck window.
    std::thread::sleep(Duration::from_secs(5));
    std::process::exit(code);
}

fn main() {
    let session = ProbeSession::new().expect("create isolated popup probe directory");
    let targets = session.targets();
    DOWNLOAD_TARGETS.set(targets.clone()).unwrap();
    universal_agents_desktop_lib::webview::use_data_directory(
        session.webview_data_dir().to_path_buf(),
    );
    universal_agents_desktop_lib::webview::use_save_destination(save_download);

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let broker = TcpListener::bind("127.0.0.1:0").unwrap();
    let broker_port = broker.local_addr().unwrap().port();

    // UA's secure broker serves credential forms on its own port. The form
    // reports back to the Web UI server, since the two origins differ.
    serve(broker, None, move |_path| {
        format!(
            r#"<h1>Credential form</h1><script>
            (async () => {{
              let denied = false;
              try {{ await window.__TAURI_INTERNALS__.invoke('runtime_status'); }}
              catch (e) {{ denied = /not allowed|denied|permissions/i.test(String(e)); }}
              new Image().src = 'http://127.0.0.1:{port}/broker-result?denied=' + denied;
            }})();
            </script>"#
        )
    });

    let http_filename = targets.http_filename().to_owned();
    let blob_filename = targets.blob_filename().to_owned();
    let cancel_filename = targets.cancel_filename().to_owned();
    serve(listener, Some(http_filename.clone()), move |path| {
        if path == "/download" {
            "fixture: config\n".into()
        } else if path.starts_with("/event") {
            println!("Popup event: {path}");
            "ok".into()
        } else if path.starts_with("/broker-result") {
            if path.contains("denied=true") {
                println!("Popup event: broker form opened in an app window");
                PASSED.fetch_or(BROKER, Ordering::SeqCst);
            } else {
                eprintln!("Popup check failed: {path}");
            }
            "ok".into()
        } else if path.starts_with("/result") {
            if path.contains("cookie=true") && path.contains("denied=true") {
                PASSED.fetch_or(
                    if path.contains("deferred") {
                        DEFERRED
                    } else {
                        SAME_ORIGIN
                    },
                    Ordering::SeqCst,
                );
            } else {
                eprintln!("Popup check failed: {path}");
            }
            "ok".into()
        } else if path.starts_with("/child") {
            r#"<script>
            (async () => {
              let denied = false;
              try { await window.__TAURI_INTERNALS__.invoke('runtime_status'); }
              catch (e) { denied = /not allowed|denied|permissions/i.test(String(e)); }
              fetch('/result?cookie=' + document.cookie.includes('ua_smoke=shared') + '&denied=' + denied + '&kind=' + encodeURIComponent(location.search));
            })();
            </script>"#
                .into()
        } else {
            format!(
                r#"<h1>Native popup smoke test</h1>
            <button id="probe-http" onclick="window.uaSmokeDownload('http')">HTTP download</button>
            <button id="probe-blob" onclick="window.uaSmokeDownload('blob')">Blob download</button>
            <button id="probe-cancel" onclick="window.uaSmokeDownload('cancel')">Cancel download</button>
            <script>
            document.cookie = 'ua_smoke=shared; path=/';
            function clickBlank(href) {{
              let link = document.createElement('a');
              link.href = href; link.target = '_blank'; link.rel = 'noopener noreferrer';
              document.body.append(link); link.click();
            }}
            setTimeout(() => {{
              clickBlank('/child');
              setTimeout(() => {{
                fetch('/event?phase=deferred-timer-fired');
                let child = window.open('about:blank', '_blank');
                fetch('/event?phase=deferred-open&child=' + Boolean(child));
                if (child) setTimeout(() => {{
                  fetch('/event?phase=deferred-navigate');
                  child.location='/child?deferred';
                }}, 100);
              }}, 2500);
              setTimeout(() => clickBlank('http://127.0.0.1:{broker_port}/credential-collection/smoke'), 4000);
              setTimeout(() => clickBlank('{EXTERNAL_URL}'), 5500);
              function download(href, name) {{
                const link = document.createElement('a');
                link.href = href; link.download = name;
                document.body.append(link); link.click(); link.remove();
              }}
              window.uaSmokeDownload = (kind) => {{
                fetch('/event?download=' + kind);
                if (kind === 'http') download('/download', '{http_filename}');
                if (kind === 'blob') download(URL.createObjectURL(new Blob(['FIXTURE=only\n'], {{type: 'text/plain'}})), '{blob_filename}');
                if (kind === 'cancel') download(URL.createObjectURL(new Blob(['cancel me'], {{type: 'text/plain'}})), '{cancel_filename}');
              }};
              if (!{native_gestures}) {{
                setTimeout(() => window.uaSmokeDownload('http'), 7000);
                setTimeout(() => window.uaSmokeDownload('blob'), 9000);
                setTimeout(() => window.uaSmokeDownload('cancel'), 11000);
              }}
            }}, 800);
            </script>"#,
                native_gestures = cfg!(windows),
            )
        }
    });

    universal_agents_desktop_lib::webview::use_external_opener(record_external);
    let mut context = tauri::generate_context!();
    context.config_mut().identifier = "com.universalagents.desktop.popup-smoke".into();
    context.config_mut().app.windows.clear();

    #[cfg(windows)]
    let webview_downloads_dir = session.webview_downloads_dir().to_path_buf();

    let app = tauri::Builder::default()
        .plugin(
            tauri_plugin_log::Builder::new()
                .level(log::LevelFilter::Debug)
                .targets([tauri_plugin_log::Target::new(
                    tauri_plugin_log::TargetKind::Stdout,
                )
                .filter(|metadata| metadata.target().starts_with("universal_agents_desktop"))])
                .build(),
        )
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![runtime_status])
        .setup(move |app| {
            let window = universal_agents_desktop_lib::webview::build_runtime_window(
                app.handle(),
                "webchat-smoke",
                format!("http://127.0.0.1:{port}/").parse().unwrap(),
                broker_port,
            )
            .unwrap();
            #[cfg(windows)]
            configure_download_dir(&window, &webview_downloads_dir);
            #[cfg(not(windows))]
            let _ = window;

            let handle = app.handle().clone();
            std::thread::spawn(move || {
                for tick in 0..450 {
                    #[cfg(windows)]
                    if let Some(kind) = match tick {
                        80 => Some("http"),
                        100 => Some("blob"),
                        120 => Some("cancel"),
                        _ => None,
                    } {
                        let window = handle.get_webview_window("webchat-smoke").unwrap();
                        click_download(&window, kind);
                    }
                    #[cfg(not(windows))]
                    let _ = tick;
                    for (path, expected, bit) in [
                        (targets.http_saved_path(), "fixture: config\n", HTTP_DOWNLOAD),
                        (targets.blob_saved_path(), "FIXTURE=only\n", BLOB_DOWNLOAD),
                    ] {
                        if std::fs::read_to_string(path).ok().as_deref() == Some(expected) {
                            PASSED.fetch_or(bit, Ordering::SeqCst);
                        }
                    }
                    if PASSED.load(Ordering::SeqCst) == ALL {
                        // Give the empty window from the external link time to close.
                        std::thread::sleep(Duration::from_millis(1500));
                        let pages = handle
                            .webview_windows()
                            .keys()
                            .filter(|label| label.starts_with("ua-page-"))
                            .count();
                        if pages != EXPECTED_PAGES {
                            eprintln!(
                                "FAIL: {pages} UA page windows are open (expected {EXPECTED_PAGES}); an external link left an empty window"
                            );
                            exit_with_failsafe(&handle, 1);
                            return;
                        }
                        println!(
                            "PASS: popups share cookies and deny desktop commands; broker and external links follow policy; HTTP and blob downloads save exact contents and cancellation is handled"
                        );
                        exit_with_failsafe(&handle, 0);
                        return;
                    }
                    std::thread::sleep(Duration::from_millis(100));
                }
                eprintln!(
                    "FAIL: popup check bitmask {} (expected {ALL})",
                    PASSED.load(Ordering::SeqCst)
                );
                exit_with_failsafe(&handle, 1);
            });
            Ok(())
        })
        .build(context)
        .expect("native popup smoke app");

    let exit_code = app.run_return(|_, _| {});
    if let Err(error) = session.cleanup() {
        eprintln!("WARN: popup probe temporary directory cleanup failed: {error}");
    }
    if exit_code != 0 {
        std::process::exit(exit_code);
    }
}

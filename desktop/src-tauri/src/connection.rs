use crate::monitor::Status;
use std::collections::HashSet;
use tauri::Url;

pub const CONSOLE: &str = "http://127.0.0.1:8000";
pub const LAUNCHER: &str = "http://tauri.localhost";

pub fn allowed(url: &Url) -> bool {
    url.scheme() == "http" && url.username().is_empty() && url.password().is_none()
        && matches!(url.origin().ascii_serialization().as_str(), CONSOLE | LAUNCHER)
}

fn parse_alerts(bytes: &[u8]) -> Option<HashSet<String>> {
    let body: serde_json::Value = serde_json::from_slice(bytes).ok()?;
    body.get("active")?.as_array()?.iter()
        .filter(|item| item["muted_until"].is_null())
        .map(|item| item["id"].as_str().map(str::to_owned))
        .collect()
}

pub fn client() -> ureq::Agent {
    ureq::Agent::config_builder()
        .proxy(None)
        .max_redirects(0)
        .http_status_as_error(false)
        .timeout_global(Some(std::time::Duration::from_secs(5)))
        .build().into()
}

pub fn probe(agent: &ureq::Agent, origin: &str) -> Status {
    let Ok(mut health) = agent.get(format!("{origin}/readyz")).call() else {
        return Status::Offline;
    };
    let ready = health.status() == 200 && health.body_mut().with_config().limit(65536).read_to_vec().ok()
        .and_then(|bytes| serde_json::from_slice::<serde_json::Value>(&bytes).ok())
        .is_some_and(|body| body["status"] == "ready");
    if !ready { return Status::Unready; }
    let Ok(index) = agent.get(format!("{origin}/")).call() else { return Status::Offline; };
    if index.status() == 200 && index.headers().get("X-Senvt-Console").is_some_and(|h| h == "1") {
        Status::Ready
    } else {
        Status::MissingUi
    }
}

pub fn active_alerts(agent: &ureq::Agent) -> Option<HashSet<String>> {
    let mut response = agent.get(format!("{CONSOLE}/api/v1/alerts")).call().ok()?;
    if response.status() != 200 { return None; }
    let bytes = response.body_mut().with_config().limit(2 * 1024 * 1024).read_to_vec().ok()?;
    parse_alerts(&bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn navigation_allows_only_the_console_and_the_launcher() {
        for path in ["http://127.0.0.1:8000/workbench?mode=copilot", "http://tauri.localhost/#offline"] {
            assert!(allowed(&Url::parse(path).unwrap()));
        }
        for path in ["http://127.0.0.1:8001/", "https://example.org", "http://tauri.localhost.evil.test/",
                     "http://user@127.0.0.1:8000/", "http://127.0.0.1:8000@example.org/", "file:///C:/test"] {
            assert!(!allowed(&Url::parse(path).unwrap()), "{path}");
        }
    }

    #[test]
    fn alerts_ignore_muted_and_resolved_and_reject_bad_snapshots() {
        let data = br#"{"active":[{"id":"one","muted_until":null},{"id":"two","muted_until":"later"}],"resolved":[{"id":"past"}]}"#;
        assert_eq!(parse_alerts(data), Some(HashSet::from(["one".into()])));
        assert_eq!(parse_alerts(br#"{"active":[{}]}"#), None);
        assert_eq!(parse_alerts(b"{}"), None);
    }

    #[test]
    fn readiness_requires_a_real_console_and_never_follows_redirects() {
        use std::{io::{Read, Write}, net::TcpListener};
        for (health, index, expected) in [
            ("200 OK", "200 OK\r\nX-Senvt-Console: 1", Status::Ready),
            ("200 OK", "200 OK", Status::MissingUi),
            ("200 OK", "302 Found\r\nLocation: /wrong\r\nX-Senvt-Console: 1", Status::MissingUi),
            ("503 Service Unavailable", "", Status::Unready),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let origin = format!("http://{}", listener.local_addr().unwrap());
            let server = std::thread::spawn(move || {
                for (path, status) in [("/readyz", health), ("/", index)] {
                    if status.is_empty() { break; }
                    let (mut client, _) = listener.accept().unwrap();
                    let mut request = [0; 1024];
                    let n = client.read(&mut request).unwrap();
                    assert!(request[..n].starts_with(format!("GET {path} HTTP/").as_bytes()));
                    let body = r#"{"status":"ready"}"#;
                    write!(client,"HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{body}", body.len()).unwrap();
                }
            });
            assert_eq!(probe(&client(), &origin), expected);
            server.join().unwrap();
        }
    }
}

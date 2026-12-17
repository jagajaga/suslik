// SPDX-License-Identifier: AGPL-3.0-only
//! federation's entry point (docs/CIRCLES.md §4, §13). Settings, from its environment:
//!
//!   FEDERATION_ENDPOINT        https://<FEDERATION_PUBLIC_NAME>/federation/v1 (per instance, never in the repository)
//!   FED_PUBLIC_LISTEN          the public listener on desk-public (public-edge terminates TLS)      [0.0.0.0:8460]
//!   FED_LOCAL_LISTEN           the local interface on desk, for desk-core's bearer only             [0.0.0.0:8461]
//!   FED_LOCAL_BEARER_FILE      desk-core's bearer                    [/keys/federation-local/bearer]
//!   FED_SIGNER_SOCKET          fed-signer's socket                   [/run/fed-signer/signer.sock]
//!   CIRCLES_DIR                the chains, read-only but for marks/federation                       [/circles]
//!   MLS_DURABLE_DIR, MLS_SECRETS_DIR, FED_TIP_PATH                    [/mls-durable, /mls-secrets, /fed-tip/tip.json]
//!   FED_MARKS_DIR              its marks of the chains, never backed up                 [CIRCLES_DIR/marks/federation]
//!   DESK_EGRESS_URL, DESK_EGRESS_TOKEN_FILE   the only way out        [http://desk-egress:3128, /keys/desk-egress-federation/bearer]
//!   FED_SLOT_S, FED_SLOT_MIN_S, FED_HELD_MS, FED_ASK_TTL_S            timing (defaults from §7.1–§7.3)
//!   FED_EXTRA_CA_FILE          an extra root certificate (the two-stack CI test only; the stack never sets it)
//!
//!   federation --check         healthcheck: the local listener answers

use federation::{api, service, signer_client, store, transport};
use std::sync::Arc;
use std::time::Duration;

fn env(k: &str, d: &str) -> String {
    std::env::var(k).unwrap_or_else(|_| d.to_owned())
}

fn num(k: &str, d: u64) -> u64 {
    std::env::var(k).ok().and_then(|v| v.parse().ok()).unwrap_or(d)
}

fn die(msg: impl std::fmt::Display) -> ! {
    eprintln!("federation: {msg}");
    std::process::exit(1)
}

fn read_secret(path: &str) -> Vec<u8> {
    std::fs::read_to_string(path).map(|s| s.trim().as_bytes().to_vec()).unwrap_or_else(|e| die(format!("{path}: {e}")))
}

#[tokio::main]
async fn main() {
    if std::env::args().nth(1).as_deref() == Some("--check") {
        let addr = env("FED_LOCAL_LISTEN", "0.0.0.0:8461").replace("0.0.0.0", "127.0.0.1");
        let ok = tokio::time::timeout(Duration::from_secs(3), async {
            let mut s = tokio::net::TcpStream::connect(&addr).await.ok()?;
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            s.write_all(b"GET /healthz HTTP/1.0\r\n\r\n").await.ok()?;
            let mut buf = vec![0u8; 64];
            let n = s.read(&mut buf).await.ok()?;
            Some(buf[..n].starts_with(b"HTTP/1.0 200") || buf[..n].starts_with(b"HTTP/1.1 200"))
        })
        .await;
        std::process::exit(if matches!(ok, Ok(Some(true))) { 0 } else { 1 });
    }
    tracing_subscriber::fmt().with_env_filter(env("RUST_LOG", "info")).with_target(false).init();

    let endpoint = std::env::var("FEDERATION_ENDPOINT").unwrap_or_else(|_| die("FEDERATION_ENDPOINT is not set"));
    if !suslik_fedproto::identity::valid_endpoint(&endpoint) {
        die("FEDERATION_ENDPOINT is not https://…/federation/v1");
    }
    let mut cfg = service::Config::new(&endpoint, env("CIRCLES_DIR", "/circles").into(), env("FED_TIP_PATH", "/fed-tip/tip.json").into());
    cfg.marks_dir = std::env::var("FED_MARKS_DIR").ok().map(Into::into);
    cfg.slot_s = num("FED_SLOT_S", cfg.slot_s);
    cfg.slot_min_s = num("FED_SLOT_MIN_S", cfg.slot_min_s);
    cfg.ask_ttl_s = num("FED_ASK_TTL_S", cfg.ask_ttl_s);
    if let Ok(v) = std::env::var("FED_HELD_MS") {
        let base: u64 = v.parse().unwrap_or(2000);
        cfg.held_ms = (base, if base == 0 { 0 } else { 1000 });
    }

    let db = store::Db::open(env("MLS_DURABLE_DIR", "/mls-durable").as_ref(), env("MLS_SECRETS_DIR", "/mls-secrets").as_ref())
        .unwrap_or_else(|e| die(e));
    let signer = Arc::new(signer_client::SocketSigner { path: env("FED_SIGNER_SOCKET", "/run/fed-signer/signer.sock").into() });
    // fed-signer may still be starting
    let mut tries = 0;
    while federation::mls::RootSigner::identity(signer.as_ref()).is_err() {
        tries += 1;
        if tries > 60 {
            die("fed-signer does not answer");
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    let token = String::from_utf8(read_secret(&env("DESK_EGRESS_TOKEN_FILE", "/keys/desk-egress-federation/bearer"))).unwrap_or_default();
    let mut egress = transport::Egress::new(&env("DESK_EGRESS_URL", "http://desk-egress:3128"), &token);
    if let Ok(ca) = std::env::var("FED_EXTRA_CA_FILE") {
        egress = transport::Egress::with_extra_ca(&env("DESK_EGRESS_URL", "http://desk-egress:3128"), &token, &ca);
    }
    let net = Arc::new(egress.unwrap_or_else(|e| die(e)));
    let fed = service::Fed::new(cfg, db, signer, net).unwrap_or_else(|e| die(e));
    match fed.start_check() {
        Ok(0) => tracing::info!("started: {} at {}", fed.fp, fed.cfg.endpoint),
        Ok(n) => tracing::warn!("restored from a backup: {n} groups quarantined until their owners rejoin them"),
        Err(e) => die(e),
    }

    let bearer = read_secret(&env("FED_LOCAL_BEARER_FILE", "/keys/federation-local/bearer"));
    let public = tokio::net::TcpListener::bind(env("FED_PUBLIC_LISTEN", "0.0.0.0:8460")).await.unwrap_or_else(|e| die(e));
    let local = tokio::net::TcpListener::bind(env("FED_LOCAL_LISTEN", "0.0.0.0:8461")).await.unwrap_or_else(|e| die(e));
    let public_app = api::public(fed.clone());
    let local_app = api::local(fed.clone(), bearer).route("/healthz", axum::routing::get(|| async { "ok" }));
    tokio::spawn(async move { axum::serve(public, public_app).await.unwrap_or_else(|e| die(e)) });
    tokio::spawn(async move { axum::serve(local, local_app).await.unwrap_or_else(|e| die(e)) });

    // federation's own clock: deliveries, holding replies and closes, Updates, pruning, equivocation checks
    let mut tick: u64 = 0;
    let mut sigterm = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).unwrap_or_else(|e| die(e));
    loop {
        tokio::select! {
            _ = tokio::time::sleep(Duration::from_secs(1)) => {}
            _ = sigterm.recv() => { tracing::info!("stopping"); return; }
        }
        tick += 1;
        if let Err(e) = fed.timers() {
            tracing::warn!("timers: {e}");
        }
        fed.flush().await;
        if tick.is_multiple_of(60) {
            let _ = fed.updates().await;
        }
        if tick.is_multiple_of(3600) {
            let _ = fed.prune_epochs();
            let _ = fed.check_equivocation().await;
        }
    }
}

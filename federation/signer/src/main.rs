// SPDX-License-Identifier: AGPL-3.0-only
//! fed-signer's entry point: a Unix socket on a volume shared with federation, nothing else.
//!
//!   FED_SIGNER_SOCKET    the socket path (default /run/fed-signer/signer.sock)
//!   FED_SIGNER_KEY_DIR   its own volume: the plain root key and its ledger (default /var/lib/fed-signer)
//!   CIRCLES_DIR          DATA_DIR/circles, read-only but for marks/fed-signer (default /circles)
//!   FEDERATION_ENDPOINT  this Suslik's https://…/federation/v1, the only endpoint it certifies
//!   FED_SIGNER_SEALED_DIR  where the root key sealed to the owner's recovery key goes, for the backup
//!                        (default /sealed; empty: none)

use std::os::unix::fs::PermissionsExt;
use std::sync::{Arc, Mutex};

fn env(k: &str, d: &str) -> String {
    std::env::var(k).unwrap_or_else(|_| d.to_owned())
}

fn main() {
    if std::env::args().nth(1).as_deref() == Some("--check") {
        // healthcheck: the socket answers `identity`
        let path = env("FED_SIGNER_SOCKET", "/run/fed-signer/signer.sock");
        let ok = std::os::unix::net::UnixStream::connect(&path).and_then(|mut s| {
            use std::io::{BufRead, BufReader, Write};
            writeln!(s, r#"{{"op":"identity"}}"#)?;
            let mut line = String::new();
            BufReader::new(s).read_line(&mut line)?;
            Ok(line.contains(r#""ok":true"#))
        });
        std::process::exit(if matches!(ok, Ok(true)) { 0 } else { 1 });
    }
    let cfg = fed_signer::Config {
        key_dir: env("FED_SIGNER_KEY_DIR", "/var/lib/fed-signer").into(),
        circles_dir: env("CIRCLES_DIR", "/circles").into(),
        endpoint: std::env::var("FEDERATION_ENDPOINT").unwrap_or_default(),
        sealed_dir: Some(env("FED_SIGNER_SEALED_DIR", "/sealed")).filter(|d| !d.is_empty()).map(Into::into),
    };
    let signer = match fed_signer::Signer::open(cfg) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("fed-signer: {e}");
            std::process::exit(1);
        }
    };
    eprintln!("fed-signer: root {}", signer.fp());
    let path = env("FED_SIGNER_SOCKET", "/run/fed-signer/signer.sock");
    let _ = std::fs::remove_file(&path);
    let listener = std::os::unix::net::UnixListener::bind(&path).unwrap_or_else(|e| {
        eprintln!("fed-signer: bind {path}: {e}");
        std::process::exit(1);
    });
    // federation runs as the same group: owner and group may connect, nobody else
    let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o660));
    let signer = Arc::new(Mutex::new(signer));
    // the sealed root follows the newest effective recovery key (a rotation takes effect after 24 h, a restore after
    // the owner accepts the heads): checked now and every ten minutes
    {
        let s = signer.clone();
        std::thread::spawn(move || loop {
            let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map(|d| d.as_millis() as i64).unwrap_or(0);
            if let Ok(g) = s.lock() {
                match g.backup_root(now) {
                    Ok(true) => eprintln!("fed-signer: root sealed to the recovery key"),
                    Ok(false) => {}
                    Err(e) => eprintln!("fed-signer: sealing the root: {e}"),
                }
            }
            std::thread::sleep(std::time::Duration::from_secs(600));
        });
    }
    for conn in listener.incoming().flatten() {
        let s = signer.clone();
        std::thread::spawn(move || fed_signer::serve_conn(&s, conn));
    }
}

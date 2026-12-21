// SPDX-License-Identifier: AGPL-3.0-only
//! federation: this Suslik's MLS member and, for groups it created, their hub (docs/CIRCLES.md §10).
#![forbid(unsafe_code)]

pub mod api;
pub mod mls;
pub mod service;
pub mod transport;
pub mod signer_client;
pub mod store;

#[derive(Debug, thiserror::Error)]
pub enum Error {
    #[error("bad request: {0}")]
    Bad(String),
    #[error("refused: {0}")]
    Refused(String),
    #[error("not found: {0}")]
    NotFound(String),
    #[error("authentication service: {0}")]
    As(String),
    #[error("mls: {0}")]
    Mls(String),
    /// fed-signer refused: its own checks said no. Final: the same request is refused again.
    #[error("signer: {0}")]
    Signer(String),
    /// fed-signer was not reached, or gave no answer that could be read (connect, write, read, parse). Temporary:
    /// nothing was queued, and the same request may pass once fed-signer is back. It may have co-signed the frame: an
    /// answer's repeat is the same frame, which it co-signs again.
    #[error("fed-signer unreachable: {0}")]
    SignerUnreachable(String),
    /// fed-signer held a co-signature: the asker is suspended (chains::HELD_SUSPENDED). Retry once the owner lifts it;
    /// nothing was queued and the ask stays open.
    #[error("held: {0}")]
    Held(String),
    #[error("network: {0}")]
    Net(String),
    #[error("store: {0}")]
    Store(String),
}

impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Self {
        Error::Store(e.to_string())
    }
}

pub fn now_s() -> u64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_secs()
}

pub fn now_ms() -> i64 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_millis() as i64
}

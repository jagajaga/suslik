// SPDX-License-Identifier: AGPL-3.0-only
//! The two HTTP surfaces (docs/CIRCLES.md §14.3).
//!
//! Public, under /federation/v1 on `desk-public`: every answer is JSON padded to one fixed size (8 KiB), and
//! anything unknown, unauthenticated or refused gets the same 404 as an unknown path. Bodies are capped at 64 KiB.
//! Local, on `desk`, for desk-core's bearer only: the interface of §10.1.

use crate::service::{b64v, Fed};
use crate::Error;
use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Path, Query, State};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::Router;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::sync::Arc;
use suslik_fedproto::chains::HELD_SUSPENDED;
use suslik_fedproto::crypto::unb64;
use suslik_fedproto::{dcbor, strict_json};

pub const PAD: usize = 8192;
pub const MAX_BODY: usize = 64 * 1024;

/// JSON padded with spaces to exactly 8 KiB (larger answers to the next 8 KiB step), so sizes tell nothing.
fn padded(status: StatusCode, v: &Value) -> Response {
    let mut s = v.to_string();
    let target = s.len().div_ceil(PAD).max(1) * PAD;
    s.extend(std::iter::repeat_n(' ', target - s.len()));
    (status, [("content-type", "application/json"), ("x-content-type-options", "nosniff"), ("cache-control", "no-store")], s).into_response()
}

fn not_found() -> Response {
    padded(StatusCode::NOT_FOUND, &json!({"error": "not found"}))
}

fn bearer(h: &HeaderMap) -> Option<Vec<u8>> {
    h.get("authorization")?.to_str().ok()?.strip_prefix("Bearer ").and_then(unb64)
}

fn body(b: &Bytes) -> Option<Value> {
    strict_json::from_slice(b).ok()
}

fn gid_of(v: &Value) -> Option<Vec<u8>> {
    b64v(v.get("group")?).filter(|g| g.len() == 32)
}

async fn join(State(f): State<Arc<Fed>>, b: Bytes) -> Response {
    let Some(v) = body(&b) else { return not_found() };
    let (Some(t), Some(kp)) = (v.get("token").and_then(b64v), v.get("key_package").and_then(b64v)) else { return not_found() };
    match tokio::task::block_in_place(|| f.join(&t, &kp)) {
        Ok(r) => padded(StatusCode::OK, &r),
        Err(_) => not_found(),
    }
}

async fn deliver(State(f): State<Arc<Fed>>, h: HeaderMap, b: Bytes) -> Response {
    let Some(v) = body(&b) else { return not_found() };
    let (Some(gid), Some(msg), Some(tok)) = (gid_of(&v), v.get("message").and_then(b64v), bearer(&h)) else { return not_found() };
    if f.check_token(&gid, &tok).is_err() {
        return not_found();
    }
    // processing failures are counted and logged; the sender learns nothing from the answer
    let _ = tokio::task::block_in_place(|| f.deliver(&gid, &msg));
    padded(StatusCode::ACCEPTED, &json!({}))
}

async fn commit(State(f): State<Arc<Fed>>, h: HeaderMap, b: Bytes) -> Response {
    let Some(v) = body(&b) else { return not_found() };
    let (Some(gid), Some(msg), Some(tok)) = (gid_of(&v), v.get("commit").and_then(b64v), bearer(&h)) else { return not_found() };
    let ok = f.check_token(&gid, &tok).is_ok();
    match tokio::task::block_in_place(|| f.commit(&gid, &msg, ok)) {
        Ok(Ok(())) => padded(StatusCode::OK, &json!({})),
        Ok(Err(missing)) => padded(StatusCode::CONFLICT, &json!({"missing": missing})),
        Err(_) => not_found(),
    }
}

async fn commits(State(f): State<Arc<Fed>>, h: HeaderMap, Query(q): Query<HashMap<String, String>>) -> Response {
    let gid = q.get("group").and_then(|g| unb64(g)).filter(|g| g.len() == 32);
    let since = q.get("since").and_then(|s| s.parse::<i64>().ok()).unwrap_or(0);
    let (Some(gid), Some(tok)) = (gid, bearer(&h)) else { return not_found() };
    if f.check_token(&gid, &tok).is_err() {
        return not_found();
    }
    match f.commits_since(&gid, since) {
        Ok(c) => padded(StatusCode::OK, &json!({"commits": c})),
        Err(_) => not_found(),
    }
}

async fn epoch(State(f): State<Arc<Fed>>, h: HeaderMap, Query(q): Query<HashMap<String, String>>) -> Response {
    let gid = q.get("group").and_then(|g| unb64(g)).filter(|g| g.len() == 32);
    let req = h.get("x-suslik-request").and_then(|v| v.to_str().ok()).and_then(unb64).and_then(|b| dcbor::decode(&b).ok());
    let sig = h.get("x-suslik-sig").and_then(|v| v.to_str().ok()).and_then(unb64);
    let (Some(gid), Some(req), Some(sig)) = (gid, req, sig) else { return not_found() };
    match f.epoch(&gid, &req, &sig) {
        Ok(r) => padded(StatusCode::OK, &r),
        Err(_) => not_found(),
    }
}

async fn rejoin(State(f): State<Arc<Fed>>, b: Bytes) -> Response {
    match body(&b).map(|v| tokio::task::block_in_place(|| f.on_rejoin(&v))) {
        Some(Ok(())) => padded(StatusCode::ACCEPTED, &json!({})),
        _ => not_found(),
    }
}

async fn welcome(State(f): State<Arc<Fed>>, b: Bytes) -> Response {
    match body(&b).map(|v| tokio::task::block_in_place(|| f.on_welcome(&v))) {
        Some(Ok(())) => padded(StatusCode::ACCEPTED, &json!({})),
        _ => not_found(),
    }
}

async fn notice(State(f): State<Arc<Fed>>, b: Bytes) -> Response {
    match body(&b).map(|v| tokio::task::block_in_place(|| f.on_notice(&v))) {
        Some(Ok(())) => padded(StatusCode::ACCEPTED, &json!({})),
        _ => not_found(),
    }
}

async fn fallback() -> Response {
    not_found()
}

pub fn public(f: Arc<Fed>) -> Router {
    let v1 = Router::new()
        .route("/join", post(join))
        .route("/deliver", post(deliver))
        .route("/commit", post(commit))
        .route("/commits", get(commits))
        .route("/epoch", get(epoch))
        .route("/rejoin", post(rejoin))
        .route("/welcome", post(welcome))
        .route("/notice", post(notice))
        .fallback(fallback)
        .with_state(f);
    Router::new()
        .nest("/federation/v1", v1)
        .fallback(fallback)
        .layer(DefaultBodyLimit::max(MAX_BODY))
        .layer(axum::middleware::map_response(uniform))
}

/// Whatever axum itself answers (too large, wrong method, unreadable body) looks like any other unknown path.
async fn uniform(r: Response) -> Response {
    match r.status().as_u16() {
        200 | 202 | 409 => r,
        _ => not_found(),
    }
}

// ---------------------------------------------------------------------------------------------------- local

#[derive(Clone)]
pub struct Local {
    pub fed: Arc<Fed>,
    pub bearer: Arc<Vec<u8>>,
}

/// The local interface's status and code for each error. desk-core retries 5xx (and 408, 429) and records any other
/// 4xx as final; 409 asker_suspended is a hold it keeps by its code (frontdesk/PROTOCOL.md §10).
fn status_of(e: &Error) -> (StatusCode, &'static str) {
    match e {
        Error::Bad(_) => (StatusCode::BAD_REQUEST, "bad_request"),
        Error::Refused(_) | Error::As(_) => (StatusCode::FORBIDDEN, "refused"),
        Error::Signer(_) => (StatusCode::FORBIDDEN, "signer_refused"),
        Error::SignerUnreachable(_) => (StatusCode::SERVICE_UNAVAILABLE, "signer_unreachable"),
        Error::Held(_) => (StatusCode::CONFLICT, HELD_SUSPENDED),
        Error::NotFound(_) => (StatusCode::NOT_FOUND, "not_found"),
        Error::Net(_) => (StatusCode::BAD_GATEWAY, "unreachable"),
        _ => (StatusCode::INTERNAL_SERVER_ERROR, "internal"),
    }
}

fn err(e: Error) -> Response {
    let (status, kind) = status_of(&e);
    (status, axum::Json(json!({"error": kind, "detail": e.to_string()}))).into_response()
}

fn ok(v: Value) -> Response {
    axum::Json(v).into_response()
}

fn authed(l: &Local, h: &HeaderMap) -> bool {
    let Some(t) = h.get("authorization").and_then(|v| v.to_str().ok()).and_then(|s| s.strip_prefix("Bearer ")) else { return false };
    // constant time
    let a = t.as_bytes();
    let b = l.bearer.as_slice();
    a.len() == b.len() && a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

macro_rules! guard {
    ($l:expr, $h:expr) => {
        if !authed(&$l, &$h) {
            return (StatusCode::UNAUTHORIZED, axum::Json(json!({"error": "unauthorized"}))).into_response();
        }
    };
}

fn jbody(b: &Bytes) -> Result<Value, Error> {
    strict_json::from_slice(b).map_err(|e| Error::Bad(e.to_string()))
}

async fn l_identity(State(l): State<Local>, h: HeaderMap) -> Response {
    guard!(l, h);
    ok(json!({"fp": l.fed.fp, "endpoint": l.fed.cfg.endpoint, "root": suslik_fedproto::crypto::b64(&l.fed.root),
              "suite": suslik_fedproto::SUITE_NAME}))
}

async fn l_invite(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    let r = jbody(&b).and_then(|v| tokio::task::block_in_place(|| l.fed.invite(&v["approval"])));
    r.map(ok).unwrap_or_else(err)
}

async fn l_accept(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    let v = match jbody(&b) {
        Ok(v) => v,
        Err(e) => return err(e),
    };
    let code = v["code"].as_str().unwrap_or_default().to_owned();
    l.fed.accept(&v["approval"], &code).await.map(ok).unwrap_or_else(err)
}

async fn l_peers(State(l): State<Local>, h: HeaderMap) -> Response {
    guard!(l, h);
    l.fed.peers().map(ok).unwrap_or_else(err)
}

async fn l_safety(State(l): State<Local>, h: HeaderMap, Path(fp): Path<String>) -> Response {
    guard!(l, h);
    l.fed.safety(&fp).map(ok).unwrap_or_else(err)
}

async fn l_verify(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    jbody(&b).and_then(|v| tokio::task::block_in_place(|| l.fed.verify(&v["approval"]))).map(ok).unwrap_or_else(err)
}

async fn l_send(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    let r = jbody(&b).and_then(|v| tokio::task::block_in_place(|| l.fed.send(&v)));
    if r.is_ok() {
        l.fed.flush().await;
    }
    r.map(ok).unwrap_or_else(err)
}

async fn l_receive(State(l): State<Local>, h: HeaderMap, Query(q): Query<HashMap<String, String>>) -> Response {
    guard!(l, h);
    let after = q.get("after").and_then(|s| s.parse().ok()).unwrap_or(0);
    let wait = q.get("wait").and_then(|s| s.parse::<u64>().ok()).unwrap_or(0).min(25);
    let first = l.fed.receive(after);
    if wait > 0 && first.as_ref().is_ok_and(|v| v["items"].as_array().is_some_and(|a| a.is_empty())) {
        let _ = tokio::time::timeout(std::time::Duration::from_secs(wait), l.fed.inbox.notified()).await;
        return l.fed.receive(after).map(ok).unwrap_or_else(err);
    }
    first.map(ok).unwrap_or_else(err)
}

async fn l_ack(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    jbody(&b).and_then(|v| l.fed.ack(v["upto"].as_i64().unwrap_or(0))).map(|_| ok(json!({}))).unwrap_or_else(err)
}

async fn l_remove(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    let v = match jbody(&b) {
        Ok(v) => v,
        Err(e) => return err(e),
    };
    l.fed.remove(&v["approval"], false).await.map(ok).unwrap_or_else(err)
}

async fn l_rejoin(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    let v = match jbody(&b) {
        Ok(v) => v,
        Err(e) => return err(e),
    };
    l.fed.rejoin(&v["approval"]).await.map(ok).unwrap_or_else(err)
}

async fn l_accept_rejoin(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    let v = match jbody(&b) {
        Ok(v) => v,
        Err(e) => return err(e),
    };
    l.fed.accept_rejoin(&v["approval"]).await.map(ok).unwrap_or_else(err)
}

async fn l_cards(State(l): State<Local>, h: HeaderMap) -> Response {
    guard!(l, h);
    l.fed.cards().map(ok).unwrap_or_else(err)
}

async fn l_dismiss(State(l): State<Local>, h: HeaderMap, Path(id): Path<String>) -> Response {
    guard!(l, h);
    l.fed.dismiss_card(&id).map(|_| ok(json!({}))).unwrap_or_else(err)
}
/// The owner's app fetches its copy of the pre-signed revocation (CIRCLES.md §10.7): fed-signer checks the
/// `peer.revocation` approval itself and wraps the statement to the device's own key-agreement key.
async fn l_revocation(State(l): State<Local>, h: HeaderMap, b: Bytes) -> Response {
    guard!(l, h);
    jbody(&b).and_then(|v| tokio::task::block_in_place(|| l.fed.signer.revocation(&v["approval"]))).map(ok).unwrap_or_else(err)
}
async fn l_status(State(l): State<Local>, h: HeaderMap) -> Response {
    guard!(l, h);
    l.fed.status().map(ok).unwrap_or_else(err)
}

pub fn local(fed: Arc<Fed>, bearer: Vec<u8>) -> Router {
    Router::new()
        .route("/v1/identity", get(l_identity))
        .route("/v1/invite", post(l_invite))
        .route("/v1/accept", post(l_accept))
        .route("/v1/peers", get(l_peers))
        .route("/v1/peers/{fp}/safety", get(l_safety))
        .route("/v1/verify", post(l_verify))
        .route("/v1/send", post(l_send))
        .route("/v1/receive", get(l_receive))
        .route("/v1/ack", post(l_ack))
        .route("/v1/remove", post(l_remove))
        .route("/v1/cards", get(l_cards))
        .route("/v1/cards/{id}/dismiss", post(l_dismiss))
        .route("/v1/rejoin", post(l_rejoin))
        .route("/v1/rejoin/accept", post(l_accept_rejoin))
        .route("/v1/status", get(l_status))
        .route("/v1/revocation", post(l_revocation))
        .layer(DefaultBodyLimit::max(MAX_BODY))
        .with_state(Local { fed, bearer: Arc::new(bearer) })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fed_signer_out_of_reach_is_temporary_and_only_its_own_refusal_is_final() {
        let s = |e: Error| status_of(&e);
        assert_eq!(s(Error::SignerUnreachable("connect: no such file".into())), (StatusCode::SERVICE_UNAVAILABLE, "signer_unreachable"));
        assert_eq!(s(Error::Signer("the approval does not name this frame".into())), (StatusCode::FORBIDDEN, "signer_refused"));
        assert_eq!(s(Error::Held("asker_suspended: suspended".into())), (StatusCode::CONFLICT, HELD_SUSPENDED));
        assert_eq!(s(Error::Refused("that ask was answered or closed".into())), (StatusCode::FORBIDDEN, "refused"));
        assert_eq!(s(Error::Net("timeout".into())), (StatusCode::BAD_GATEWAY, "unreachable"));
        assert_eq!(s(Error::Store("locked".into())), (StatusCode::INTERNAL_SERVER_ERROR, "internal"));
    }
}

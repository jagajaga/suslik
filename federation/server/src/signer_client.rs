// SPDX-License-Identifier: AGPL-3.0-only
//! fed-signer over its Unix socket: one JSON request per line, one answer per line.

use crate::mls::RootSigner;
use crate::Error;
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use suslik_fedproto::chains::HELD_SUSPENDED;
use suslik_fedproto::crypto::{b64, unb64};
use suslik_fedproto::identity::Identity;

pub struct SocketSigner {
    pub path: PathBuf,
}

/// The shared request/answer logic, for the socket and for in-process signers in tests.
pub trait Call: Send + Sync {
    fn call(&self, req: Value) -> Result<Value, Error>;
}

impl Call for SocketSigner {
    fn call(&self, req: Value) -> Result<Value, Error> {
        let mut s = std::os::unix::net::UnixStream::connect(&self.path).map_err(|e| Error::Signer(e.to_string()))?;
        s.set_read_timeout(Some(std::time::Duration::from_secs(30))).ok();
        writeln!(s, "{req}").map_err(|e| Error::Signer(e.to_string()))?;
        let mut line = String::new();
        BufReader::new(s).read_line(&mut line).map_err(|e| Error::Signer(e.to_string()))?;
        let v: Value = serde_json::from_str(&line).map_err(|e| Error::Signer(e.to_string()))?;
        if v["ok"] == json!(true) {
            Ok(v["result"].clone())
        } else {
            Err(Error::Signer(v["error"].as_str().unwrap_or("refused").to_owned()))
        }
    }
}

impl<T: Call> RootSigner for T {
    fn identity(&self) -> Result<(Vec<u8>, String, String), Error> {
        let r = self.call(json!({"op": "identity"}))?;
        let root = r["root"].as_str().and_then(unb64).ok_or_else(|| Error::Signer("root".into()))?;
        Ok((root, r["fp"].as_str().unwrap_or_default().into(), r["endpoint"].as_str().unwrap_or_default().into()))
    }

    fn leaf_cert(&self, group: &[u8], sig_key: &[u8; 32], not_after: u64, approval: Option<&Value>) -> Result<Identity, Error> {
        let r = self.call(json!({"op": "leaf_cert", "group": b64(group), "sig_key": b64(sig_key), "not_after": not_after,
                                 "approval": approval.cloned().unwrap_or(Value::Null)}))?;
        let get = |k: &str| r[k].as_str().and_then(unb64).ok_or_else(|| Error::Signer(k.to_owned()));
        Ok(Identity {
            id: r["id"].as_str().unwrap_or_default().into(),
            root: get("root")?.try_into().map_err(|_| Error::Signer("root".into()))?,
            group: group.to_vec(),
            endpoint: r["endpoint"].as_str().unwrap_or_default().into(),
            sig_key: *sig_key,
            not_after: r["not_after"].as_u64().unwrap_or(not_after),
            cert: get("cert")?.try_into().map_err(|_| Error::Signer("cert".into()))?,
        })
    }

    fn cosign(&self, req: Value) -> Result<Vec<u8>, Error> {
        let mut req = req;
        req["op"] = json!("cosign");
        let r = self.call(req).map_err(|e| match e {
            Error::Signer(m) if m.starts_with(&format!("{HELD_SUSPENDED}:")) => Error::Held(m),
            e => e,
        })?;
        r["cosig"].as_str().and_then(unb64).ok_or_else(|| Error::Signer("cosig".into()))
    }

    fn revocation(&self, approval: &Value) -> Result<Value, Error> {
        let r = self.call(json!({"op": "revocation", "approval": approval}))?;
        Ok(json!({"wrapped": r["wrapped"], "fp": r["fp"]}))
    }

    fn statement(&self, kind: &str, body: Value, approval: &Value) -> Result<(Value, Vec<u8>), Error> {
        let r = self.call(json!({"op": "statement", "kind": kind, "body": body, "approval": approval}))?;
        Ok((r["statement"].clone(), r["sig"].as_str().and_then(unb64).ok_or_else(|| Error::Signer("sig".into()))?))
    }
}

// SPDX-License-Identifier: AGPL-3.0-only
//! fed-signer over its Unix socket: one JSON request per line, one answer per line.

use crate::mls::RootSigner;
use crate::Error;
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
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
        let s = std::os::unix::net::UnixStream::connect(&self.path).map_err(unreachable("connect"))?;
        s.set_read_timeout(Some(std::time::Duration::from_secs(30))).ok();
        exchange(s, &req)
    }
}

/// fed-signer not reached, or no answer read from it: temporary (503 signer_unreachable), never its refusal (403
/// signer_refused, final), so desk-core retries the one and records the other.
fn unreachable(step: &'static str) -> impl Fn(std::io::Error) -> Error {
    move |e| Error::SignerUnreachable(format!("{step}: {e}"))
}

/// One request line out, one answer line back. Only an answer fed-signer gave (`ok: false`) is its refusal.
fn exchange<S: Read + Write>(mut s: S, req: &Value) -> Result<Value, Error> {
    writeln!(s, "{req}").map_err(unreachable("write"))?;
    let mut line = String::new();
    BufReader::new(s).read_line(&mut line).map_err(unreachable("read"))?;
    let v: Value = serde_json::from_str(&line).map_err(|e| Error::SignerUnreachable(format!("parse: {e}")))?;
    if v["ok"] == json!(true) {
        Ok(v["result"].clone())
    } else {
        Err(Error::Signer(v["error"].as_str().unwrap_or("refused").to_owned()))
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::io;

    /// A socket that fails where it is told to, or answers with `reply`.
    struct Fake {
        fail_write: bool,
        fail_read: bool,
        reply: io::Cursor<Vec<u8>>,
    }

    impl Fake {
        fn answering(reply: &str) -> Self {
            Fake { fail_write: false, fail_read: false, reply: io::Cursor::new(reply.as_bytes().to_vec()) }
        }
    }

    impl Write for Fake {
        fn write(&mut self, b: &[u8]) -> io::Result<usize> {
            if self.fail_write {
                return Err(io::Error::from(io::ErrorKind::BrokenPipe));
            }
            Ok(b.len())
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    impl Read for Fake {
        fn read(&mut self, b: &mut [u8]) -> io::Result<usize> {
            if self.fail_read {
                return Err(io::Error::from(io::ErrorKind::TimedOut));
            }
            self.reply.read(b)
        }
    }

    fn unreachable_at(r: Result<Value, Error>, step: &str) {
        match r {
            Err(Error::SignerUnreachable(m)) => assert!(m.starts_with(&format!("{step}:")), "{m}"),
            other => panic!("{step}: {other:?}"),
        }
    }

    #[test]
    fn a_signer_that_is_not_there_is_unreachable_not_a_refusal() {
        let path = std::env::temp_dir().join(format!("fed-signer-absent-{}.sock", std::process::id()));
        unreachable_at(SocketSigner { path }.call(json!({"op": "identity"})), "connect");
    }

    #[test]
    fn a_request_that_cannot_be_written_is_unreachable() {
        let mut f = Fake::answering("");
        f.fail_write = true;
        unreachable_at(exchange(f, &json!({"op": "cosign"})), "write");
    }

    #[test]
    fn an_answer_that_cannot_be_read_is_unreachable() {
        let mut f = Fake::answering("");
        f.fail_read = true;
        unreachable_at(exchange(f, &json!({"op": "cosign"})), "read");
    }

    #[test]
    fn an_answer_that_is_not_json_or_missing_is_unreachable() {
        unreachable_at(exchange(Fake::answering("Bad Gateway\n"), &json!({})), "parse");
        unreachable_at(exchange(Fake::answering(""), &json!({})), "parse"); // closed without a line: it died mid-call
    }

    #[test]
    fn only_fed_signers_own_answer_is_a_refusal() {
        match exchange(Fake::answering("{\"ok\":false,\"error\":\"the approval does not name this frame\"}\n"), &json!({})) {
            Err(Error::Signer(m)) => assert_eq!(m, "the approval does not name this frame"),
            other => panic!("{other:?}"),
        }
        assert_eq!(exchange(Fake::answering("{\"ok\":true,\"result\":{\"cosig\":\"x\"}}\n"), &json!({})).unwrap(), json!({"cosig": "x"}));
    }

    #[test]
    fn a_held_co_signature_stays_a_hold() {
        struct Holds;
        impl Call for Holds {
            fn call(&self, _: Value) -> Result<Value, Error> {
                Err(Error::Signer(format!("{HELD_SUSPENDED}: the asker's Suslik is suspended")))
            }
        }
        assert!(matches!(Holds.cosign(json!({})), Err(Error::Held(_))));
    }
}

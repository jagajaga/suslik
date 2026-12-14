// SPDX-License-Identifier: AGPL-3.0-only
//! Application messages inside MLS (docs/CIRCLES.md §10.9), and their padding.
//!
//! One dCBOR map per message: {v: 1, type, id: <16 random bytes, hex>, re?, to?, at: <unix minutes>, body, cosig?}.
//! Bodies are closed schemas per type: unknown fields refuse the message, unknown types are dropped and
//! counted. Nothing in a message runs a tool, changes a setting or reaches the main agent: these are data.
//!
//! Padding: the MLS plaintext is u32 BE length ‖ frame ‖ zero bytes. Front-desk types are always exactly
//! 8 KiB, so a network observer cannot tell an answer from a close; the rest pad to 512 B, 2 KiB, then
//! whole 2 KiB steps.

use crate::crypto::{b64, h, unb64, unhex};
use crate::dcbor;
use crate::labels;
use serde_json::{json, Map, Value};
use thiserror::Error;

pub const FRONT_DESK_SIZE: usize = 8192;
pub const ASK_MAX_CHARS: usize = 1000;
pub const ANSWER_MAX_CHARS: usize = 1800;
pub const MAX_SLOTS: usize = 3;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum FrameError {
    #[error("malformed: {0}")]
    Malformed(&'static str),
    #[error("unknown type")]
    UnknownType,
    #[error("padding")]
    Padding,
    #[error("too large for its padding class")]
    TooLarge,
    #[error("co-signature missing")]
    NoCosig,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    Ask,
    AskHeld,
    Answer,
    AskClosed,
    Proposal,
    ProposalReply,
    KeypackageRequest,
    Keypackage,
    DeliveryToken,
    EndpointMoved,
    Cover,
}

impl Kind {
    pub fn parse(s: &str) -> Option<Self> {
        Some(match s {
            "ask" => Self::Ask,
            "ask.held" => Self::AskHeld,
            "answer" => Self::Answer,
            "ask.closed" => Self::AskClosed,
            "proposal" => Self::Proposal,
            "proposal.reply" => Self::ProposalReply,
            "keypackage.request" => Self::KeypackageRequest,
            "keypackage" => Self::Keypackage,
            "delivery.token" => Self::DeliveryToken,
            "endpoint.moved" => Self::EndpointMoved,
            "cover" => Self::Cover,
            _ => return None,
        })
    }
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Ask => "ask",
            Self::AskHeld => "ask.held",
            Self::Answer => "answer",
            Self::AskClosed => "ask.closed",
            Self::Proposal => "proposal",
            Self::ProposalReply => "proposal.reply",
            Self::KeypackageRequest => "keypackage.request",
            Self::Keypackage => "keypackage",
            Self::DeliveryToken => "delivery.token",
            Self::EndpointMoved => "endpoint.moved",
            Self::Cover => "cover",
        }
    }
    /// Front-desk messages: padded to one fixed size.
    pub fn front_desk(self) -> bool {
        matches!(self, Self::Ask | Self::AskHeld | Self::Answer | Self::AskClosed | Self::Cover)
    }
    /// Messages that speak for the owner: co-signed by fed-signer under the root, dropped without it.
    pub fn cosigned(self) -> bool {
        matches!(self, Self::Ask | Self::Answer | Self::Proposal | Self::ProposalReply)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Frame {
    pub kind: Kind,
    pub id: String,
    pub re: Option<String>,
    pub to: Option<String>,
    pub at: i64,
    pub body: Value,
    pub cosig: Option<Vec<u8>>,
}

fn is_msg_id(s: &str) -> bool {
    s.len() == 32 && unhex(s).is_some()
}

fn text_field(b: &Map<String, Value>, k: &'static str, max: usize) -> Result<(), FrameError> {
    let t = b.get(k).and_then(Value::as_str).ok_or(FrameError::Malformed(k))?;
    if t.is_empty() || t.chars().count() > max {
        return Err(FrameError::Malformed(k));
    }
    Ok(())
}

fn only(b: &Map<String, Value>, allowed: &[&str]) -> Result<(), FrameError> {
    if b.keys().all(|k| allowed.contains(&k.as_str())) {
        Ok(())
    } else {
        Err(FrameError::Malformed("unknown body field"))
    }
}

/// A language tag: letters, digits and hyphens, at most 35 characters (BCP 47's practical bound).
fn lang_ok(v: &Value) -> bool {
    v.as_str().is_some_and(|s| !s.is_empty() && s.len() <= 35 && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-'))
}

pub fn check_body(kind: Kind, body: &Value) -> Result<(), FrameError> {
    let b = body.as_object().ok_or(FrameError::Malformed("body"))?;
    match kind {
        Kind::Ask => {
            only(b, &["text", "lang", "owner_only", "tz"])?;
            text_field(b, "text", ASK_MAX_CHARS)?;
            if !b.get("owner_only").is_some_and(Value::is_boolean) {
                return Err(FrameError::Malformed("owner_only"));
            }
            if b.get("lang").is_some_and(|l| !lang_ok(l)) {
                return Err(FrameError::Malformed("lang"));
            }
            if b.get("tz").is_some_and(|t| !t.as_str().is_some_and(|s| !s.is_empty() && s.len() <= 64)) {
                return Err(FrameError::Malformed("tz"));
            }
        }
        Kind::Answer => {
            only(b, &["text"])?;
            text_field(b, "text", ANSWER_MAX_CHARS)?;
        }
        Kind::AskHeld | Kind::AskClosed | Kind::Cover | Kind::KeypackageRequest => only(b, &[])?,
        Kind::Proposal | Kind::ProposalReply => {
            only(b, &["slots"])?;
            let slots = b.get("slots").and_then(Value::as_array).ok_or(FrameError::Malformed("slots"))?;
            if slots.len() > MAX_SLOTS || (kind == Kind::Proposal && slots.is_empty()) {
                return Err(FrameError::Malformed("slots"));
            }
            for s in slots {
                let ok = s.as_array().is_some_and(|p| {
                    p.len() == 2 && p[0].as_i64().is_some_and(|t| t > 0) && p[1].as_i64().is_some_and(|m| (1..=24 * 60).contains(&m))
                });
                if !ok {
                    return Err(FrameError::Malformed("slot"));
                }
            }
        }
        Kind::Keypackage => {
            only(b, &["kp"])?;
            let kp = b.get("kp").and_then(Value::as_str).and_then(unb64).ok_or(FrameError::Malformed("kp"))?;
            if kp.is_empty() || kp.len() > 6000 {
                return Err(FrameError::Malformed("kp"));
            }
        }
        Kind::DeliveryToken => {
            only(b, &["token"])?;
            if b.get("token").and_then(Value::as_str).and_then(unb64).map(|t| t.len()) != Some(32) {
                return Err(FrameError::Malformed("token"));
            }
        }
        Kind::EndpointMoved => {
            only(b, &["endpoint", "statement"])?;
            let e = b.get("endpoint").and_then(Value::as_str).ok_or(FrameError::Malformed("endpoint"))?;
            if !crate::identity::valid_endpoint(e) {
                return Err(FrameError::Malformed("endpoint"));
            }
            if b.get("statement").and_then(Value::as_str).and_then(unb64).map(|s| s.len()) != Some(64) {
                return Err(FrameError::Malformed("statement"));
            }
        }
    }
    Ok(())
}

pub fn new_id() -> String {
    hex::encode(rand::random::<[u8; 16]>())
}

impl Frame {
    pub fn to_value(&self) -> Value {
        let mut m = Map::new();
        m.insert("v".into(), json!(1));
        m.insert("type".into(), json!(self.kind.as_str()));
        m.insert("id".into(), json!(self.id));
        if let Some(r) = &self.re {
            m.insert("re".into(), json!(r));
        }
        if let Some(t) = &self.to {
            m.insert("to".into(), json!(t));
        }
        m.insert("at".into(), json!(self.at));
        m.insert("body".into(), self.body.clone());
        if let Some(c) = &self.cosig {
            m.insert("cosig".into(), json!(b64(c)));
        }
        Value::Object(m)
    }

    pub fn encode(&self) -> Vec<u8> {
        dcbor::encode(&self.to_value()).expect("frames are in the subset")
    }

    /// Parse and check a frame. `Err(UnknownType)` is the drop-and-count case.
    pub fn decode(b: &[u8]) -> Result<Self, FrameError> {
        let v = dcbor::decode(b).map_err(|_| FrameError::Malformed("not dCBOR"))?;
        Self::from_value(&v)
    }

    pub fn from_value(v: &Value) -> Result<Self, FrameError> {
        let o = v.as_object().ok_or(FrameError::Malformed("not a map"))?;
        only(o, &["v", "type", "id", "re", "to", "at", "body", "cosig"])?;
        if o.get("v").and_then(Value::as_i64) != Some(1) {
            return Err(FrameError::Malformed("v"));
        }
        let kind = Kind::parse(o.get("type").and_then(Value::as_str).ok_or(FrameError::Malformed("type"))?)
            .ok_or(FrameError::UnknownType)?;
        let id = o.get("id").and_then(Value::as_str).filter(|s| is_msg_id(s)).ok_or(FrameError::Malformed("id"))?;
        let re = match o.get("re") {
            None => None,
            Some(r) => Some(r.as_str().filter(|s| is_msg_id(s)).ok_or(FrameError::Malformed("re"))?.to_owned()),
        };
        let to = match o.get("to") {
            None => None,
            Some(t) => Some(t.as_str().filter(|s| crate::crypto::is_fingerprint(s)).ok_or(FrameError::Malformed("to"))?.to_owned()),
        };
        let at = o.get("at").and_then(Value::as_i64).filter(|a| *a > 0).ok_or(FrameError::Malformed("at"))?;
        let body = o.get("body").cloned().ok_or(FrameError::Malformed("body"))?;
        check_body(kind, &body)?;
        let cosig = match o.get("cosig") {
            None => None,
            Some(c) => Some(c.as_str().and_then(unb64).filter(|s| s.len() == 64).ok_or(FrameError::Malformed("cosig"))?),
        };
        if kind.cosigned() && cosig.is_none() {
            return Err(FrameError::NoCosig);
        }
        if !kind.cosigned() && cosig.is_some() {
            return Err(FrameError::Malformed("cosig on an unsigned type"));
        }
        if matches!(kind, Kind::AskHeld | Kind::AskClosed | Kind::Answer | Kind::ProposalReply) && re.is_none() {
            return Err(FrameError::Malformed("re"));
        }
        Ok(Self { kind, id: id.to_owned(), re, to, at, body, cosig })
    }

    /// What fed-signer co-signs, and peers, desk-core and the app check (§9.2): the group, the message id,
    /// `re`, `at`, the type, `lang`, the body hash and the recipients' root fingerprints.
    pub fn cosig_input(&self, group: &[u8], recipients: &[String]) -> Vec<u8> {
        let mut to: Vec<&String> = recipients.iter().collect();
        to.sort();
        to.dedup();
        let body_hash = h(&[&dcbor::encode(&self.body).expect("subset")]);
        let m = json!({"group": b64(group), "id": self.id, "re": self.re, "at": self.at, "type": self.kind.as_str(),
                       "lang": self.body.get("lang"), "body_sha256": hex::encode(body_hash), "to": to});
        labels::with_label(labels::COSIG, &dcbor::encode(&m).expect("subset"))
    }
}

pub fn padded_size(kind: Kind, len: usize) -> Result<usize, FrameError> {
    let need = len + 4;
    if kind.front_desk() {
        return if need <= FRONT_DESK_SIZE { Ok(FRONT_DESK_SIZE) } else { Err(FrameError::TooLarge) };
    }
    Ok(if need <= 512 {
        512
    } else if need <= 2048 {
        2048
    } else if need <= 16 * 2048 {
        need.div_ceil(2048) * 2048
    } else {
        return Err(FrameError::TooLarge);
    })
}

pub fn pad(frame: &Frame) -> Result<Vec<u8>, FrameError> {
    let enc = frame.encode();
    let size = padded_size(frame.kind, enc.len())?;
    let mut out = Vec::with_capacity(size);
    out.extend_from_slice(&(enc.len() as u32).to_be_bytes());
    out.extend_from_slice(&enc);
    out.resize(size, 0);
    Ok(out)
}

/// Strip padding; the size must be the one its type pads to, and the padding all zeros.
pub fn unpad(b: &[u8]) -> Result<Frame, FrameError> {
    if b.len() < 4 {
        return Err(FrameError::Padding);
    }
    let n = u32::from_be_bytes(b[..4].try_into().unwrap()) as usize;
    if n > b.len() - 4 || b[4 + n..].iter().any(|x| *x != 0) {
        return Err(FrameError::Padding);
    }
    let f = Frame::decode(&b[4..4 + n])?;
    if padded_size(f.kind, n)? != b.len() {
        return Err(FrameError::Padding);
    }
    Ok(f)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ask(text: &str) -> Frame {
        Frame { kind: Kind::Ask, id: new_id(), re: None, to: None, at: 29_000_000,
                body: json!({"text": text, "owner_only": false, "lang": "en"}), cosig: Some(vec![1; 64]) }
    }

    #[test]
    fn front_desk_messages_are_all_one_size() {
        let held = Frame { kind: Kind::AskHeld, id: new_id(), re: Some(new_id()), to: None, at: 1, body: json!({}), cosig: None };
        let closed = Frame { kind: Kind::AskClosed, ..held.clone() };
        let answer = Frame { kind: Kind::Answer, body: json!({"text": "é".repeat(ANSWER_MAX_CHARS)}), cosig: Some(vec![2; 64]), ..held.clone() };
        // the largest answer: 1,800 four-byte characters still fits
        let big = Frame { body: json!({"text": "𝔸".repeat(ANSWER_MAX_CHARS)}), ..answer.clone() };
        for f in [ask("when are you free?"), held, closed, answer, big] {
            let p = pad(&f).unwrap();
            assert_eq!(p.len(), FRONT_DESK_SIZE);
            assert_eq!(unpad(&p).unwrap(), f);
        }
    }

    #[test]
    fn other_messages_pad_to_buckets() {
        let tok = Frame { kind: Kind::DeliveryToken, id: new_id(), re: None, to: None, at: 1,
                          body: json!({"token": b64(&[3; 32])}), cosig: None };
        assert_eq!(pad(&tok).unwrap().len(), 512);
        let kp = Frame { kind: Kind::Keypackage, body: json!({"kp": b64(&[1; 2900])}), ..tok.clone() };
        assert_eq!(pad(&kp).unwrap().len(), 4096);
    }

    #[test]
    fn padding_is_checked() {
        let mut p = pad(&ask("hi")).unwrap();
        *p.last_mut().unwrap() = 1;
        assert_eq!(unpad(&p), Err(FrameError::Padding));
        let p = pad(&ask("hi")).unwrap();
        assert_eq!(unpad(&p[..4096]), Err(FrameError::Padding));
    }

    #[test]
    fn schemas_are_closed() {
        assert_eq!(Frame::from_value(&json!({"v":1,"type":"run.tool","id":new_id(),"at":1,"body":{}})),
                   Err(FrameError::UnknownType));
        let mut v = ask("x").to_value();
        v["body"]["intent"] = json!("availability");
        assert!(Frame::from_value(&v).is_err());
        let mut v = ask("x").to_value();
        v.as_object_mut().unwrap().remove("cosig");
        assert_eq!(Frame::from_value(&v), Err(FrameError::NoCosig));
        assert!(Frame::from_value(&ask(&"a".repeat(ASK_MAX_CHARS + 1)).to_value()).is_err());
        let held = json!({"v":1,"type":"ask.held","id":new_id(),"at":1,"body":{}});
        assert!(Frame::from_value(&held).is_err(), "ask.held needs re");
    }

    /// federation/vectors/cosig.json, made in Python from frontdesk/proto.py (desk-core's side of the check): the
    /// same bytes to co-sign, and a co-signature over them that verifies here.
    #[test]
    fn cosig_input_matches_the_python_vector() {
        let v: Value = serde_json::from_str(include_str!("../../vectors/cosig.json")).unwrap();
        let root = crate::crypto::unb64(v["root_pub"].as_str().unwrap()).unwrap();
        let cases = v["cases"].as_array().unwrap();
        assert_eq!(cases.len(), 2);
        for c in cases {
            let mut fv = c["frame"].clone();
            fv["cosig"] = c["cosig"].clone();
            let f = Frame::from_value(&fv).unwrap();
            let group = crate::crypto::unb64(c["group"].as_str().unwrap()).unwrap();
            let to: Vec<String> = c["to"].as_array().unwrap().iter().map(|s| s.as_str().unwrap().to_owned()).collect();
            let input = f.cosig_input(&group, &to);
            assert_eq!(hex::encode(&input), c["input_hex"].as_str().unwrap());
            assert!(crate::crypto::ed25519_verify(&root, &input, f.cosig.as_ref().unwrap()));
            assert!(!crate::crypto::ed25519_verify(&root, &f.cosig_input(&group, &to[..1]), f.cosig.as_ref().unwrap())
                    || to.len() == 1);
        }
    }

    #[test]
    fn cosig_input_binds_every_field() {
        let f = ask("x");
        let base = f.cosig_input(b"g", &["b".repeat(64)]);
        assert_ne!(base, f.cosig_input(b"h", &["b".repeat(64)]));
        assert_ne!(base, f.cosig_input(b"g", &["c".repeat(64)]));
        let mut g = f.clone();
        g.re = Some(new_id());
        assert_ne!(base, g.cosig_input(b"g", &["b".repeat(64)]));
        let mut g = f.clone();
        g.at += 1;
        assert_ne!(base, g.cosig_input(b"g", &["b".repeat(64)]));
        let mut g = f.clone();
        g.body["text"] = json!("y");
        assert_ne!(base, g.cosig_input(b"g", &["b".repeat(64)]));
        // the co-signature itself is not part of what it signs
        let mut g = f.clone();
        g.cosig = Some(vec![9; 64]);
        assert_eq!(base, g.cosig_input(b"g", &["b".repeat(64)]));
    }

    const KINDS: [Kind; 11] = [Kind::Ask, Kind::AskHeld, Kind::Answer, Kind::AskClosed, Kind::Proposal, Kind::ProposalReply,
                               Kind::KeypackageRequest, Kind::Keypackage, Kind::DeliveryToken, Kind::EndpointMoved, Kind::Cover];

    #[test]
    fn every_kind_parses_from_its_name() {
        for k in KINDS {
            assert_eq!(Kind::parse(k.as_str()), Some(k));
        }
        assert_eq!(Kind::parse("Ask"), None);
    }

    fn body_ok(kind: Kind, body: Value) -> bool {
        check_body(kind, &body).is_ok()
    }

    #[test]
    fn ask_lang_and_tz_are_bounded() {
        let ask = |extra: Value| {
            let mut b = json!({"text": "hi", "owner_only": true});
            for (k, v) in extra.as_object().unwrap() {
                b[k] = v.clone();
            }
            body_ok(Kind::Ask, b)
        };
        assert!(ask(json!({})));
        assert!(ask(json!({"lang": "en-GB", "tz": "Europe/Berlin"})));
        assert!(ask(json!({"lang": format!("x-{}", "a".repeat(33))})), "35 characters");
        for bad in [json!(""), json!("a".repeat(36)), json!("en_GB"), json!("en GB"), json!(5)] {
            assert!(!ask(json!({ "lang": bad })), "lang {bad}");
        }
        assert!(ask(json!({"tz": "a".repeat(64)})));
        for bad in [json!(""), json!("a".repeat(65)), json!(5)] {
            assert!(!ask(json!({ "tz": bad })), "tz {bad}");
        }
        assert!(!body_ok(Kind::Ask, json!({"text": "hi"})), "owner_only is required");
        assert!(!body_ok(Kind::Ask, json!({"text": "hi", "owner_only": "no"})));
        assert!(!body_ok(Kind::Ask, json!({"text": "", "owner_only": true})));
    }

    #[test]
    fn slots_are_one_to_three_real_times() {
        let p = |slots: Value| body_ok(Kind::Proposal, json!({ "slots": slots }));
        let r = |slots: Value| body_ok(Kind::ProposalReply, json!({ "slots": slots }));
        assert!(p(json!([[1, 30]])));
        assert!(p(json!([[1, 1], [2, 1440], [3, 60]])));
        assert!(!p(json!([[1, 1], [2, 1440], [3, 60], [4, 60]])), "four slots");
        assert!(!r(json!([[1, 1], [2, 1440], [3, 60], [4, 60]])), "four slots in a reply");
        assert!(!p(json!([])), "a proposal proposes something");
        assert!(r(json!([])), "a reply may decline every slot");
        assert!(r(json!([[5, 45]])));
        for bad in [json!([0, 30]), json!([-1, 30]), json!([1, 0]), json!([1, 1441]), json!([1, 30, 9]), json!([1]), json!("x")] {
            assert!(!p(json!([bad])), "slot {bad}");
        }
        assert!(!body_ok(Kind::Proposal, json!({})));
    }

    #[test]
    fn keypackages_tokens_and_endpoints_are_bounded() {
        let kp = |n: usize| body_ok(Kind::Keypackage, json!({"kp": b64(&vec![1; n])}));
        assert!(kp(1) && kp(6000));
        assert!(!kp(0) && !kp(6001));
        let tok = |n: usize| body_ok(Kind::DeliveryToken, json!({"token": b64(&vec![1; n])}));
        assert!(tok(32));
        assert!(!tok(31) && !tok(33));
        let ep = "https://fed.example.org/federation/v1";
        let moved = |e: &str, n: usize| body_ok(Kind::EndpointMoved, json!({"endpoint": e, "statement": b64(&vec![1; n])}));
        assert!(moved(ep, 64));
        assert!(!moved("http://fed.example.org/federation/v1", 64));
        assert!(!moved(ep, 63) && !moved(ep, 65));
        for k in [Kind::AskHeld, Kind::AskClosed, Kind::Cover, Kind::KeypackageRequest] {
            assert!(body_ok(k, json!({})));
            assert!(!body_ok(k, json!({"x": 1})));
        }
        assert!(!body_ok(Kind::Answer, json!({"text": "a".repeat(ANSWER_MAX_CHARS + 1)})));
    }

    #[test]
    fn ids_are_sixteen_bytes_of_hex_and_at_is_positive() {
        let tok = Frame { kind: Kind::DeliveryToken, id: new_id(), re: None, to: None, at: 1, body: json!({"token": b64(&[3; 32])}), cosig: None };
        Frame::from_value(&tok.to_value()).unwrap();
        for (k, v) in [("id", json!("zz".repeat(16))), ("id", json!("ab".repeat(15))), ("id", json!("AB".repeat(16))),
                       ("re", json!("ab".repeat(15))), ("to", json!("ab".repeat(31))), ("at", json!(0)), ("at", json!(-1)),
                       ("v", json!(2)), ("cosig", json!(b64(&[1; 64])))] {
            let mut v2 = tok.to_value();
            v2[k] = v.clone();
            assert!(Frame::from_value(&v2).is_err(), "{k}={v}");
        }
        let mut with_to = tok.to_value();
        with_to["to"] = json!("ab".repeat(32));
        assert_eq!(Frame::from_value(&with_to).unwrap().to.as_deref(), Some("ab".repeat(32).as_str()));
    }

    #[test]
    fn padded_sizes_count_the_length_prefix() {
        assert_eq!(padded_size(Kind::Ask, FRONT_DESK_SIZE - 4), Ok(FRONT_DESK_SIZE));
        assert_eq!(padded_size(Kind::Ask, FRONT_DESK_SIZE - 3), Err(FrameError::TooLarge));
        assert_eq!(padded_size(Kind::Keypackage, 508), Ok(512));
        assert_eq!(padded_size(Kind::Keypackage, 509), Ok(2048));
        assert_eq!(padded_size(Kind::Keypackage, 2044), Ok(2048));
        assert_eq!(padded_size(Kind::Keypackage, 2045), Ok(4096));
        assert_eq!(padded_size(Kind::Keypackage, 16 * 2048 - 4), Ok(16 * 2048));
        assert_eq!(padded_size(Kind::Keypackage, 16 * 2048 - 3), Err(FrameError::TooLarge));
    }

    #[test]
    fn unpad_refuses_short_and_overlong_prefixes() {
        for n in 0..4 {
            assert_eq!(unpad(&vec![0; n]), Err(FrameError::Padding), "{n} bytes");
        }
        // a zero length reaches the frame decoder, which finds nothing there
        assert_eq!(unpad(&[0, 0, 0, 0]), Err(FrameError::Malformed("not dCBOR")));
        let p = pad(&ask("hi")).unwrap();
        for n in [p.len() - 3, p.len(), p.len() + 4, u32::MAX as usize] {
            let mut q = p.clone();
            q[..4].copy_from_slice(&(n as u32).to_be_bytes());
            assert_eq!(unpad(&q), Err(FrameError::Padding), "length {n}");
        }
    }

    #[test]
    fn a_frame_that_fills_its_bucket_exactly_needs_no_zeros() {
        let base = Frame { kind: Kind::Keypackage, id: new_id(), re: None, to: None, at: 1, body: json!({}), cosig: None };
        let f = (1..400)
            .flat_map(|n| [None, Some("ab".repeat(32))].map(|to| Frame { to, body: json!({"kp": b64(&vec![1; n])}), ..base.clone() }))
            .find(|f| f.encode().len() == 508)
            .expect("some keypackage frame encodes to 508 bytes");
        let p = pad(&f).unwrap();
        assert_eq!(p.len(), 512);
        assert_eq!(unpad(&p).unwrap(), f);
    }
}

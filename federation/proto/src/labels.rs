// SPDX-License-Identifier: AGPL-3.0-only
//! Domain-separation labels. Every signature federation or fed-signer makes or checks is over
//! `label ‖ 0x00 ‖ message`, with a label from this list, so no signature can pass for another kind.
//! None of them starts with "MLS 1.0 ", the prefix of MLS's own SignWithLabel (RFC 9420 §5.1.2), so
//! nothing signed here can collide with a signature MLS makes with the same leaf key.

pub const LEAF: &str = "suslik-leaf-v1";
pub const COSIG: &str = "suslik-cosig-v1";
pub const OUT_OF_BAND: &str = "suslik-out-of-band-v1";
pub const REVOCATION: &str = "suslik-revocation-v1";

/// Typed root statements (§10.4): each only with an approver signature.
pub fn statement(kind: &str) -> Option<&'static str> {
    Some(match kind {
        "rejoin" => "suslik-statement-rejoin-v1",
        "endpoint.moved" => "suslik-statement-endpoint-moved-v1",
        "root.rotate" => "suslik-statement-root-rotate-v1",
        "welcome" => "suslik-statement-welcome-v1",
        "keypackage.request" => "suslik-statement-keypackage-request-v1",
        _ => return None,
    })
}

pub fn with_label(label: &str, msg: &[u8]) -> Vec<u8> {
    let mut v = Vec::with_capacity(label.len() + 1 + msg.len());
    v.extend_from_slice(label.as_bytes());
    v.push(0);
    v.extend_from_slice(msg);
    v
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn labels_are_distinct_and_never_mls() {
        let mut all = vec![LEAF, COSIG, OUT_OF_BAND, REVOCATION];
        for k in ["rejoin", "endpoint.moved", "root.rotate", "welcome", "keypackage.request"] {
            all.push(statement(k).unwrap());
        }
        let set: std::collections::HashSet<_> = all.iter().collect();
        assert_eq!(set.len(), all.len());
        assert!(all.iter().all(|l| !l.starts_with("MLS 1.0")));
        assert!(statement("anything").is_none());
        // the separator byte stops one label being a prefix trick for another
        assert_ne!(with_label("a", b"bc"), with_label("ab", b"c"));
    }
}

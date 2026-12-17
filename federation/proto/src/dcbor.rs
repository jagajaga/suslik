// SPDX-License-Identifier: AGPL-3.0-only
//! Deterministic CBOR (RFC 8949 §4.2.1) of the JSON subset every signed object uses
//! (frontdesk/PROTOCOL.md): objects with text keys, arrays, text, integers with |n| < 2^53, bool, null.
//! No floats, no byte strings, no tags. Shortest integer heads, definite lengths, map keys sorted
//! bytewise by their encoding.
//!
//! The decoder is the strict inverse: it refuses anything the encoder would not have produced, so a
//! signature over `encode(decode(b))` is a signature over `b`. Every public parser starts here, so it
//! is fuzzed (federation/fuzz) and bounded in depth and size.

use serde_json::{Map, Number, Value};
use thiserror::Error;

pub const MAX_SAFE: i64 = (1i64 << 53) - 1;
pub const MAX_DEPTH: usize = 32;

#[derive(Debug, Error, PartialEq, Eq)]
pub enum DcborError {
    #[error("not in the signed JSON subset: {0}")]
    Subset(&'static str),
    #[error("truncated")]
    Truncated,
    #[error("trailing bytes")]
    Trailing,
    #[error("not deterministic: {0}")]
    NotCanonical(&'static str),
    #[error("too deep")]
    TooDeep,
}

fn head(out: &mut Vec<u8>, major: u8, n: u64) {
    let m = major << 5;
    if n < 24 {
        out.push(m | n as u8);
    } else if n <= 0xff {
        out.push(m | 24);
        out.push(n as u8);
    } else if n <= 0xffff {
        out.push(m | 25);
        out.extend_from_slice(&(n as u16).to_be_bytes());
    } else if n <= 0xffff_ffff {
        out.push(m | 26);
        out.extend_from_slice(&(n as u32).to_be_bytes());
    } else {
        out.push(m | 27);
        out.extend_from_slice(&n.to_be_bytes());
    }
}

/// dCBOR of a JSON value; refuses values outside the subset.
pub fn encode(v: &Value) -> Result<Vec<u8>, DcborError> {
    let mut out = Vec::new();
    enc(v, &mut out, 0)?;
    Ok(out)
}

fn enc(v: &Value, out: &mut Vec<u8>, depth: usize) -> Result<(), DcborError> {
    if depth > MAX_DEPTH {
        return Err(DcborError::TooDeep);
    }
    match v {
        Value::Null => out.push(0xf6),
        Value::Bool(false) => out.push(0xf4),
        Value::Bool(true) => out.push(0xf5),
        Value::Number(n) => {
            let i = n.as_i64().ok_or(DcborError::Subset("number is not an integer"))?;
            if !(-MAX_SAFE..=MAX_SAFE).contains(&i) {
                return Err(DcborError::Subset("integer out of range"));
            }
            if i >= 0 {
                head(out, 0, i as u64)
            } else {
                head(out, 1, (-1 - i) as u64)
            }
        }
        Value::String(s) => {
            head(out, 3, s.len() as u64);
            out.extend_from_slice(s.as_bytes());
        }
        Value::Array(a) => {
            head(out, 4, a.len() as u64);
            for x in a {
                enc(x, out, depth + 1)?;
            }
        }
        Value::Object(m) => {
            let mut entries: Vec<(Vec<u8>, &Value)> = Vec::with_capacity(m.len());
            for (k, x) in m {
                let mut kb = Vec::with_capacity(k.len() + 2);
                head(&mut kb, 3, k.len() as u64);
                kb.extend_from_slice(k.as_bytes());
                entries.push((kb, x));
            }
            entries.sort_by(|a, b| a.0.cmp(&b.0));
            head(out, 5, entries.len() as u64);
            for (kb, x) in entries {
                out.extend_from_slice(&kb);
                enc(x, out, depth + 1)?;
            }
        }
    }
    Ok(())
}

/// Strict decode: the bytes must be exactly what `encode` makes of the result.
pub fn decode(b: &[u8]) -> Result<Value, DcborError> {
    let mut pos = 0;
    let v = dec(b, &mut pos, 0)?;
    if pos != b.len() {
        return Err(DcborError::Trailing);
    }
    Ok(v)
}

fn take<'a>(b: &'a [u8], pos: &mut usize, n: usize) -> Result<&'a [u8], DcborError> {
    let end = pos.checked_add(n).ok_or(DcborError::Truncated)?;
    if end > b.len() {
        return Err(DcborError::Truncated);
    }
    let s = &b[*pos..end];
    *pos = end;
    Ok(s)
}

fn read_head(b: &[u8], pos: &mut usize) -> Result<(u8, u8, u64), DcborError> {
    let ib = take(b, pos, 1)?[0];
    let major = ib >> 5;
    let ai = ib & 0x1f;
    let n = match ai {
        0..=23 => ai as u64,
        24 => {
            let x = take(b, pos, 1)?[0] as u64;
            if x < 24 {
                return Err(DcborError::NotCanonical("long head"));
            }
            x
        }
        25 => {
            let x = u16::from_be_bytes(take(b, pos, 2)?.try_into().unwrap()) as u64;
            if x <= 0xff {
                return Err(DcborError::NotCanonical("long head"));
            }
            x
        }
        26 => {
            let x = u32::from_be_bytes(take(b, pos, 4)?.try_into().unwrap()) as u64;
            if x <= 0xffff {
                return Err(DcborError::NotCanonical("long head"));
            }
            x
        }
        27 => {
            let x = u64::from_be_bytes(take(b, pos, 8)?.try_into().unwrap());
            if x <= 0xffff_ffff {
                return Err(DcborError::NotCanonical("long head"));
            }
            x
        }
        _ => return Err(DcborError::Subset("indefinite length or reserved")),
    };
    Ok((major, ai, n))
}

fn dec(b: &[u8], pos: &mut usize, depth: usize) -> Result<Value, DcborError> {
    if depth > MAX_DEPTH {
        return Err(DcborError::TooDeep);
    }
    let (major, ai, n) = read_head(b, pos)?;
    match major {
        0 => {
            if n > MAX_SAFE as u64 {
                return Err(DcborError::Subset("integer out of range"));
            }
            Ok(Value::Number(Number::from(n as i64)))
        }
        1 => {
            if n >= MAX_SAFE as u64 {
                return Err(DcborError::Subset("integer out of range"));
            }
            Ok(Value::Number(Number::from(-1 - n as i64)))
        }
        3 => {
            let s = take(b, pos, usize::try_from(n).map_err(|_| DcborError::Truncated)?)?;
            let s = std::str::from_utf8(s).map_err(|_| DcborError::Subset("text is not UTF-8"))?;
            Ok(Value::String(s.to_owned()))
        }
        4 => {
            // every item takes at least one byte: refuse counts the input cannot hold before allocating
            if n > (b.len() - *pos) as u64 {
                return Err(DcborError::Truncated);
            }
            let mut a = Vec::with_capacity(n as usize);
            for _ in 0..n {
                a.push(dec(b, pos, depth + 1)?);
            }
            Ok(Value::Array(a))
        }
        5 => {
            if n.saturating_mul(2) > (b.len() - *pos) as u64 {
                return Err(DcborError::Truncated);
            }
            let mut m = Map::new();
            let mut last: Option<Vec<u8>> = None;
            for _ in 0..n {
                let kstart = *pos;
                let (km, _, kn) = read_head(b, pos)?;
                if km != 3 {
                    return Err(DcborError::Subset("map key is not text"));
                }
                let ks = take(b, pos, usize::try_from(kn).map_err(|_| DcborError::Truncated)?)?;
                let key = std::str::from_utf8(ks).map_err(|_| DcborError::Subset("text is not UTF-8"))?;
                let kenc = b[kstart..*pos].to_vec();
                if let Some(prev) = &last {
                    if *prev >= kenc {
                        return Err(DcborError::NotCanonical("map keys unsorted or repeated"));
                    }
                }
                last = Some(kenc);
                let v = dec(b, pos, depth + 1)?;
                m.insert(key.to_owned(), v);
            }
            Ok(Value::Object(m))
        }
        7 => match ai {
            20 => Ok(Value::Bool(false)),
            21 => Ok(Value::Bool(true)),
            22 => Ok(Value::Null),
            _ => Err(DcborError::Subset("float or other simple value")),
        },
        _ => Err(DcborError::Subset("byte string or tag")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn known_encodings() {
        // RFC 8949 Appendix A, restricted to the subset
        let cases: &[(Value, &str)] = &[
            (json!(0), "00"),
            (json!(23), "17"),
            (json!(24), "1818"),
            (json!(1000), "1903e8"),
            (json!(1000000), "1a000f4240"),
            (json!(-1), "20"),
            (json!(-1000), "3903e7"),
            (json!(false), "f4"),
            (json!(true), "f5"),
            (json!(null), "f6"),
            (json!(""), "60"),
            (json!("IETF"), "6449455446"),
            (json!([1, [2, 3], [4, 5]]), "8301820203820405"),
            (json!({"a": 1, "b": [2, 3]}), "a26161016162820203"),
            (json!(MAX_SAFE), "1b001fffffffffffff"),
        ];
        for (v, h) in cases {
            assert_eq!(hex::encode(encode(v).unwrap()), *h, "{v}");
            assert_eq!(&decode(&hex::decode(h).unwrap()).unwrap(), v);
        }
    }

    #[test]
    fn keys_sort_by_encoding_not_by_text() {
        // "z" (1 byte) sorts before "aa" (2 bytes): length is in the head
        let v = json!({"aa": 1, "z": 2});
        assert_eq!(hex::encode(encode(&v).unwrap()), "a2617a0262616101");
    }

    #[test]
    fn refuses_outside_the_subset() {
        assert!(encode(&json!(1.5)).is_err());
        assert!(encode(&json!(MAX_SAFE + 1)).is_err());
        for h in [
            "1817",       // 23 in a long head
            "190017",     // long head
            "a2616201616101", // unsorted keys
            "a2616101616102", // repeated key
            "40",         // byte string
            "c100",       // tag
            "f97e00",     // float
            "9f00ff",     // indefinite array
            "a10100",     // integer key
            "62c328",     // invalid UTF-8
            "0000",       // trailing
            "1b0020000000000000", // 2^53
            "9a7fffffff", // huge count, no items
        ] {
            assert!(decode(&hex::decode(h).unwrap()).is_err(), "{h}");
        }
    }

    #[test]
    fn depth_is_bounded() {
        let mut b = vec![0x81u8; MAX_DEPTH + 2];
        b.push(0);
        assert_eq!(decode(&b), Err(DcborError::TooDeep));
    }
}

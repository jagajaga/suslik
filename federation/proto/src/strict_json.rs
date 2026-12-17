// SPDX-License-Identifier: AGPL-3.0-only
//! JSON input as the other implementations read it: duplicate keys are refused (serde_json would keep the
//! last one silently, so Python and Rust could disagree on what was signed), and so are floats.

use serde::de::{self, DeserializeSeed, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Number, Value};
use std::fmt;

struct Strict(usize);

impl<'de> DeserializeSeed<'de> for Strict {
    type Value = Value;
    fn deserialize<D: de::Deserializer<'de>>(self, d: D) -> Result<Value, D::Error> {
        d.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Strict {
    type Value = Value;
    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a JSON value without floats or repeated keys")
    }
    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_bool<E>(self, b: bool) -> Result<Value, E> {
        Ok(Value::Bool(b))
    }
    fn visit_i64<E>(self, n: i64) -> Result<Value, E> {
        Ok(Value::Number(n.into()))
    }
    fn visit_u64<E: de::Error>(self, n: u64) -> Result<Value, E> {
        i64::try_from(n).map(|n| Value::Number(Number::from(n))).map_err(|_| E::custom("integer too large"))
    }
    fn visit_f64<E: de::Error>(self, _: f64) -> Result<Value, E> {
        Err(E::custom("floats are refused"))
    }
    fn visit_str<E>(self, s: &str) -> Result<Value, E> {
        Ok(Value::String(s.to_owned()))
    }
    fn visit_string<E>(self, s: String) -> Result<Value, E> {
        Ok(Value::String(s))
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut a: A) -> Result<Value, A::Error> {
        if self.0 > crate::dcbor::MAX_DEPTH {
            return Err(de::Error::custom("too deep"));
        }
        let mut v = vec![];
        while let Some(x) = a.next_element_seed(Strict(self.0 + 1))? {
            v.push(x);
        }
        Ok(Value::Array(v))
    }
    fn visit_map<A: MapAccess<'de>>(self, mut a: A) -> Result<Value, A::Error> {
        if self.0 > crate::dcbor::MAX_DEPTH {
            return Err(de::Error::custom("too deep"));
        }
        let mut m = Map::new();
        while let Some(k) = a.next_key::<String>()? {
            let v = a.next_value_seed(Strict(self.0 + 1))?;
            if m.insert(k, v).is_some() {
                return Err(de::Error::custom("a repeated key"));
            }
        }
        Ok(Value::Object(m))
    }
}

pub fn from_slice(b: &[u8]) -> Result<Value, serde_json::Error> {
    let mut d = serde_json::Deserializer::from_slice(b);
    let v = Strict(0).deserialize(&mut d)?;
    d.end()?;
    Ok(v)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn phase_two_dcbor_vectors() {
        let v: Value = serde_json::from_str(include_str!("../../../frontdesk/vectors/dcbor.json")).unwrap();
        for c in v["ok"].as_array().unwrap() {
            let enc = crate::dcbor::encode(&c["json"]).unwrap();
            assert_eq!(hex::encode(&enc), c["cbor_hex"].as_str().unwrap(), "{}", c["json"]);
            assert_eq!(crate::dcbor::decode(&enc).unwrap(), c["json"]);
        }
        for c in v["bad_cbor"].as_array().unwrap() {
            assert!(crate::dcbor::decode(&hex::decode(c["cbor_hex"].as_str().unwrap()).unwrap()).is_err(), "{}", c["why"]);
        }
        for c in v["bad_json"].as_array().unwrap() {
            let refused = match from_slice(c["json"].as_str().unwrap().as_bytes()) {
                Err(_) => true,
                Ok(x) => crate::dcbor::encode(&x).is_err(),
            };
            assert!(refused, "{}", c["why"]);
        }
    }

    #[test]
    fn repeated_keys_and_floats() {
        assert!(from_slice(br#"{"a":1,"a":2}"#).is_err());
        assert!(from_slice(br#"{"a":{"b":1,"b":1}}"#).is_err());
        assert!(from_slice(b"1.0").is_err());
        assert!(from_slice(br#"{"a":[1,"x",null,true]}"#).is_ok());
    }
}

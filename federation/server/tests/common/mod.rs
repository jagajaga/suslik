// SPDX-License-Identifier: AGPL-3.0-only
//! Two Susliks in one test process: each with its own chains (a desk-core stand-in), its own fed-signer and its
//! own two MLS files.
#![allow(dead_code)]

use federation::signer_client::Call;
use federation::Error;
use serde_json::{json, Value};
use std::path::PathBuf;
use std::sync::Mutex;
use suslik_fedproto::chains::testchains::Writer;

pub struct LocalSigner(pub Mutex<fed_signer::Signer>);

impl Call for LocalSigner {
    fn call(&self, req: Value) -> Result<Value, Error> {
        self.0.lock().unwrap().handle(&req).map_err(|e| Error::Signer(e.0))
    }
}

pub struct Side {
    pub name: &'static str,
    pub dir: PathBuf,
    pub chains: Writer,
    pub signer: LocalSigner,
    pub fp: String,
    pub endpoint: String,
}

impl Side {
    pub fn new(name: &'static str) -> Self {
        let dir = std::env::temp_dir().join(format!("fed-{name}-{}", rand::random::<u64>()));
        let endpoint = format!("https://fed.{name}.example/federation/v1");
        let mut chains = Writer::new(&dir.join("circles"));
        let s = fed_signer::Signer::open(fed_signer::Config {
            key_dir: dir.join("signer"),
            circles_dir: dir.join("circles"),
            endpoint: endpoint.clone(),
        })
        .unwrap();
        let fp = s.fp();
        chains.append("askers", "root.pin", &fp, json!({}));
        Self { name, dir, chains, signer: LocalSigner(Mutex::new(s)), fp, endpoint }
    }

    pub fn db(&self) -> federation::store::Db {
        federation::store::Db::open(&self.dir.join("mls-durable"), &self.dir.join("mls-secrets")).unwrap()
    }

    /// The owner binds the other Suslik to a person (asker.peer in the askers chain).
    pub fn bind(&mut self, other_fp: &str, person: &str) {
        self.chains.append("askers", "asker.peer", &format!("as_{person}"), json!({"person": person, "root": other_fp}));
    }
}

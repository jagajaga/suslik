// SPDX-License-Identifier: AGPL-3.0-only
//! The only MLS state in the stack, in two SQLite files (docs/CIRCLES.md §10.10):
//!
//!   mls-durable/state.db   groups, members, verified peers, the public half of openmls' group state,
//!                          the hub's commit log, a metadata-only log (backed up)
//!   mls-secrets/state.db   epoch and message secrets, leaf HPKE and signature private keys, KeyPackage private
//!                          keys, delivery tokens, and every plaintext: inbound asks and answers, open-ask state,
//!                          the send queues (never backed up)
//!
//! Both are in rollback-journal mode and the secrets file is ATTACHed, so processing a message and its state change
//! commit as one transaction across both files: a crash in the middle leaves the old state, and the sender, not yet
//! acknowledged, sends again.
//!
//! openmls' SQLite provider keeps everything in one schema, so its secret tables live only in the attached file
//! (unqualified names resolve there once `main` has none), and `openmls_group_data`, which mixes public and secret
//! rows, is a TEMP view over a public table and a secret one, with INSTEAD OF triggers that route each row by its
//! `data_type`. `tests/store.rs` pins that no secret ever reaches the durable file.

use openmls_libcrux_crypto::CryptoProvider;
use openmls_sqlite_storage::{Codec, SqliteStorageProvider};
use openmls_traits::OpenMlsProvider;
use rusqlite::{params, Connection, OptionalExtension};
use std::path::{Path, PathBuf};

#[derive(Default)]
pub struct JsonCodec;

impl Codec for JsonCodec {
    type Error = serde_json::Error;
    fn to_vec<T: serde::Serialize>(value: &T) -> Result<Vec<u8>, Self::Error> {
        serde_json::to_vec(value)
    }
    fn from_slice<T: serde::de::DeserializeOwned>(slice: &[u8]) -> Result<T, Self::Error> {
        serde_json::from_slice(slice)
    }
}

pub type Storage<'a> = SqliteStorageProvider<JsonCodec, &'a Connection>;

/// openmls' view of our state: libcrux crypto (X-Wing) and the two-file SQLite storage.
pub struct Provider<'a> {
    pub crypto: &'a CryptoProvider,
    pub storage: Storage<'a>,
}

impl<'a> OpenMlsProvider for Provider<'a> {
    type CryptoProvider = CryptoProvider;
    type RandProvider = CryptoProvider;
    type StorageProvider = Storage<'a>;

    fn storage(&self) -> &Self::StorageProvider {
        &self.storage
    }
    fn crypto(&self) -> &Self::CryptoProvider {
        self.crypto
    }
    fn rand(&self) -> &Self::RandProvider {
        self.crypto
    }
}

/// openmls' secret tables (openmls_sqlite_storage 0.3.0, migrations V1–V2), created only in the secrets file.
const SECRET_TABLES: &[(&str, &str)] = &[
    ("openmls_encryption_keys", "CREATE TABLE IF NOT EXISTS secrets.openmls_encryption_keys (provider_version INTEGER NOT NULL, public_key BLOB PRIMARY KEY, key_pair BLOB NOT NULL)"),
    ("openmls_epoch_keys_pairs", "CREATE TABLE IF NOT EXISTS secrets.openmls_epoch_keys_pairs (provider_version INTEGER NOT NULL, group_id BLOB NOT NULL, epoch_id BLOB NOT NULL, leaf_index INTEGER NOT NULL, key_pairs BLOB NOT NULL, PRIMARY KEY (group_id, epoch_id, leaf_index))"),
    ("openmls_key_packages", "CREATE TABLE IF NOT EXISTS secrets.openmls_key_packages (provider_version INTEGER NOT NULL, key_package_ref BLOB PRIMARY KEY, key_package BLOB NOT NULL)"),
    ("openmls_psks", "CREATE TABLE IF NOT EXISTS secrets.openmls_psks (provider_version INTEGER NOT NULL, psk_id BLOB PRIMARY KEY, psk_bundle BLOB NOT NULL)"),
    ("openmls_signature_keys", "CREATE TABLE IF NOT EXISTS secrets.openmls_signature_keys (provider_version INTEGER NOT NULL, public_key BLOB PRIMARY KEY, signature_key BLOB NOT NULL)"),
];

/// openmls group data rows that hold secrets.
pub const SECRET_GROUP_DATA: &[&str] = &["message_secrets", "group_epoch_secrets", "resumption_psk_store"];

const OUR_SCHEMA: &str = r#"
CREATE TABLE IF NOT EXISTS main.fed_meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS main.groups (
  gid BLOB PRIMARY KEY, role TEXT NOT NULL, state TEXT NOT NULL, hub_fp TEXT NOT NULL, person TEXT,
  created_at INTEGER NOT NULL, tip INTEGER NOT NULL DEFAULT 0, needs_update INTEGER NOT NULL DEFAULT 0,
  last_update_at INTEGER NOT NULL DEFAULT 0, sent_since_update INTEGER NOT NULL DEFAULT 0,
  cert_not_after INTEGER NOT NULL DEFAULT 0, alert TEXT);
CREATE TABLE IF NOT EXISTS main.members (
  gid BLOB NOT NULL, leaf INTEGER NOT NULL, fp TEXT NOT NULL, root BLOB NOT NULL, endpoint TEXT NOT NULL,
  how TEXT NOT NULL, PRIMARY KEY (gid, leaf));
CREATE TABLE IF NOT EXISTS main.peers (
  fp TEXT PRIMARY KEY, root BLOB NOT NULL, endpoint TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0,
  blocked INTEGER NOT NULL DEFAULT 0, paired_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS main.invites (
  token_hash TEXT PRIMARY KEY, gid BLOB NOT NULL, expires INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS main.hub_commits (gid BLOB NOT NULL, epoch INTEGER NOT NULL, msg BLOB NOT NULL, PRIMARY KEY (gid, epoch));
CREATE TABLE IF NOT EXISTS main.my_tokens (gid BLOB NOT NULL, token_hash TEXT NOT NULL, epoch INTEGER NOT NULL, PRIMARY KEY (gid, token_hash));
-- a quarantined group this Suslik's owner asked to rejoin (peer.rejoin): only then does a Welcome for it count
CREATE TABLE IF NOT EXISTS main.rejoins_asked (gid BLOB PRIMARY KEY, asked_at INTEGER NOT NULL);
-- delivery is idempotent: each accepted MLS message's hash, and each frame id with its hash, kept for the sender's
-- retry window plus ask_ttl, in the same transaction as the MLS state that processed them
CREATE TABLE IF NOT EXISTS main.seen_wire (gid BLOB NOT NULL, h TEXT NOT NULL, at INTEGER NOT NULL, PRIMARY KEY (gid, h));
CREATE TABLE IF NOT EXISTS main.seen_frames (gid BLOB NOT NULL, id TEXT NOT NULL, h TEXT NOT NULL, at INTEGER NOT NULL,
  PRIMARY KEY (gid, id));
CREATE TABLE IF NOT EXISTS main.cards (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, gid BLOB, peer_fp TEXT, created_at INTEGER NOT NULL,
  payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open');
CREATE TABLE IF NOT EXISTS main.meta_log (at INTEGER NOT NULL, kind TEXT NOT NULL, gid BLOB, detail TEXT);
CREATE TABLE IF NOT EXISTS main.counters (name TEXT PRIMARY KEY, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS main.approvals_used (k TEXT PRIMARY KEY, at INTEGER NOT NULL);

CREATE TABLE IF NOT EXISTS secrets.peer_tokens (gid BLOB NOT NULL, fp TEXT NOT NULL, token BLOB NOT NULL, PRIMARY KEY (gid, fp));
CREATE TABLE IF NOT EXISTS secrets.inbox (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, gid BLOB NOT NULL, peer_fp TEXT NOT NULL, frame BLOB NOT NULL,
  received_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS secrets.outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, gid BLOB, dest TEXT NOT NULL, path TEXT NOT NULL, body BLOB NOT NULL,
  not_before INTEGER NOT NULL, next_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL, kind TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS secrets.open_asks (
  gid BLOB NOT NULL, id TEXT NOT NULL, peer_fp TEXT NOT NULL, received_at INTEGER NOT NULL, held_at INTEGER NOT NULL,
  close_at INTEGER NOT NULL, held_sent INTEGER NOT NULL DEFAULT 0, answered INTEGER NOT NULL DEFAULT 0,
  frame BLOB NOT NULL, PRIMARY KEY (gid, id));
CREATE TABLE IF NOT EXISTS secrets.pending_frames (
  id INTEGER PRIMARY KEY AUTOINCREMENT, gid BLOB NOT NULL, frame BLOB NOT NULL, send_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS secrets.outgoing_asks (
  gid BLOB NOT NULL, id TEXT NOT NULL, peer_fp TEXT NOT NULL, sent_at INTEGER NOT NULL, state TEXT NOT NULL,
  PRIMARY KEY (gid, id));
-- every answer handed over, by its frame id: the frame's own minute (written before fed-signer is asked, so a repeat is
-- the very same frame), and once queued (gid, send_at) the reply desk-core got, which a repeat gets again
CREATE TABLE IF NOT EXISTS secrets.handed_answers (
  id TEXT PRIMARY KEY, peer_fp TEXT NOT NULL, re TEXT NOT NULL, body_h TEXT NOT NULL, frame_at INTEGER NOT NULL,
  gid BLOB, send_at INTEGER, at INTEGER NOT NULL);
"#;

pub struct Db {
    pub conn: Connection,
    pub crypto: CryptoProvider,
    pub durable: PathBuf,
    pub secrets: PathBuf,
}

#[derive(Debug, thiserror::Error)]
pub enum StoreError {
    #[error("sqlite: {0}")]
    Sql(#[from] rusqlite::Error),
    #[error("migrations: {0}")]
    Migrate(String),
    #[error("crypto: {0:?}")]
    Crypto(openmls_traits::types::CryptoError),
}

impl Db {
    /// Open (and on first use create) both files under their own directories.
    pub fn open(durable_dir: &Path, secrets_dir: &Path) -> Result<Self, StoreError> {
        std::fs::create_dir_all(durable_dir).map_err(|e| StoreError::Migrate(e.to_string()))?;
        std::fs::create_dir_all(secrets_dir).map_err(|e| StoreError::Migrate(e.to_string()))?;
        let durable = durable_dir.join("state.db");
        let secrets = secrets_dir.join("state.db");
        let mut conn = Connection::open(&durable)?;
        conn.execute_batch("PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL; PRAGMA secure_delete=ON;")?;
        conn.execute("ATTACH DATABASE ?1 AS secrets", params![secrets.to_string_lossy()])?;
        conn.execute_batch("PRAGMA secrets.journal_mode=DELETE; PRAGMA secrets.synchronous=FULL; PRAGMA secrets.secure_delete=ON;")?;
        // openmls' own migrations create every table in main; ours then move the secret ones out
        {
            let mut sp: SqliteStorageProvider<JsonCodec, &mut Connection> = SqliteStorageProvider::new(&mut conn);
            sp.run_migrations().map_err(|e| StoreError::Migrate(e.to_string()))?;
        }
        Self::split(&conn)?;
        conn.execute_batch(OUR_SCHEMA)?;
        // The secrets file is not backed up, desk-core's receive cursor is: a fresh inbox numbers on from the clock, so
        // what arrives after a restore is above any cursor kept from before it.
        conn.execute(
            "INSERT INTO secrets.sqlite_sequence (name, seq) SELECT 'inbox', ?1
             WHERE NOT EXISTS (SELECT 1 FROM secrets.sqlite_sequence WHERE name = 'inbox')",
            params![crate::now_ms()],
        )?;
        let crypto = CryptoProvider::new().map_err(StoreError::Crypto)?;
        Ok(Self { conn, crypto, durable, secrets })
    }

    fn table_in(conn: &Connection, schema: &str, name: &str) -> Result<bool, rusqlite::Error> {
        let q = format!("SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?1");
        Ok(conn.query_row(&q, params![name], |_| Ok(())).optional()?.is_some())
    }

    fn split(conn: &Connection) -> Result<(), StoreError> {
        let tx = conn.unchecked_transaction()?;
        for (name, ddl) in SECRET_TABLES {
            tx.execute_batch(ddl)?;
            if Self::table_in(&tx, "main", name)? {
                tx.execute_batch(&format!("INSERT OR REPLACE INTO secrets.{name} SELECT * FROM main.{name}; DROP TABLE main.{name};"))?;
            }
        }
        tx.execute_batch(
            "CREATE TABLE IF NOT EXISTS secrets.openmls_group_data_sec (provider_version INTEGER NOT NULL, group_id BLOB NOT NULL, \
             data_type TEXT NOT NULL, group_data BLOB NOT NULL, PRIMARY KEY (group_id, data_type));",
        )?;
        let list = SECRET_GROUP_DATA.iter().map(|t| format!("'{t}'")).collect::<Vec<_>>().join(",");
        if Self::table_in(&tx, "main", "openmls_group_data")? {
            tx.execute_batch(&format!(
                "CREATE TABLE IF NOT EXISTS main.openmls_group_data_pub (provider_version INTEGER NOT NULL, group_id BLOB NOT NULL, \
                 data_type TEXT NOT NULL, group_data BLOB NOT NULL, PRIMARY KEY (group_id, data_type));
                 INSERT OR REPLACE INTO main.openmls_group_data_pub SELECT * FROM main.openmls_group_data WHERE data_type NOT IN ({list});
                 INSERT OR REPLACE INTO secrets.openmls_group_data_sec SELECT * FROM main.openmls_group_data WHERE data_type IN ({list});
                 DROP TABLE main.openmls_group_data;"
            ))?;
        }
        tx.commit()?;
        // TEMP objects live per connection and may name tables of any schema
        conn.execute_batch(&format!(
            "CREATE TEMP VIEW IF NOT EXISTS openmls_group_data AS
               SELECT provider_version, group_id, data_type, group_data FROM openmls_group_data_pub
               UNION ALL SELECT provider_version, group_id, data_type, group_data FROM openmls_group_data_sec;
             CREATE TEMP TRIGGER IF NOT EXISTS openmls_group_data_ins INSTEAD OF INSERT ON openmls_group_data BEGIN
               INSERT OR REPLACE INTO openmls_group_data_pub (provider_version, group_id, data_type, group_data)
                 SELECT NEW.provider_version, NEW.group_id, NEW.data_type, NEW.group_data WHERE NEW.data_type NOT IN ({list});
               INSERT OR REPLACE INTO openmls_group_data_sec (provider_version, group_id, data_type, group_data)
                 SELECT NEW.provider_version, NEW.group_id, NEW.data_type, NEW.group_data WHERE NEW.data_type IN ({list});
             END;
             CREATE TEMP TRIGGER IF NOT EXISTS openmls_group_data_del INSTEAD OF DELETE ON openmls_group_data BEGIN
               DELETE FROM openmls_group_data_pub WHERE group_id = OLD.group_id AND data_type = OLD.data_type;
               DELETE FROM openmls_group_data_sec WHERE group_id = OLD.group_id AND data_type = OLD.data_type;
             END;"
        ))?;
        Ok(())
    }

    pub fn provider(&self) -> Provider<'_> {
        Provider { crypto: &self.crypto, storage: SqliteStorageProvider::new(&self.conn) }
    }

    /// Run `f` in one IMMEDIATE transaction across both files.
    pub fn atomic<T, E: From<rusqlite::Error>>(&self, f: impl FnOnce(&Self) -> Result<T, E>) -> Result<T, E> {
        self.conn.execute_batch("BEGIN IMMEDIATE")?;
        match f(self) {
            Ok(v) => {
                self.conn.execute_batch("COMMIT")?;
                Ok(v)
            }
            Err(e) => {
                let _ = self.conn.execute_batch("ROLLBACK");
                Err(e)
            }
        }
    }

    pub fn meta_get(&self, k: &str) -> Result<Option<String>, rusqlite::Error> {
        self.conn.query_row("SELECT v FROM fed_meta WHERE k=?1", params![k], |r| r.get(0)).optional()
    }

    pub fn meta_set(&self, k: &str, v: &str) -> Result<(), rusqlite::Error> {
        self.conn.execute("INSERT OR REPLACE INTO fed_meta (k, v) VALUES (?1, ?2)", params![k, v]).map(|_| ())
    }

    pub fn count(&self, name: &str) -> Result<(), rusqlite::Error> {
        self.conn
            .execute("INSERT INTO counters (name, n) VALUES (?1, 1) ON CONFLICT(name) DO UPDATE SET n = n + 1", params![name])
            .map(|_| ())
    }

    pub fn log(&self, kind: &str, gid: Option<&[u8]>, detail: &str) -> Result<(), rusqlite::Error> {
        self.conn
            .execute("INSERT INTO meta_log (at, kind, gid, detail) VALUES (?1, ?2, ?3, ?4)", params![crate::now_s() as i64, kind, gid, detail])
            .map(|_| ())
    }
}

// SPDX-License-Identifier: AGPL-3.0-only
//! How federation reaches other Susliks. In the stack: HTTPS only, only through desk-egress (an HTTP CONNECT
//! proxy that refuses private, loopback, link-local, CGNAT and stack addresses after resolving and pins what it
//! resolved), with federation's own bearer. federation itself is on no network with a route out.
//! Tests swap this for an in-process router per Suslik.

use crate::Error;
use serde_json::Value;
use std::future::Future;
use std::pin::Pin;
use std::time::Duration;
use suslik_fedproto::identity::valid_endpoint;

pub type BoxFut<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Answers are capped like requests: 64 KiB.
pub const MAX_BODY: usize = 64 * 1024;

#[derive(Debug, Clone)]
pub struct Reply {
    pub status: u16,
    pub body: Value,
}

#[derive(Debug, Clone)]
pub struct Request {
    pub method: &'static str,
    /// the peer's endpoint, `https://…/federation/v1`
    pub endpoint: String,
    /// below the endpoint, e.g. `/deliver`
    pub path: String,
    pub bearer: Option<String>,
    pub headers: Vec<(String, String)>,
    pub body: Option<Value>,
}

pub trait Transport: Send + Sync {
    fn send(&self, req: Request) -> BoxFut<'_, Result<Reply, Error>>;
}

pub struct Egress {
    client: reqwest::Client,
}

impl Egress {
    /// `proxy` is desk-egress (`http://desk-egress:3128`), `token` federation's bearer there.
    pub fn new(proxy: &str, token: &str) -> Result<Self, Error> {
        Self::build(proxy, token, None)
    }

    /// The same, also trusting one extra root (the two-stack CI test's local CA; the stack never sets it).
    pub fn with_extra_ca(proxy: &str, token: &str, ca_pem_file: &str) -> Result<Self, Error> {
        let pem = std::fs::read(ca_pem_file).map_err(|e| Error::Net(e.to_string()))?;
        Self::build(proxy, token, Some(reqwest::Certificate::from_pem(&pem).map_err(|e| Error::Net(e.to_string()))?))
    }

    fn build(proxy: &str, token: &str, ca: Option<reqwest::Certificate>) -> Result<Self, Error> {
        let p = reqwest::Proxy::all(proxy).map_err(|e| Error::Net(e.to_string()))?.basic_auth("federation", token);
        let mut b = reqwest::Client::builder();
        if let Some(c) = ca {
            b = b.add_root_certificate(c);
        }
        let client = b
            .proxy(p)
            .https_only(true)
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(20))
            .connect_timeout(Duration::from_secs(10))
            .user_agent("suslik-federation/1")
            .build()
            .map_err(|e| Error::Net(e.to_string()))?;
        Ok(Self { client })
    }
}

impl Transport for Egress {
    fn send(&self, req: Request) -> BoxFut<'_, Result<Reply, Error>> {
        Box::pin(async move {
            if !valid_endpoint(&req.endpoint) {
                return Err(Error::Net("not a federation endpoint".into()));
            }
            let url = format!("{}{}", req.endpoint, req.path);
            let mut rb = match req.method {
                "GET" => self.client.get(&url),
                _ => self.client.post(&url),
            };
            if let Some(t) = &req.bearer {
                rb = rb.bearer_auth(t);
            }
            for (k, v) in &req.headers {
                rb = rb.header(k, v);
            }
            if let Some(b) = &req.body {
                rb = rb.json(b);
            }
            let mut resp = rb.send().await.map_err(|e| Error::Net(e.without_url().to_string()))?;
            let status = resp.status().as_u16();
            let mut buf = Vec::new();
            while let Some(chunk) = resp.chunk().await.map_err(|e| Error::Net(e.without_url().to_string()))? {
                buf.extend_from_slice(&chunk);
                if buf.len() > MAX_BODY {
                    return Err(Error::Net("answer too large".into()));
                }
            }
            let body = if buf.iter().all(|b| b.is_ascii_whitespace()) {
                Value::Null
            } else {
                suslik_fedproto::strict_json::from_slice(&buf).map_err(|_| Error::Net("answer is not JSON".into()))?
            };
            Ok(Reply { status, body })
        })
    }
}

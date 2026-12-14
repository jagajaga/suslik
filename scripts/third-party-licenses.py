#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""THIRD_PARTY_LICENSES.md: every third-party component this tree pins, with its licence.

The dependency set is read from the files that pin it — never kept twice:

    Python packages   the hashed lock files (*requirements*.txt) and `pip install NAME`
                      lines in the Dockerfiles
    Go modules        telegram-backup/tools/*/go.mod (the build list of the two helpers)
    Rust crates       federation/Cargo.lock (the federation service and fed-signer)
    images, programs  scripts/pins.py (images by tag and digest, downloads by checksum)
    Debian packages   `apt-get install` lines in the Dockerfiles

What is NOT derived is the licence of each name: that is the table below, checked by hand
against each upstream (PyPI metadata, the module's LICENSE file, the image's source; for a crate,
the `license` its manifest declares, as `cargo metadata` reports it). A new dependency therefore
fails the check until somebody looks its licence up and adds a row.

    third-party-licenses.py            write THIRD_PARTY_LICENSES.md
    third-party-licenses.py --check    exit 1 when a dependency has no row, or the file is stale
                                       (tests/test_third_party_licenses.py runs this)

Stdlib only.
"""
from __future__ import annotations

import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import pins  # noqa: E402

OUT = "THIRD_PARTY_LICENSES.md"
GO_TOOLS = ("telegram-backup/tools/getmedia", "telegram-backup/tools/getcontacts")
CARGO_LOCKS = {"federation/Cargo.lock": "federation"}
DEV_LOCKS = ("requirements-dev.txt", "requirements-reuse.txt")

# ── licences, looked up by hand (SPDX identifiers) ───────────────────────────────────────
PYPI = {
    "annotated-doc": "MIT", "annotated-types": "MIT", "anthropic": "MIT", "anyascii": "ISC", "anyio": "MIT", "attrs": "MIT",
    "babel": "BSD-3-Clause",
    "bleach": "Apache-2.0", "boolean-py": "BSD-2-Clause", "blessed": "MIT", "certifi": "MPL-2.0", "cffi": "MIT-0",
    "charset-normalizer": "MIT", "click": "BSD-3-Clause", "curl-cffi": "MIT", "cryptography": "Apache-2.0 OR BSD-3-Clause",
    "editor": "MIT", "fastapi": "MIT", "garminconnect": "MIT", "gpsoauth": "MIT", "h11": "MIT", "httpcore": "BSD-3-Clause",
    "httptools": "MIT", "httpx": "BSD-3-Clause", "httpx-sse": "MIT", "idna": "BSD-3-Clause",
    "iniconfig": "MIT", "inquirer": "MIT", "javaobj-py3": "Apache-2.0", "jinja2": "BSD-3-Clause",
    "jinxed": "MPL-2.0", "kernels": "Apache-2.0", "license-expression": "Apache-2.0", "jsonschema": "MIT", "jsonschema-specifications": "MIT",
    "markdown-it-py": "MIT", "markupsafe": "BSD-3-Clause", "mcp": "MIT", "mdurl": "MIT",
    "neo4j": "Apache-2.0 AND Python-2.0", "numpy": "BSD-3-Clause", "onnxruntime": "MIT", "opentelemetry-api": "Apache-2.0", "packaging": "Apache-2.0 OR BSD-2-Clause", "pexpect": "ISC",
    "pluggy": "MIT", "protobuf": "BSD-3-Clause", "ptyprocess": "ISC", "pycparser": "BSD-3-Clause",
    "pycryptodome": "BSD-2-Clause AND Unlicense", "pycryptodomex": "BSD-2-Clause AND Unlicense",
    "pydantic": "MIT", "pydantic-core": "MIT", "pydantic-settings": "MIT", "pygments": "BSD-2-Clause",
    "pyjwt": "MIT", "pytest": "MIT", "python-debian": "GPL-2.0-or-later", "python-dotenv": "BSD-3-Clause",
    "python-magic": "MIT", "python-multipart": "Apache-2.0",
    "pytz": "MIT", "pyyaml": "MIT", "readchar": "MIT", "referencing": "MIT", "requests": "Apache-2.0",
    "reuse": "Apache-2.0 AND CC0-1.0 AND CC-BY-SA-4.0 AND GPL-3.0-or-later", "rich": "MIT", "rpds-py": "MIT", "ruff": "MIT", "tree-sitter": "MIT", "tree-sitter-javascript": "MIT", "runs": "MIT", "sherpa-onnx": "Apache-2.0", "sse-starlette": "BSD-3-Clause",
    "starlette": "BSD-3-Clause", "timezonefinder": "MIT", "tomlkit": "MIT", "tqdm": "MPL-2.0 AND MIT", "typing-extensions": "PSF-2.0",
    "typing-inspection": "MIT", "ua-generator": "Apache-2.0", "urllib3": "MIT", "uvicorn": "BSD-3-Clause", "uvloop": "MIT OR Apache-2.0",
    "wa-crypt-tools": "GPL-3.0-or-later", "wabdd": "Apache-2.0", "watchfiles": "MIT", "wcwidth": "MIT",
    "weasyprint": "BSD-3-Clause",
    "webencodings": "BSD-3-Clause", "websockets": "BSD-3-Clause", "whatsapp-chat-exporter": "MIT",
    "xmod": "MIT",
    # the local embedder (embedder/requirements.txt)
    "cloudpickle": "BSD-3-Clause", "filelock": "MIT", "fsspec": "BSD-3-Clause", "hf-xet": "Apache-2.0",
    "httpcore2": "BSD-3-Clause", "httpx2": "BSD-3-Clause", "huggingface-hub": "Apache-2.0",
    "joblib": "BSD-3-Clause", "mpmath": "BSD-3-Clause", "narwhals": "MIT", "networkx": "BSD-3-Clause",
    "regex": "Apache-2.0 AND CNRI-Python", "safetensors": "Apache-2.0", "scikit-learn": "BSD-3-Clause",
    "scipy": "BSD-3-Clause", "sentence-transformers": "Apache-2.0", "setuptools": "MIT",
    "shellingham": "ISC", "sympy": "BSD-3-Clause", "threadpoolctl": "BSD-3-Clause",
    "tokenizers": "Apache-2.0",
    "torch": "BSD-3-Clause AND Apache-2.0 AND MIT AND BSD-2-Clause AND BSL-1.0 AND ISC AND Zlib",
    "transformers": "Apache-2.0", "truststore": "MIT", "typer": "MIT",
}
GO = {
    "github.com/andybalholm/brotli": "MIT", "github.com/cenkalti/backoff/v4": "MIT", "github.com/cespare/xxhash/v2": "MIT",
    "github.com/coder/websocket": "ISC", "github.com/dlclark/regexp2": "MIT", "github.com/fatih/color": "MIT",
    "github.com/ghodss/yaml": "MIT AND BSD-3-Clause", "github.com/go-faster/errors": "BSD-3-Clause",
    "github.com/go-faster/jx": "MIT", "github.com/go-faster/xor": "BSD-3-Clause",
    "github.com/go-faster/yaml": "Apache-2.0 AND MIT", "github.com/google/uuid": "BSD-3-Clause",
    "github.com/gotd/ige": "MIT", "github.com/gotd/log": "Apache-2.0", "github.com/gotd/neo": "BSD-3-Clause", "github.com/gotd/td": "MIT",
    "github.com/klauspost/compress": "Apache-2.0 AND BSD-3-Clause AND MIT", "github.com/kr/pretty": "MIT",
    "github.com/mattn/go-colorable": "MIT", "github.com/mattn/go-isatty": "MIT",
    "github.com/ogen-go/ogen": "Apache-2.0", "github.com/refraction-networking/utls": "BSD-3-Clause",
    "github.com/segmentio/asm": "MIT",
    "github.com/shopspring/decimal": "MIT", "github.com/yuin/goldmark": "MIT", "go.etcd.io/bbolt": "MIT",
    "go.opentelemetry.io/otel": "Apache-2.0", "go.opentelemetry.io/otel/metric": "Apache-2.0",
    "go.opentelemetry.io/otel/trace": "Apache-2.0", "go.uber.org/atomic": "MIT",
    "go.uber.org/multierr": "MIT", "go.uber.org/zap": "MIT", "golang.org/x/crypto": "BSD-3-Clause",
    "golang.org/x/exp": "BSD-3-Clause", "golang.org/x/mod": "BSD-3-Clause", "golang.org/x/net": "BSD-3-Clause",
    "golang.org/x/sync": "BSD-3-Clause", "golang.org/x/sys": "BSD-3-Clause", "golang.org/x/text": "BSD-3-Clause",
    "golang.org/x/tools": "BSD-3-Clause", "gopkg.in/check.v1": "BSD-2-Clause",
    "gopkg.in/yaml.v2": "Apache-2.0 AND MIT", "rsc.io/qr": "BSD-3-Clause",
}
# Rust crates (federation/Cargo.lock): each crate's declared `license` (`cargo metadata --format-version 1`), with the
# old "/" read as OR. Regenerate a row from there when a crate moves; never guess one.
CRATES = {
    "aead": "MIT OR Apache-2.0", "aes": "MIT OR Apache-2.0", "aes-gcm": "Apache-2.0 OR MIT",
    "aho-corasick": "Unlicense OR MIT", "async-trait": "MIT OR Apache-2.0", "atomic-waker": "Apache-2.0 OR MIT",
    "autocfg": "Apache-2.0 OR MIT", "axum": "MIT", "axum-core": "MIT", "base16ct": "Apache-2.0 OR MIT",
    "base64": "MIT OR Apache-2.0", "base64ct": "Apache-2.0 OR MIT", "bindgen": "BSD-3-Clause",
    "bitflags": "MIT OR Apache-2.0", "block-buffer": "MIT OR Apache-2.0", "bumpalo": "MIT OR Apache-2.0",
    "bytes": "MIT", "cc": "MIT OR Apache-2.0", "cexpr": "Apache-2.0 OR MIT", "cfg-if": "MIT OR Apache-2.0",
    "cfg_aliases": "MIT", "chacha20": "MIT OR Apache-2.0", "chacha20poly1305": "Apache-2.0 OR MIT",
    "cipher": "MIT OR Apache-2.0", "clang-sys": "Apache-2.0", "cmov": "Apache-2.0 OR MIT",
    "const-oid": "Apache-2.0 OR MIT", "core-models": "Apache-2.0", "cpufeatures": "MIT OR Apache-2.0",
    "crabgrind": "MIT", "crossbeam-deque": "MIT OR Apache-2.0", "crossbeam-epoch": "MIT OR Apache-2.0",
    "crossbeam-utils": "MIT OR Apache-2.0", "crypto-bigint": "Apache-2.0 OR MIT",
    "crypto-common": "MIT OR Apache-2.0", "ctr": "MIT OR Apache-2.0", "ctutils": "Apache-2.0 OR MIT",
    "curve25519-dalek": "BSD-3-Clause", "curve25519-dalek-derive": "MIT OR Apache-2.0", "data-encoding": "MIT",
    "der": "Apache-2.0 OR MIT", "deranged": "MIT OR Apache-2.0", "digest": "MIT OR Apache-2.0",
    "displaydoc": "MIT OR Apache-2.0", "ecdsa": "Apache-2.0 OR MIT", "ed25519": "Apache-2.0 OR MIT",
    "ed25519-dalek": "BSD-3-Clause", "either": "MIT OR Apache-2.0", "elliptic-curve": "Apache-2.0 OR MIT",
    "equivalent": "Apache-2.0 OR MIT", "errno": "MIT OR Apache-2.0", "fallible-iterator": "MIT OR Apache-2.0",
    "fallible-streaming-iterator": "MIT OR Apache-2.0", "ff": "MIT OR Apache-2.0",
    "fiat-crypto": "MIT OR Apache-2.0 OR BSD-1-Clause", "find-msvc-tools": "MIT OR Apache-2.0", "foldhash": "Zlib",
    "form_urlencoded": "MIT OR Apache-2.0", "futures-channel": "MIT OR Apache-2.0",
    "futures-core": "MIT OR Apache-2.0", "futures-task": "MIT OR Apache-2.0", "futures-util": "MIT OR Apache-2.0",
    "generic-array": "MIT", "getrandom": "MIT OR Apache-2.0", "ghash": "Apache-2.0 OR MIT",
    "glob": "MIT OR Apache-2.0", "group": "MIT OR Apache-2.0", "hashbrown": "MIT OR Apache-2.0",
    "hashlink": "MIT OR Apache-2.0", "hax-lib": "Apache-2.0", "hax-lib-macros": "Apache-2.0",
    "hax-lib-macros-types": "Apache-2.0", "heck": "MIT OR Apache-2.0", "hex": "MIT OR Apache-2.0",
    "hkdf": "MIT OR Apache-2.0", "hmac": "MIT OR Apache-2.0", "hpke-rs": "MPL-2.0", "hpke-rs-crypto": "MPL-2.0",
    "hpke-rs-libcrux": "MPL-2.0", "hpke-rs-rust-crypto": "MPL-2.0", "http": "MIT OR Apache-2.0", "http-body": "MIT",
    "http-body-util": "MIT", "httparse": "MIT OR Apache-2.0", "httpdate": "MIT OR Apache-2.0",
    "hybrid-array": "MIT OR Apache-2.0", "hyper": "MIT", "hyper-rustls": "Apache-2.0 OR ISC OR MIT",
    "hyper-util": "MIT", "icu_collections": "Unicode-3.0", "icu_locale_core": "Unicode-3.0",
    "icu_normalizer": "Unicode-3.0", "icu_normalizer_data": "Unicode-3.0", "icu_properties": "Unicode-3.0",
    "icu_properties_data": "Unicode-3.0", "icu_provider": "Unicode-3.0", "idna": "MIT OR Apache-2.0",
    "idna_adapter": "Apache-2.0 OR MIT", "indexmap": "Apache-2.0 OR MIT", "inout": "MIT OR Apache-2.0",
    "ipnet": "MIT OR Apache-2.0", "itertools": "MIT OR Apache-2.0", "itoa": "MIT OR Apache-2.0",
    "js-sys": "MIT OR Apache-2.0", "k256": "Apache-2.0 OR MIT", "keccak": "Apache-2.0 OR MIT",
    "kem": "Apache-2.0 OR MIT", "lazy_static": "MIT OR Apache-2.0", "libc": "MIT OR Apache-2.0",
    "libcrux-aead": "Apache-2.0", "libcrux-aes": "Apache-2.0", "libcrux-chacha20poly1305": "Apache-2.0",
    "libcrux-curve25519": "Apache-2.0", "libcrux-ecdh": "Apache-2.0", "libcrux-ed25519": "Apache-2.0",
    "libcrux-hacl-rs": "Apache-2.0", "libcrux-hkdf": "Apache-2.0", "libcrux-hmac": "Apache-2.0",
    "libcrux-hmac-drbg": "Apache-2.0", "libcrux-intrinsics": "Apache-2.0", "libcrux-kem": "Apache-2.0",
    "libcrux-macros": "Apache-2.0", "libcrux-ml-kem": "Apache-2.0", "libcrux-p256": "Apache-2.0",
    "libcrux-platform": "Apache-2.0", "libcrux-poly1305": "Apache-2.0", "libcrux-secrets": "Apache-2.0",
    "libcrux-sha2": "Apache-2.0", "libcrux-sha3": "Apache-2.0", "libcrux-traits": "Apache-2.0", "libloading": "ISC",
    "libsqlite3-sys": "MIT", "litemap": "Unicode-3.0", "log": "MIT OR Apache-2.0",
    "lru-slab": "MIT OR Apache-2.0 OR Zlib", "matchers": "MIT", "matchit": "MIT AND BSD-3-Clause",
    "memchr": "Unlicense OR MIT", "mime": "MIT OR Apache-2.0", "minimal-lexical": "MIT OR Apache-2.0", "mio": "MIT",
    "ml-dsa": "Apache-2.0 OR MIT", "ml-kem": "Apache-2.0 OR MIT", "module-lattice": "Apache-2.0 OR MIT",
    "nom": "MIT", "num-bigint": "MIT OR Apache-2.0", "num-conv": "MIT OR Apache-2.0",
    "num-integer": "MIT OR Apache-2.0", "num-traits": "MIT OR Apache-2.0", "once_cell": "MIT OR Apache-2.0",
    "opaque-debug": "MIT OR Apache-2.0", "openmls": "MIT", "openmls_basic_credential": "MIT",
    "openmls_libcrux_crypto": "MIT", "openmls_memory_storage": "MIT", "openmls_rust_crypto": "MIT",
    "openmls_serialization_helpers": "MIT", "openmls_sqlite_storage": "MIT", "openmls_test": "MIT",
    "openmls_traits": "MIT", "p256": "Apache-2.0 OR MIT", "p384": "Apache-2.0 OR MIT", "pastey": "MIT OR Apache-2.0",
    "pem-rfc7468": "Apache-2.0 OR MIT", "percent-encoding": "MIT OR Apache-2.0",
    "pin-project-lite": "Apache-2.0 OR MIT", "pkcs8": "Apache-2.0 OR MIT", "pkg-config": "MIT OR Apache-2.0",
    "poly1305": "Apache-2.0 OR MIT", "polyval": "Apache-2.0 OR MIT", "potential_utf": "Unicode-3.0",
    "powerfmt": "MIT OR Apache-2.0", "ppv-lite86": "MIT OR Apache-2.0", "prettyplease": "MIT OR Apache-2.0",
    "primeorder": "Apache-2.0 OR MIT", "proc-macro-error-attr2": "MIT OR Apache-2.0",
    "proc-macro-error2": "MIT OR Apache-2.0", "proc-macro2": "MIT OR Apache-2.0", "quinn": "MIT OR Apache-2.0",
    "quinn-proto": "MIT OR Apache-2.0", "quinn-udp": "MIT OR Apache-2.0", "quote": "MIT OR Apache-2.0",
    "r-efi": "MIT OR Apache-2.0 OR LGPL-2.1-or-later", "rand": "MIT OR Apache-2.0",
    "rand_chacha": "MIT OR Apache-2.0", "rand_core": "MIT OR Apache-2.0", "rand_pcg": "MIT OR Apache-2.0",
    "rayon": "MIT OR Apache-2.0", "rayon-core": "MIT OR Apache-2.0", "refinery": "MIT",
    "refinery-core": "MIT OR Apache-2.0", "refinery-macros": "MIT OR Apache-2.0", "regex": "MIT OR Apache-2.0",
    "regex-automata": "MIT OR Apache-2.0", "regex-syntax": "MIT OR Apache-2.0", "reqwest": "MIT OR Apache-2.0",
    "rfc6979": "Apache-2.0 OR MIT", "ring": "Apache-2.0 AND ISC", "rusqlite": "MIT",
    "rustc-hash": "Apache-2.0 OR MIT", "rustc_version": "MIT OR Apache-2.0", "rustls": "Apache-2.0 OR ISC OR MIT",
    "rustls-pki-types": "MIT OR Apache-2.0", "rustls-webpki": "ISC", "rustversion": "MIT OR Apache-2.0",
    "ryu": "Apache-2.0 OR BSL-1.0", "same-file": "Unlicense OR MIT", "sec1": "Apache-2.0 OR MIT",
    "semver": "MIT OR Apache-2.0", "serde": "MIT OR Apache-2.0", "serde_bytes": "MIT OR Apache-2.0",
    "serde_core": "MIT OR Apache-2.0", "serde_derive": "MIT OR Apache-2.0", "serde_json": "MIT OR Apache-2.0",
    "serde_path_to_error": "MIT OR Apache-2.0", "serde_spanned": "MIT OR Apache-2.0",
    "serde_urlencoded": "MIT OR Apache-2.0", "sha2": "MIT OR Apache-2.0", "sha3": "MIT OR Apache-2.0",
    "shake": "MIT OR Apache-2.0", "sharded-slab": "MIT", "shlex": "MIT OR Apache-2.0",
    "signal-hook-registry": "MIT OR Apache-2.0", "signature": "Apache-2.0 OR MIT", "siphasher": "MIT OR Apache-2.0",
    "slab": "MIT", "smallvec": "MIT OR Apache-2.0", "socket2": "MIT OR Apache-2.0", "spki": "Apache-2.0 OR MIT",
    "sponge-cursor": "MIT OR Apache-2.0", "stable_deref_trait": "MIT OR Apache-2.0", "subtle": "BSD-3-Clause",
    "syn": "MIT OR Apache-2.0", "sync_wrapper": "Apache-2.0", "synstructure": "MIT",
    "thiserror": "MIT OR Apache-2.0", "thiserror-impl": "MIT OR Apache-2.0", "thread_local": "MIT OR Apache-2.0",
    "time": "MIT OR Apache-2.0", "time-core": "MIT OR Apache-2.0", "time-macros": "MIT OR Apache-2.0",
    "tinystr": "Unicode-3.0", "tinyvec": "Zlib OR Apache-2.0 OR MIT", "tls_codec": "Apache-2.0 OR MIT",
    "tls_codec_derive": "Apache-2.0 OR MIT", "tokio": "MIT", "tokio-macros": "MIT",
    "tokio-rustls": "MIT OR Apache-2.0", "toml": "MIT OR Apache-2.0", "toml_datetime": "MIT OR Apache-2.0",
    "toml_parser": "MIT OR Apache-2.0", "toml_writer": "MIT OR Apache-2.0", "tower": "MIT", "tower-http": "MIT",
    "tower-layer": "MIT", "tower-service": "MIT", "tracing": "MIT", "tracing-attributes": "MIT",
    "tracing-core": "MIT", "tracing-subscriber": "MIT", "try-lock": "MIT", "typenum": "MIT OR Apache-2.0",
    "unicode-ident": "(MIT OR Apache-2.0) AND Unicode-3.0", "universal-hash": "MIT OR Apache-2.0",
    "untrusted": "ISC", "url": "MIT OR Apache-2.0", "utf8_iter": "Apache-2.0 OR MIT",
    "utf_types": "Apache-2.0 OR MIT", "uuid": "Apache-2.0 OR MIT", "vcpkg": "MIT OR Apache-2.0",
    "version_check": "MIT OR Apache-2.0", "walkdir": "Unlicense OR MIT", "want": "MIT",
    "wasi": "Apache-2.0 WITH LLVM-exception OR Apache-2.0 OR MIT", "wasm-bindgen": "MIT OR Apache-2.0",
    "wasm-bindgen-futures": "MIT OR Apache-2.0", "wasm-bindgen-macro": "MIT OR Apache-2.0",
    "wasm-bindgen-macro-support": "MIT OR Apache-2.0", "wasm-bindgen-shared": "MIT OR Apache-2.0",
    "web-sys": "MIT OR Apache-2.0", "web-time": "MIT OR Apache-2.0", "webpki-roots": "CDLA-Permissive-2.0",
    "winapi-util": "Unlicense OR MIT", "windows-link": "MIT OR Apache-2.0", "windows-sys": "MIT OR Apache-2.0",
    "windows-targets": "MIT OR Apache-2.0", "windows_aarch64_gnullvm": "MIT OR Apache-2.0",
    "windows_aarch64_msvc": "MIT OR Apache-2.0", "windows_i686_gnu": "MIT OR Apache-2.0",
    "windows_i686_gnullvm": "MIT OR Apache-2.0", "windows_i686_msvc": "MIT OR Apache-2.0",
    "windows_x86_64_gnu": "MIT OR Apache-2.0", "windows_x86_64_gnullvm": "MIT OR Apache-2.0",
    "windows_x86_64_msvc": "MIT OR Apache-2.0", "winnow": "MIT", "writeable": "Unicode-3.0",
    "x-wing": "Apache-2.0 OR MIT", "x25519-dalek": "BSD-3-Clause", "yoke": "Unicode-3.0",
    "yoke-derive": "Unicode-3.0", "zerocopy": "BSD-2-Clause OR Apache-2.0 OR MIT",
    "zerocopy-derive": "BSD-2-Clause OR Apache-2.0 OR MIT", "zerofrom": "Unicode-3.0",
    "zerofrom-derive": "Unicode-3.0", "zeroize": "Apache-2.0 OR MIT", "zeroize_derive": "Apache-2.0 OR MIT",
    "zerotrie": "Unicode-3.0", "zerovec": "Unicode-3.0", "zerovec-derive": "Unicode-3.0", "zmij": "MIT",
}
# Images and downloaded programs: licence, source, how this tree uses it.
PROGRAMS = {
    "ghcr.io/openclaw/openclaw": ("MIT", "https://github.com/openclaw/openclaw", "base of the gateway image"),
    "memgraph/memgraph": ("BUSL-1.1", "https://github.com/memgraph/memgraph",
                          "graph database service (Community), over Bolt; see docs/LICENSING.md"),
    "zepai/knowledge-graph-mcp": ("Apache-2.0", "https://github.com/getzep/graphiti",
                                  "base of the graph service and feeder image (graphiti/memgraph)"),
    "caddy": ("Apache-2.0", "https://github.com/caddyserver/caddy", "web front and internal proxies"),
    "authelia/authelia": ("Apache-2.0", "https://github.com/authelia/authelia", "sign-in service"),
    "coaurora": ("MIT", "https://github.com/jagajaga/coaurora",
                 "the setup page's aurora background, vendored unmodified in `setup/vendor/coaurora/` "
                 "and inlined into the page"),
    "couchdb": ("Apache-2.0", "https://github.com/apache/couchdb", "database of the sync module"),
    "tailscale/tailscale": ("BSD-3-Clause", "https://github.com/tailscale/tailscale", "service; its CLI is copied into the gateway image"),
    "rclone/rclone": ("MIT", "https://github.com/rclone/rclone", "binary copied into images"),
    "restic/restic": ("BSD-2-Clause", "https://github.com/restic/restic", "binary copied into the backup image"),
    "python": ("PSF-2.0", "https://github.com/docker-library/python", "base image (Debian underneath)"),
    "public.ecr.aws/docker/library/python": ("PSF-2.0", "https://github.com/docker-library/python",
                                             "base of the Suslik meetings image (Docker's python image, via AWS ECR Public)"),
    "node": ("MIT", "https://github.com/nodejs/docker-node", "base of the Suslik gateway image (Alpine underneath)"),
    "golang": ("BSD-3-Clause", "https://github.com/golang/go", "build stage only; not in a final image"),
    "rust": ("MIT OR Apache-2.0", "https://github.com/rust-lang/docker-rust",
             "build stage of the federation image only; not in a final image"),
    "gcr.io/distroless/cc-debian12": ("Apache-2.0", "https://github.com/GoogleContainerTools/distroless",
                                      "base of the federation image (Debian's libc, libgcc and CA certificates underneath)"),
    "docker": ("Apache-2.0", "https://github.com/docker/cli", "CLI and Compose plugin copied into the scheduler image"),
    "denoland/deno": ("MIT", "https://github.com/denoland/deno", "base of the LiveSync bridge image"),
    "rclone": ("MIT", "https://github.com/rclone/rclone", "binary in the telegram-backup image"),
    "tdl": ("AGPL-3.0-only", "https://github.com/iyear/tdl", "separate program run by the telegram backup, built "
            "from its Go module with telegram-backup/tools/tdl/main.go (AGPL-3.0, its own Telegram application); "
            "not linked into the rest of this project's code"),
    "voyage": ("Apache-2.0", "https://huggingface.co/MongoDB/voyage-4-nano",
               "model weights (MongoDB/voyage-4-nano) fetched at a pinned revision into the local embedder image"),
    "bridge": ("none declared", "https://github.com/vrtmrz/livesync-bridge",
               "cloned and patched when the sync module's image is built; see docs/modules/sync.md"),
}
# Programs the OWNER installs on the host for an optional module (scripts/logins install-cli
# downloads them from their publisher and checks the published SHA-256). Nothing here pins,
# ships or links them; this project runs them as separate programs.
OWNER_INSTALLED = {
    "pass-cli": ("GPL-3.0", "https://github.com/protonpass/pass-cli",
                 "Proton Pass CLI, run by the host for module logins (LOGINS_PROVIDER=protonpass)"),
    "bw": ("GPL-3.0", "https://github.com/bitwarden/clients",
           "Bitwarden CLI, run by the host for module logins (LOGINS_PROVIDER=bitwarden); install-cli takes the "
           "open-source build (bw-oss), the other builds also contain code under the Bitwarden License v1.0"),
}
DEBIAN = {
    "7zip": "LGPL-2.1-or-later AND BSD-3-Clause (unRAR restriction)", "bash": "GPL-3.0-or-later",
    "ca-certificates": "MPL-2.0 AND GPL-2.0-or-later", "chromium": "BSD-3-Clause and others",
    "curl": "curl", "ffmpeg": "GPL-2.0-or-later AND LGPL-2.1-or-later", "file": "BSD-2-Clause",
    "fonts-dejavu-core": "Bitstream-Vera (DejaVu changes: public domain)", "fonts-liberation": "OFL-1.1",
    "fonts-noto-core": "OFL-1.1", "git": "GPL-2.0-only", "libharfbuzz-subset0": "MIT",
    "libpango-1.0-0": "LGPL-2.0-or-later", "libpangoft2-1.0-0": "LGPL-2.0-or-later",
    "jq": "MIT", "perl": "GPL-1.0-or-later OR Artistic-1.0-Perl", "python3": "PSF-2.0", "python3-pip": "MIT",
    "publicsuffix": "MPL-2.0",
    "rsync": "GPL-3.0-or-later", "tzdata": "public domain", "unzip": "Info-ZIP",
    "util-linux": "GPL-2.0-or-later and others", "zstd": "BSD-3-Clause OR GPL-2.0-only",
}


# ── the dependency set ───────────────────────────────────────────────────────────────────
def _read(root: str, rel: str) -> str:
    with open(os.path.join(root, rel), encoding="utf-8") as f:
        return f.read()


def _tracked(root: str) -> list[str]:
    """The files of the public tree (what scripts/publish-export.sh keeps)."""
    import spdx
    return spdx.public_paths(root)


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def python_packages(root: str) -> dict[str, dict]:
    """name -> {versions: {...}, where: {...}} from the lock files and the Dockerfiles."""
    out: dict[str, dict] = {}
    for rel in _tracked(root):
        base = os.path.basename(rel)
        if re.fullmatch(r"requirements[\w.-]*\.txt", base):
            for m in re.finditer(r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)", _read(root, rel), re.M):
                e = out.setdefault(norm(m.group(1)), {"versions": set(), "where": set()})
                e["versions"].add(m.group(2))
                e["where"].add("development" if rel in DEV_LOCKS else os.path.dirname(rel) or ".")
        elif base.startswith("Dockerfile"):
            for m in re.finditer(r"pip install\s+((?:\\\n|[^\n\\&])*)", _read(root, rel)):
                for arg in m.group(1).split():
                    arg = arg.strip("'\"")
                    if arg.startswith("-") or not re.match(r"[A-Za-z]", arg) or arg.endswith(".txt"):
                        continue
                    name = re.split(r"[<>=!~\[]", arg, 1)[0]
                    e = out.setdefault(norm(name), {"versions": set(), "where": set()})
                    e["versions"].add(arg[len(name):] or "unpinned")
                    e["where"].add(os.path.dirname(rel) or ".")
    return out


def go_modules(root: str) -> dict[str, set]:
    out: dict[str, set] = {}
    for tool in GO_TOOLS:
        text = _read(root, f"{tool}/go.mod")
        for m in re.finditer(r"^\s*(?:require\s+)?([a-z0-9.-]+\.[a-z]+/\S+) (v\S+)", text, re.M):
            out.setdefault(m.group(1), set()).add(m.group(2))
    return out


def rust_crates(root: str) -> dict[str, dict]:
    """name -> {versions, where}: the registry crates of each Cargo.lock (the workspace's own crates have no source)."""
    import tomllib
    out: dict[str, dict] = {}
    for rel, where in CARGO_LOCKS.items():
        if not os.path.isfile(os.path.join(root, rel)):
            continue
        for p in tomllib.loads(_read(root, rel)).get("package", []):
            if p.get("source"):
                e = out.setdefault(p["name"], {"versions": set(), "where": set()})
                e["versions"].add(p["version"])
                e["where"].add(where)
    return out


def programs(root: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in pins.image_pins(root):
        if p["file"].startswith(pins.NOT_OURS):     # an owner module's example: his to build, never shipped by us
            continue
        e = out.setdefault(p["name"], {"versions": set(), "kind": "image"})
        e["versions"].add(p["tag"])
    for d in pins.downloads(root):
        e = out.setdefault(d["name"], {"versions": set(), "kind": "download"})
        e["versions"].add(d["version"][:12] if "commit" in d["sums"] else d["version"])
    # tdl, built from its Go module at the version telegram-backup/tools/tdl/go.mod requires
    m = re.search(r"^\s*github\.com/iyear/tdl (v\S+)", _read(root, "telegram-backup/tools/tdl/go.mod"), re.M)
    if m:
        out.setdefault("tdl", {"versions": set(), "kind": "download"})["versions"].add(m.group(1).lstrip("v"))
    # Code vendored into the tree: setup/vendor/<name>/VERSION is "<version> <commit>" then file sums.
    vendor = os.path.join(root, "setup", "vendor")
    for name in sorted(os.listdir(vendor)) if os.path.isdir(vendor) else []:
        head = _read(root, f"setup/vendor/{name}/VERSION").split("\n", 1)[0].split()
        e = out.setdefault(name, {"versions": set(), "kind": "vendored"})
        e["versions"].add(f"{head[0]} ({head[1][:12]})")
    return out


def debian_packages(root: str) -> dict[str, set]:
    out: dict[str, set] = {}
    for rel in _tracked(root):
        if not os.path.basename(rel).startswith("Dockerfile"):
            continue
        for m in re.finditer(r"apt-get install((?:\\\n|[^\n&\\])*)", _read(root, rel)):
            for word in m.group(1).replace("\\\n", " ").split():
                if not word.startswith("-") and re.fullmatch(r"[a-z0-9][a-z0-9.+-]+", word):
                    out.setdefault(word, set()).add(os.path.dirname(rel))
    return out


def unknown(root: str = ROOT) -> list[str]:
    """Dependencies that have no licence row yet."""
    miss = [f"python package {n}" for n in python_packages(root) if n not in PYPI]
    miss += [f"go module {n}" for n in go_modules(root) if n not in GO]
    miss += [f"rust crate {n}" for n in rust_crates(root) if n not in CRATES]
    miss += [f"image or program {n}" for n in programs(root) if n not in PROGRAMS]
    miss += [f"debian package {n}" for n in debian_packages(root) if n not in DEBIAN]
    return sorted(miss)


# ── the document ─────────────────────────────────────────────────────────────────────────
COPYLEFT = re.compile(r"\bA?GPL|LGPL|MPL|BUSL|none declared")


def _v(versions) -> str:
    return ", ".join(sorted(versions))


def render(root: str = ROOT) -> str:
    py, go, prog, deb = python_packages(root), go_modules(root), programs(root), debian_packages(root)
    rs = rust_crates(root)
    lines = [
        "# Third-party software",
        "",
        "<!-- Generated by scripts/third-party-licenses.py from the lock files, go.mod, Cargo.lock, scripts/pins.py",
        "     and the Dockerfiles. Do not edit by hand: change the table in that script and run it. -->",
        "",
        "This repository contains this project's own code (AGPL-3.0-only, [LICENSE](LICENSE); a",
        "commercial licence is available, [COMMERCIAL.md](COMMERCIAL.md)). The installer and the",
        "image builds download the components below; none of them is copied into this repository.",
        "Each keeps its own licence, and no licence from this project's copyright holder covers it.",
        "Licences are given as SPDX identifiers as each upstream declares them; the full texts and",
        "copyright notices are part of each component (the package's metadata, the module's",
        "`LICENSE`, the image's source) and travel with it into every image that contains it.",
        "",
        "## Required notices",
        "",
        "- **MIT, BSD, ISC, PSF, MIT-0, Unlicense, Zlib, Unicode-3.0, CDLA-Permissive-2.0**: keep the",
        "  copyright and licence notice. The packages, modules, crates and binaries carry their own; an",
        "  image built from this tree keeps them.",
        "- **Apache-2.0**: keep the `LICENSE` and any `NOTICE` file, and state changes. Two packages",
        "  are changed when the WhatsApp importer's image is built: `wabdd` (Apache-2.0, by",
        "  `whatsapp-importer/patch_wabdd.py`: the GCM tag of `.mcrypt1` files is verified instead of",
        "  decrypted as data) and `whatsapp-chat-exporter` (MIT, by `patch_vcard.py`: contact cards).",
        "- **MPL-2.0** (`certifi`, `jinxed`, `tqdm`, `ca-certificates`, the `hpke-rs` crates): used",
        "  unmodified; their source is where the version below is published.",
        "- **GPL, AGPL** (`tdl`, `wa-crypt-tools`, Debian programs): whoever distributes them",
        "  — an image that contains them, for instance — must offer their source. This project",
        "  only downloads them from their publishers; the sources are at the URLs below. `tdl` is",
        "  built from its published Go module with a small `main` of this project (AGPL-3.0,",
        "  `telegram-backup/tools/tdl`), and run as a separate program. `wa-crypt-tools`",
        "  is a dependency of `wabdd`, which the WhatsApp importer imports: in the importer's",
        "  container they run as one program, which the GPL allows under this project's AGPL.",
        "- **Programs you install yourself** (`pass-cli`, `bw`, GPL-3.0, for module `logins`): not",
        "  shipped, pinned or linked; the host runs them as separate programs. Listed below.",
        "- **Business Source License 1.1** (Memgraph Community, the graph database): source-available,",
        "  not open source. Its grant allows production use for your own internal purposes only, not",
        "  distributing it or offering it to third parties as a service; each version becomes",
        "  Apache-2.0 four years after release. Pulled from its publisher, never modified; see",
        "  docs/LICENSING.md.",
        "- **No licence** (`livesync-bridge`): see docs/modules/sync.md before enabling `sync`.",
        "",
        "## Images and programs",
        "",
        "| Component | Version | Licence | Use | Source |",
        "|---|---|---|---|---|",
    ]
    for name in sorted(prog):
        lic, src, use = PROGRAMS.get(name, ("?", "", ""))
        lines.append(f"| `{name}` | {_v(prog[name]['versions'])} | {lic} | {use} | {src} |")
    lines += ["", "## Programs the owner installs", "",
              "Downloaded on the owner's request (`scripts/logins install-cli`) from their publisher, checked",
              "against the publisher's SHA-256, and run by the host as separate programs.", "",
              "| Program | Licence | Use | Source |", "|---|---|---|---|"]
    for name in sorted(OWNER_INSTALLED):
        lic, src, use = OWNER_INSTALLED[name]
        lines.append(f"| `{name}` | {lic} | {use} | {src} |")
    lines += ["", "## Debian packages added by the Dockerfiles", "",
              "Installed from the base image's Debian release, unmodified; each image's",
              "`/usr/share/doc/<package>/copyright` holds the full terms.", "",
              "| Package | Licence (main) | Images |", "|---|---|---|"]
    for name in sorted(deb):
        lines.append(f"| `{name}` | {DEBIAN.get(name, '?')} | {', '.join(sorted(deb[name]))} |")
    lines += ["", "## Python packages", "",
              "From the hashed lock files; `development` is the test and lint tooling, which no image contains.", "",
              "| Package | Version | Licence | Where |", "|---|---|---|---|"]
    for name in sorted(py):
        lines.append(f"| `{name}` | {_v(py[name]['versions'])} | {PYPI.get(name, '?')} | {', '.join(sorted(py[name]['where']))} |")
    lines += ["", "## Go modules", "",
              "The build list of the Telegram backup's helpers (`telegram-backup/tools`), both of which",
              "use the same modules. Not every module of the list is linked into a binary; all are listed.", "",
              "| Module | Version | Licence |", "|---|---|---|"]
    for name in sorted(go):
        lines.append(f"| `{name}` | {_v(go[name])} | {GO.get(name, '?')} |")
    lines += ["", "## Rust crates", "",
              "The crates of `federation/Cargo.lock`, which the federation image (the federation service and",
              "fed-signer) is built from, with the licence each crate's manifest declares. The lock lists every",
              "platform's crates; only those for Linux are compiled.", "",
              "| Crate | Version | Licence | Where |", "|---|---|---|---|"]
    for name in sorted(rs):
        lines.append(f"| `{name}` | {_v(rs[name]['versions'])} | {CRATES.get(name, '?')} | {', '.join(sorted(rs[name]['where']))} |")
    copyleft = sorted({f"`{n}`" for n, (lic, _, _) in PROGRAMS.items() if n in prog and COPYLEFT.search(lic)}
                      | {f"`{n}`" for n in py if COPYLEFT.search(PYPI.get(n, "")) and "GPL" in PYPI.get(n, "")})
    lines += ["", f"Copyleft, source-available or unlicensed, in summary: {', '.join(copyleft)}.", ""]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    miss = unknown()
    if miss:
        print("third-party-licenses: no licence row for:\n  " + "\n  ".join(miss)
              + "\nLook each up upstream and add it to the table in scripts/third-party-licenses.py.")
        return 1
    text = render()
    path = os.path.join(ROOT, OUT)
    if "--check" in argv:
        current = open(path, encoding="utf-8").read() if os.path.isfile(path) else ""
        if current != text:
            print(f"third-party-licenses: {OUT} is out of date: run scripts/third-party-licenses.py")
            return 1
        print(f"third-party-licenses: {OUT} is up to date")
        return 0
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(f"third-party-licenses: wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

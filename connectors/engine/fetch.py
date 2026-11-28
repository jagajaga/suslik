# SPDX-License-Identifier: AGPL-3.0-only
"""HTTP for a connector run: every request through the egress proxy, never directly.

The sandbox has no route out but the proxy, and this module does not rely on that alone: it has
no plain-HTTP handler, it ignores NO_PROXY, every URL it opens (the definition's, a cursor that is
a full URL, a redirect) must be https on 443 and inside the definition's domains, and TLS is
verified against the system store (a test points CX_CA_FILE at its own CA; nothing turns
verification off).

Caps: MAX_PAGES pages and MAX_ITEMS items per fetch per run, MAX_BYTES per answer, and TIMEOUT
seconds for a whole request (connect, tunnel, TLS, headers and body together, not per socket call).
Errors are sentences this module writes itself; nothing from a request (headers, the secret) or
from an exception's text goes into them."""
from __future__ import annotations

import base64
import http.client
import json
import socket
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request

from connectors.engine import template
from connectors.engine.definition import host_allowed, url_host

MAX_PAGES = 200
MAX_ITEMS = 50_000
MAX_BYTES = 8 * 1024 * 1024
TIMEOUT = 30
USER_AGENT = "Suslik-connector/1"


class Failed(Exception):
    """The run (or one fetch) failed; `sentence` is shown to the owner as is."""

    def __init__(self, sentence: str):
        super().__init__(sentence)
        self.sentence = sentence


class NeedsSignin(Failed):
    """The source refused the sign-in (HTTP 401 or 403): the owner has to sign in again."""


def allowed_url(url: str, domains: list[str]) -> str | None:
    """The host of `url` when it is https on 443 inside `domains`, else None."""
    reasons: list[str] = []
    host = url_host(url, "url", reasons)
    return host if host is not None and host_allowed(host, domains) else None


class _ViaProxy(urllib.request.BaseHandler):
    """Sends every https request through the proxy as a CONNECT tunnel carrying the run's token.
    Unlike urllib's ProxyHandler it never consults NO_PROXY, so no request can go direct."""
    handler_order = 100                                    # before the HTTPS handler opens anything

    def __init__(self, hostport: str, token: str):
        self.hostport = hostport
        self.auth = "Basic " + base64.b64encode(f"run:{token}".encode()).decode()

    def https_open(self, req):
        req.add_unredirected_header("Proxy-Authorization", self.auth)  # urllib moves it onto the CONNECT
        req.set_proxy(self.hostport, "http")
        return None


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to a URL the definition allows."""

    def __init__(self, domains: list[str]):
        self.domains = domains

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        newurl = urllib.parse.urljoin(req.full_url, newurl)
        host = allowed_url(newurl, self.domains)
        if host is None:
            raise Failed(f"{urllib.parse.urlsplit(req.full_url).hostname} redirected outside the connector's domains.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def proxy_hostport(proxy: str) -> str:
    """host:port of HTTPS_PROXY (http://cx-egress:3128)."""
    parts = urllib.parse.urlsplit(proxy)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise Failed("HTTPS_PROXY must be an http:// address of the egress proxy.")
    try:
        port = parts.port
    except ValueError:
        raise Failed("HTTPS_PROXY has a port that is not a number from 0 to 65535.") from None
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname   # an IPv6 literal keeps its brackets
    return f"{host}:{3128 if port is None else port}"


class Client:
    def __init__(self, *, proxy: str, proxy_token: str, domains: list[str], headers: dict[str, str],
                 title: str, cafile: str | None = None):
        ctx = ssl.create_default_context(cafile=cafile) if cafile else ssl.create_default_context()
        self.opener = urllib.request.OpenerDirector()
        for h in (_ViaProxy(proxy_hostport(proxy), proxy_token), urllib.request.HTTPSHandler(context=ctx),
                  _Redirects(domains), urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor()):
            self.opener.add_handler(h)
        self.domains, self.headers, self.title = domains, headers, title
        self.requests = 0

    def _open(self, req) -> bytes:
        """The body of `req`, within TIMEOUT seconds in all. A socket timeout only bounds each wait,
        so a source that trickles bytes would hold the run for ever; the request runs in a helper
        thread and is abandoned when the deadline passes (the process exits soon after)."""
        box: dict = {}

        def work():
            try:
                with self.opener.open(req, timeout=TIMEOUT) as resp:
                    box["data"] = resp.read(MAX_BYTES + 1)
            except BaseException as e:                      # handed to the caller, which maps it to a sentence
                box["error"] = e

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(TIMEOUT)
        if t.is_alive():
            raise TimeoutError
        if "error" in box:
            raise box["error"]
        return box["data"]

    def get(self, url: str, where: str):
        """The JSON answer at `url`; raises Failed or NeedsSignin with a sentence naming `where`."""
        host = allowed_url(url, self.domains)
        if host is None:
            raise Failed(f"{where}: the address is outside the connector's domains.")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                   **self.headers})
        self.requests += 1
        try:
            data = self._open(req)
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (401, 403):
                raise NeedsSignin(f"{self.title} did not accept the sign-in (HTTP {e.code}); sign in again.") from None
            raise Failed(f"{where}: {host} answered HTTP {e.code}.") from None
        except (TimeoutError, socket.timeout):
            raise Failed(f"{where}: {host} did not answer within {TIMEOUT} seconds.") from None
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, socket.timeout)):
                raise Failed(f"{where}: {host} did not answer within {TIMEOUT} seconds.") from None
            if isinstance(e.reason, ssl.SSLError):
                raise Failed(f"{where}: {host}'s certificate could not be verified.") from None
            raise Failed(f"{where}: {host} could not be reached through the egress proxy.") from None
        except Failed:
            raise
        except (OSError, ValueError, http.client.HTTPException):   # a dropped connection, a malformed answer
            raise Failed(f"{where}: the connection to {host} broke off.") from None
        if len(data) > MAX_BYTES:
            raise Failed(f"{where}: {host}'s answer is larger than {MAX_BYTES // (1024 * 1024)} MB.")
        try:
            return json.loads(data)
        except ValueError:
            raise Failed(f"{where}: {host}'s answer is not JSON.") from None


def items_of(answer, f: dict) -> list:
    """The items of one answer: the list at `items`, parallel arrays at `zip` zipped one item per
    index, or the answer itself (a list, or one object)."""
    if "zip" in f:
        arrays = template.lookup(answer, f["zip"])
        if not isinstance(arrays, dict):
            raise Failed(f"{f['id']}: the answer has no object of lists at {f['zip']}.")
        columns = {k: v for k, v in arrays.items() if isinstance(v, list)}
        n = max((len(v) for v in columns.values()), default=0)
        return [{k: (v[i] if i < len(v) else None) for k, v in columns.items()} for i in range(n)]
    found = template.lookup(answer, f["items"]) if "items" in f else answer
    if isinstance(found, dict) and "items" not in f:
        return [found]
    if not isinstance(found, list):
        raise Failed(f"{f['id']}: the answer has no list at {f.get('items', 'its top level')}.")
    return found


def first_url(f: dict, window: dict) -> str:
    data = {"window": window}
    url = template.render(f["url"], data)
    query = {k: template.render(v, data) for k, v in f.get("query", {}).items()}
    return _with_query(url, query)


def _with_query(url: str, extra: dict) -> str:
    parts = urllib.parse.urlsplit(url)
    pairs = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k not in extra]
    pairs += list(extra.items())
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(pairs)))


def fetch_all(client: Client, f: dict, window: dict) -> tuple[list, str | None]:
    """Every item of one fetch for `window`, following `next`. Returns (items, problem): problem is
    None when the fetch completed, else a sentence (items so far are still returned)."""
    url = first_url(f, window)
    items: list = []
    cursors: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        answer = client.get(url, f["id"])
        items.extend(items_of(answer, f))
        if len(items) > MAX_ITEMS:
            return items[:MAX_ITEMS], f"{f['id']}: had more than {MAX_ITEMS} items; only the first {MAX_ITEMS} were kept."
        if "next" not in f:
            return items, None
        cursor = template.lookup(answer, f["next"]["from"])
        if cursor is None or cursor == "" or not isinstance(cursor, (str, int)) or isinstance(cursor, bool):
            return items, None
        cursor = str(cursor)
        if cursor in cursors:
            return items, None                                 # the source repeats itself: done
        cursors.add(cursor)
        if "query" in f["next"]:
            url = _with_query(url, {f["next"]["query"]: cursor})
        else:
            url = cursor                                       # a full URL: get() checks it against domains
    return items, f"{f['id']}: had more than {MAX_PAGES} pages; only the first {MAX_PAGES} were read."

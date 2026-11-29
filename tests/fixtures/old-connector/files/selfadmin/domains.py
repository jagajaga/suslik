# SPDX-License-Identifier: AGPL-3.0-only
"""Which site a web address belongs to, decided strictly enough to hand it a password.

A site is the registrable domain ("eTLD+1") of the host: `www.rec.us` and `book.rec.us` belong
to `rec.us`; `rec.us.evil.com` belongs to `evil.com`; `foo.github.io` is its own site because
`github.io` is a public suffix. The public suffix list is read from the system's copy (Debian
and Ubuntu package `publicsuffix`); without it nothing is matched (fail closed).

Refused outright, whatever the vault says:
  * anything but https (port 443 or none);
  * user info in the address (`https://rec.us@evil.com`);
  * IP addresses, single-label hosts, a host that is itself a public suffix;
  * internationalised names: any non-ASCII character, any `xn--` label. Look-alikes
    (`rес.us` with Cyrillic letters) arrive as one of these. A site whose real name is
    internationalised cannot be used here; that is the price of the rule.
"""
from __future__ import annotations

import ipaddress
import os
import re
import urllib.parse

PSL_PATHS = ("/usr/share/publicsuffix/public_suffix_list.dat",)
LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class Refused(ValueError):
    """The address is not one a credential may be used on; the message says why, plainly."""


class Suffixes:
    def __init__(self, text: str):
        self.rules: set[str] = set()
        self.wild: set[str] = set()
        self.exceptions: set[str] = set()
        for line in text.splitlines():
            rule = line.strip().split(" ")[0] if line.strip() else ""
            if not rule or rule.startswith("//"):
                continue
            rule = rule.lower()
            if rule.startswith("!"):
                self.exceptions.add(rule[1:])
            elif rule.startswith("*."):
                self.wild.add(rule[2:])
            else:
                self.rules.add(rule)

    def public_suffix(self, host: str) -> str:
        """The longest matching public suffix (the PSL algorithm; the default rule is `*`)."""
        labels = host.split(".")
        for i in range(len(labels)):
            cand = ".".join(labels[i:])
            if cand in self.exceptions:
                return ".".join(labels[i + 1:])
            if cand in self.rules:
                return cand
            if i + 1 < len(labels) and ".".join(labels[i + 1:]) in self.wild:
                return cand
        return labels[-1]


_cache: dict[str, Suffixes] = {}


def suffixes(path: str | None = None) -> Suffixes:
    paths = [path] if path else [os.environ.get("MYBOT_PSL") or "", *PSL_PATHS]
    for p in paths:
        if p and os.path.isfile(p):
            if p not in _cache:
                with open(p, encoding="utf-8") as f:
                    _cache[p] = Suffixes(f.read())
            return _cache[p]
    raise Refused("the public suffix list is not installed on the host (apt install publicsuffix)")


def check_host(host: str) -> str:
    """The host in lower case if it is a plain ASCII DNS name, else Refused."""
    if not host:
        raise Refused("the address has no host")
    if any(ord(ch) > 127 for ch in host):
        raise Refused("the host has non-ASCII characters (possible look-alike)")
    host = host.lower().rstrip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
        is_ip = True
    except ValueError:
        is_ip = False
    if is_ip:
        raise Refused("the host is an IP address, not a site")
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253:
        raise Refused("the host is not a full domain name")
    for label in labels:
        if label.startswith("xn--"):
            raise Refused("the host is an internationalised (punycode) name (possible look-alike)")
        if not LABEL.match(label):
            raise Refused("the host has characters a domain name cannot have")
    return host


def parse_origin(url: str) -> tuple[str, str]:
    """(origin, host) of an https address; Refused for anything else."""
    if not isinstance(url, str) or len(url) > 2048 or any(ord(c) < 33 for c in url):
        raise Refused("not a web address")
    p = urllib.parse.urlsplit(url)
    if p.scheme.lower() != "https":
        raise Refused("only https pages get credentials")
    if "@" in p.netloc or p.username or p.password:
        raise Refused("the address carries a user name (a classic disguise)")
    try:
        port = p.port
    except ValueError:
        raise Refused("the address has an invalid port") from None
    host = check_host(p.hostname or "")
    if port not in (None, 443):
        raise Refused("only the standard https port is accepted")
    return f"https://{host}", host


def site_of(host: str, psl: Suffixes | None = None) -> str:
    """The registrable domain of `host`; Refused when the host is a public suffix itself."""
    host = check_host(host)
    suffix = (psl or suffixes()).public_suffix(host)
    if host == suffix:
        raise Refused("the host is a public suffix, not a site")
    rest = host[: -len(suffix) - 1]
    return rest.split(".")[-1] + "." + suffix


def site_of_url(url: str, psl: Suffixes | None = None) -> str:
    return site_of(parse_origin(url)[1], psl)


def vault_sites(urls, psl: Suffixes | None = None) -> set[str]:
    """The sites of the addresses stored with a vault item. Entries without a scheme are read as
    https; anything refused (http, IP, look-alike) is simply not a site of the item."""
    out = set()
    for u in urls or []:
        if not isinstance(u, str) or not u.strip():
            continue
        u = u.strip()
        # the stored address names the site; the page itself must still be https
        u = re.sub(r"^http://", "https://", u, flags=re.I) if "://" in u else "https://" + u
        try:
            out.add(site_of_url(u, psl))
        except Refused:
            continue
    return out

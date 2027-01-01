"""Shared URL, SSRF, and redirect safety helpers for INFOJOY."""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from collections import OrderedDict
from urllib.parse import urljoin, urlparse

from requests import Response
import requests

from logging_utils import (
    get_logger,
    log_error,
    log_http_request,
    log_http_response,
    log_redirect,
)

_sec_logger = get_logger("infojoy.security")

_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "169.254.169.254",
    "169.254.170.2",
    "100.100.100.200",
    "fd00:ec2::254",
})

_BLOCKED_SUFFIXES = (
    ".local",
    ".localhost",
    ".internal",
    ".arpa",
)

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
_IPV6_ULA = ipaddress.ip_network("fc00::/7")

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: OrderedDict[tuple[str, int], tuple[float, list[ipaddress.IPv4Address | ipaddress.IPv6Address]]] = OrderedDict()
_DNS_CACHE_TTL = 15.0
_DNS_CACHE_MAX = 512


def _resolve_ips_cached(hostname: str, lookup_port: int) -> tuple[bool, str | None, list]:
    now = time.monotonic()
    key = (hostname, lookup_port)
    with _DNS_CACHE_LOCK:
        cached = _DNS_CACHE.get(key)
        if cached and now < cached[0]:
            _DNS_CACHE.move_to_end(key)
            return True, None, cached[1]
        if cached:
            _DNS_CACHE.pop(key, None)

    try:
        resolved = socket.getaddrinfo(hostname, lookup_port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return False, f"Host could not be resolved: {exc}", []

    if not resolved:
        return False, "Host could not be resolved.", []

    ips = []
    for _, _, _, _, sockaddr in resolved:
        addr_str = sockaddr[0]
        if "%" in addr_str:
            addr_str = addr_str.split("%", 1)[0]
        try:
            ips.append(ipaddress.ip_address(addr_str))
        except ValueError:
            return False, "Resolved address is invalid.", []

    with _DNS_CACHE_LOCK:
        _DNS_CACHE[key] = (now + _DNS_CACHE_TTL, ips)
        _DNS_CACHE.move_to_end(key)
        while len(_DNS_CACHE) > _DNS_CACHE_MAX:
            _DNS_CACHE.popitem(last=False)
    return True, None, ips


def is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IPv4/IPv6 address is private, loopback, link-local, metadata, or reserved."""
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    ):
        return True

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in _CGNAT_NET:
            return True
        return False

    # IPv6 special ranges and embedded IPv4 addresses
    if ip_obj in _IPV6_ULA or ip_obj in _NAT64_WELL_KNOWN or ip_obj in _NAT64_LOCAL:
        return True

    if ip_obj.ipv4_mapped is not None and is_blocked_ip(ip_obj.ipv4_mapped):
        return True
    if ip_obj.sixtofour is not None and is_blocked_ip(ip_obj.sixtofour):
        return True
    teredo = ip_obj.teredo
    if teredo is not None:
        if is_blocked_ip(teredo[0]) or is_blocked_ip(teredo[1]):
            return True

    return False


def validate_safe_url(url: str, *, resolve_dns: bool = True) -> tuple[bool, str | None]:
    """Validate that a URL is public HTTP(S) and does not target localhost, private, or metadata hosts."""
    if not url or not isinstance(url, str):
        return False, "URL is missing."

    cleaned = url.strip()
    if any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return False, "URL contains invalid control characters."

    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return False, "Malformed URL."

    if parsed.scheme.lower() not in ("http", "https"):
        return False, "Invalid URL scheme."

    if parsed.username is not None or parsed.password is not None:
        return False, "Embedded URL credentials are not allowed."

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False, "URL hostname is missing."

    if hostname in _BLOCKED_HOSTNAMES or any(hostname.endswith(sfx) for sfx in _BLOCKED_SUFFIXES):
        return False, "Host is blocked."

    try:
        port = parsed.port
    except ValueError:
        return False, "Invalid URL port."

    if port is not None and port not in (80, 443) and port < 1024:
        return False, "Privileged port is blocked."

    # Direct IP literal check (handles IPv4 and bracketed IPv6)
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        if is_blocked_ip(ip):
            return False, "IP address is blocked."
        return True, None

    if not resolve_dns:
        return True, None

    lookup_port = port or (443 if parsed.scheme.lower() == "https" else 80)
    ok_dns, dns_err, ips = _resolve_ips_cached(hostname, lookup_port)
    if not ok_dns:
        return False, dns_err

    for resolved_ip in ips:
        if is_blocked_ip(resolved_ip):
            return False, "Host resolves to a blocked IP address."

    return True, None


def assert_safe_url(url: str, *, resolve_dns: bool = True) -> str:
    """Raise ValueError if URL fails SSRF validation; otherwise return stripped URL."""
    ok, reason = validate_safe_url(url, resolve_dns=resolve_dns)
    if not ok:
        raise ValueError(reason or "Unsafe URL blocked.")
    return url.strip()


def safe_session_request(
    session: requests.Session,
    method: str,
    url: str,
    *,
    max_redirects: int = 5,
    headers_factory=None,
    cancel_check=None,
    **kwargs,
) -> requests.Response:
    """
    Execute an HTTP request while manually validating every redirect hop against SSRF rules.
    Caller is responsible for closing the returned Response.
    """
    kwargs = dict(kwargs)
    kwargs["allow_redirects"] = False
    current_url = assert_safe_url(url)
    current_method = method.upper()

    for hop in range(max_redirects + 1):
        if cancel_check and cancel_check():
            raise requests.RequestException("Request cancelled")

        req_kwargs = dict(kwargs)
        if headers_factory is not None:
            req_kwargs["headers"] = headers_factory(current_url)

        log_http_request(_sec_logger, current_method, current_url, is_private=True)
        t_req = time.perf_counter()
        try:
            resp = session.request(current_method, current_url, **req_kwargs)
        except requests.RequestException as exc:
            log_error(_sec_logger, "HTTP", "REQUEST", exc, message=f"{current_method} failed", url=current_url, is_private=True)
            raise

        elapsed_ms = (time.perf_counter() - t_req) * 1000.0
        log_http_response(
            _sec_logger,
            current_method,
            current_url,
            resp.status_code,
            elapsed_ms=elapsed_ms,
            final_url=getattr(resp, "url", None),
            is_private=True,
        )
        if resp.status_code in _REDIRECT_STATUSES:
            location = resp.headers.get("Location")
            resp.close()
            if not location:
                err = requests.HTTPError(f"Redirect ({resp.status_code}) missing Location header")
                log_error(_sec_logger, "HTTP", "REDIRECT", err, url=current_url, is_private=True)
                raise err
            next_url = urljoin(current_url, location.strip())
            log_redirect(_sec_logger, current_url, next_url, resp.status_code, hop=hop + 1, is_private=True)
            current_url = assert_safe_url(next_url)
            if resp.status_code in (301, 302, 303) and current_method not in ("GET", "HEAD"):
                current_method = "GET"
            continue

        return resp

    err = requests.TooManyRedirects(f"Exceeded {max_redirects} redirects")
    log_error(_sec_logger, "HTTP", "REDIRECT", err, url=current_url, is_private=True)
    raise err

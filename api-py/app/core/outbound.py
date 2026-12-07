"""
Outbound-request guard for merchant-supplied webhook URLs (finding D16, SSRF).

A merchant chooses `webhookUrl`, and our worker POSTs to it from inside our network.
Without a guard, `http://169.254.169.254/latest/meta-data/` (cloud credentials),
`http://localhost:6379` (Redis) or `http://postgres:5432` are all one registration away.

Two layers, because neither is enough alone:

1. `validate_webhook_url` at registration (no network I/O): http(s) only, no
   credentials in the URL, and no host that is *obviously* internal (an IP literal in a
   private/loopback/link-local/reserved range, `localhost`, single-label names like
   `redis`, `*.internal`). Fast feedback for the merchant, but a public-looking name can
   still resolve to 10.0.0.5, and DNS can change after registration.

2. `resolve_webhook_target` at delivery time (the real control): resolve the host, refuse
   if ANY address is non-public, then connect to the exact address we checked. Pinning
   the IP closes the DNS-rebinding window (a TTL-0 record that answers 1.2.3.4 to our
   check and 127.0.0.1 to the HTTP client's own lookup). TLS still verifies the
   certificate against the original hostname via SNI, and the Host header carries the
   original name, so the receiver can't tell the difference.

Redirects are never followed (httpx's default), so a public receiver can't bounce the
request to an internal one with a 302.

`WEBHOOK_ALLOW_PRIVATE_NETWORKS=1` turns the address checks off for local development
(e.g. examples/webhook-receiver on localhost:4000). Scheme and credential checks stay on.
"""
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit, urlunsplit

from app.core.config import get_settings

ALLOWED_SCHEMES = {"http", "https"}
MAX_URL_LENGTH = 2048
BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class UnsafeWebhookURL(ValueError):
    """The URL is malformed or points somewhere we must never send a request."""


def _private_allowed() -> bool:
    return get_settings().webhook_allow_private_networks


def is_public_ip(ip: IPAddress) -> bool:
    """
    Globally routable unicast only. `is_global` already excludes RFC 1918, loopback,
    link-local (incl. 169.254.169.254 metadata), CGNAT 100.64/10, 0.0.0.0/8, reserved,
    documentation and ULA ranges. An IPv4-mapped IPv6 address (::ffff:127.0.0.1) is
    judged by the IPv4 address it maps to, since that is where the packet goes.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _parse(url: object) -> SplitResult:
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise UnsafeWebhookURL("webhookUrl must be an http(s) URL")
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise UnsafeWebhookURL("webhookUrl must be an http(s) URL") from None
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not parts.hostname:
        raise UnsafeWebhookURL("webhookUrl must be an http(s) URL")
    if parts.username is not None or parts.password is not None:
        raise UnsafeWebhookURL("webhookUrl must not contain credentials")
    return parts


def _literal_ip(host: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def validate_webhook_url(url: object) -> str:
    """Registration-time check (no DNS). Returns the URL, stripped; raises UnsafeWebhookURL."""
    parts = _parse(url)
    if not _private_allowed():
        host = parts.hostname.rstrip(".").lower()
        ip = _literal_ip(host)
        if ip is not None:
            if not is_public_ip(ip):
                raise UnsafeWebhookURL("webhookUrl must point to a public address")
        elif host == "localhost" or host.endswith(BLOCKED_HOST_SUFFIXES) or "." not in host:
            # Single-label names (`redis`, `postgres`, `api`) are how containers find
            # each other; no public receiver is reachable by one.
            raise UnsafeWebhookURL("webhookUrl must point to a public address")
    return urlunsplit(parts)


@dataclass(frozen=True)
class WebhookTarget:
    url: str                  # original URL with the host replaced by the vetted IP
    host_header: str          # original host[:port], sent as Host
    sni_hostname: str | None  # original hostname for TLS SNI + cert check (https only)
    ip: str


def _resolve(host: str, port: int) -> list[IPAddress]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    # Deduplicate, keep resolver order (it already applies RFC 6724 preferences).
    return list(dict.fromkeys(ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos))


def resolve_webhook_target(url: str) -> WebhookTarget:
    """
    Delivery-time check. Raises UnsafeWebhookURL for a forbidden destination and
    socket.gaierror (OSError) if the name doesn't resolve, which callers treat as a
    transient delivery failure.
    """
    parts = _parse(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)

    addresses = _resolve(host, port)
    if not addresses:
        raise socket.gaierror(f"no addresses for {host}")
    if not _private_allowed():
        # ANY private answer blocks: with several A records, the client might pick that one.
        if bad := [str(ip) for ip in addresses if not is_public_ip(ip)]:
            raise UnsafeWebhookURL(f"{host} resolves to a non-public address ({', '.join(bad)})")

    ip = addresses[0]
    ip_host = f"[{ip}]" if ip.version == 6 else str(ip)
    netloc = f"{ip_host}:{parts.port}" if parts.port else ip_host
    host_header = parts.netloc  # no credentials possible here, _parse rejected them
    is_https = parts.scheme.lower() == "https"
    return WebhookTarget(
        url=urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, "")),
        host_header=host_header,
        sni_hostname=host if is_https else None,
        ip=str(ip),
    )

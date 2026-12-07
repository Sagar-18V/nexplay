"""D16: SSRF guard for merchant webhook URLs (registration check + delivery-time pinning)."""
import ipaddress
import os
import re
import socket
from contextlib import contextmanager
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "postgresql://u:p@localhost:1/x")
os.environ.setdefault("REDIS_URL", "redis://localhost:1")

import pytest

from app.core import outbound
from app.core.config import get_settings
from app.core.outbound import (
    UnsafeWebhookURL,
    is_public_ip,
    resolve_webhook_target,
    validate_webhook_url,
)
from app.worker import tasks


@pytest.fixture(autouse=True)
def strict(monkeypatch):
    monkeypatch.delenv("WEBHOOK_ALLOW_PRIVATE_NETWORKS", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def fake_dns(monkeypatch, answers: dict[str, list[str]]):
    def _resolve(host, port):
        if host not in answers:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [ipaddress.ip_address(a) for a in answers[host]]
    monkeypatch.setattr(outbound, "_resolve", _resolve)


# ------------------------------------------------------------------ address classes
@pytest.mark.parametrize("addr", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254",  # cloud metadata
    "100.64.0.1", "0.0.0.0", "255.255.255.255", "224.0.0.1",
    "::1", "fe80::1", "fc00::1", "::", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
])
def test_internal_addresses_are_not_public(addr):
    assert not is_public_ip(ipaddress.ip_address(addr))


@pytest.mark.parametrize("addr", ["93.184.215.14", "8.8.8.8", "2606:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses(addr):
    assert is_public_ip(ipaddress.ip_address(addr))


# ------------------------------------------------------------------ registration check
@pytest.mark.parametrize("url", [
    "https://hooks.merchant.com/nexpay", "http://hooks.merchant.com:8080/x?y=1", "https://8.8.8.8/hook",
])
def test_registration_accepts_public_urls(url):
    assert validate_webhook_url(url) == url


@pytest.mark.parametrize("url,reason", [
    ("ftp://hooks.merchant.com/x", "http(s)"),
    ("file:///etc/passwd", "http(s)"),
    ("gopher://127.0.0.1:6379/_FLUSHALL", "http(s)"),
    ("not a url", "http(s)"),
    ("https://", "http(s)"),
    ("https://host:99999/x", "http(s)"),
    (12345, "http(s)"),
    ("https://user:pw@hooks.merchant.com/x", "credentials"),
    ("http://127.0.0.1:6379/", "public"),
    ("http://169.254.169.254/latest/meta-data/", "public"),
    ("http://[::1]/", "public"),
    ("http://[::ffff:10.0.0.1]/", "public"),
    ("http://localhost:8000/v1/metrics", "public"),
    ("http://api.localhost/", "public"),
    ("http://redis:6379/", "public"),           # docker-compose service names
    ("http://postgres/", "public"),
    ("http://metadata.google.internal/", "public"),
    ("http://LOCALHOST./", "public"),
])
def test_registration_rejects_unsafe_urls(url, reason):
    with pytest.raises(UnsafeWebhookURL, match=re.escape(reason)):
        validate_webhook_url(url)


def test_dev_flag_allows_private_hosts_but_keeps_scheme_check(monkeypatch):
    monkeypatch.setenv("WEBHOOK_ALLOW_PRIVATE_NETWORKS", "1")
    get_settings.cache_clear()
    assert validate_webhook_url("http://localhost:4000/webhook") == "http://localhost:4000/webhook"
    with pytest.raises(UnsafeWebhookURL):
        validate_webhook_url("file:///etc/passwd")


# ------------------------------------------------------------------ delivery-time resolution
def test_public_name_that_resolves_private_is_blocked(monkeypatch):
    # Passes the registration check, but the DNS answer is internal.
    fake_dns(monkeypatch, {"hooks.evil.com": ["10.0.0.5"]})
    validate_webhook_url("https://hooks.evil.com/x")
    with pytest.raises(UnsafeWebhookURL, match="10.0.0.5"):
        resolve_webhook_target("https://hooks.evil.com/x")


def test_any_private_answer_blocks(monkeypatch):
    fake_dns(monkeypatch, {"hooks.evil.com": ["93.184.215.14", "127.0.0.1"]})
    with pytest.raises(UnsafeWebhookURL, match="127.0.0.1"):
        resolve_webhook_target("https://hooks.evil.com/x")


def test_target_is_pinned_to_the_vetted_ip(monkeypatch):
    fake_dns(monkeypatch, {"hooks.merchant.com": ["93.184.215.14"]})
    t = resolve_webhook_target("https://hooks.merchant.com:8443/nexpay?v=2")
    assert t.url == "https://93.184.215.14:8443/nexpay?v=2"
    assert t.host_header == "hooks.merchant.com:8443"
    assert t.sni_hostname == "hooks.merchant.com"   # TLS cert still checked against the name


def test_ipv6_target_and_plain_http(monkeypatch):
    fake_dns(monkeypatch, {"hooks.merchant.com": ["2606:4700::1111"]})
    t = resolve_webhook_target("http://hooks.merchant.com")
    assert t.url == "http://[2606:4700::1111]/"
    assert t.host_header == "hooks.merchant.com" and t.sni_hostname is None


def test_unresolvable_name_is_a_transient_error(monkeypatch):
    fake_dns(monkeypatch, {})
    with pytest.raises(OSError):
        resolve_webhook_target("https://alpha.test/hook")


# ------------------------------------------------------------------ worker integration
class _FakeSession:
    def __init__(self, log):
        self.log = log

    def scalar(self, _stmt):
        return self.log

    def commit(self):
        pass


def _fake_log(url):
    from datetime import datetime

    from app.db.enums import WebhookStatus
    return SimpleNamespace(
        id="log-1", event="payment.succeeded", payload={"a": 1}, created_at=datetime(2026, 1, 1),
        status=WebhookStatus.PENDING, attempts=0, last_attempted_at=None, delivered_at=None,
        merchant=SimpleNamespace(webhook_url=url, api_key="k"),
    )


@pytest.fixture
def worker(monkeypatch):
    log = _fake_log("https://hooks.merchant.com/nexpay")
    sent = []

    @contextmanager
    def scope():
        yield _FakeSession(log)

    class _Client:
        def __init__(self, **kwargs):
            sent.append({"client": kwargs})

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, **kwargs):
            sent[-1].update(url=url, **kwargs)
            return SimpleNamespace(status_code=200)

    monkeypatch.setattr(tasks, "session_scope", scope)
    monkeypatch.setattr(tasks.httpx, "Client", _Client)
    return SimpleNamespace(log=log, sent=sent)


def test_worker_posts_to_pinned_ip_with_original_host_and_sni(monkeypatch, worker):
    fake_dns(monkeypatch, {"hooks.merchant.com": ["93.184.215.14"]})
    assert tasks._deliver("log-1") == "delivered"
    (req,) = worker.sent
    assert req["url"] == "https://93.184.215.14/nexpay"
    assert req["headers"]["Host"] == "hooks.merchant.com"
    assert req["extensions"] == {"sni_hostname": "hooks.merchant.com"}
    assert req["client"]["follow_redirects"] is False and req["client"]["trust_env"] is False


def test_worker_never_sends_to_internal_address(monkeypatch, worker):
    fake_dns(monkeypatch, {"hooks.merchant.com": ["169.254.169.254"]})
    with pytest.raises(tasks.DeliveryBlocked):
        tasks._deliver("log-1")
    assert worker.sent == []


def test_worker_dns_failure_is_retryable(monkeypatch, worker):
    fake_dns(monkeypatch, {})
    with pytest.raises(tasks.DeliveryFailed):
        tasks._deliver("log-1")
    assert worker.sent == []


def test_blocked_delivery_dead_letters_without_retrying(monkeypatch):
    from app.worker.celery_app import celery_app
    calls, failed = [], []

    def deliver(log_id):
        calls.append(log_id)
        raise tasks.DeliveryBlocked("hooks.evil.com resolves to a non-public address (10.0.0.5)")

    monkeypatch.setattr(tasks, "_deliver", deliver)
    monkeypatch.setattr(tasks, "_mark_failed", lambda i, reason: failed.append(i))
    celery_app.conf.task_always_eager = True
    try:
        assert tasks.deliver_webhook.apply(args=["log-9"]).result == "blocked"
    finally:
        celery_app.conf.task_always_eager = False
    assert calls == ["log-9"] and failed == ["log-9"]

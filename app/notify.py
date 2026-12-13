"""Alert delivery to agencies: signed webhook plus an email stub.

Webhook requests carry `X-ALPR-Signature: sha256=<hex>` = HMAC-SHA256(secret, raw body),
and `X-ALPR-Alert-Id` so receivers can de-duplicate retries.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import ipaddress
import logging
import socket
from typing import Protocol
from urllib.parse import urlparse

log = logging.getLogger("alpr.notify")


class DeliveryError(Exception):
    pass


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def check_public_host(url: str) -> None:
    """Refuse webhook URLs that resolve to private, loopback, link-local or other non-public
    addresses, so an agency account can't make the server call its own internal network (SSRF)."""
    host = urlparse(url).hostname
    if not host:
        raise DeliveryError("webhook URL has no host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise DeliveryError("webhook host does not resolve")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise DeliveryError("webhook host resolves to a non-public address")


class Notifier(Protocol):
    def send_webhook(self, *, url: str, secret: str, alert_id: str, payload: dict) -> None: ...
    def send_email(self, *, to: str, subject: str, body: str) -> None: ...


class HttpNotifier:
    def __init__(self, timeout: float = 5.0):
        self.timeout = timeout

    def send_webhook(self, *, url, secret, alert_id, payload):
        import httpx

        check_public_host(url)  # re-checked at send time: DNS can change after setup
        body = json.dumps(payload, separators=(",", ":"), default=str).encode()
        try:
            r = httpx.post(url, content=body, timeout=self.timeout, follow_redirects=False, headers={
                "Content-Type": "application/json", "X-ALPR-Alert-Id": alert_id,
                "X-ALPR-Signature": sign(secret, body)})
        except httpx.HTTPError as e:
            raise DeliveryError(f"webhook error: {type(e).__name__}")
        if r.status_code >= 300:
            raise DeliveryError(f"webhook HTTP {r.status_code}")

    def send_email(self, *, to, subject, body):
        # Stub: wire to SES/SendGrid/Postmark in production.
        log.info("EMAIL to=%s subject=%s", to, subject)


class RecordingNotifier:
    """For tests and local dev: records what would have been sent."""
    def __init__(self):
        self.webhooks: list[dict] = []
        self.emails: list[dict] = []
        self.fail_webhooks = False

    def send_webhook(self, *, url, secret, alert_id, payload):
        if self.fail_webhooks:
            raise DeliveryError("webhook HTTP 503")
        body = json.dumps(payload, separators=(",", ":"), default=str).encode()
        self.webhooks.append({"url": url, "alert_id": alert_id, "payload": payload, "signature": sign(secret, body)})

    def send_email(self, *, to, subject, body):
        self.emails.append({"to": to, "subject": subject, "body": body})


notifier: Notifier = HttpNotifier()

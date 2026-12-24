"""
Webhook alerting plugin.

POSTs a JSON description of a finding to one or more configured URLs.
Outbound requests are restricted: https only, no private, loopback or
link-local addresses, no redirects. Each restriction can be relaxed in the
plugin configuration.
"""

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import time
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from .base import BaseAlertingPlugin

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-SIEMatic-Signature"
DEFAULT_TIMEOUT = 10
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 1.0
MESSAGE_LIMIT = 500


class WebhookRefused(Exception):
    """The destination breaks the configured policy. Never retried."""


def _is_blocked_address(value):
    ip = ipaddress.ip_address(value.split("%", 1)[0])
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _make_guarded(connection_class):
    """Check the address a socket really connected to (guards DNS rebinding)."""

    class Guarded(connection_class):
        allow_private = False

        def _new_conn(self):
            sock = super()._new_conn()
            if not self.allow_private:
                try:
                    blocked = _is_blocked_address(sock.getpeername()[0])
                except ValueError:
                    blocked = True
                if blocked:
                    sock.close()
                    raise WebhookRefused("destination resolved to a non-public address")
            return sock

    return Guarded


class _GuardedAdapter(HTTPAdapter):
    def __init__(self, allow_private, **kwargs):
        self._allow_private = allow_private
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        allow = self._allow_private
        http_conn = type("HTTPConn", (_make_guarded(HTTPConnection),), {"allow_private": allow})
        https_conn = type("HTTPSConn", (_make_guarded(HTTPSConnection),), {"allow_private": allow})
        http_pool = type("HTTPPool", (HTTPConnectionPool,), {"ConnectionCls": http_conn})
        https_pool = type("HTTPSPool", (HTTPSConnectionPool,), {"ConnectionCls": https_conn})
        self.poolmanager.pool_classes_by_scheme = {"http": http_pool, "https": https_pool}


class WebhookAlert(BaseAlertingPlugin):
    """
    Alerting plugin that POSTs findings as JSON to webhook URLs.

    Config keys:
      urls                    list of destination URLs (required)
      secret_env              name of an environment variable that holds the
                              HMAC-SHA256 secret (optional)
      timeout                 seconds per attempt, default 10
      attempts                tries per URL, default 3
      backoff                 seconds before the second try, doubled after, default 1
      allowed_hosts           host names that may be called (optional, default any)
      allow_private_addresses allow private, loopback and link-local targets, default False
      allow_insecure_http     allow http:// URLs, default False
      base_url                public URL of the SIEMatic web UI, used for the link
    """
    name = 'webhook_alert'

    def send_alert(self, finding):
        urls = self.config.get('urls') or []
        if not urls:
            logger.warning("No URLs configured for webhook alert")
            return
        body = json.dumps(self.build_payload(finding), default=str).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'User-Agent': 'SIEMatic-webhook'}

        secret_env = self.config.get('secret_env')
        if secret_env:
            secret = os.environ.get(secret_env)
            if not secret:
                logger.error(
                    "Webhook alert for finding %s not sent: environment variable %s is not set",
                    finding.id, secret_env,
                )
                return
            digest = hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest()
            headers[SIGNATURE_HEADER] = f"sha256={digest}"

        for index, url in enumerate(urls):
            self._deliver(finding, index, url, body, headers)

    def build_payload(self, finding):
        event = finding.event
        base_url = (self.config.get('base_url') or '').rstrip('/')
        link = f"{base_url}/findings/{finding.id}/" if base_url else None
        return {
            'finding_id': finding.id,
            'rule': finding.rule_name,
            'severity': finding.severity,
            'time': finding.created_at.isoformat() if finding.created_at else None,
            'host': event.host,
            'message': (finding.description or '')[:MESSAGE_LIMIT],
            'link': link,
            'mitre_tactic': finding.mitre_tactic,
            'mitre_technique': finding.mitre_technique,
            'event': {
                'id': event.id,
                'index': event.index,
                'sourcetype': event.sourcetype,
                'source': event.source,
                'fields': event.extracted_fields or {},
            },
        }

    def _check_url(self, url):
        parts = urlsplit(url)
        allow_http = self.config.get('allow_insecure_http', False)
        if parts.scheme != 'https' and not (allow_http and parts.scheme == 'http'):
            raise WebhookRefused("scheme not allowed")
        host = parts.hostname
        if not host:
            raise WebhookRefused("no host in URL")
        allowed = self.config.get('allowed_hosts')
        if allowed and host.lower() not in {h.lower() for h in allowed}:
            raise WebhookRefused("host not in allow-list")
        if not self.config.get('allow_private_addresses', False):
            try:
                infos = socket.getaddrinfo(host, parts.port or (443 if parts.scheme == 'https' else 80),
                                           type=socket.SOCK_STREAM)
            except socket.gaierror:
                raise WebhookRefused("host does not resolve")
            for info in infos:
                if _is_blocked_address(info[4][0]):
                    raise WebhookRefused("destination resolves to a non-public address")
        return host

    def _deliver(self, finding, index, url, body, headers):
        attempts = max(1, int(self.config.get('attempts', DEFAULT_ATTEMPTS)))
        delay = float(self.config.get('backoff', DEFAULT_BACKOFF))
        timeout = float(self.config.get('timeout', DEFAULT_TIMEOUT))
        # Log the position, never the URL: webhook URLs often carry tokens.
        label = f"url #{index + 1}"
        failure = None
        for attempt in range(1, attempts + 1):
            try:
                self._check_url(url)
                self._post(url, body, headers, timeout)
                logger.info("Webhook alert sent for finding %s to %s", finding.id, label)
                return
            except WebhookRefused as e:
                logger.error("Webhook alert for finding %s to %s refused: %s", finding.id, label, e)
                return
            except _Retryable as e:
                failure = e.kind
            except requests.exceptions.RequestException as e:
                refused = _find_refusal(e)
                if refused:
                    logger.error("Webhook alert for finding %s to %s refused: %s",
                                 finding.id, label, refused)
                    return
                failure = type(e).__name__
            if attempt < attempts:
                time.sleep(delay * 2 ** (attempt - 1))
        logger.error("Webhook alert for finding %s to %s failed after %d attempts: %s",
                     finding.id, label, attempts, failure)

    def _post(self, url, body, headers, timeout):
        session = requests.Session()
        session.trust_env = False  # ignore proxy variables that would bypass the address check
        adapter = _GuardedAdapter(allow_private=self.config.get('allow_private_addresses', False))
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        try:
            response = session.post(url, data=body, headers=headers, timeout=timeout,
                                    allow_redirects=False)
        finally:
            session.close()
        if 300 <= response.status_code < 400:
            raise WebhookRefused("redirect refused")
        if response.status_code >= 500 or response.status_code == 429:
            raise _Retryable(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise WebhookRefused(f"receiver rejected the alert with HTTP {response.status_code}")


class _Retryable(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def _find_refusal(exc):
    """Find a WebhookRefused wrapped inside a requests/urllib3 exception chain."""
    seen = set()
    stack = [exc]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, WebhookRefused):
            return str(current)
        stack.extend([current.__cause__, current.__context__])
        stack.extend(a for a in getattr(current, 'args', ()) if isinstance(a, BaseException))
        reason = getattr(current, 'reason', None)
        if isinstance(reason, BaseException):
            stack.append(reason)
    return None

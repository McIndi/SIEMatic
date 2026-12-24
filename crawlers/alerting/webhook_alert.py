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
import re
import socket
import threading
import time
import traceback
from urllib.parse import quote, unquote, urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from .base import BaseAlertingPlugin

logger = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-SIEMatic-Signature"
DEFAULT_TIMEOUT = 10
DEFAULT_ATTEMPT_DEADLINE = 15
DEFAULT_ATTEMPTS = 3
DEFAULT_BACKOFF = 1.0
MESSAGE_LIMIT = 500


class WebhookRefused(Exception):
    """The destination breaks the configured policy. Never retried."""


# Blocked by network as well as by the ipaddress flags, so the policy does not
# depend on how a given Python version classifies these ranges.
_BLOCKED_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "100.64.0.0/10",    # carrier-grade NAT (includes 100.100.100.200)
    "168.63.129.16/32",  # Azure platform address
    "2002::/16",        # 6to4
    "64:ff9b::/96",     # NAT64
    "64:ff9b:1::/48",   # local-use NAT64
))


def _is_blocked_address(value):
    ip = ipaddress.ip_address(value.split("%", 1)[0])
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if any(ip.version == net.version and ip in net for net in _BLOCKED_NETWORKS):
        return True
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


class _Cancelled(Exception):
    """The attempt passed its deadline and must not touch the network any more."""


class _Attempt:
    """State shared by one delivery attempt and its connection objects."""

    def __init__(self, allow_private):
        self.allow_private = allow_private
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.sockets = []
        self.host = None   # host name from the URL, as checked
        self.ip = None     # the one address every connection must use

    def check_live(self):
        if self.cancel.is_set():
            raise _Cancelled()

    def track(self, sock):
        with self.lock:
            if not self.cancel.is_set():
                self.sockets.append(sock)
                return
        _close(sock)
        raise _Cancelled()

    def abort(self):
        """Stop the attempt: nothing new may connect or send, open sockets are shut down."""
        with self.lock:
            self.cancel.set()
            sockets, self.sockets = self.sockets, []
        for sock in sockets:
            _close(sock)


def _close(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except (OSError, ValueError):
        pass
    try:
        sock.close()
    except OSError:
        pass


def _norm_host(host):
    return (host or "").strip("[]").rstrip(".").lower()


def _make_guarded(connection_class):
    """Connection that only ever dials the address that was checked."""

    class Guarded(connection_class):
        attempt = None

        def _new_conn(self):
            st = self.attempt
            st.check_live()
            if st.ip is None or _norm_host(self.host) != st.host:
                raise WebhookRefused("destination was not checked")
            sock = socket.create_connection((st.ip, self.port), self.timeout)
            st.track(sock)
            if not st.allow_private:
                try:
                    blocked = _is_blocked_address(sock.getpeername()[0])
                except ValueError:
                    blocked = True
                if blocked:
                    _close(sock)
                    raise WebhookRefused("destination resolved to a non-public address")
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            return sock

        def connect(self):
            super().connect()
            # After TLS the connection holds a new socket object. Track that one too.
            self.attempt.track(self.sock)
            self.attempt.check_live()

        def request(self, *args, **kwargs):
            self.attempt.check_live()
            return super().request(*args, **kwargs)

    return Guarded


class _GuardedAdapter(HTTPAdapter):
    def __init__(self, attempt, **kwargs):
        self._attempt = attempt
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        http_conn = type("HTTPConn", (_make_guarded(HTTPConnection),), {"attempt": self._attempt})
        https_conn = type("HTTPSConn", (_make_guarded(HTTPSConnection),), {"attempt": self._attempt})
        http_pool = type("HTTPPool", (HTTPConnectionPool,), {"ConnectionCls": http_conn})
        https_pool = type("HTTPSPool", (HTTPSConnectionPool,), {"ConnectionCls": https_conn})
        self.poolmanager.pool_classes_by_scheme = {"http": http_pool, "https": https_pool}


class _UrlScrubFilter(logging.Filter):
    """Drop any log record that contains the path or query of a URL in use.

    Webhook URLs often carry a token in the path. HTTP libraries log URLs,
    sometimes with a traceback, so the check covers message, arguments and
    exception text.
    """

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self._fragments = {}

    def add(self, fragments):
        with self._lock:
            for f in fragments:
                self._fragments[f] = self._fragments.get(f, 0) + 1

    def discard(self, fragments):
        with self._lock:
            for f in fragments:
                left = self._fragments.get(f, 0) - 1
                if left > 0:
                    self._fragments[f] = left
                else:
                    self._fragments.pop(f, None)

    def filter(self, record):
        with self._lock:
            fragments = list(self._fragments)
        if not fragments:
            return True
        parts = []
        try:
            parts.append(record.getMessage())
        except Exception:
            parts.append(str(record.msg))
        parts.append(str(record.msg))
        parts.append(repr(record.args))
        if record.exc_text:
            parts.append(record.exc_text)
        if record.exc_info and record.exc_info[0] is not None:
            parts.append("".join(traceback.format_exception(*record.exc_info)))
        if record.stack_info:
            parts.append(record.stack_info)
        text = "\n".join(parts)
        return not any(f in text for f in fragments)


_scrub_filter = _UrlScrubFilter()
_FILTERED_LOGGERS = ("urllib3", "urllib3.connectionpool", "urllib3.connection",
                     "urllib3.response", "urllib3.util.retry", __name__)


def _install_log_guards():
    """Idempotent. Run before each attempt because logging config can reset loggers."""
    for name in _FILTERED_LOGGERS:
        log = logging.getLogger(name)
        if _scrub_filter not in log.filters:
            log.addFilter(_scrub_filter)
    for name in ('urllib3', 'urllib3.connectionpool'):
        logging.getLogger(name).setLevel(logging.WARNING)


def _url_fragments(url):
    """Parts of a URL that may hold a secret: path and query, in raw and decoded form."""
    try:
        parts = urlsplit(url)
        path_query = parts.path + (f"?{parts.query}" if parts.query else "")
    except ValueError:
        return {url} if len(url) > 3 else set()
    found = set()
    for value in (path_query, unquote(path_query), quote(unquote(path_query), safe="/?=&")):
        if len(value) > 1:
            found.add(value)
    for segment in re.split(r"[/?&=;]", unquote(path_query)):
        if len(segment) >= 4:
            found.add(segment)
    return found


class WebhookAlert(BaseAlertingPlugin):
    """
    Alerting plugin that POSTs findings as JSON to webhook URLs.

    Config keys:
      urls                    list of destination URLs (required)
      secret_env              name of an environment variable that holds the
                              HMAC-SHA256 secret (optional)
      timeout                 seconds per socket operation, default 10
      attempt_deadline        total seconds one attempt may take, default 15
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
                    "Webhook alert for finding %s not sent: signing secret is not available",
                    finding.id,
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

    def _check_url(self, url, attempt):
        """Validate the URL, resolve it once, and pin the checked address on the attempt."""
        if re.search(r"[\s\\\x00-\x1f\x7f]", url):
            raise WebhookRefused("invalid URL")
        try:
            parts = urlsplit(url)
            port = parts.port
            host = parts.hostname
        except ValueError:
            raise WebhookRefused("invalid URL")
        if '@' in parts.netloc:
            raise WebhookRefused("user information in URL is not allowed")
        allow_http = self.config.get('allow_insecure_http', False)
        if parts.scheme != 'https' and not (allow_http and parts.scheme == 'http'):
            raise WebhookRefused("scheme not allowed")
        if not host:
            raise WebhookRefused("no host in URL")
        allowed = self.config.get('allowed_hosts')
        if allowed and _norm_host(host) not in {_norm_host(h) for h in allowed}:
            raise WebhookRefused("host not in allow-list")
        try:
            infos = socket.getaddrinfo(host, port or (443 if parts.scheme == 'https' else 80),
                                       type=socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            raise WebhookRefused("host does not resolve")
        if not infos:
            raise WebhookRefused("host does not resolve")
        if not attempt.allow_private:
            for info in infos:
                if _is_blocked_address(info[4][0]):
                    raise WebhookRefused("destination resolves to a non-public address")
        attempt.check_live()
        attempt.host = _norm_host(host)
        attempt.ip = infos[0][4][0]

    def _deliver(self, finding, index, url, body, headers):
        attempts = max(1, int(self.config.get('attempts', DEFAULT_ATTEMPTS)))
        delay = float(self.config.get('backoff', DEFAULT_BACKOFF))
        timeout = float(self.config.get('timeout', DEFAULT_TIMEOUT))
        # Log the position, never the URL: webhook URLs often carry tokens.
        label = f"url #{index + 1}"
        failure = None
        for attempt in range(1, attempts + 1):
            try:
                self._post(url, body, headers, timeout)
                logger.info("Webhook alert sent for finding %s to %s", finding.id, label)
                return
            except WebhookRefused as e:
                logger.error("Webhook alert for finding %s to %s refused: %s", finding.id, label, e)
                return
            except _Retryable as e:
                failure = e.kind
            if attempt < attempts:
                time.sleep(delay * 2 ** (attempt - 1))
        logger.error("Webhook alert for finding %s to %s failed after %d attempts: %s",
                     finding.id, label, attempts, failure)

    def _post(self, url, body, headers, timeout):
        """One attempt. Reads status and headers only, and stops at a hard deadline.

        Raises only WebhookRefused or _Retryable. Both carry fixed text or an
        exception class name, never text from the HTTP stack or the URL.
        """
        deadline = float(self.config.get('attempt_deadline', DEFAULT_ATTEMPT_DEADLINE))
        _install_log_guards()
        fragments = _url_fragments(url)
        _scrub_filter.add(fragments)
        attempt = _Attempt(self.config.get('allow_private_addresses', False))
        session = requests.Session()
        session.trust_env = False  # ignore proxy variables that would bypass the address check
        adapter = _GuardedAdapter(attempt)
        session.mount('http://', adapter)
        session.mount('https://', adapter)
        outcome = {}

        def work():
            try:
                self._check_url(url, attempt)
                response = session.post(url, data=body, headers=headers, timeout=timeout,
                                        allow_redirects=False, stream=True)
                try:
                    outcome['status'] = response.status_code
                finally:
                    response.close()  # never read the body
            except BaseException as e:  # reduced to a class name or fixed text below
                refused = _find_refusal(e)
                if refused:
                    outcome['refused'] = refused
                else:
                    outcome['error_class'] = type(e).__name__

        try:
            worker = threading.Thread(target=work, daemon=True, name="webhook-attempt")
            worker.start()
            worker.join(deadline)
            timed_out = worker.is_alive()
            if timed_out:
                attempt.abort()
                worker.join(1)
            else:
                attempt.cancel.set()
            session.close()
        finally:
            _scrub_filter.discard(fragments)
        if timed_out:
            raise _Retryable("attempt deadline exceeded")
        if 'refused' in outcome:
            raise WebhookRefused(outcome['refused'])
        if 'error_class' in outcome:
            raise _Retryable(outcome['error_class'])
        status = outcome['status']
        if 300 <= status < 400:
            raise WebhookRefused("redirect refused")
        if status >= 500 or status == 429:
            raise _Retryable(f"HTTP {status}")
        if status >= 400:
            raise WebhookRefused(f"receiver rejected the alert with HTTP {status}")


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

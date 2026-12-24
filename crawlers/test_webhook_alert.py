import datetime
import hashlib
import socket
import ssl
import tempfile
import hmac
import json
import logging
import os
import threading
import time
import tracemalloc
import traceback
import warnings
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from django.core import mail
from django.test import TestCase, override_settings

from events.models import Event

from .alerting.webhook_alert import WebhookAlert, _BLOCKED_NETWORKS, _is_blocked_address
import ipaddress

from .alerting.email_alert import EmailAlert
from .alerting.webhook_alert import _GuardedAdapter
from .models import Finding

SECRET = "s3cr3t-value-for-tests"


class FakeReceiver:
    """Local HTTP server that records requests and replays scripted responses."""

    def __init__(self, responses=None, delay=0, big=0, drip=False):
        self.big = big
        self.drip = drip
        self.requests = []
        self.responses = list(responses or [(200, {})])
        self.delay = delay
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(length)
                outer.requests.append((self.path, dict(self.headers), body))
                if outer.delay:
                    time.sleep(outer.delay)
                status, headers = outer.responses[min(len(outer.requests), len(outer.responses)) - 1]
                try:
                    if outer.drip:  # endless header, one byte at a time
                        self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                        self.wfile.flush()
                        for _ in range(200):
                            self.wfile.write(b"X")
                            self.wfile.flush()
                            time.sleep(0.2)
                        return
                    if outer.big:
                        self.send_response(status)
                        self.send_header('Content-Length', str(outer.big))
                        self.end_headers()
                        chunk = b"A" * 65536
                        for _ in range(outer.big // len(chunk)):
                            self.wfile.write(chunk)
                        return
                    self.send_response(status)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}/hook"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _self_signed_cert(directory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    cert_path, key_path = os.path.join(directory, "c.pem"), os.path.join(directory, "k.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                  serialization.NoEncryption()))
    return cert_path, key_path


class RawReceiver:
    """Plain TCP server that sends fixed bytes (optionally over TLS, optionally one byte at a time)."""

    def __init__(self, payload=b"", tls_dir=None, drip=False):
        self.payload, self.drip, self.accepted = payload, drip, 0
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(5)
        self.port = self.listener.getsockname()[1]
        self.ctx = None
        if tls_dir:
            self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.ctx.load_cert_chain(*_self_signed_cert(tls_dir))
        self.stop = False
        self.thread = threading.Thread(target=self.serve, daemon=True)

    def serve(self):
        while not self.stop:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.accepted += 1
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        try:
            if self.ctx:
                conn = self.ctx.wrap_socket(conn, server_side=True)
            conn.settimeout(2)
            conn.recv(65536)
            if self.drip:
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                for _ in range(100):
                    conn.sendall(b"X")
                    time.sleep(0.2)
            else:
                conn.sendall(self.payload)
        except (OSError, ssl.SSLError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop = True
        self.listener.close()


class WebhookAlertTests(TestCase):
    def setUp(self):
        event = Event.objects.create(
            host="web-01", data="failed login", extracted_fields={"user": "alice", "src_ip": "10.1.2.3"},
        )
        self.finding = Finding.objects.create(
            event=event, rule_name="Failed login", description="Too many failures.", severity="high",
        )

    def config(self, receiver, **extra):
        cfg = {
            "urls": [receiver.url], "allow_private_addresses": True, "allow_insecure_http": True,
            "backoff": 0, "timeout": 2, "base_url": "https://siem.example.test/",
        }
        cfg.update(extra)
        return cfg

    def test_success_sends_expected_payload(self):
        with FakeReceiver() as rx:
            WebhookAlert(self.config(rx)).send_alert(self.finding)
        self.assertEqual(len(rx.requests), 1)
        path, headers, body = rx.requests[0]
        data = json.loads(body)
        self.assertEqual(data["rule"], "Failed login")
        self.assertEqual(data["severity"], "high")
        self.assertEqual(data["host"], "web-01")
        self.assertEqual(data["message"], "Too many failures.")
        self.assertEqual(data["link"], f"https://siem.example.test/findings/{self.finding.id}/")
        self.assertEqual(data["event"]["fields"], {"user": "alice", "src_ip": "10.1.2.3"})
        self.assertTrue(data["time"])
        self.assertNotIn("X-SIEMatic-Signature", headers)

    def test_signature_matches_body(self):
        with mock.patch.dict(os.environ, {"WH_SECRET": SECRET}), FakeReceiver() as rx:
            WebhookAlert(self.config(rx, secret_env="WH_SECRET")).send_alert(self.finding)
        _, headers, body = rx.requests[0]
        expected = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-SIEMatic-Signature"], f"sha256={expected}")

    def test_missing_secret_sends_nothing(self):
        env = {k: v for k, v in os.environ.items() if k != "WH_SECRET"}
        with mock.patch.dict(os.environ, env, clear=True), FakeReceiver() as rx:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                WebhookAlert(self.config(rx, secret_env="WH_SECRET")).send_alert(self.finding)
        self.assertEqual(rx.requests, [])

    def test_timeout_retries_then_logs_class(self):
        with FakeReceiver(delay=0.5) as rx:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                WebhookAlert(self.config(rx, timeout=0.1)).send_alert(self.finding)
            time.sleep(1.6)  # let the slow handlers finish before shutdown
        self.assertEqual(len(rx.requests), 3)
        self.assertIn("ReadTimeout", logs.output[-1])

    def test_5xx_retries_until_success(self):
        with FakeReceiver([(503, {}), (500, {}), (200, {})]) as rx:
            WebhookAlert(self.config(rx)).send_alert(self.finding)
        self.assertEqual(len(rx.requests), 3)

    def test_5xx_gives_up_after_three_tries(self):
        with FakeReceiver([(502, {})]) as rx:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                WebhookAlert(self.config(rx)).send_alert(self.finding)
        self.assertEqual(len(rx.requests), 3)
        self.assertIn("HTTP 502", logs.output[-1])

    def test_4xx_is_not_retried(self):
        with FakeReceiver([(400, {})]) as rx:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                WebhookAlert(self.config(rx)).send_alert(self.finding)
        self.assertEqual(len(rx.requests), 1)

    def test_redirect_is_refused_and_not_followed(self):
        with FakeReceiver() as target, FakeReceiver([(302, {"Location": target.url})]) as rx:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                WebhookAlert(self.config(rx)).send_alert(self.finding)
        self.assertEqual(len(rx.requests), 1)
        self.assertEqual(target.requests, [])
        self.assertIn("redirect refused", logs.output[-1])

    def test_loopback_refused_by_default(self):
        with FakeReceiver() as rx:
            cfg = self.config(rx, allow_private_addresses=False)
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                WebhookAlert(cfg).send_alert(self.finding)
        self.assertEqual(rx.requests, [])

    def test_private_literals_refused(self):
        for host in ("10.0.0.5", "192.168.1.1", "169.254.169.254", "[::1]", "[fe80::1]", "[::ffff:127.0.0.1]"):
            with self.subTest(host=host):
                cfg = {"urls": [f"https://{host}/hook"], "backoff": 0}
                with mock.patch("requests.Session.post") as post:
                    with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                        WebhookAlert(cfg).send_alert(self.finding)
                post.assert_not_called()

    def test_hostname_resolving_private_refused(self):
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.9", 443))]):
            with mock.patch("requests.Session.post") as post:
                with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                    WebhookAlert({"urls": ["https://hooks.example.test/x"]}).send_alert(self.finding)
        post.assert_not_called()

    def test_http_refused_by_default(self):
        with mock.patch("requests.Session.post") as post:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                WebhookAlert({"urls": ["http://hooks.example.test/x"]}).send_alert(self.finding)
        post.assert_not_called()

    def test_host_allow_list(self):
        with mock.patch("requests.Session.post") as post:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                WebhookAlert({"urls": ["https://other.example.test/x"],
                              "allowed_hosts": ["hooks.example.test"]}).send_alert(self.finding)
        post.assert_not_called()
        self.assertIn("allow-list", logs.output[-1])

    def test_secret_and_url_not_in_logs(self):
        url_token = "tok-9f8e7d"
        with mock.patch.dict(os.environ, {"WH_SECRET": SECRET}), FakeReceiver([(500, {})]) as rx:
            cfg = self.config(rx, secret_env="WH_SECRET", urls=[rx.url + "?t=" + url_token])
            with self.assertLogs("crawlers.alerting.webhook_alert", logging.DEBUG) as logs:
                WebhookAlert(cfg).send_alert(self.finding)
        text = "\n".join(logs.output)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(url_token, text)
        self.assertNotIn(hashlib.sha256(SECRET.encode()).hexdigest(), text)

    def test_slow_drip_receiver_stops_at_deadline(self):
        with FakeReceiver(drip=True) as rx:
            cfg = self.config(rx, attempts=1, attempt_deadline=1, timeout=10)
            start = time.monotonic()
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                WebhookAlert(cfg).send_alert(self.finding)
            elapsed = time.monotonic() - start
        self.assertLess(elapsed, 4)
        self.assertIn("deadline", logs.output[-1])

    def test_big_body_is_not_read(self):
        with FakeReceiver(big=200 * 1024 * 1024) as rx:
            cfg = self.config(rx, attempts=1)
            tracemalloc.start()
            try:
                start = time.monotonic()
                WebhookAlert(cfg).send_alert(self.finding)
                elapsed = time.monotonic() - start
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertLess(elapsed, 5)
        self.assertLess(peak, 8 * 1024 * 1024)

    def test_urllib3_and_root_logs_never_carry_path_token(self):
        token = "TOKEN-XYZ"
        root = logging.getLogger()
        old = root.level
        root.setLevel(logging.DEBUG)  # as when DEBUG is on in settings
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Grab(logging.DEBUG)
        root.addHandler(handler)
        try:
            for status in (200, 429, 404, 503, 302):
                with self.subTest(status=status):
                    records.clear()
                    with FakeReceiver([(status, {"Location": "http://127.0.0.1:1/x"})]) as rx:
                        url = rx.url.replace("/hook", f"/services/{token}")
                        cfg = self.config(rx, urls=[url], attempts=1)
                        WebhookAlert(cfg).send_alert(self.finding)
                    self.assertTrue(records)
                    for r in records:
                        blob = " ".join([r.getMessage(), repr(r.args), repr(r.exc_info)])
                        self.assertNotIn(token, blob)
        finally:
            root.removeHandler(handler)
            root.setLevel(old)

    def test_cgnat_6to4_nat64_blocked_by_explicit_networks(self):
        for addr in ("100.64.0.1", "100.100.100.200", "100.127.255.254",
                     "2002:7f00:1::1", "2002:0a00:1::1", "64:ff9b::7f00:1", "64:ff9b:1::1"):
            with self.subTest(addr=addr):
                ip = ipaddress.ip_address(addr)
                self.assertTrue(any(ip in n for n in _BLOCKED_NETWORKS))
                self.assertTrue(_is_blocked_address(addr))
        self.assertFalse(_is_blocked_address("100.128.0.1"))
        self.assertFalse(_is_blocked_address("93.184.216.34"))

    # -- one request per alert, nothing after the deadline --

    def _slow_once(self, real, delay):
        calls = []

        def wrapper(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                time.sleep(delay)
            return real(*a, **k)

        return wrapper

    def test_slow_dns_after_deadline_sends_nothing(self):
        with FakeReceiver() as rx:
            cfg = self.config(rx, attempts=1, attempt_deadline=0.4)
            with mock.patch("crawlers.alerting.webhook_alert.socket.getaddrinfo",
                            side_effect=self._slow_once(socket.getaddrinfo, 1.2)):
                with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                    WebhookAlert(cfg).send_alert(self.finding)
                time.sleep(1.6)
        self.assertEqual(rx.requests, [])

    def test_slow_connect_after_deadline_sends_nothing(self):
        with FakeReceiver() as rx:
            cfg = self.config(rx, attempts=1, attempt_deadline=0.4)
            with mock.patch("crawlers.alerting.webhook_alert.socket.create_connection",
                            side_effect=self._slow_once(socket.create_connection, 1.2)):
                with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                    WebhookAlert(cfg).send_alert(self.finding)
                time.sleep(1.6)
        self.assertEqual(rx.requests, [])

    def test_slow_dns_then_retry_delivers_exactly_once(self):
        for target, real in (("getaddrinfo", socket.getaddrinfo),
                             ("create_connection", socket.create_connection)):
            with self.subTest(slow=target), FakeReceiver() as rx:
                cfg = self.config(rx, attempts=3, attempt_deadline=0.4)
                with mock.patch(f"crawlers.alerting.webhook_alert.socket.{target}",
                                side_effect=self._slow_once(real, 1.2)):
                    WebhookAlert(cfg).send_alert(self.finding)
                    time.sleep(1.6)
                self.assertEqual(len(rx.requests), 1)

    def test_https_header_drip_ends_the_worker_thread(self):
        def no_verify(adapter, conn, url, verify, cert):
            conn.cert_reqs = "CERT_NONE"
            conn.ca_certs = None

        with tempfile.TemporaryDirectory() as tmp, RawReceiver(tls_dir=tmp, drip=True) as rx:
            cfg = {"urls": [f"https://127.0.0.1:{rx.port}/hook"], "allow_private_addresses": True,
                   "attempts": 1, "attempt_deadline": 1, "timeout": 10}
            with mock.patch.object(_GuardedAdapter, "cert_verify", no_verify), \
                    warnings.catch_warnings():
                warnings.simplefilter("ignore")
                start = time.monotonic()
                with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                    WebhookAlert(cfg).send_alert(self.finding)
                elapsed = time.monotonic() - start
            self.assertEqual(rx.accepted, 1)
        self.assertLess(elapsed, 4)
        self.assertIn("deadline", logs.output[-1])
        alive = [t for t in threading.enumerate() if t.name == "webhook-attempt" and t.is_alive()]
        self.assertEqual(alive, [])

    # -- no URL text in any log record --

    def _capture_all_logs(self):
        root = logging.getLogger()
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Grab(logging.DEBUG)
        old = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(handler)

        def restore():
            root.removeHandler(handler)
            root.setLevel(old)

        self.addCleanup(restore)
        return records

    def test_no_url_text_in_any_log_for_every_failure(self):
        token = "TOKEN-QRS789"
        records = self._capture_all_logs()
        malformed = b"HTTP/1.1 200 OK\r\nBroken\r\nContent-Length: 0\r\n\r\n"

        def url_for(rx, scheme="http"):
            return f"{scheme}://127.0.0.1:{rx.port}/services/{token}?k={token}"

        with FakeReceiver(delay=0.5) as slow, FakeReceiver([(503, {})]) as five, \
                FakeReceiver([(302, {"Location": "http://127.0.0.1:1/" + token})]) as redir, \
                FakeReceiver([(200, {})]) as ok, FakeReceiver([(429, {})]) as limited, \
                FakeReceiver([(404, {})]) as missing, RawReceiver(malformed) as bad_headers, \
                RawReceiver(b"") as plain_tls_target:
            free = socket.socket()
            free.bind(("127.0.0.1", 0))
            closed_port = free.getsockname()[1]
            free.close()
            cases = {
                "bad port": (f"http://127.0.0.1:99999/services/{token}", {}),
                "non-numeric port": (f"http://127.0.0.1:abc/services/{token}", {}),
                "malformed headers": (url_for(bad_headers), {}),
                "connection error": (f"http://127.0.0.1:{closed_port}/services/{token}", {}),
                "timeout": (url_for(slow), {"timeout": 0.1}),
                "5xx": (url_for(five), {}),
                "redirect": (url_for(redir), {}),
                "success": (url_for(ok), {}),
                "429": (url_for(limited), {}),
                "4xx": (url_for(missing), {}),
                "bad TLS": (url_for(plain_tls_target, "https"), {}),
                "policy refusal": (f"https://10.0.0.1/services/{token}", {"allow_private_addresses": False}),
                "userinfo": (f"https://user:{token}@example.com/x", {}),
            }
            for label, (url, extra) in cases.items():
                with self.subTest(case=label):
                    records.clear()
                    cfg = {"urls": [url], "allow_private_addresses": True, "allow_insecure_http": True,
                           "backoff": 0, "timeout": 2, "attempts": 1}
                    cfg.update(extra)
                    WebhookAlert(cfg).send_alert(self.finding)
                    self.assertTrue(records, "expected at least one log record")
                    for r in records:
                        blob = " ".join([r.getMessage(), str(r.msg), repr(r.args), str(r.exc_text),
                                         repr(r.exc_info)])
                        self.assertNotIn(token, blob, r.name)
                        self.assertNotIn("services", blob, r.name)
                        self.assertNotIn("99999", blob, r.name)
                        self.assertIsNone(r.exc_info)
            time.sleep(1.2)

    def test_urllib3_header_parse_warning_is_dropped(self):
        """Probe: urllib3 logs the full URL with a traceback when headers fail to parse."""
        token = "TOKEN-HDR456"
        records = self._capture_all_logs()
        malformed = b"HTTP/1.1 200 OK\r\nBroken\r\nContent-Length: 0\r\n\r\n"
        with RawReceiver(malformed) as rx:
            cfg = {"urls": [f"http://127.0.0.1:{rx.port}/services/{token}"], "allow_private_addresses": True,
                   "allow_insecure_http": True, "attempts": 1}
            WebhookAlert(cfg).send_alert(self.finding)
        for r in records:
            self.assertNotIn(token, " ".join([r.getMessage(), repr(r.exc_info)]))
            if r.exc_info:
                self.assertNotIn(token, "".join(traceback.format_exception(*r.exc_info)))

    # -- address pinning --

    def test_public_name_with_a_private_answer_never_connects(self):
        answers = [(2, 1, 6, "", ("93.184.216.34", 443)), (2, 1, 6, "", ("10.0.0.7", 443))]
        with mock.patch("crawlers.alerting.webhook_alert.socket.getaddrinfo", return_value=answers), \
                mock.patch("crawlers.alerting.webhook_alert.socket.create_connection") as connect:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                WebhookAlert({"urls": ["https://mixed.example.test/x"], "attempts": 1}).send_alert(self.finding)
        connect.assert_not_called()

    def test_https_rebinding_connects_only_to_the_checked_address(self):
        public = [(2, 1, 6, "", ("93.184.216.34", 443))]
        private = [(2, 1, 6, "", ("10.0.0.7", 443))]
        targets = []

        def fake_connect(address, *a, **k):
            targets.append(address)
            raise ConnectionRefusedError()

        resolver = mock.Mock(side_effect=[public, private, private, private])
        with mock.patch("crawlers.alerting.webhook_alert.socket.getaddrinfo", resolver), \
                mock.patch("crawlers.alerting.webhook_alert.socket.create_connection", side_effect=fake_connect):
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                WebhookAlert({"urls": ["https://rebind.example.test/x"], "attempts": 1}).send_alert(self.finding)
        self.assertEqual(targets, [("93.184.216.34", 443)])
        self.assertEqual(resolver.call_count, 1)  # resolved once, then pinned

    def test_encoded_and_tricky_hosts_are_refused_without_connecting(self):
        urls = [
            "https://2130706433/x",              # decimal 127.0.0.1
            "https://0177.0.0.1/x",              # octal
            "https://0x7f.0.0.1/x",              # hex
            "https://0x7f000001/x",
            "https://127.1/x",                   # short form
            "https://[::ffff:127.0.0.1]/x",      # IPv6-mapped IPv4
            "https://[::ffff:7f00:1]/x",
            "https://localhost./x",              # trailing dot
            "https://localhost/x",
            "https://example.com@127.0.0.1/x",   # user information
            "https://127.0.0.1#@example.com/x",
            "https://127.0.0.1\\@example.com/x",  # backslash
            "https://user:pw@example.com/x",
            "https://example.com:bad/x",
            "https://[fe80::1%25eth0]/x",
            "https://%31%32%37.0.0.1/x",         # percent-encoded digits
            "https://127%2e0%2e0%2e1/x",         # percent-encoded dots
            "https://%6c%6f%63%61%6c%68%6f%73%74/x",
            "https://\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54/x",  # fullwidth "localhost"
            "https://127\u30020\u30020\u30021/x",   # ideographic full stops
            "https://localhost\u3002/x",
            "https://\u2460\u2461\u2462.0.0.1/x",   # circled digits
        ]
        with mock.patch("crawlers.alerting.webhook_alert.socket.create_connection") as connect:
            for url in urls:
                with self.subTest(url=url):
                    with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR"):
                        WebhookAlert({"urls": [url], "attempts": 1, "backoff": 0}).send_alert(self.finding)
        connect.assert_not_called()

    def test_azure_wireserver_blocked(self):
        self.assertTrue(_is_blocked_address("168.63.129.16"))

    def test_email_alert_output_is_unchanged(self):
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                               DEFAULT_FROM_EMAIL="siematic@example.test"):
            EmailAlert({"recipients": ["soc@example.test"]}).send_alert(self.finding)
        message = mail.outbox[-1]
        self.assertEqual(message.subject, "SIEMatic Alert: Failed login - HIGH")
        self.assertEqual(message.from_email, "siematic@example.test")
        self.assertEqual(message.to, ["soc@example.test"])
        self.assertEqual(message.body, f"""
Finding Details:
- Rule: Failed login
- Severity: high
- Description: Too many failures.
- Event ID: {self.finding.event.id}
- Created: {self.finding.created_at}

Event Data: failed login...
""")

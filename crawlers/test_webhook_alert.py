import hashlib
import hmac
import json
import logging
import os
import threading
import time
import tracemalloc
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from django.test import TestCase

from events.models import Event

from .alerting.webhook_alert import WebhookAlert, _BLOCKED_NETWORKS, _is_blocked_address
import ipaddress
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
        self.url = f"http://127.0.0.1:{self.server.server_port}/hook"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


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

    def test_connect_time_guard_catches_rebinding(self):
        # The pre-check is bypassed, as if DNS changed after it ran.
        with FakeReceiver() as rx:
            cfg = self.config(rx, allow_private_addresses=False)
            plugin = WebhookAlert(cfg)
            with mock.patch.object(WebhookAlert, "_check_url", return_value="127.0.0.1"):
                with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                    plugin.send_alert(self.finding)
        self.assertEqual(rx.requests, [])
        self.assertIn("non-public", logs.output[-1])

    def test_path_token_never_in_log_records(self):
        """Webhook URLs often carry a secret in the path. No failure mode may log it."""
        token = "T0KEN-abc123/xyz"
        cases = {}

        def closed_port_url():
            import socket
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            s.close()
            return f"http://127.0.0.1:{port}/services/{token}"

        with FakeReceiver(delay=0.5) as slow, FakeReceiver([(503, {})]) as five, \
                FakeReceiver([(302, {"Location": "http://127.0.0.1:1/" + token})]) as redir, \
                FakeReceiver() as plain:
            cases["connection error"] = (closed_port_url(), {})
            cases["timeout"] = (slow.url.replace("/hook", f"/services/{token}"), {"timeout": 0.1})
            cases["5xx"] = (five.url.replace("/hook", f"/services/{token}"), {})
            cases["redirect"] = (redir.url.replace("/hook", f"/services/{token}"), {})
            # https to a plain HTTP server fails the TLS handshake
            cases["bad TLS"] = (plain.url.replace("http://", "https://").replace("/hook", f"/services/{token}"), {})
            cases["policy refusal"] = (f"https://10.0.0.1/services/{token}", {"allow_private_addresses": False})
            for label, (url, extra) in cases.items():
                with self.subTest(case=label):
                    cfg = {"urls": [url], "allow_private_addresses": True, "allow_insecure_http": True,
                           "backoff": 0, "timeout": 2}
                    cfg.update(extra)
                    with self.assertLogs("crawlers.alerting.webhook_alert", logging.DEBUG) as logs:
                        WebhookAlert(cfg).send_alert(self.finding)
                    for record in logs.records:
                        blob = " ".join([record.getMessage(), str(record.msg), repr(record.args),
                                         repr(record.exc_info), str(record.exc_text)])
                        self.assertNotIn("T0KEN", blob)
                        self.assertNotIn("xyz", blob)
                        self.assertIsNone(record.exc_info)
            time.sleep(1.6)

    def test_missing_secret_log_has_no_variable_name_or_value(self):
        env = {k: v for k, v in os.environ.items() if k != "WH_SECRET_NAME_X"}
        with mock.patch.dict(os.environ, env, clear=True), FakeReceiver() as rx:
            with self.assertLogs("crawlers.alerting.webhook_alert", "ERROR") as logs:
                WebhookAlert(self.config(rx, secret_env="WH_SECRET_NAME_X")).send_alert(self.finding)
        self.assertNotIn("WH_SECRET_NAME_X", "\n".join(logs.output))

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

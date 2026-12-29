"""Tests for agent transport configuration."""

import asyncio
import logging
import tempfile
import socket
import json
import time
import os
from datetime import timedelta
from io import StringIO
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from threading import Event, Thread
from unittest.mock import Mock, patch

import psutil

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from agent.models import Agent, BatchReceipt, Checkpoint
from agent.plugins.base import (
    BatchExpired,
    CheckpointedPlugin,
    PermanentDeliveryError,
    build_batch,
    collection_status,
    fetch_checkpoints,
)
from agent.plugins import plugin_process_manager
from agent.plugins.plugin_process_manager import (
    LOGIN_TIMEOUT,
    PluginProcessManager,
    RECONNECT_BACKOFF,
    RECONNECT_BACKOFF_MAX,
    _backoff_settings,
    authenticate,
    config_log_summary,
    get_session_cookie,
    get_indexer_transport,
    reconnect_delay,
    restart_limit_from_config,
    sender_process,
)
from agent.plugins.host_security_posture_plugin import HostSecurityPosturePlugin
from agent.plugins.network_security_plugin import NetworkSecurityPlugin
from agent.plugins.watchdog_plugin import WatchdogPlugin
from tools.gen_dev_cert import generate_certificate


class CheckpointModelTests(TestCase):
    def test_agent_and_checkpoint_identity_are_unique(self):
        user = get_user_model().objects.create_user(username='shipper')
        agent = Agent.objects.create(
            agent_id='cluster-a',
            user=user,
            hostname='node-a',
            address='192.0.2.10',
            version='1.0',
        )
        Checkpoint.objects.create(
            target='kube_logs:pod-a:container-a',
            cursor='cursor-1',
            agent=agent,
            index='kubernetes',
            source='pod-a/container-a',
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            Agent.objects.create(agent_id='cluster-a')
        with self.assertRaises(IntegrityError), transaction.atomic():
            Checkpoint.objects.create(
                target='kube_logs:pod-a:container-a',
                cursor='cursor-2',
            )

    def test_batch_receipt_identity_is_scoped_to_target(self):
        BatchReceipt.objects.create(
            target='keycloak:realm-a',
            batch_id='batch-1',
            content_digest='a' * 64,
            cursor='cursor-1',
            count=2,
        )
        BatchReceipt.objects.create(
            target='keycloak:realm-b',
            batch_id='batch-1',
            content_digest='a' * 64,
            cursor='cursor-1',
            count=2,
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            BatchReceipt.objects.create(
                target='keycloak:realm-a',
                batch_id='batch-1',
                content_digest='b' * 64,
                cursor='cursor-2',
                count=1,
            )

    def test_agent_group_has_only_shipper_permissions(self):
        group = Group.objects.get(name='Agent')

        self.assertEqual(
            set(group.permissions.values_list('content_type__app_label', 'codename')),
            {
                ('events', 'add_event'),
                ('agent', 'add_agent'),
                ('agent', 'change_agent'),
                ('agent', 'add_checkpoint'),
                ('agent', 'change_checkpoint'),
            },
        )


class ReceiptMaintenanceTests(TestCase):
    def test_prune_batch_receipts_removes_only_expired_rows(self):
        old = BatchReceipt.objects.create(
            target='old-target',
            batch_id='old-batch',
            content_digest='a' * 64,
            cursor='old',
            count=1,
        )
        current = BatchReceipt.objects.create(
            target='current-target',
            batch_id='current-batch',
            content_digest='b' * 64,
            cursor='current',
            count=1,
        )
        BatchReceipt.objects.filter(pk=old.pk).update(
            created=timezone.now() - timedelta(days=31)
        )

        output = StringIO()
        call_command('prune_batch_receipts', days=30, stdout=output)

        self.assertEqual(list(BatchReceipt.objects.values_list('pk', flat=True)), [current.pk])
        self.assertIn('Deleted 1', output.getvalue())


class ShipperSecurityCommandTests(TestCase):
    def test_check_shipper_users_fails_when_agent_can_also_read_events(self):
        user = get_user_model().objects.create_user(username='unsafe-shipper')
        user.groups.add(Group.objects.get(name='Agent'))
        user.groups.add(Group.objects.get(name='Registered User'))

        with self.assertRaisesRegex(CommandError, 'unsafe-shipper'):
            call_command('check_shipper_users')

    def test_check_shipper_users_accepts_write_only_agent(self):
        user = get_user_model().objects.create_user(username='safe-shipper')
        user.groups.add(Group.objects.get(name='Agent'))
        user.groups.remove(Group.objects.get(name='Registered User'))

        call_command('check_shipper_users', stdout=StringIO())

    def test_check_shipper_users_catches_direct_event_read_permission(self):
        user = get_user_model().objects.create_user(username='direct-reader')
        user.groups.add(Group.objects.get(name='Agent'))
        user.groups.remove(Group.objects.get(name='Registered User'))
        user.user_permissions.add(Permission.objects.get(
            content_type__app_label='events',
            codename='view_event',
        ))

        with self.assertRaisesRegex(CommandError, 'direct-reader'):
            call_command('check_shipper_users')


class HeartbeatPayloadTests(SimpleTestCase):
    def test_heartbeat_has_agent_identity_and_routing_metadata(self):
        from agent.management.commands.agent import build_heartbeat

        heartbeat = build_heartbeat(
            agent_id='shipper-a',
            hostname='node-a',
            children_alive={'plugin-a': True},
            plugin_managers={'plugin-a': {'alive': True, 'attempts': 0}},
            timestamp=123.0,
        )

        self.assertEqual(heartbeat['agent_id'], 'shipper-a')
        self.assertEqual(heartbeat['index'], 'agents')
        self.assertEqual(heartbeat['source'], 'agent_heartbeat')
        self.assertEqual(heartbeat['host'], 'node-a')
        self.assertEqual(heartbeat['sourcetype'], 'json')

    def test_checkpointed_plugin_receives_indexer_connection_details(self):
        from agent.management.commands.agent import build_plugin_config

        indexer = {'host': 'siematic-indexer', 'port': 8000}
        credentials = {'username': 'shipper', 'password': 'secret'}
        config = build_plugin_config(
            {'name': 'kube_logs', 'enabled': True},
            {
                'agent_id': 'kube-shipper',
                'hostname': 'collector-0',
                'indexer_credentials': credentials,
            },
            indexer,
        )

        self.assertEqual(config['indexer'], indexer)
        self.assertEqual(config['indexer_credentials'], credentials)


class IndexerTransportTests(SimpleTestCase):
    def test_plugin_config_log_summary_never_contains_secret_values(self):
        summary = config_log_summary({
            'name': 'kube_logs',
            'indexer_credentials': {
                'username': 'shipper',
                'password': 'do-not-log-this',
            },
            'kubernetes': {'token': 'also-do-not-log-this'},
        })

        self.assertEqual(
            summary,
            'indexer_credentials,kubernetes,name',
        )
        self.assertNotIn('do-not-log-this', summary)
        self.assertNotIn('also-do-not-log-this', summary)

    def test_plain_transport_remains_available(self):
        transport = get_indexer_transport({'tls': False})

        self.assertEqual(transport['http_scheme'], 'http')
        self.assertEqual(transport['websocket_scheme'], 'ws')
        self.assertIsNone(transport['websocket_ssl'])
        self.assertIs(transport['requests_verify'], True)

    def test_tls_transport_uses_ca_bundle_for_https_and_websocket(self):
        with tempfile.TemporaryDirectory() as directory:
            cert = Path(directory) / 'indexer.crt'
            key = Path(directory) / 'indexer.key'
            generate_certificate(cert, key, ['localhost'])

            transport = get_indexer_transport({
                'tls': True,
                'ca_bundle': str(cert),
            })

        self.assertEqual(transport['http_scheme'], 'https')
        self.assertEqual(transport['websocket_scheme'], 'wss')
        self.assertEqual(transport['requests_verify'], str(cert))
        self.assertIsNotNone(transport['websocket_ssl'])

    def test_missing_ca_bundle_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'INDEXER_CA_BUNDLE does not exist'):
            get_indexer_transport({
                'tls': True,
                'ca_bundle': 'missing-ca.pem',
            })


class _StopSender(BaseException):
    """
    Ends the sender loop from inside a test.

    A BaseException rather than an Exception because the sender catches
    Exception in two places and would otherwise reconnect forever.
    """


class _FakeWebSocket:
    def __init__(self, outcomes, sent):
        self._outcomes = outcomes
        self._sent = sent

    async def send(self, payload):
        self._sent.append(payload)
        outcome = self._outcomes.pop(0)
        if outcome is not None:
            raise outcome


def _fake_connect(outcomes, sent, cookies):
    """Stand in for websockets.connect, recording the cookie it was given."""
    class _Connection:
        def __init__(self, _uri, **options):
            cookies.append(options['additional_headers']['Cookie'])

        async def __aenter__(self):
            return _FakeWebSocket(outcomes, sent)

        async def __aexit__(self, *_exc):
            return False

    return _Connection


def _no_sleep(limit=50):
    """
    Skip the reconnect backoff, and stop the sender if it idles.

    Without the limit a regression does not fail the test, it hangs it: the
    sender that drops its batch goes back to polling an empty queue and never
    sends again, so the assertion is never reached.
    """
    calls = {'n': 0}

    async def sleep(_seconds):
        calls['n'] += 1
        if calls['n'] > limit:
            raise _StopSender()

    return sleep


class SenderProcessTests(SimpleTestCase):
    """
    The two ways the sender silently stopped delivering events.

    Both were found by reading the code rather than from a failure report, so
    these exist to keep them from coming back.
    """

    def _run(self, outcomes, queued, cookies_returned):
        queue = Queue()
        for event in queued:
            queue.put(event)
        sent = []
        cookies = []

        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie',
            side_effect=cookies_returned,
        ), patch(
            'agent.plugins.plugin_process_manager.websockets.connect',
            _fake_connect(outcomes, sent, cookies),
        ), patch(
            'agent.plugins.plugin_process_manager.asyncio.sleep',
            _no_sleep(),
        ):
            with self.assertRaises(_StopSender):
                sender_process(queue, {'tls': False}, {'username': 'a', 'password': 'b'})

        return sent, cookies

    def test_a_batch_that_fails_to_send_is_kept_for_the_next_connection(self):
        # The queue is drained before the send, so a batch dropped here is
        # gone. An indexer restart used to lose everything in flight.
        sent, _cookies = self._run(
            outcomes=[ConnectionResetError('indexer restarted'), _StopSender()],
            queued=[{'data': 'only event'}],
            cookies_returned=['first', 'second'],
        )

        self.assertEqual(len(sent), 2)
        self.assertEqual(json.loads(sent[0]), json.loads(sent[1]))
        self.assertEqual(json.loads(sent[1])[0]['data'], 'only event')

    def test_each_reconnect_authenticates_again(self):
        # Logging in once at startup meant an expired session produced an
        # endless reconnect loop with a cookie the indexer always rejects.
        _sent, cookies = self._run(
            outcomes=[ConnectionResetError('session expired'), _StopSender()],
            queued=[{'data': 'only event'}],
            cookies_returned=['first', 'second'],
        )

        self.assertEqual(cookies, ['sessionid=first', 'sessionid=second'])

    def test_failed_logins_never_end_the_sender(self):
        # A sender that exits is restarted at once by the supervisor, so the
        # whole fleet would log in again together. It keeps waiting instead.
        queue = Queue()
        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie',
            return_value=None,
        ) as login, patch(
            'agent.plugins.plugin_process_manager.asyncio.sleep',
            _no_sleep(limit=20),
        ):
            with self.assertRaises(_StopSender):
                sender_process(queue, {'tls': False}, {'username': 'a', 'password': 'b'})

        self.assertGreater(login.call_count, 5)

    def test_waits_grow_with_failures_and_stay_under_the_cap(self):
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) >= 15:
                raise _StopSender()

        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie',
            return_value=None,
        ), patch('agent.plugins.plugin_process_manager.asyncio.sleep', sleep):
            with self.assertRaises(_StopSender):
                sender_process(
                    Queue(),
                    {'tls': False, 'reconnect_backoff': 1, 'reconnect_backoff_max': 30},
                    {'username': 'a', 'password': 'b'},
                )

        self.assertLessEqual(max(waits), 30)
        self.assertGreater(max(waits), 15)
        self.assertLess(waits[0], 1.01)

    def test_a_good_connection_resets_the_failure_count(self):
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) >= 4:
                raise _StopSender()

        sent, cookies = [], []
        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie',
            side_effect=[None, None, None, 'ok', None, None],
        ), patch(
            'agent.plugins.plugin_process_manager.websockets.connect',
            _fake_connect([], sent, cookies),
        ), patch('agent.plugins.plugin_process_manager.asyncio.sleep', sleep):
            queue = Queue()
            # The empty-queue poll sleeps once connected, ending the run.
            with self.assertRaises(_StopSender):
                sender_process(
                    queue,
                    {'tls': False, 'reconnect_backoff': 1, 'reconnect_backoff_max': 1000},
                    {'username': 'a', 'password': 'b'},
                )

        # Three failures waited 0.5-1, 1-2 and 2-4 s; then the login worked.
        self.assertEqual(cookies, ['sessionid=ok'])
        self.assertGreater(waits[2], 1.9)

    def test_complete_batch_is_forwarded_as_typed_envelope_and_acknowledged(self):
        batch = {
            '_target': 'keycloak:realm-a',
            '_agent': {
                'agent_id': 'shipper-keycloak',
                'hostname': 'keycloak-0',
                'version': '1.0',
            },
            'agent_id': 'shipper-keycloak',
            'batch_id': 'batch-1',
            'cursor': 'cursor-1',
            'events': [{'index': 'keycloak', 'source': 'realm-a', 'value': 1}],
        }
        event_queue = Queue()
        event_queue.put(batch)
        ack_queue = Queue()
        sent = []
        responses = [
            {'type': 'resume_result', 'checkpoints': {'keycloak:realm-a': None}},
            {
                'type': 'ack',
                'target': 'keycloak:realm-a',
                'batch_id': 'batch-1',
                'cursor': 'cursor-1',
                'count': 1,
            },
        ]

        class Socket(_FakeWebSocket):
            async def recv(self):
                return json.dumps(responses.pop(0))

        class Connection:
            async def __aenter__(self):
                return Socket([None, None], sent)

            async def __aexit__(self, *_exc):
                return False

        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie',
            return_value='session',
        ), patch(
            'agent.plugins.plugin_process_manager.websockets.connect',
            return_value=Connection(),
        ), patch(
            'agent.plugins.plugin_process_manager.asyncio.sleep',
            _no_sleep(),
        ):
            with self.assertRaises(_StopSender):
                sender_process(
                    event_queue,
                    {'tls': False},
                    {'username': 'a', 'password': 'b'},
                    ack_queue,
                )

        resume, envelope = map(json.loads, sent)
        self.assertEqual(resume['type'], 'resume')
        self.assertEqual(envelope['type'], 'batch')
        self.assertEqual(
            envelope['created_at'], plugin_process_manager._batch_envelope(batch)['created_at']
        )
        self.assertEqual(envelope['target'], batch['_target'])
        self.assertNotIn('_target', envelope)
        self.assertNotIn('_agent', envelope)
        self.assertEqual(ack_queue.get_nowait()['status'], 'ack')

    def test_permanent_resume_nack_is_forwarded_instead_of_reconnected_forever(self):
        batch = {
            '_target': 'keycloak:realm-a',
            '_agent': {
                'agent_id': 'shipper-keycloak',
                'hostname': 'keycloak-0',
                'version': '1.0',
            },
            'agent_id': 'shipper-keycloak',
            'batch_id': 'batch-1',
            'cursor': 'cursor-1',
            'events': [{'index': 'keycloak', 'source': 'realm-a', 'value': 1}],
        }
        event_queue = Queue()
        event_queue.put(batch)
        ack_queue = Queue()
        sent = []

        class Socket(_FakeWebSocket):
            async def recv(self):
                return json.dumps({
                    'type': 'nack',
                    'error': 'agent_id_owned_by_another_user',
                    'retryable': False,
                })

        class Connection:
            async def __aenter__(self):
                return Socket([None], sent)

            async def __aexit__(self, *_exc):
                return False

        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie',
            return_value='session',
        ), patch(
            'agent.plugins.plugin_process_manager.websockets.connect',
            return_value=Connection(),
        ), patch(
            'agent.plugins.plugin_process_manager.asyncio.sleep',
            _no_sleep(),
        ):
            with self.assertRaises(_StopSender):
                sender_process(
                    event_queue,
                    {'tls': False},
                    {'username': 'a', 'password': 'b'},
                    ack_queue,
                )

        self.assertEqual(len(sent), 1)
        failure = ack_queue.get_nowait()
        self.assertEqual(failure['status'], 'nack')
        self.assertIs(failure['retryable'], False)
        self.assertEqual(failure['target'], batch['_target'])
        self.assertEqual(failure['batch_id'], batch['batch_id'])


class ReconnectDelayTests(SimpleTestCase):
    def test_delay_is_jittered_and_capped(self):
        values = {reconnect_delay(3, 1, 100) for _ in range(50)}
        self.assertGreater(len(values), 10)
        self.assertTrue(all(4 <= v <= 8 for v in values))
        self.assertTrue(all(v <= 100 for v in (reconnect_delay(500, 1, 100),)))

    def test_a_fleet_spreads_out_over_the_window(self):
        # 600 senders that fail together must not retry together.
        delays = [reconnect_delay(5, 2, 120) for _ in range(600)]
        self.assertGreater(max(delays) - min(delays), 20)
        self.assertLessEqual(max(delays), 64)


class ReconnectStormTests(SimpleTestCase):
    """
    A fleet of real senders against a fake indexer that logs in one client
    at a time, as one busy core does, and is down for the first moments.

    Times are scaled down: a login costs 10 ms where the real one costs about
    350 ms, and the back-off limits are scaled to match.
    """

    SENDERS = 120
    LOGIN_COST = 0.01
    CLIENT_TIMEOUT = 0.4
    OUTAGE = 0.5

    def _run_fleet(self, cfg):
        import asyncio
        import threading
        import time

        import requests

        real_sleep = asyncio.sleep
        stop = threading.Event()
        login_lock = threading.Lock()
        started = time.monotonic()
        connected = []
        skipped = []

        def login(_cfg, _credentials):
            if time.monotonic() - started < self.OUTAGE:
                raise requests.ConnectionError('indexer is down')
            # A client waits at most CLIENT_TIMEOUT. The indexer does not
            # spend time on a login nobody is waiting for.
            if not login_lock.acquire(timeout=self.CLIENT_TIMEOUT):
                skipped.append(1)
                raise requests.Timeout('login timed out')
            try:
                time.sleep(self.LOGIN_COST)
            finally:
                login_lock.release()
            return 'session'

        async def sleep(seconds):
            if stop.is_set():
                raise _StopSender()
            await real_sleep(seconds)

        fleet_connect = _fake_connect([], [], [])

        class Connection(fleet_connect):
            async def __aenter__(self):
                connected.append(time.monotonic() - started)
                return await super().__aenter__()

        def run():
            try:
                sender_process(Queue(), cfg, {'username': 'a', 'password': 'b'})
            except _StopSender:
                pass

        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie', login,
        ), patch(
            'agent.plugins.plugin_process_manager.websockets.connect', Connection,
        ), patch('agent.plugins.plugin_process_manager.asyncio.sleep', sleep):
            threads = [threading.Thread(target=run, daemon=True) for _ in range(self.SENDERS)]
            for thread in threads:
                thread.start()
            deadline = time.monotonic() + 20
            while len(connected) < self.SENDERS and time.monotonic() < deadline:
                time.sleep(0.05)
            stop.set()
            for thread in threads:
                thread.join(timeout=5)
        return sorted(connected)

    def test_a_fleet_reconnects_after_an_outage_within_a_bounded_time(self):
        # The test scales time down, so it lowers the production floor.
        floor = patch(
            'agent.plugins.plugin_process_manager.RECONNECT_BACKOFF_FLOOR', 0.01,
        )
        floor.start()
        self.addCleanup(floor.stop)
        connected = self._run_fleet({
            'tls': False,
            'reconnect_backoff': 0.05,
            'reconnect_backoff_max': 1.0,
        })

        self.assertEqual(len(connected), self.SENDERS)
        # Serving every login takes 120 * 10 ms = 1.2 s after the outage.
        self.assertLess(connected[-1], 8.0)


class BackoffSettingsTests(SimpleTestCase):
    def setUp(self):
        # Each test starts with nothing warned about yet.
        warned = patch(
            'agent.plugins.plugin_process_manager._warned_backoff_settings',
            set(), create=True,
        )
        warned.start()
        self.addCleanup(warned.stop)

    def test_a_bad_value_logs_one_warning_across_many_calls(self):
        cfg = {'reconnect_backoff': -1, 'reconnect_backoff_max': 1e30}
        with self.assertLogs(
            'agent.plugins.plugin_process_manager', level='WARNING',
        ) as logs:
            for _ in range(5):
                _backoff_settings(cfg)

        # One for the rejected base, one for the lowered cap, not ten.
        self.assertEqual(len(logs.records), 2)

    def test_the_cap_is_never_below_a_large_base(self):
        # 600 is above the default cap of 120, so a rejected cap that falls
        # back to the default used to come out below the base.
        for label, cfg in (
            ('missing', {'reconnect_backoff': 600}),
            ('text', {'reconnect_backoff': 600, 'reconnect_backoff_max': 'x'}),
            ('too small', {'reconnect_backoff': 600, 'reconnect_backoff_max': 5}),
        ):
            with self.subTest(cap=label):
                base, cap = _backoff_settings(cfg)
                self.assertEqual(base, 600.0)
                self.assertGreaterEqual(cap, base)

    def test_bad_values_fall_back_to_the_defaults(self):
        for bad in (0, -1, -0.0, float('nan'), float('inf'), -float('inf'), 'x', None, 0.1):
            with self.subTest(bad=bad):
                plugin_process_manager._warned_backoff_settings.clear()
                with self.assertLogs(
                    'agent.plugins.plugin_process_manager', level='WARNING',
                ) as logs:
                    base, cap = _backoff_settings({
                        'reconnect_backoff': bad,
                        'reconnect_backoff_max': bad,
                    })
                self.assertEqual(base, RECONNECT_BACKOFF)
                self.assertEqual(cap, RECONNECT_BACKOFF_MAX)
                self.assertGreaterEqual(len(logs.records), 1)

    def test_huge_values_are_lowered_and_the_cap_never_undercuts_the_base(self):
        base, cap = _backoff_settings({
            'reconnect_backoff': 1e30, 'reconnect_backoff_max': 1e300,
        })
        self.assertEqual((base, cap), (3600.0, 3600.0))
        base, cap = _backoff_settings({
            'reconnect_backoff': 10, 'reconnect_backoff_max': 5,
        })
        self.assertEqual((base, cap), (10.0, RECONNECT_BACKOFF_MAX))

    def test_a_spinning_or_negative_setting_cannot_end_or_spin_the_sender(self):
        for bad in (0, -5, float('nan')):
            with self.subTest(bad=bad):
                waits = []

                async def sleep(seconds):
                    waits.append(seconds)
                    if len(waits) >= 5:
                        raise _StopSender()

                with patch(
                    'agent.plugins.plugin_process_manager.get_session_cookie',
                    return_value=None,
                ), patch('agent.plugins.plugin_process_manager.asyncio.sleep', sleep):
                    with self.assertRaises(_StopSender):
                        sender_process(
                            Queue(),
                            {'tls': False, 'reconnect_backoff': bad,
                             'reconnect_backoff_max': bad},
                            {'username': 'a', 'password': 'b'},
                        )
                self.assertTrue(all(w >= 0.5 for w in waits), waits)

    def test_an_unexpected_login_error_does_not_end_the_sender(self):
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) >= 3:
                raise _StopSender()

        with patch(
            'agent.plugins.plugin_process_manager.get_session_cookie',
            side_effect=ValueError('boom'),
        ), patch('agent.plugins.plugin_process_manager.asyncio.sleep', sleep):
            with self.assertRaises(_StopSender):
                sender_process(
                    Queue(), {'tls': False}, {'username': 'a', 'password': 'b'},
                )
        self.assertEqual(len(waits), 3)


class LoginRequestTests(SimpleTestCase):
    def _session(self, post_error=None):
        session = Mock()
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.get.return_value = Mock(text='', status_code=200)
        session.cookies.get.side_effect = lambda name: {
            'csrftoken': 'tok', 'sessionid': 'sid',
        }.get(name)
        if post_error:
            session.post.side_effect = post_error
        else:
            session.post.return_value = Mock(status_code=302)
        return session

    def test_both_login_requests_use_the_timeout(self):
        session = self._session()
        with patch(
            'agent.plugins.plugin_process_manager.requests.Session',
            return_value=session,
        ):
            get_session_cookie({'tls': False}, {'username': 'a', 'password': 'b'})

        self.assertEqual(session.get.call_args.kwargs['timeout'], LOGIN_TIMEOUT)
        self.assertEqual(session.post.call_args.kwargs['timeout'], LOGIN_TIMEOUT)

    def test_a_failed_login_does_not_log_the_password_or_body(self):
        import requests

        secret = 'hunter2-not-a-real-password'
        session = self._session(post_error=requests.Timeout('read timed out'))
        with patch(
            'agent.plugins.plugin_process_manager.requests.Session',
            return_value=session,
        ), self.assertLogs(
            'agent.plugins.plugin_process_manager', level='DEBUG',
        ) as logs:
            result = asyncio.run(authenticate(
                {'tls': False}, {'username': 'alice', 'password': secret},
                max_retries=1,
            ))

        self.assertIsNone(result)
        text = '\n'.join(
            logging.Formatter().format(record) for record in logs.records
        )
        self.assertNotIn(secret, text)
        self.assertNotIn('csrfmiddlewaretoken', text)


class SenderShutdownTests(SimpleTestCase):
    def _manager(self, proc):
        manager = PluginProcessManager('x:Y', {}, indexer_cfg={})
        manager.sender_proc = proc
        return manager

    def test_stop_terminates_then_joins_the_sender(self):
        proc = Mock()
        proc.is_alive.side_effect = [True, False]
        self._manager(proc).stop()

        proc.terminate.assert_called_once()
        proc.join.assert_called()
        proc.kill.assert_not_called()

    def test_stop_kills_and_joins_a_sender_that_ignores_terminate(self):
        proc = Mock()
        proc.is_alive.return_value = True
        self._manager(proc).stop()

        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual(proc.join.call_count, 2)

    def test_stop_reaps_a_sender_that_already_exited(self):
        proc = Mock()
        proc.is_alive.return_value = False
        self._manager(proc).stop()

        proc.join.assert_called_once()


class _FakeProcess:
    next_pid = 100

    def __init__(self, target=None, args=()):
        self.pid = None
        self.alive = False

    def start(self):
        _FakeProcess.next_pid += 1
        self.pid = _FakeProcess.next_pid
        self.alive = True

    def is_alive(self):
        return self.alive


class PluginRestartTests(SimpleTestCase):
    def setUp(self):
        self.now = 1000.0
        patches = [
            patch(
                'agent.plugins.plugin_process_manager.multiprocessing.Process',
                _FakeProcess,
            ),
            patch(
                'agent.plugins.plugin_process_manager.time.monotonic',
                lambda: self.now,
            ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_manager(self, **config):
        manager = PluginProcessManager(
            'agent.plugins.example_plugin:ExamplePlugin',
            {'restart_backoff': 10, 'restart_backoff_max': 60, **config},
            indexer_cfg={},
        )
        manager.sender_proc = _FakeProcess()
        manager.sender_proc.start()
        manager._start_plugin_process()
        return manager

    def crash(self, manager):
        manager.child_processes[0].alive = False

    def test_restart_config_follows_crawler_convention(self):
        self.assertIsNone(restart_limit_from_config(True))
        self.assertEqual(restart_limit_from_config(False), 0)
        self.assertEqual(restart_limit_from_config(3), 3)
        with self.assertRaises(ValueError):
            restart_limit_from_config(-1)

    def test_default_keeps_restarting_with_capped_exponential_backoff(self):
        manager = self.make_manager()
        delays = []
        with self.assertLogs('agent.plugins.plugin_process_manager', 'WARNING'):
            for _ in range(6):
                self.crash(manager)
                manager.check_and_restart()
                self.assertEqual(manager.plugins_alive(), 0)
                delays.append(manager.next_restart_at - self.now)
                self.now = manager.next_restart_at
                manager.check_and_restart()
                self.assertEqual(manager.plugins_alive(), 1)

        self.assertEqual(delays, [10, 20, 40, 60, 60, 60])
        self.assertEqual(manager.restart_attempts[manager.plugin_path], 6)

    def test_restart_waits_for_backoff_without_blocking(self):
        manager = self.make_manager()
        self.crash(manager)
        with self.assertLogs('agent.plugins.plugin_process_manager', 'WARNING'):
            manager.check_and_restart()

        self.now += 9
        manager.check_and_restart()
        self.assertEqual(manager.plugins_alive(), 0)
        self.assertEqual(manager.children_alive(), 1)

        self.now += 1
        manager.check_and_restart()
        self.assertEqual(manager.plugins_alive(), 1)

    def test_stable_process_resets_attempts(self):
        manager = self.make_manager(restart_reset_after=300)
        manager.restart_attempts[manager.plugin_path] = 4
        self.now += 301
        self.crash(manager)
        with self.assertLogs('agent.plugins.plugin_process_manager', 'WARNING'):
            manager.check_and_restart()

        self.assertEqual(manager.next_restart_at - self.now, 10)

    def test_integer_limit_still_stops_restarting(self):
        manager = self.make_manager(restart=1)
        with self.assertLogs('agent.plugins.plugin_process_manager', 'WARNING'):
            self.crash(manager)
            manager.check_and_restart()
            self.now = manager.next_restart_at
            manager.check_and_restart()
            self.crash(manager)
            manager.check_and_restart()

        self.assertIsNone(manager.next_restart_at)
        self.assertEqual(manager.plugins_alive(), 0)


class ExampleCheckpointedPlugin(CheckpointedPlugin):
    def collect_once(self, timestamp=None):
        return []


class CheckpointedPluginTests(SimpleTestCase):
    def setUp(self):
        self.event_queue = Queue(maxsize=2)
        self.ack_queue = Queue(maxsize=2)
        self.plugin = ExampleCheckpointedPlugin(
            {
                'agent_id': 'shipper-keycloak',
                'hostname': 'keycloak-0',
                'version': '1.0',
            },
            self.event_queue,
            self.ack_queue,
            Event(),
        )

    def test_build_batch_is_deterministic_and_owned_by_plugin(self):
        first = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )
        second = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )

        self.assertEqual(first, second)
        self.assertEqual(first['_target'], 'keycloak:realm-a')
        self.assertEqual(first['agent_id'], 'shipper-keycloak')

    def test_busy_nack_waits_retry_after_plus_jitter(self):
        batch = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'nack',
            'error': 'busy',
            'retryable': True,
            'retry_after': 4.0,
        })
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'ack',
            'cursor': batch['cursor'],
        })

        with patch.object(self.plugin.stop_event, 'wait', return_value=False) as wait:
            acknowledgement = self.plugin.deliver_batch(batch, timeout=0.1)

        self.assertEqual(acknowledgement['status'], 'ack')
        waited = wait.call_args.args[0]
        self.assertGreaterEqual(waited, 4.0)
        self.assertLessEqual(waited, 6.0)

    def test_nack_requeues_the_identical_retained_batch(self):
        batch = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'nack',
            'retryable': True,
        })
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'ack',
            'cursor': batch['cursor'],
        })

        with patch.object(self.plugin.stop_event, 'wait', return_value=False) as wait:
            acknowledgement = self.plugin.deliver_batch(batch, timeout=0.1)

        self.assertIs(self.event_queue.get_nowait(), batch)
        self.assertIs(self.event_queue.get_nowait(), batch)
        self.assertEqual(acknowledgement['status'], 'ack')
        self.assertEqual(
            self.plugin.acknowledged_positions['keycloak:realm-a'],
            'cursor-1',
        )
        wait.assert_called_once_with(1.0)

    def test_permanent_nack_emits_error_and_stops_target_without_retrying(self):
        batch = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'nack',
            'error': 'batch_id_reused',
            'retryable': False,
        })

        with self.assertRaisesRegex(PermanentDeliveryError, 'batch_id_reused'):
            self.plugin.deliver_batch(batch, timeout=0.1)

        self.assertIs(self.event_queue.get_nowait(), batch)
        status = self.event_queue.get_nowait()
        self.assertEqual(status['collection_state'], 'error')
        self.assertEqual(status['delivery_target'], 'keycloak:realm-a')
        self.assertTrue(self.event_queue.empty())
        self.assertEqual(
            self.plugin.failed_targets['keycloak:realm-a'],
            'batch_id_reused',
        )

    def test_late_ack_for_completed_batch_is_not_retained(self):
        batch = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'ack',
        })
        self.plugin.deliver_batch(batch, timeout=0.1)
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'ack',
        })

        self.assertIsNone(
            self.plugin._next_acknowledgement('other-target', 'other-batch', 0.01)
        )
        self.assertEqual(self.plugin._ack_backlog, {})

    def test_queue_backpressure_blocks_instead_of_growing(self):
        queue = Queue(maxsize=1)
        queue.put({'already': 'full'})
        self.plugin.event_queue = queue
        batch = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )
        thread = Thread(target=self.plugin.enqueue_batch, args=(batch,))

        thread.start()
        thread.join(timeout=0.05)
        self.assertTrue(thread.is_alive())
        queue.get_nowait()
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())
        self.assertIs(queue.get_nowait(), batch)

    def test_sender_death_timeout_requeues_the_identical_batch(self):
        batch = build_batch(
            agent=self.plugin.agent,
            target='keycloak:realm-a',
            cursor='cursor-1',
            events=[{'id': 'event-1'}],
            record_identities=['event-1'],
        )
        result = []
        thread = Thread(
            target=lambda: result.append(self.plugin.deliver_batch(batch, timeout=0.05))
        )

        thread.start()
        dequeued_by_dead_sender = self.event_queue.get(timeout=1)
        replayed_for_new_sender = self.event_queue.get(timeout=1)
        self.assertIs(dequeued_by_dead_sender, batch)
        self.assertIs(replayed_for_new_sender, batch)
        self.ack_queue.put({
            'target': batch['_target'],
            'batch_id': batch['batch_id'],
            'status': 'ack',
            'cursor': batch['cursor'],
        })
        thread.join(timeout=1)

        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0]['status'], 'ack')

    def test_collection_status_rejects_unknown_state(self):
        with self.assertRaisesRegex(ValueError, 'state'):
            collection_status('unknown', source='keycloak')

        status = collection_status('partial', source='keycloak', error='one realm failed')
        self.assertEqual(status['collection_state'], 'partial')
        self.assertEqual(status['collection_error'], 'one realm failed')

    def test_fetch_checkpoints_sends_resume_and_returns_server_cursors(self):
        sent = []

        class Socket:
            async def send(self, payload):
                sent.append(json.loads(payload))

            async def recv(self):
                return json.dumps({
                    'type': 'resume_result',
                    'checkpoints': {'keycloak:realm-a': 'cursor-1'},
                })

        class Connection:
            async def __aenter__(self):
                return Socket()

            async def __aexit__(self, *_exc):
                return False

        with patch(
            'agent.plugins.plugin_process_manager.authenticate',
            return_value='session',
        ), patch(
            'websockets.connect',
            return_value=Connection(),
        ):
            checkpoints = fetch_checkpoints(
                {'tls': False},
                {'username': 'a', 'password': 'b'},
                ['keycloak:realm-a'],
                self.plugin.agent,
            )

        self.assertEqual(checkpoints, {'keycloak:realm-a': 'cursor-1'})
        self.assertEqual(sent[0]['type'], 'resume')
        self.assertEqual(sent[0]['agent'], self.plugin.agent)


class NeverDropPlugin(ExampleCheckpointedPlugin):
    spool_drop_oldest = False


def _record(n, pad=10, **extra):
    record = {
        'batch_id': f'b{n}', '_target': 't', '_agent': {'agent_id': 'a1'},
        'agent_id': 'a1', 'cursor': str(n), 'created_at': time.time(),
        'events': [{'pad': 'x' * pad}],
    }
    record.update(extra)
    return record


class SpoolTests(SimpleTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.now = 0.0

    def make(self, cls=ExampleCheckpointedPlugin, **config):
        settings = {
            'agent_id': 'a1',
            'hostname': 'h1',
            'spool_dir': self._tmp.name,
            'delivery': 'typed',
        }
        settings.update(config)
        plugin = cls(settings, Queue(), Queue(), Event())
        plugin._clock = lambda: self.now
        return plugin

    def ack_all(self, plugin):
        for _, batch in plugin.spool.pending():
            plugin.ack_queue.put({
                'target': batch['_target'], 'batch_id': batch['batch_id'],
                'status': 'ack',
            })

    def drain_ids(self, plugin):
        plugin.drain_spool(timeout=1)
        sent = []
        while not plugin.event_queue.empty():
            sent.append(plugin.event_queue.get_nowait())
        return sent

    def set_created(self, plugin, age_seconds):
        for name, batch in plugin.spool.pending():
            batch['created_at'] = time.time() - age_seconds
            Path(self._tmp.name, name).write_text(json.dumps(batch), encoding='utf-8')

    def test_delivery_defaults_to_legacy_and_sends_plain_events(self):
        plugin = self.make(delivery='legacy')
        plugin.config.pop('delivery')
        self.assertEqual(
            ExampleCheckpointedPlugin({'agent_id': 'a'}, Queue(), Queue(), Event()).delivery,
            'legacy',
        )
        plugin.submit_events('t', [{'n': 1}, {'n': 2}], cursor='c')
        self.assertEqual(plugin.event_queue.get_nowait(), {'n': 1})
        self.assertEqual(plugin.event_queue.get_nowait(), {'n': 2})
        self.assertEqual(len(plugin.spool), 0)

    def test_rejects_unknown_delivery(self):
        with self.assertRaises(ValueError):
            self.make(delivery='maybe')

    def test_full_spool_drops_oldest_and_status_event_counts_them(self):
        plugin = self.make(coalesce_max_events=1, spool_max_bytes=2500)
        for number in range(10):
            plugin.submit_events('t', [{'n': number, 'pad': 'x' * 300}], cursor=number)
        names = [batch['cursor'] for _, batch in plugin.spool.pending()]
        self.assertLess(len(names), 10)
        self.assertEqual(names, sorted(names))
        self.assertEqual(names[-1], '9')
        dropped = 10 - len(names)
        self.assertEqual(plugin.spool.dropped_events, dropped)
        self.assertLessEqual(plugin.spool.total_bytes(), 2500)
        self.ack_all(plugin)
        plugin.drain_spool(timeout=1)
        status = plugin.event_queue.get_nowait()
        self.assertEqual(status['collection_state'], 'partial')
        self.assertEqual(status['dropped_batches'], dropped)
        self.assertEqual(status['dropped_events'], dropped)

    def test_unacked_batches_replay_with_same_ids_after_rebuild(self):
        plugin = self.make(coalesce_max_events=1)
        for number in range(3):
            plugin.submit_events('t', [{'n': number}], cursor=number)
        before = [batch['batch_id'] for _, batch in plugin.spool.pending()]
        self.assertEqual(len(before), 3)
        del plugin

        rebuilt = self.make()
        self.assertEqual(
            [batch['batch_id'] for _, batch in rebuilt.spool.pending()], before
        )
        self.ack_all(rebuilt)
        sent = [b['batch_id'] for b in self.drain_ids(rebuilt)]
        self.assertEqual(sent, before)
        self.assertEqual(len(rebuilt.spool), 0)

    def test_leftover_temporary_file_is_discarded(self):
        Path(self._tmp.name, '000000000001.batch.tmp').write_text('{', encoding='utf-8')
        plugin = self.make()
        self.assertEqual(plugin.spool.pending(), [])
        self.assertEqual(list(Path(self._tmp.name).iterdir()), [])

    def test_coalesces_by_event_count(self):
        plugin = self.make(coalesce_max_events=500)
        for start in range(0, 499, 100):
            plugin.submit_events('t', [{'n': i} for i in range(start, min(start + 100, 499))], cursor=start)
        self.assertEqual(len(plugin.spool), 0)
        plugin.submit_events('t', [{'n': 499}], cursor=499)
        batches = plugin.spool.pending()
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0][1]['events']), 500)

    def test_coalesces_by_time_window(self):
        plugin = self.make()
        plugin.submit_events('t', [{'n': 1}], cursor=1)
        self.now = 9.9
        plugin.submit_events('t', [{'n': 2}], cursor=2)
        self.assertEqual(len(plugin.spool), 0)
        self.now = 10.0
        self.assertTrue(plugin.flush_due())
        batches = plugin.spool.pending()
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0][1]['events'], [{'n': 1}, {'n': 2}])
        self.assertEqual(batches[0][1]['cursor'], '2')

    def test_never_drop_plugin_stops_reading_at_full_spool(self):
        plugin = self.make(NeverDropPlugin, coalesce_max_events=1, spool_max_bytes=1000)
        results = []
        for n in range(4):
            results.append(
                plugin.submit_events('t', [{'n': n, 'pad': 'x' * 300}], cursor=n)
            )
            if not results[-1]:
                break
        self.assertTrue(results[0])
        self.assertFalse(results[-1])
        self.assertEqual(plugin.spool.dropped_batches, 0)
        kept = [batch['cursor'] for _, batch in plugin.spool.pending()]
        self.assertEqual(kept, [str(i) for i in range(len(kept))])
        self.assertTrue(plugin._buffers['t']['events'])
        for name, _ in plugin.spool.pending():
            plugin.spool.remove(name)
        self.assertTrue(plugin.flush_due())
        self.assertNotIn('t', plugin._buffers)

    # Review round 1

    def test_oversize_batch_is_rejected_before_any_eviction(self):
        from agent.plugins.base import BatchSpool, BatchTooLarge
        for drop in (True, False):
            with tempfile.TemporaryDirectory() as directory:
                spool = BatchSpool(directory, 700)
                self.assertTrue(spool.add(_record(1, 50), drop_oldest=drop))
                before = [b['batch_id'] for _, b in spool.pending()]
                with self.assertRaises(BatchTooLarge):
                    spool.add(_record(2, 1100), drop_oldest=drop)
                self.assertEqual([b['batch_id'] for _, b in spool.pending()], before)
                self.assertEqual(spool.dropped_batches, 0)

    def test_write_failure_keeps_pending_batches_and_removes_temp_file(self):
        import errno
        from agent.plugins.base import BatchSpool
        for drop in (True, False):
            with tempfile.TemporaryDirectory() as directory:
                spool = BatchSpool(directory, 1000)
                spool.add(_record(1, 150), drop_oldest=drop)
                spool.add(_record(2, 150), drop_oldest=drop)
                before = [b['batch_id'] for _, b in spool.pending()]
                size = spool.total_bytes()
                with patch('agent.plugins.base.os.fsync',
                           side_effect=OSError(errno.ENOSPC, 'full')):
                    self.assertFalse(spool.add(_record(3, 150), drop_oldest=drop))
                self.assertEqual([b['batch_id'] for _, b in spool.pending()], before)
                self.assertEqual(spool.total_bytes(), size)
                self.assertEqual(spool.dropped_batches, 0)
                self.assertEqual(
                    [n for n in os.listdir(directory) if n.endswith('.tmp')], []
                )

    def test_corrupt_final_file_does_not_block_replay(self):
        plugin = self.make(coalesce_max_events=1)
        for number in range(2):
            plugin.submit_events('t', [{'n': number}], cursor=str(number))
        good = [b['batch_id'] for _, b in plugin.spool.pending()]
        Path(self._tmp.name, '000000000099.batch').write_text('{"bat', encoding='utf-8')
        rebuilt = self.make()
        self.ack_all(rebuilt)
        self.assertEqual([b['batch_id'] for b in self.drain_ids(rebuilt)], good)
        self.assertEqual(rebuilt.spool.corrupt_batches, 1)
        self.assertTrue(Path(self._tmp.name, '000000000099.batch.corrupt').exists())

    def test_big_submit_is_split_by_count_and_by_size(self):
        plugin = self.make(spool_max_bytes=100 * 1024 * 1024)
        plugin.submit_events('t', [{'n': n} for n in range(1250)], cursor='c')
        plugin.flush_due(force=True)
        sizes = [len(b['events']) for _, b in plugin.spool.pending()]
        self.assertEqual(sum(sizes), 1250)
        self.assertTrue(all(0 < n <= 500 for n in sizes))

    def test_quiet_plugin_flushes_after_ten_seconds_via_service(self):
        plugin = self.make()
        plugin.submit_events('t', [{'n': 1}], cursor='c')
        self.assertEqual(len(plugin.spool), 0)
        self.now = 10.0
        with patch.object(plugin, 'drain_spool') as drain:
            plugin.service()
        self.assertEqual(len(plugin.spool), 1)
        drain.assert_called_once()

    def test_drop_counters_survive_restart_and_clear_only_after_status_queued(self):
        plugin = self.make(coalesce_max_events=1, spool_max_bytes=2500)
        for number in range(10):
            plugin.submit_events('t', [{'n': number, 'pad': 'x' * 300}], cursor=str(number))
        dropped = plugin.spool.dropped_events
        self.assertGreater(dropped, 0)
        del plugin

        rebuilt = self.make(spool_max_bytes=2500)
        self.assertEqual(rebuilt.spool.unreported_drops(), (dropped, dropped))
        rebuilt.event_queue = Queue(maxsize=1)
        rebuilt.event_queue.put({'busy': True})
        rebuilt.stop_event.set()
        with self.assertRaises(RuntimeError):
            rebuilt.drain_spool(timeout=0.01)
        self.assertEqual(rebuilt.spool.unreported_drops(), (dropped, dropped))
        again = self.make(spool_max_bytes=2500)
        self.assertEqual(again.spool.unreported_drops(), (dropped, dropped))

    # Review round 2

    def test_identical_chunks_get_distinct_ids_and_own_cursors(self):
        plugin = self.make()
        events = [{'same': 'event'}] * 1000
        cursors = [str(i + 1) for i in range(1000)]
        plugin.submit_events('t', events, cursor='1000', event_cursors=cursors)
        plugin.flush_due(force=True)
        batches = [b for _, b in plugin.spool.pending()]
        self.assertEqual([len(b['events']) for b in batches], [500, 500])
        self.assertEqual(batches[0]['events'], batches[1]['events'])
        self.assertNotEqual(batches[0]['batch_id'], batches[1]['batch_id'])
        self.assertEqual([b['cursor'] for b in batches], ['500', '1000'])
        # Ids are stable: the same ids come back after a rebuild.
        ids = [b['batch_id'] for b in batches]
        rebuilt = self.make()
        self.assertEqual([b['batch_id'] for _, b in rebuilt.spool.pending()], ids)

    def test_legacy_spool_replays_with_original_id_and_write_time(self):
        legacy = _record(1)
        del legacy['created_at']
        path = Path(self._tmp.name, '000000000001.batch')
        path.write_text(json.dumps(legacy), encoding='utf-8')
        written = time.time() - 3600
        os.utime(path, (written, written))
        expected = dict(legacy, created_at=path.stat().st_mtime)
        self.assertEqual(self.make().spool.pending()[0][1], expected)
        rebuilt = self.make()
        self.ack_all(rebuilt)
        self.assertEqual(self.drain_ids(rebuilt), [expected])
        self.assertFalse(path.exists())

    def test_expired_legacy_spool_uses_normal_expiry_path(self):
        legacy = _record(1)
        del legacy['created_at']
        path = Path(self._tmp.name, '000000000001.batch')
        path.write_text(json.dumps(legacy), encoding='utf-8')
        written = time.time() - 8 * 86400
        os.utime(path, (written, written))
        plugin = self.make()
        sent = self.drain_ids(plugin)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['dropped_batches'], 1)
        self.assertEqual(plugin.spool.corrupt_batches, 0)

    def test_transient_read_error_keeps_spool_file_for_retry(self):
        plugin = self.make(coalesce_max_events=1)
        plugin.submit_events('t', [{'n': 1}], cursor='1')
        before = plugin.spool.pending()
        with patch.object(plugin.spool, 'load', side_effect=PermissionError('busy')):
            with self.assertRaises(PermissionError):
                plugin.spool.pending()
        self.assertEqual(plugin.spool.pending(), before)
        self.assertEqual(plugin.spool.corrupt_batches, 0)

    def test_record_missing_fields_is_quarantined_and_later_files_replay(self):
        plugin = self.make(coalesce_max_events=1)
        plugin.submit_events('t', [{'n': 1}], cursor='1')
        good = plugin.spool.pending()[0][1]['batch_id']
        Path(self._tmp.name, '000000000050.batch').write_text(
            json.dumps({'batch_id': 'only-id'}), encoding='utf-8')
        Path(self._tmp.name, '000000000060.batch').write_text(
            json.dumps(_record(60, created_at='yesterday')), encoding='utf-8')
        rebuilt = self.make()
        self.ack_all(rebuilt)
        self.assertEqual([b['batch_id'] for b in self.drain_ids(rebuilt)], [good])
        self.assertEqual(rebuilt.spool.corrupt_batches, 2)

    def test_size_is_measured_on_the_transmitted_text(self):
        from agent.plugins.plugin_process_manager import _batch_envelope
        # Multibyte text becomes \\uXXXX escapes (6 bytes) in the sent JSON.
        plugin = self.make(spool_max_bytes=100 * 1024 * 1024)
        text = '\u00e9' * 100_000  # 200 KB as UTF-8, 600 KB as sent
        plugin.submit_events('t', [{'m': text}] * 4, cursor='\u00e9' * 2000)
        plugin.flush_due(force=True)
        batches = [b for _, b in plugin.spool.pending()]
        self.assertGreater(len(batches), 1)
        for batch in batches:
            sent = json.dumps(_batch_envelope(batch)).encode('utf-8')
            self.assertLessEqual(len(sent), 1_048_576)

    def test_event_that_cannot_fit_alone_is_recorded_and_does_not_loop(self):
        for cls in (ExampleCheckpointedPlugin, NeverDropPlugin):
            with tempfile.TemporaryDirectory() as directory:
                plugin = self.make(cls, spool_dir=directory, spool_max_bytes=50 * 1024 * 1024)
                ok = plugin.submit_events(
                    't', [{'big': '\u00e9' * 200_000}, {'n': 1}], cursor='c'
                )
                plugin.flush_due(force=True)
                self.assertTrue(ok)
                self.assertEqual(plugin.oversize_events, 1)
                self.assertEqual(plugin.spool.dropped_events, 1)
                self.assertEqual(
                    [b['events'] for _, b in plugin.spool.pending()], [[{'n': 1}]]
                )

    def test_quarantined_bytes_count_and_are_capped(self):
        from agent.plugins.base import BatchSpool
        with tempfile.TemporaryDirectory() as directory:
            spool = BatchSpool(directory, 1000)
            for i in range(4):
                Path(directory, f'{i + 1:012d}.batch').write_text('x' * 200, encoding='utf-8')
            spool.pending()
            corrupt = sum(
                os.path.getsize(os.path.join(directory, n))
                for n in os.listdir(directory) if n.endswith('.corrupt')
            )
            self.assertLessEqual(corrupt, 250)
            self.assertEqual(spool.total_bytes(), corrupt)

    def test_never_drop_restart_preserves_pending_batches_under_smaller_cap(self):
        plugin = self.make(NeverDropPlugin, coalesce_max_events=1)
        for n in range(3):
            plugin.submit_events('t', [{'n': n, 'pad': 'x' * 300}], cursor=n)
        before = plugin.spool.pending()
        rebuilt = self.make(NeverDropPlugin, spool_max_bytes=1000, coalesce_max_events=1)
        self.assertEqual(rebuilt.spool.pending(), before)
        self.assertFalse(rebuilt.submit_events('t', [{'n': 3}], cursor=3))
        self.assertEqual(rebuilt.spool.dropped_batches, 0)
        self.ack_all(rebuilt)
        self.assertEqual(self.drain_ids(rebuilt), [batch for _, batch in before])
        self.assertTrue(rebuilt.flush_due())

    def test_failed_publish_does_not_evict_pending_batches(self):
        from agent.plugins.base import BatchSpool
        spool = BatchSpool(self._tmp.name, 1000)
        spool.add(_record(1, 400))
        before = spool.pending()
        with patch('agent.plugins.base.os.replace', side_effect=OSError('busy')):
            self.assertFalse(spool.add(_record(2, 400)))
        self.assertEqual(spool.pending(), before)
        self.assertEqual(spool.dropped_batches, 0)

    def test_cap_is_recovered_on_open_and_holds_after_failed_eviction(self):
        from agent.plugins.base import BatchSpool
        with tempfile.TemporaryDirectory() as directory:
            big = BatchSpool(directory, 10_000)
            for i in range(5):
                big.add(_record(i, 300))
            # Reopen with a smaller cap, as after an interrupted eviction.
            small = BatchSpool(directory, 1000)
            self.assertLessEqual(small.total_bytes(), 1000)
            self.assertGreater(small.dropped_batches, 0)
            # An eviction that fails: the new batch is not stored, cap holds.
            before = small.total_bytes()
            oldest = small._path(small._names()[0])
            real_remove = os.remove

            def fail_oldest(path):
                if path == oldest:
                    raise OSError('busy')
                real_remove(path)

            with patch('agent.plugins.base.os.remove', side_effect=fail_oldest):
                self.assertFalse(small.add(_record(9, 450)))
            self.assertLessEqual(small.total_bytes(), 1000)
            self.assertEqual(small.total_bytes(), before)

    def test_batch_older_than_max_age_is_dropped_and_counted(self):
        plugin = self.make(coalesce_max_events=1)
        plugin.submit_events('t', [{'n': 1}, {'n': 2}], cursor='1')
        self.set_created(plugin, 8 * 24 * 3600)
        plugin.submit_events('t', [{'n': 3}], cursor='3')
        fresh = [b['batch_id'] for _, b in plugin.spool.pending()][-1]
        plugin.ack_queue.put({'target': 't', 'batch_id': fresh, 'status': 'ack'})
        sent = self.drain_ids(plugin)
        self.assertEqual(sent[0]['dropped_batches'], 2)
        self.assertEqual(sent[0]['dropped_events'], 2)
        self.assertEqual(sent[1]['batch_id'], fresh)
        self.assertEqual(len(plugin.spool), 0)

    def test_created_at_is_kept_across_retries_and_restart(self):
        plugin = self.make(coalesce_max_events=1)
        plugin.submit_events('t', [{'n': 1}], cursor='1')
        created = plugin.spool.pending()[0][1]['created_at']
        rebuilt = self.make()
        self.assertEqual(rebuilt.spool.pending()[0][1]['created_at'], created)

    def test_max_age_setting_is_in_days(self):
        plugin = self.make(coalesce_max_events=1, AGENT_MAX_BATCH_AGE=1)
        plugin.submit_events('t', [{'n': 1}], cursor='1')
        self.set_created(plugin, 25 * 3600)
        plugin.drain_spool(timeout=0.1)
        self.assertEqual(plugin.event_queue.get_nowait()['dropped_batches'], 1)

    def test_never_drop_plugin_drops_stale_batch_but_rewinds(self):
        plugin = self.make(NeverDropPlugin, coalesce_max_events=1)
        plugin.read_positions['t'] = '99'
        plugin.acknowledged_positions['t'] = '5'
        plugin.submit_events('t', [{'n': 1}], cursor='99')
        self.set_created(plugin, 30 * 24 * 3600)
        plugin.drain_spool(timeout=0.1)
        self.assertEqual(len(plugin.spool), 0)
        self.assertEqual(plugin.spool.dropped_batches, 0)
        self.assertNotIn('t', plugin.read_positions)  # reread from the last ack

    def test_indexer_too_old_nack_is_final_for_the_batch_only(self):
        plugin = self.make(coalesce_max_events=1)
        plugin.submit_events('t', [{'n': 1}], cursor='1')
        batch_id = plugin.spool.pending()[0][1]['batch_id']
        plugin.ack_queue.put({'target': 't', 'batch_id': batch_id, 'status': 'nack',
                              'error': 'batch_too_old', 'retryable': False})
        plugin.drain_spool(timeout=1)
        self.assertEqual(len(plugin.spool), 0)
        self.assertEqual(plugin.spool.dropped_batches, 1)
        self.assertEqual(plugin.failed_targets, {})

    def test_direct_delivery_stamps_created_at_and_expires_on_retry(self):
        plugin = self.make(AGENT_MAX_BATCH_AGE=1)
        batch = build_batch(agent=plugin.agent, target='t', cursor='1',
                            events=[{'n': 1}], record_identities=['1'])
        batch['created_at'] = time.time() - 2 * 86400
        with self.assertRaises(BatchExpired):
            plugin.deliver_batch(batch, timeout=0.1)
        self.assertTrue(plugin.event_queue.empty())
        fresh = build_batch(agent=plugin.agent, target='t', cursor='2',
                            events=[{'n': 2}], record_identities=['2'])
        plugin.ack_queue.put({'target': 't', 'batch_id': fresh['batch_id'], 'status': 'ack'})
        plugin.deliver_batch(fresh, timeout=0.1)
        self.assertIn('created_at', fresh)


class WatchdogPluginTests(SimpleTestCase):
    def test_refuses_project_root_that_contains_log_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            base_dir = Path(directory)
            (base_dir / 'logs').mkdir()
            with override_settings(BASE_DIR=base_dir):
                with self.assertRaisesRegex(ValueError, 'overlaps'):
                    WatchdogPlugin(
                        {'path_to_watch': str(base_dir)},
                        Queue(),
                        Event(),
                    )

    def test_accepts_non_overlapping_watch_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            base_dir = Path(directory)
            watch_dir = base_dir / 'watched'
            watch_dir.mkdir()
            (base_dir / 'logs').mkdir()
            with override_settings(BASE_DIR=base_dir):
                plugin = WatchdogPlugin(
                    {'path_to_watch': str(watch_dir)},
                    Queue(),
                    Event(),
                )

        self.assertEqual(plugin.path, str(watch_dir.resolve()))

    def test_refuses_missing_watch_directory_without_creating_it(self):
        with tempfile.TemporaryDirectory() as directory:
            base_dir = Path(directory)
            (base_dir / 'logs').mkdir()
            watch_dir = base_dir / 'watched'
            with override_settings(BASE_DIR=base_dir):
                with self.assertRaisesRegex(ValueError, 'does not exist'):
                    WatchdogPlugin(
                        {'path_to_watch': str(watch_dir)},
                        Queue(),
                        Event(),
                    )

            self.assertFalse(watch_dir.exists())

    def test_agent_settings_disable_watchdog_with_explicit_path(self):
        with patch.dict('os.environ', {'DJANGO_SECRET_KEY': 'test-secret'}):
            from SIEMatic.settings.agent import AGENT

        watchdog_config = next(
            plugin for plugin in AGENT['plugins'] if plugin['name'] == 'watchdog'
        )
        self.assertFalse(watchdog_config['enabled'])
        self.assertTrue(watchdog_config['path_to_watch'])

        network_config = next(
            plugin
            for plugin in AGENT['plugins']
            if plugin['name'] == 'network_security'
        )
        self.assertTrue(network_config['enabled'])

        posture_config = next(
            plugin
            for plugin in AGENT['plugins']
            if plugin['name'] == 'host_security_posture'
        )
        self.assertTrue(posture_config['enabled'])


class HostSecurityPosturePluginTests(SimpleTestCase):
    def setUp(self):
        self.queue = Queue()
        self.stop_event = Event()
        self.plugin = HostSecurityPosturePlugin(
            {
                'host': 'test-host',
                'poll_interval': 900,
                'status_interval': 3600,
                'collect_local_accounts': False,
            },
            self.queue,
            self.stop_event,
        )

    def _drain(self):
        events = []
        while not self.queue.empty():
            events.append(self.queue.get_nowait())
        return events

    @patch.object(HostSecurityPosturePlugin, '_collect_security_controls')
    @patch.object(HostSecurityPosturePlugin, '_collect_filesystems')
    @patch.object(HostSecurityPosturePlugin, '_collect_user_sessions')
    @patch.object(HostSecurityPosturePlugin, '_collect_network_interfaces')
    @patch.object(HostSecurityPosturePlugin, '_collect_host_identity')
    def test_emits_json_serializable_initial_component_snapshots(
        self,
        host_identity,
        interfaces,
        sessions,
        filesystems,
        controls,
    ):
        host_identity.return_value = {'os': 'ExampleOS'}
        interfaces.return_value = [{'name': 'eth0', 'is_up': True}]
        sessions.return_value = [{'username': 'alice'}]
        filesystems.return_value = [{'mountpoint': '/'}]
        controls.return_value = {'firewall': {'state': 'enabled'}}

        self.plugin.collect_once(timestamp=1000.0)

        events = self._drain()
        self.assertEqual(
            [event['component'] for event in events[:-1]],
            [
                'host_identity',
                'network_interfaces',
                'user_sessions',
                'filesystems',
                'security_controls',
            ],
        )
        self.assertTrue(
            all(event['event_type'] == 'posture_snapshot' for event in events[:-1])
        )
        self.assertEqual(events[-1]['event_type'], 'collection_status')
        self.assertEqual(events[-1]['data']['state'], 'ok')
        json.dumps(events)

    @patch.object(HostSecurityPosturePlugin, '_collect_snapshot')
    def test_emits_only_changed_components_after_initial_snapshot(self, collect):
        collect.side_effect = [
            ({'host_identity': {'os': 'One'}, 'filesystems': []}, []),
            ({'host_identity': {'os': 'Two'}, 'filesystems': []}, []),
        ]

        self.plugin.collect_once(timestamp=1000.0)
        self._drain()
        self.plugin.collect_once(timestamp=1001.0)

        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event_type'], 'posture_changed')
        self.assertEqual(events[0]['component'], 'host_identity')
        self.assertEqual(events[0]['data'], {'os': 'Two'})
        self.assertEqual(events[0]['previous'], {'os': 'One'})

    @patch.object(HostSecurityPosturePlugin, '_collect_snapshot')
    def test_reports_partial_collection_without_discarding_good_data(self, collect):
        collect.return_value = (
            {'host_identity': {'os': 'ExampleOS'}},
            [{'component': 'local_accounts', 'error_type': 'AccessDenied'}],
        )

        self.plugin.collect_once(timestamp=1000.0)

        events = self._drain()
        self.assertEqual(events[0]['event_type'], 'posture_snapshot')
        self.assertEqual(events[1]['event_type'], 'collection_status')
        self.assertEqual(events[1]['data']['state'], 'partial')
        self.assertEqual(
            events[1]['data']['components_failed'],
            ['local_accounts'],
        )

    @patch('agent.plugins.host_security_posture_plugin.psutil.net_if_stats')
    @patch('agent.plugins.host_security_posture_plugin.psutil.net_if_addrs')
    def test_normalizes_network_interfaces(self, net_if_addrs, net_if_stats):
        net_if_addrs.return_value = {
            'eth0': [
                SimpleNamespace(
                    family=socket.AF_INET,
                    address='10.0.0.2',
                    netmask='255.255.255.0',
                    broadcast='10.0.0.255',
                    ptp=None,
                )
            ]
        }
        net_if_stats.return_value = {
            'eth0': SimpleNamespace(
                isup=True,
                duplex=psutil.NIC_DUPLEX_FULL,
                speed=1000,
                mtu=1500,
            )
        }

        interfaces = self.plugin._collect_network_interfaces()

        self.assertEqual(interfaces[0]['name'], 'eth0')
        self.assertEqual(interfaces[0]['duplex'], 'full')
        self.assertEqual(interfaces[0]['addresses'][0]['family'], 'ipv4')
        self.assertEqual(interfaces[0]['addresses'][0]['address'], '10.0.0.2')

    @patch.object(HostSecurityPosturePlugin, '_collect_windows_controls')
    @patch(
        'agent.plugins.host_security_posture_plugin.platform.system',
        return_value='Windows',
    )
    def test_dispatches_security_controls_by_platform(
        self,
        _system,
        windows_controls,
    ):
        windows_controls.return_value = {'firewall': {'state': 'available'}}

        result = self.plugin._collect_security_controls()

        self.assertEqual(result, windows_controls.return_value)
        windows_controls.assert_called_once_with()

    @patch.object(HostSecurityPosturePlugin, '_run')
    @patch(
        'agent.plugins.host_security_posture_plugin.shutil.which',
        return_value='/usr/sbin/ufw',
    )
    def test_linux_firewall_distinguishes_inactive_from_active(
        self,
        _which,
        run,
    ):
        run.return_value = 'Status: inactive'

        result = self.plugin._linux_firewall()

        self.assertEqual(result, {'provider': 'ufw', 'state': 'disabled'})

    @patch.object(HostSecurityPosturePlugin, '_run')
    @patch(
        'agent.plugins.host_security_posture_plugin.shutil.which',
        return_value='/usr/bin/lsblk',
    )
    def test_linux_disk_encryption_detects_nested_luks_devices(
        self,
        _which,
        run,
    ):
        run.return_value = json.dumps({
            'blockdevices': [
                {
                    'name': 'sda',
                    'type': 'disk',
                    'children': [
                        {
                            'name': 'sda2',
                            'type': 'part',
                            'fstype': 'crypto_LUKS',
                        }
                    ],
                }
            ]
        })

        result = self.plugin._linux_disk_encryption()

        self.assertEqual(result['state'], 'detected')
        self.assertEqual(result['encrypted_devices'], ['sda2'])

    def test_rejects_non_positive_intervals(self):
        with self.assertRaisesRegex(ValueError, 'command_timeout'):
            HostSecurityPosturePlugin(
                {'command_timeout': 0},
                self.queue,
                self.stop_event,
            )


class NetworkSecurityPluginTests(SimpleTestCase):
    def setUp(self):
        self.queue = Queue()
        self.stop_event = Event()
        self.plugin = NetworkSecurityPlugin(
            {
                'host': 'test-host',
                'poll_interval': 30,
                'status_interval': 300,
            },
            self.queue,
            self.stop_event,
        )

    @staticmethod
    def _connection(
        *,
        socket_type=socket.SOCK_STREAM,
        local=('0.0.0.0', 8080),
        remote=(),
        status=psutil.CONN_LISTEN,
        pid=123,
    ):
        return SimpleNamespace(
            family=socket.AF_INET,
            type=socket_type,
            laddr=local,
            raddr=remote,
            status=status,
            pid=pid,
        )

    @staticmethod
    def _process():
        process = Mock()
        process.name.return_value = 'example-server'
        process.exe.return_value = '/opt/example-server'
        process.username.return_value = 'service-user'
        process.cmdline.return_value = ['example-server', '--listen']
        return process

    def _drain(self):
        events = []
        while not self.queue.empty():
            events.append(self.queue.get_nowait())
        return events

    @patch('agent.plugins.network_security_plugin.psutil.Process')
    @patch('agent.plugins.network_security_plugin.psutil.net_connections')
    def test_collects_listeners_and_active_connections(
        self,
        net_connections,
        process,
    ):
        net_connections.return_value = [
            self._connection(),
            self._connection(
                local=('10.0.0.2', 50123),
                remote=('203.0.113.10', 443),
                status=psutil.CONN_ESTABLISHED,
            ),
        ]
        process.return_value = self._process()

        self.plugin.collect_once(timestamp=1000.0)

        events = self._drain()
        self.assertEqual(
            [event['event_type'] for event in events],
            ['listener_added', 'connection_opened', 'collection_status'],
        )
        listener = events[0]['data']
        self.assertEqual(listener['protocol'], 'tcp')
        self.assertEqual(listener['local_scope'], 'wildcard')
        self.assertEqual(listener['process_name'], 'example-server')
        self.assertIsNone(listener['process_cmdline'])
        connection = events[1]['data']
        self.assertEqual(connection['remote_address'], '203.0.113.10')
        self.assertEqual(connection['remote_port'], 443)
        self.assertEqual(events[2]['data']['state'], 'ok')
        process.assert_called_once_with(123)

    @patch('agent.plugins.network_security_plugin.psutil.Process')
    @patch('agent.plugins.network_security_plugin.psutil.net_connections')
    def test_emits_diffs_without_repeating_unchanged_sockets(
        self,
        net_connections,
        process,
    ):
        listener = self._connection()
        net_connections.return_value = [listener]
        process.return_value = self._process()

        self.plugin.collect_once(timestamp=1000.0)
        self._drain()
        self.plugin.collect_once(timestamp=1001.0)
        self.assertEqual(self._drain(), [])

        net_connections.return_value = []
        self.plugin.collect_once(timestamp=1002.0)
        events = self._drain()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event_type'], 'listener_removed')

    @patch('agent.plugins.network_security_plugin.psutil.net_connections')
    def test_reports_collection_permission_failure(self, net_connections):
        net_connections.side_effect = psutil.AccessDenied(pid=1)

        self.plugin.collect_once(timestamp=1000.0)

        event = self.queue.get_nowait()
        self.assertEqual(event['event_type'], 'collection_status')
        self.assertEqual(event['data']['state'], 'error')
        self.assertIn('AccessDenied', event['data']['error'])

    @patch('agent.plugins.network_security_plugin.psutil.Process')
    @patch('agent.plugins.network_security_plugin.psutil.net_connections')
    def test_udp_socket_without_remote_endpoint_is_a_listener(
        self,
        net_connections,
        process,
    ):
        net_connections.return_value = [
            self._connection(
                socket_type=socket.SOCK_DGRAM,
                local=('127.0.0.1', 5353),
                status=psutil.CONN_NONE,
                pid=None,
            )
        ]

        self.plugin.collect_once(timestamp=1000.0)

        events = self._drain()
        self.assertEqual(events[0]['event_type'], 'listener_added')
        self.assertEqual(events[0]['data']['protocol'], 'udp')
        self.assertEqual(events[0]['data']['local_scope'], 'loopback')
        process.assert_not_called()

    def test_rejects_non_positive_intervals(self):
        with self.assertRaisesRegex(ValueError, 'poll_interval'):
            NetworkSecurityPlugin(
                {'poll_interval': 0},
                self.queue,
                self.stop_event,
            )

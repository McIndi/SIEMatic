"""
Tests for the indexer app.

This module contains unit tests for indexer models, consumers, and routing.
"""
import json
import tempfile
import asyncio
import time
from datetime import timedelta
from pathlib import Path
import sys

from asgiref.sync import async_to_sync
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from unittest.mock import patch

from agent.models import Agent, BatchReceipt, Checkpoint
from events.models import Event
from indexer.consumers import (
    EventConsumer,
    ProtocolError,
    _build_event,
    _bulk_create_events,
    create_events,
)
from indexer.management.commands.indexer import build_daphne_command
from tools.gen_dev_cert import generate_certificate


class DaphneCommandTests(SimpleTestCase):
    def test_plain_endpoint_uses_bind_and_port(self):
        command = build_daphne_command(sys.executable, '127.0.0.1', '5001')

        self.assertIn('-b', command)
        self.assertIn('-p', command)
        self.assertNotIn('-e', command)
        self.assertEqual(
            command[command.index('--websocket-max-message-size') + 1],
            '1048576',
        )
        self.assertEqual(
            command[command.index('--websocket-max-frame-size') + 1],
            '1048576',
        )

    def test_verbosity_stays_below_asyncio_debug(self):
        command = build_daphne_command(sys.executable, '127.0.0.1', '5001')

        self.assertLess(int(command[command.index('-v') + 1]), 3)

    def test_tls_endpoint_uses_certificate_and_key(self):
        with tempfile.TemporaryDirectory() as directory:
            cert = Path(directory) / 'indexer.crt'
            key = Path(directory) / 'indexer.key'
            generate_certificate(cert, key, ['localhost'])
            command = build_daphne_command(
                sys.executable, '127.0.0.1', '5001', cert, key
            )

        endpoint = command[command.index('-e') + 1]
        self.assertTrue(endpoint.startswith('ssl:5001:'))
        self.assertIn('privateKey=', endpoint)
        self.assertIn('certKey=', endpoint)
        self.assertNotIn('-b', command)

    def test_partial_tls_configuration_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'must either both be set'):
            build_daphne_command(
                sys.executable, '127.0.0.1', '5001', 'cert.pem', None
            )


class WebSocketBatchIngestTests(TestCase):
    def test_batch_uses_one_insert_and_extracts_all_events(self):
        built_events = [
            _build_event({'sequence': sequence})
            for sequence in range(3)
        ]

        with self.assertNumQueries(1):
            events = _bulk_create_events(built_events)

        self.assertEqual(len(events), 3)
        self.assertEqual(Event.objects.count(), 3)
        self.assertEqual(
            [event.extracted_fields['sequence'] for event in events],
            [0, 1, 2],
        )

    def test_malformed_batch_item_does_not_drop_other_events(self):
        events = async_to_sync(create_events)(
            json.dumps([
                {'sequence': 1},
                'not-json',
                {'sequence': 3},
            ])
        )

        self.assertEqual(len(events), 3)
        self.assertEqual(Event.objects.count(), 3)
        self.assertEqual(json.loads(events[1].data), {'data': 'not-json'})
        self.assertEqual(events[1].sourcetype, 'json')
        self.assertEqual(events[1].extracted_fields, {'data': 'not-json'})

    def test_explicit_logfmt_data_is_stored_raw_for_field_extraction(self):
        line = (
            'time=2026-09-06T12:21:31.793Z level=INFO '
            'msg="pipeline: plugin rejected request" plugin=example '
            'status=403 code=ibac.blocked reason="policy denied"'
        )
        events = _bulk_create_events([
            _build_event({
                'index': 'example-index',
                'source': 'example-deployment/example-container',
                'host': 'example-deployment-abc',
                'sourcetype': 'logfmt',
                'data': line,
            }, strict_payload=True)
        ])

        self.assertEqual(events[0].data, line)
        self.assertTrue(
            Event.objects.filter(
                index='example-index',
                extracted_fields__code='ibac.blocked',
            ).exists()
        )

    def test_legacy_tail_payload_keeps_its_previous_json_wrapping(self):
        payload = {
            'src_path': '/var/log/application.log',
            'event_type': 'line',
            'line': 'application started\n',
            'timestamp': 1788883200.0,
            'index': 'tail',
            'host': 'node-a',
            'source': 'tail',
            'sourcetype': 'text',
        }

        events = async_to_sync(create_events)([payload])

        self.assertEqual(events[0].index, 'tail')
        self.assertEqual(events[0].sourcetype, 'text')
        self.assertEqual(
            json.loads(events[0].data),
            {
                'src_path': '/var/log/application.log',
                'event_type': 'line',
                'line': 'application started\n',
                'timestamp': 1788883200.0,
            },
        )

    def test_structured_json_data_exposes_vault_audit_fields(self):
        audit_record = {
            'type': 'request',
            'request': {'path': 'example/data/service'},
            'auth': {'display_name': 'example-service-account'},
        }

        events = _bulk_create_events([_build_event({
            'index': 'vault',
            'source': 'vault/audit',
            'sourcetype': 'json',
            'data': audit_record,
        }, strict_payload=True)])

        self.assertEqual(events[0].extracted_fields, audit_record)
        self.assertTrue(
            Event.objects.filter(
                index='vault',
                extracted_fields__request__path='example/data/service',
            ).exists()
        )

    def test_raw_sourcetype_without_data_is_rejected(self):
        with self.assertRaisesRegex(ProtocolError, 'invalid_raw_payload'):
            _build_event({
                'index': 'example-index',
                'sourcetype': 'logfmt',
                'line': 'code=ibac.blocked',
            }, strict_payload=True)


class WebSocketAuthenticationTests(TestCase):
    def test_authenticated_connection_is_accepted(self):
        user = get_user_model().objects.create_user(username="agent")
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label='events',
                codename='add_event',
            )
        )

        async def exercise_connection():
            communicator = WebsocketCommunicator(
                EventConsumer.as_asgi(),
                "/indexer/",
            )
            communicator.scope["user"] = user
            connected, _ = await communicator.connect()
            if connected:
                await communicator.disconnect()
            return connected

        self.assertTrue(async_to_sync(exercise_connection)())

    def test_anonymous_connection_is_rejected(self):
        communicator = WebsocketCommunicator(
            EventConsumer.as_asgi(),
            "/indexer/",
        )
        communicator.scope["user"] = AnonymousUser()

        connected, _ = async_to_sync(communicator.connect)()

        self.assertFalse(connected)

    def test_authenticated_user_without_add_event_is_rejected(self):
        user = get_user_model().objects.create_user(username='viewer')

        async def exercise_connection():
            communicator = WebsocketCommunicator(EventConsumer.as_asgi(), '/indexer/')
            communicator.scope['user'] = user
            connected, _ = await communicator.connect()
            return connected

        self.assertFalse(async_to_sync(exercise_connection)())


class CheckpointProtocolTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='shipper')
        self.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label='events',
                codename='add_event',
            )
        )
        self.resume = {
            'type': 'resume',
            'agent': {
                'agent_id': 'shipper-keycloak',
                'hostname': 'keycloak-0',
                'version': '1.0',
            },
            'targets': ['keycloak:realm-a'],
        }
        self.batch = {
            'type': 'batch',
            'agent_id': 'shipper-keycloak',
            'target': 'keycloak:realm-a',
            'batch_id': 'batch-1',
            'created_at': time.time(),
            'cursor': '{"time":1,"ids":["event-1"]}',
            'events': [
                {
                    'index': 'keycloak',
                    'source': 'realm-a',
                    'host': 'keycloak-0',
                    'sourcetype': 'keycloak:event',
                    'event_id': 'event-1',
                },
            ],
        }

    async def _connect(self):
        communicator = WebsocketCommunicator(EventConsumer.as_asgi(), '/indexer/')
        communicator.scope['user'] = self.user
        communicator.scope['client'] = ('192.0.2.10', 4321)
        connected, _ = await communicator.connect()
        self.assertTrue(connected)
        return communicator

    def test_permitted_legacy_batch_still_ingests_without_reply(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to([{'sequence': 1}])
            self.assertTrue(await communicator.receive_nothing(timeout=0.05))
            await communicator.disconnect()

        async_to_sync(exercise)()
        self.assertEqual(Event.objects.count(), 1)

    def test_legacy_tail_batch_does_not_disconnect_or_retry_forever(self):
        payload = {
            'src_path': '/var/log/application.log',
            'event_type': 'line',
            'line': 'application started\n',
            'timestamp': 1788883200.0,
            'index': 'tail',
            'host': 'node-a',
            'source': 'tail',
            'sourcetype': 'text',
        }

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to([payload])
            no_reply = await communicator.receive_nothing(timeout=0.05)
            await communicator.disconnect()
            return no_reply

        self.assertTrue(async_to_sync(exercise)())
        event = Event.objects.get()
        self.assertEqual(event.index, 'tail')
        self.assertEqual(json.loads(event.data)['line'], 'application started\n')

    def test_unbounded_batch_ages_are_rejected_before_any_write(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            missing = dict(self.batch)
            del missing['created_at']
            invalid = (None, True, 'yesterday', float('nan'), float('inf'), time.time() + 3600)
            payloads = [missing] + [dict(self.batch, created_at=value) for value in invalid]
            for payload in payloads:
                await communicator.send_json_to(payload)
                reply = await communicator.receive_json_from()
                self.assertEqual(reply['error'], 'invalid_created_at')
                self.assertFalse(reply['retryable'])
            await communicator.disconnect()

        async_to_sync(exercise)()
        self.assertFalse(Event.objects.exists())
        self.assertFalse(BatchReceipt.objects.exists())
        self.assertFalse(Checkpoint.objects.exists())

    def test_batch_must_follow_resume_and_match_bound_agent(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.batch)
            before_resume = await communicator.receive_json_from()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            wrong_agent = dict(self.batch, agent_id='somebody-else')
            await communicator.send_json_to(wrong_agent)
            mismatch = await communicator.receive_json_from()
            await communicator.disconnect()
            return before_resume, mismatch

        before_resume, mismatch = async_to_sync(exercise)()
        self.assertEqual(before_resume['type'], 'nack')
        self.assertEqual(before_resume['error'], 'resume_required')
        self.assertEqual(mismatch['type'], 'nack')
        self.assertEqual(mismatch['error'], 'agent_id_mismatch')
        self.assertEqual(Event.objects.count(), 0)

    def test_resume_binds_identity_and_returns_checkpoints(self):
        Checkpoint.objects.create(
            target='keycloak:realm-a',
            cursor='stored-cursor',
            index='keycloak',
            source='realm-a',
        )

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            response = await communicator.receive_json_from()
            await communicator.disconnect()
            return response

        response = async_to_sync(exercise)()
        self.assertEqual(
            response,
            {'type': 'resume_result', 'checkpoints': {'keycloak:realm-a': 'stored-cursor'}},
        )
        agent = Agent.objects.get(agent_id='shipper-keycloak')
        self.assertEqual(agent.user, self.user)
        self.assertEqual(agent.address, '192.0.2.10')

    def test_resume_cannot_claim_another_users_agent(self):
        owner = get_user_model().objects.create_user(username='owner')
        Agent.objects.create(agent_id='shipper-keycloak', user=owner)

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            response = await communicator.receive_json_from()
            await communicator.disconnect()
            return response

        response = async_to_sync(exercise)()
        self.assertEqual(response['type'], 'nack')
        self.assertEqual(response['error'], 'agent_id_owned_by_another_user')

    def test_batch_commit_is_atomic_and_retryable(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            with patch('indexer.consumers._bulk_create_events', side_effect=RuntimeError('db down')):
                await communicator.send_json_to(self.batch)
                failed = await communicator.receive_json_from()
                rolled_back = await database_sync_to_async(
                    lambda: (
                        Event.objects.count(),
                        BatchReceipt.objects.count(),
                        Checkpoint.objects.count(),
                    )
                )()
            await communicator.send_json_to(self.batch)
            retried = await communicator.receive_json_from()
            await communicator.disconnect()
            return failed, rolled_back, retried

        failed, rolled_back, retried = async_to_sync(exercise)()
        self.assertEqual(failed['type'], 'nack')
        self.assertIs(failed['retryable'], True)
        self.assertEqual(rolled_back, (0, 0, 0))
        self.assertEqual(retried['type'], 'ack')
        self.assertEqual(retried['count'], 1)
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(BatchReceipt.objects.count(), 1)
        checkpoint = Checkpoint.objects.get(target='keycloak:realm-a')
        self.assertEqual(checkpoint.events_delivered, 1)
        agent = Agent.objects.get(agent_id='shipper-keycloak')
        self.assertEqual(agent.events_delivered, 1)
        self.assertIsNotNone(agent.last_event_at)

    def test_duplicate_batch_returns_identical_ack_without_duplicate_events(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await communicator.send_json_to(self.batch)
            first = await communicator.receive_json_from()
            await communicator.send_json_to(self.batch)
            second = await communicator.receive_json_from()
            await communicator.disconnect()
            return first, second

        first, second = async_to_sync(exercise)()
        self.assertEqual(first, second)
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(Checkpoint.objects.get().events_delivered, 1)
        self.assertEqual(Agent.objects.get().events_delivered, 1)

    @override_settings(INDEXER_MAX_BATCH_AGE_DAYS=7)
    def test_pruned_batch_cannot_be_replayed_with_or_without_its_timestamp(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await communicator.send_json_to(self.batch)
            self.assertEqual((await communicator.receive_json_from())['type'], 'ack')

            # Advance both clocks beyond the minimum retention period.
            await database_sync_to_async(BatchReceipt.objects.update)(
                created=timezone.now() - timedelta(days=9)
            )
            await database_sync_to_async(call_command)('prune_batch_receipts', days=8)
            self.assertFalse(await database_sync_to_async(BatchReceipt.objects.exists)())
            with patch('indexer.consumers.time.time', return_value=self.batch['created_at'] + 9 * 86400):
                await communicator.send_json_to(self.batch)
                stale = await communicator.receive_json_from()
                unstamped = dict(self.batch)
                del unstamped['created_at']
                await communicator.send_json_to(unstamped)
                missing = await communicator.receive_json_from()
            await communicator.disconnect()
            self.assertEqual(stale['error'], 'batch_too_old')
            self.assertEqual(missing['error'], 'invalid_created_at')
            self.assertFalse(stale['retryable'])
            self.assertFalse(missing['retryable'])

        async_to_sync(exercise)()
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(Checkpoint.objects.get().events_delivered, 1)
        self.assertFalse(BatchReceipt.objects.exists())

    def test_reused_batch_id_with_changed_cursor_is_rejected(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await communicator.send_json_to(self.batch)
            await communicator.receive_json_from()
            await communicator.send_json_to(dict(self.batch, cursor='different-cursor'))
            response = await communicator.receive_json_from()
            await communicator.disconnect()
            return response

        response = async_to_sync(exercise)()
        self.assertEqual(response['type'], 'nack')
        self.assertEqual(response['error'], 'batch_id_reused')
        self.assertIs(response['retryable'], False)
        self.assertEqual(Event.objects.count(), 1)

    def test_reused_batch_id_with_changed_content_is_rejected(self):
        changed = dict(self.batch)
        changed['events'] = [dict(self.batch['events'][0], event_id='event-2')]

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await communicator.send_json_to(self.batch)
            await communicator.receive_json_from()
            await communicator.send_json_to(changed)
            response = await communicator.receive_json_from()
            await communicator.disconnect()
            return response

        response = async_to_sync(exercise)()
        self.assertEqual(response['error'], 'batch_id_reused')
        self.assertEqual(Event.objects.count(), 1)

    def test_mixed_routing_and_nondefault_database_are_rejected(self):
        mixed = dict(self.batch)
        mixed['events'] = [
            self.batch['events'][0],
            dict(self.batch['events'][0], source='realm-b'),
        ]
        alternate_db = dict(self.batch, batch_id='batch-2')
        alternate_db['events'] = [dict(self.batch['events'][0], db_alias='other')]

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await communicator.send_json_to(mixed)
            mixed_response = await communicator.receive_json_from()
            await communicator.send_json_to(alternate_db)
            db_response = await communicator.receive_json_from()
            await communicator.disconnect()
            return mixed_response, db_response

        mixed_response, db_response = async_to_sync(exercise)()
        self.assertEqual(mixed_response['error'], 'mixed_routing')
        self.assertEqual(db_response['error'], 'invalid_db_alias')
        self.assertEqual(Event.objects.count(), 0)

    def test_missing_raw_data_is_a_permanent_protocol_error(self):
        invalid = dict(self.batch)
        invalid['events'] = [{
                'index': 'example-index',
                'source': 'example-deployment/example-container',
            'sourcetype': 'logfmt',
            'line': 'code=ibac.blocked',
        }]

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await communicator.send_json_to(invalid)
            response = await communicator.receive_json_from()
            await communicator.disconnect()
            return response

        response = async_to_sync(exercise)()
        self.assertEqual(response['error'], 'invalid_raw_payload')
        self.assertIs(response['retryable'], False)
        self.assertEqual(Event.objects.count(), 0)

    def test_different_batch_ids_with_same_content_both_land(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await communicator.send_json_to(self.batch)
            await communicator.receive_json_from()
            await communicator.send_json_to(dict(self.batch, batch_id='batch-2'))
            response = await communicator.receive_json_from()
            await communicator.disconnect()
            return response

        response = async_to_sync(exercise)()
        self.assertEqual(response['type'], 'ack')
        self.assertEqual(Event.objects.count(), 2)
        self.assertEqual(BatchReceipt.objects.count(), 2)
        self.assertEqual(Checkpoint.objects.get().events_delivered, 2)

    def test_legacy_heartbeat_refreshes_only_its_bound_agent(self):
        old_seen = timezone.now() - timedelta(minutes=10)

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            await database_sync_to_async(Agent.objects.filter(
                agent_id='shipper-keycloak'
            ).update)(last_seen=old_seen)
            await communicator.send_json_to([{
                'type': 'agent_heartbeat',
                'agent_id': 'shipper-keycloak',
                'index': 'agents',
                'source': 'agent_heartbeat',
                'host': 'keycloak-0',
                'sourcetype': 'json',
            }])
            seen = old_seen
            for _attempt in range(20):
                seen = await database_sync_to_async(
                    lambda: Agent.objects.get(agent_id='shipper-keycloak').last_seen
                )()
                if seen > old_seen:
                    break
                await asyncio.sleep(0.05)
            await communicator.disconnect()
            return seen

        seen = async_to_sync(exercise)()
        self.assertGreater(seen, old_seen)
        self.assertEqual(Event.objects.get().host, 'keycloak-0')

    @override_settings(INDEXER_MAX_MESSAGE_BYTES=128)
    def test_oversized_message_is_closed(self):
        async def exercise():
            communicator = await self._connect()
            await communicator.send_to(text_data=json.dumps({'padding': 'x' * 256}))
            response = await communicator.receive_output()
            return response

        response = async_to_sync(exercise)()
        self.assertEqual(response['type'], 'websocket.close')
        self.assertEqual(Event.objects.count(), 0)

    def test_loss_gate_reconnects_after_dropped_ack_without_duplicate_or_regression(self):
        class DropFirstAckConsumer(EventConsumer):
            dropped = False

            async def _send_json(self, payload):
                if payload.get('type') == 'ack' and not self.dropped:
                    self.dropped = True
                    return
                await super()._send_json(payload)

        async def exercise():
            first = WebsocketCommunicator(DropFirstAckConsumer.as_asgi(), '/indexer/')
            first.scope['user'] = self.user
            first.scope['client'] = ('192.0.2.10', 4321)
            connected, _ = await first.connect()
            self.assertTrue(connected)
            await first.send_json_to(self.resume)
            await first.receive_json_from()
            await first.send_json_to(self.batch)
            self.assertTrue(await first.receive_nothing(timeout=0.05))
            await first.disconnect()

            restarted_sender = await self._connect()
            await restarted_sender.send_json_to(self.resume)
            resumed = await restarted_sender.receive_json_from()
            await restarted_sender.send_json_to(self.batch)
            replay_ack = await restarted_sender.receive_json_from()
            await restarted_sender.disconnect()
            return resumed, replay_ack

        resumed, replay_ack = async_to_sync(exercise)()
        self.assertEqual(
            resumed['checkpoints']['keycloak:realm-a'],
            self.batch['cursor'],
        )
        self.assertEqual(replay_ack['type'], 'ack')
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(BatchReceipt.objects.count(), 1)
        checkpoint = Checkpoint.objects.get(target='keycloak:realm-a')
        self.assertEqual(checkpoint.cursor, self.batch['cursor'])
        self.assertEqual(checkpoint.events_delivered, 1)

    @override_settings(INDEXER_MAX_INFLIGHT_BATCHES=8)
    def test_inflight_cap_answers_busy_and_every_batch_lands_once(self):
        import threading
        import time
        from indexer import consumers

        real = consumers._persist_typed_batch
        lock = threading.Lock()
        state = {'now': 0, 'peak': 0}

        def slow_persist(agent_pk, payload):
            with lock:
                state['now'] += 1
                state['peak'] = max(state['peak'], state['now'])
            try:
                time.sleep(0.2)
                return real(agent_pk, payload)
            finally:
                with lock:
                    state['now'] -= 1

        senders = 30
        busy_seen = []

        async def sender(n):
            communicator = WebsocketCommunicator(EventConsumer.as_asgi(), '/indexer/')
            communicator.scope['user'] = self.user
            communicator.scope['client'] = ('192.0.2.10', 4321)
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            agent_id = f'shipper-{n}'
            target = f'keycloak:realm-{n}'
            await communicator.send_json_to({
                'type': 'resume',
                'agent': {'agent_id': agent_id, 'hostname': f'h{n}', 'version': '1'},
                'targets': [target],
            })
            await communicator.receive_json_from()
            batch = dict(self.batch)
            batch.update(agent_id=agent_id, target=target, batch_id=f'b-{n}')
            batch['events'] = [dict(batch['events'][0], event_id=f'e-{n}')]
            while True:
                await communicator.send_json_to(batch)
                reply = await communicator.receive_json_from(timeout=10)
                if reply['type'] == 'ack':
                    break
                self.assertEqual(reply['error'], 'busy')
                self.assertTrue(reply['retryable'])
                self.assertGreater(reply['retry_after'], 0)
                busy_seen.append(reply)
                await asyncio.sleep(reply['retry_after'])
            await communicator.disconnect()

        async def exercise():
            await asyncio.gather(*(sender(n) for n in range(senders)))

        with patch.object(consumers, '_persist_typed_batch', slow_persist):
            async_to_sync(exercise)()

        self.assertLessEqual(state['peak'], 8)
        self.assertEqual(consumers._inflight_batches, 0)
        self.assertGreaterEqual(len(busy_seen), 1)
        self.assertEqual(Event.objects.count(), senders)
        self.assertEqual(BatchReceipt.objects.count(), senders)

    @override_settings(INDEXER_MAX_INFLIGHT_BATCHES=1)
    def test_cancelled_consumer_keeps_its_slot_until_the_write_ends(self):
        import threading
        from indexer import consumers

        started = threading.Event()
        release = threading.Event()
        real = consumers._persist_typed_batch

        def blocked_persist(agent_pk, payload):
            started.set()
            release.wait(10)
            return real(agent_pk, payload)

        async def exercise():
            first = await self._connect()
            await first.send_json_to(self.resume)
            await first.receive_json_from()
            await first.send_json_to(self.batch)
            await asyncio.to_thread(started.wait, 10)
            # Cancel the consumer while its write still runs.
            first.future.cancel()
            await asyncio.sleep(0.1)
            held = consumers._inflight_batches
            # The cap is still full, so a new write cannot take a slot.
            can_take = consumers._acquire_batch_slot(1)
            if can_take:
                consumers._release_batch_slot()

            release.set()
            for _ in range(100):
                if consumers._inflight_batches == 0:
                    break
                await asyncio.sleep(0.05)
            return held, can_take, consumers._inflight_batches

        with patch.object(consumers, '_persist_typed_batch', blocked_persist):
            held, can_take, after = async_to_sync(exercise)()

        self.assertEqual(held, 1)
        self.assertFalse(can_take)
        self.assertEqual(after, 0)

    @override_settings(INDEXER_MAX_INFLIGHT_BATCHES=1)
    def test_slot_is_freed_when_the_write_never_starts(self):
        from indexer import consumers

        def failing_sync_to_async(func):
            async def call(*args, **kwargs):
                raise RuntimeError('database wrapper failed before the write')
            return call

        async def exercise():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            with patch.object(consumers, 'database_sync_to_async', failing_sync_to_async):
                await communicator.send_json_to(self.batch)
                reply = await communicator.receive_json_from()
            await communicator.disconnect()
            return reply

        reply = async_to_sync(exercise)()
        self.assertEqual(reply['error'], 'write_failed')
        self.assertEqual(consumers._inflight_batches, 0)
        self.assertTrue(consumers._acquire_batch_slot(1))
        consumers._release_batch_slot()

    def test_slot_release_is_exactly_once_when_a_late_write_is_skipped(self):
        from indexer import consumers

        consumers._acquire_batch_slot(1)
        slot = consumers._BatchSlot()
        slot.release_if_unstarted()
        self.assertEqual(consumers._inflight_batches, 0)
        # The queued write wakes up after the cancel. It must not write
        # and must not free the slot a second time.
        with patch.object(consumers, '_persist_typed_batch') as persist:
            self.assertIsNone(consumers._persist_in_slot(slot, 1, {}))
        persist.assert_not_called()
        self.assertEqual(consumers._inflight_batches, 0)

    def test_old_agent_that_ignores_retry_after_still_retries_busy_nack(self):
        # An old agent reads only type, retryable, target and batch_id.
        async def old_agent():
            communicator = await self._connect()
            await communicator.send_json_to(self.resume)
            await communicator.receive_json_from()
            attempts = 0
            while True:
                attempts += 1
                with override_settings(
                    INDEXER_MAX_INFLIGHT_BATCHES=0 if attempts == 1 else 8
                ):
                    await communicator.send_json_to(self.batch)
                    reply = await communicator.receive_json_from()
                if reply['type'] == 'ack':
                    break
                self.assertEqual(reply['type'], 'nack')
                self.assertIs(reply['retryable'], True)
                self.assertEqual(reply['batch_id'], self.batch['batch_id'])
                await asyncio.sleep(0.01)
            await communicator.disconnect()
            return attempts

        attempts = async_to_sync(old_agent)()
        self.assertEqual(attempts, 2)
        self.assertEqual(Event.objects.count(), 1)

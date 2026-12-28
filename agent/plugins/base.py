"""Shared primitives for checkpointed log shippers."""

import asyncio
import hashlib
import json
import os
import queue
import re
import time
from abc import ABC, abstractmethod
from threading import Lock


class PermanentDeliveryError(RuntimeError):
    """The server rejected a batch that cannot succeed unchanged."""


def _canonical_json(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(',', ':'),
        sort_keys=True,
    )


def build_batch(*, agent, target, cursor, events, record_identities):
    """Build the immutable object retained by a plugin until acknowledgement."""
    identity = {
        'target': target,
        'cursor': cursor,
        'record_identities': list(record_identities),
    }
    batch_id = hashlib.sha256(_canonical_json(identity).encode('utf-8')).hexdigest()
    return {
        '_target': target,
        '_agent': dict(agent),
        'agent_id': agent['agent_id'],
        'batch_id': batch_id,
        'cursor': cursor,
        'events': list(events),
    }


def collection_status(state, *, source, error=None, host='localhost', **details):
    if state not in {'ok', 'partial', 'error'}:
        raise ValueError('state must be ok, partial, or error')
    event = {
        'event_type': 'collection_status',
        'collection_state': state,
        'collection_error': error,
        'index': 'agents',
        'source': source,
        'host': host,
        'sourcetype': 'json',
        'timestamp': time.time(),
    }
    event.update(details)
    return event


async def _fetch_checkpoints(indexer_cfg, credentials, targets, agent):
    from agent.plugins.plugin_process_manager import authenticate, get_indexer_transport
    import websockets

    transport = get_indexer_transport(indexer_cfg)
    sessionid = await authenticate(indexer_cfg, credentials)
    if not sessionid:
        raise ConnectionError('Unable to authenticate to the indexer')
    host = indexer_cfg.get('host', 'localhost')
    port = indexer_cfg.get('port', 8000)
    uri = f"{transport['websocket_scheme']}://{host}:{port}/indexer/"
    options = {
        'additional_headers': {'Cookie': f'sessionid={sessionid}'},
        'max_size': indexer_cfg.get('max_message_bytes', 1_048_576),
    }
    if transport['websocket_ssl'] is not None:
        options['ssl'] = transport['websocket_ssl']
    async with websockets.connect(uri, **options) as websocket:
        await websocket.send(_canonical_json({
            'type': 'resume',
            'agent': agent,
            'targets': list(targets),
        }))
        response = json.loads(await websocket.recv())
    if response.get('type') != 'resume_result' or not isinstance(
        response.get('checkpoints'), dict
    ):
        raise ConnectionError(f'Unexpected resume response: {response!r}')
    return response['checkpoints']


def fetch_checkpoints(indexer_cfg, credentials, targets, agent):
    """Fetch server-acknowledged cursors once when a checkpointed plugin starts."""
    return asyncio.run(_fetch_checkpoints(indexer_cfg, credentials, targets, agent))


DEFAULT_SPOOL_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_COALESCE_SECONDS = 10.0
DEFAULT_COALESCE_MAX_EVENTS = 500


class BatchSpool:
    """Whole batches on disk, one file each, oldest first.

    A file is written to a temporary name and renamed, so a reader never sees
    half a batch. A kill -9 during the write loses only that one batch.
    """

    def __init__(self, directory, max_bytes):
        self.directory = directory
        self.max_bytes = int(max_bytes)
        os.makedirs(directory, exist_ok=True)
        for name in os.listdir(directory):
            if name.endswith('.tmp'):
                os.remove(os.path.join(directory, name))
        names = self._names()
        self._next = int(names[-1].split('.')[0]) + 1 if names else 1
        self.dropped_batches = 0
        self.dropped_events = 0
        self._reported_batches = 0
        self._reported_events = 0

    def _names(self):
        return sorted(n for n in os.listdir(self.directory) if n.endswith('.batch'))

    def _path(self, name):
        return os.path.join(self.directory, name)

    def total_bytes(self):
        return sum(os.path.getsize(self._path(n)) for n in self._names())

    def __len__(self):
        return len(self._names())

    def full(self):
        return self.total_bytes() >= self.max_bytes

    def load(self, name):
        with open(self._path(name), encoding='utf-8') as handle:
            return json.load(handle)

    def pending(self):
        """Return (name, batch) pairs, oldest first."""
        return [(name, self.load(name)) for name in self._names()]

    def _drop_oldest(self):
        name = self._names()[0]
        try:
            self.dropped_events += len(self.load(name).get('events', []))
        except (OSError, ValueError):
            pass
        self.dropped_batches += 1
        os.remove(self._path(name))

    def add(self, batch, *, drop_oldest=True):
        """Write a batch. Return False when it does not fit and may not drop."""
        data = json.dumps(batch, ensure_ascii=False).encode('utf-8')
        if drop_oldest:
            while self._names() and self.total_bytes() + len(data) > self.max_bytes:
                self._drop_oldest()
        elif self._names() and self.total_bytes() + len(data) > self.max_bytes:
            return False
        name = f'{self._next:012d}.batch'
        self._next += 1
        temporary = self._path(name + '.tmp')
        with open(temporary, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self._path(name))
        return True

    def remove(self, name):
        try:
            os.remove(self._path(name))
        except FileNotFoundError:
            pass

    def take_unreported_drops(self):
        """Return (batches, events) dropped since the last call."""
        batches = self.dropped_batches - self._reported_batches
        events = self.dropped_events - self._reported_events
        self._reported_batches = self.dropped_batches
        self._reported_events = self.dropped_events
        return batches, events


class CheckpointedPlugin(ABC):
    """Base class that keeps a complete batch until the sender acknowledges it.

    Plugins that use ``submit_events`` get a disk spool and coalescing when
    ``delivery`` is ``typed``. The default, ``legacy``, sends plain events as
    before. Settings: ``delivery``, ``spool_max_bytes``, ``spool_dir``,
    ``coalesce_seconds``, ``coalesce_max_events``.
    """

    # Metrics may drop the oldest batch at a full spool. A plugin whose source
    # keeps its own history (windows_event_log) sets this to False and stops
    # reading instead.
    spool_drop_oldest = True

    def __init__(self, config, event_queue, ack_queue, stop_event):
        self.config = config
        self.delivery = config.get('delivery', 'legacy')
        if self.delivery not in {'typed', 'legacy'}:
            raise ValueError('delivery must be typed or legacy')
        self._clock = time.monotonic
        self._buffers = {}
        self._spool = None
        self.event_queue = event_queue
        self.ack_queue = ack_queue
        self.stop_event = stop_event
        self.agent = {
            'agent_id': config['agent_id'],
            'hostname': config.get('hostname', ''),
            'version': config.get('version', ''),
        }
        self.read_positions = {}
        self.acknowledged_positions = {}
        self.failed_targets = {}
        self._inflight = {}
        self._inflight_lock = Lock()
        self._ack_backlog = {}
        self._ack_lock = Lock()

    @abstractmethod
    def collect_once(self, timestamp=None):
        """Collect one bounded unit of source data."""

    @property
    def spool(self):
        if self._spool is None:
            directory = self.config.get('spool_dir') or os.path.join(
                os.path.expanduser('~/.siematic/state'),
                'spool',
                re.sub(r'[^A-Za-z0-9_.-]', '_', self.agent['agent_id']),
                type(self).__name__,
            )
            self._spool = BatchSpool(
                directory,
                self.config.get('spool_max_bytes', DEFAULT_SPOOL_MAX_BYTES),
            )
        return self._spool

    def submit_events(self, target, events, *, cursor, record_identities=None):
        """Hand events to delivery. Return False if the caller must stop reading.

        Legacy: put each event on the queue, no acknowledgement.
        Typed: buffer per target, then write one batch to the spool every
        ``coalesce_seconds`` or ``coalesce_max_events`` events.
        """
        events = list(events)
        if self.delivery == 'legacy':
            for event in events:
                self.enqueue_batch(event)
            return True
        buffer = self._buffers.setdefault(
            target, {'events': [], 'identities': [], 'cursor': cursor, 'since': None}
        )
        if buffer['since'] is None:
            buffer['since'] = self._clock()
        buffer['events'].extend(events)
        buffer['identities'].extend(
            record_identities if record_identities is not None else range(
                len(buffer['identities']), len(buffer['identities']) + len(events)
            )
        )
        buffer['cursor'] = cursor
        return self.flush_due()

    def flush_due(self, *, force=False):
        """Write due buffers to the spool. False means the spool is full and
        nothing may be dropped, so the caller should stop reading."""
        ok = True
        max_events = int(self.config.get('coalesce_max_events', DEFAULT_COALESCE_MAX_EVENTS))
        window = float(self.config.get('coalesce_seconds', DEFAULT_COALESCE_SECONDS))
        for target, buffer in list(self._buffers.items()):
            if not buffer['events']:
                continue
            due = (
                force
                or len(buffer['events']) >= max_events
                or self._clock() - buffer['since'] >= window
            )
            if not due:
                continue
            batch = build_batch(
                agent=self.agent,
                target=target,
                cursor=buffer['cursor'],
                events=buffer['events'],
                record_identities=buffer['identities'],
            )
            if self.spool.add(batch, drop_oldest=self.spool_drop_oldest):
                del self._buffers[target]
            else:
                ok = False
        return ok

    def drain_spool(self, *, timeout=30):
        """Send spooled batches oldest first. Delete each file on ack."""
        dropped_batches, dropped_events = self.spool.take_unreported_drops()
        if dropped_batches:
            self.enqueue_batch(collection_status(
                'partial',
                source='agent_spool',
                host=self.agent.get('hostname') or 'localhost',
                error='spool full, oldest batches dropped',
                dropped_batches=dropped_batches,
                dropped_events=dropped_events,
            ))
        for name, batch in self.spool.pending():
            self.deliver_batch(batch, timeout=timeout)
            self.spool.remove(name)

    def enqueue_batch(self, batch):
        """Apply bounded backpressure while allowing a graceful stop."""
        while not self.stop_event.is_set():
            try:
                self.event_queue.put(batch, timeout=0.5)
                return
            except queue.Full:
                continue
        raise RuntimeError('Plugin stopped before batch could be queued')

    def deliver_batch(self, batch, *, timeout=30):
        target = batch['_target']
        if target in self.failed_targets:
            raise PermanentDeliveryError(
                f'{target}: {self.failed_targets[target]}'
            )
        with self._inflight_lock:
            if target in self._inflight:
                raise RuntimeError(f'Batch already in flight for {target}')
            self._inflight[target] = batch
        try:
            retry_attempt = 0
            while not self.stop_event.is_set():
                self.enqueue_batch(batch)
                deadline = time.monotonic() + timeout
                while not self.stop_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    acknowledgement = self._next_acknowledgement(
                        target,
                        batch['batch_id'],
                        remaining,
                    )
                    if acknowledgement is None:
                        break
                    if acknowledgement.get('status') == 'ack':
                        self.acknowledged_positions[target] = acknowledgement.get(
                            'cursor', batch['cursor']
                        )
                        return acknowledgement
                    if (
                        acknowledgement.get('status') == 'nack'
                        and not acknowledgement.get('retryable', False)
                    ):
                        error = acknowledgement.get('error', 'permanent_nack')
                        self.failed_targets[target] = error
                        self.enqueue_batch(collection_status(
                            'error',
                            source='shipper_delivery',
                            host=self.agent.get('hostname') or 'localhost',
                            error=error,
                            delivery_target=target,
                            batch_id=batch['batch_id'],
                        ))
                        raise PermanentDeliveryError(f'{target}: {error}')
                    retry_attempt += 1
                    backoff = min(
                        float(self.config.get('retry_backoff', 1.0))
                        * (2 ** (retry_attempt - 1)),
                        float(self.config.get('retry_backoff_max', 30.0)),
                    )
                    if self.stop_event.wait(backoff):
                        break
                    break
            raise RuntimeError('Plugin stopped before batch was acknowledged')
        finally:
            with self._inflight_lock:
                self._inflight.pop(target, None)
            with self._ack_lock:
                self._ack_backlog.pop((target, batch['batch_id']), None)

    def _next_acknowledgement(self, target, batch_id, timeout):
        wanted = (target, batch_id)
        with self._ack_lock:
            backlog = self._ack_backlog.get(wanted)
            if backlog:
                acknowledgement = backlog.pop(0)
                if not backlog:
                    self._ack_backlog.pop(wanted, None)
                return acknowledgement

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                acknowledgement = self.ack_queue.get(timeout=remaining)
            except queue.Empty:
                return None
            received = (
                acknowledgement.get('target'),
                acknowledgement.get('batch_id'),
            )
            if received == wanted:
                return acknowledgement
            with self._inflight_lock:
                active = self._inflight.get(received[0])
                if active is None or active.get('batch_id') != received[1]:
                    continue
            with self._ack_lock:
                self._ack_backlog.setdefault(received, []).append(acknowledgement)

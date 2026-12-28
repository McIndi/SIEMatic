"""Shared primitives for checkpointed log shippers."""

import asyncio
import hashlib
import json
import logging
import os
import queue
import random
import re
import time
from abc import ABC, abstractmethod
from threading import Lock

logger = logging.getLogger(__name__)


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
# Indexer limits (indexer/consumers.py: INDEXER_MAX_BATCH_EVENTS, INDEXER_MAX_MESSAGE_BYTES).
INDEXER_MAX_BATCH_EVENTS = 500
INDEXER_MAX_MESSAGE_BYTES = 1_048_576
DEFAULT_MAX_BATCH_AGE_DAYS = 7


class BatchExpired(RuntimeError):
    """A batch is older than the maximum batch age and was not sent."""


class BatchTooLarge(ValueError):
    """One batch is larger than the whole spool."""


class BatchSpool:
    """Whole batches on disk, one file each, oldest first.

    A file is written to a temporary name and renamed, so a reader never sees
    half a batch. A kill -9 during the write loses only that one batch. A write
    that fails (for example a full disk) changes nothing: pending batches and
    byte counts stay as they were and the temporary file is removed. Drop
    counters are kept in ``counters.json`` so they survive a restart.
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
        self.corrupt_batches = 0
        counters = {}
        try:
            with open(self._path('counters.json'), encoding='utf-8') as handle:
                counters = json.load(handle)
        except (OSError, ValueError):
            pass
        self.dropped_batches = int(counters.get('dropped_batches', 0))
        self.dropped_events = int(counters.get('dropped_events', 0))
        self._reported_batches = int(counters.get('reported_batches', 0))
        self._reported_events = int(counters.get('reported_events', 0))

    def _names(self):
        return sorted(n for n in os.listdir(self.directory) if n.endswith('.batch'))

    def _path(self, name):
        return os.path.join(self.directory, name)

    def _save_counters(self):
        temporary = self._path('counters.json.tmp')
        try:
            with open(temporary, 'w', encoding='utf-8') as handle:
                json.dump({
                    'dropped_batches': self.dropped_batches,
                    'dropped_events': self.dropped_events,
                    'reported_batches': self._reported_batches,
                    'reported_events': self._reported_events,
                }, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path('counters.json'))
        except OSError:
            logger.exception('Could not save spool counters in %s', self.directory)
            try:
                os.remove(temporary)
            except OSError:
                pass

    def total_bytes(self):
        return sum(os.path.getsize(self._path(n)) for n in self._names())

    def __len__(self):
        return len(self._names())

    def full(self):
        return self.total_bytes() >= self.max_bytes

    def load(self, name):
        with open(self._path(name), encoding='utf-8') as handle:
            return json.load(handle)

    def _quarantine(self, name):
        self.corrupt_batches += 1
        logger.error('Corrupt spool file %s in %s, moved aside', name, self.directory)
        try:
            os.replace(self._path(name), self._path(name + '.corrupt'))
        except OSError:
            logger.exception('Could not move corrupt spool file %s', name)

    def pending(self):
        """Return (name, batch) pairs, oldest first. Corrupt files are skipped."""
        result = []
        for name in self._names():
            try:
                batch = self.load(name)
                if not isinstance(batch, dict) or 'batch_id' not in batch:
                    raise ValueError('not a batch')
            except (OSError, ValueError):
                self._quarantine(name)
                continue
            result.append((name, batch))
        return result

    def age(self, name):
        """Seconds since the batch file was written."""
        try:
            return max(0.0, time.time() - os.path.getmtime(self._path(name)))
        except OSError:
            return 0.0

    def count_dropped(self, batches, events):
        self.dropped_batches += batches
        self.dropped_events += events
        self._save_counters()

    def _drop_oldest(self):
        name = self._names()[0]
        events = 0
        try:
            events = len(self.load(name).get('events', []))
        except (OSError, ValueError, AttributeError):
            pass
        os.remove(self._path(name))
        self.dropped_batches += 1
        self.dropped_events += events

    def add(self, batch, *, drop_oldest=True):
        """Write a batch. Return False when it cannot be stored now.

        Raises BatchTooLarge, before touching anything, when the batch alone is
        bigger than the cap. In drop mode the oldest batches are removed only
        after the new file is safely in place.
        """
        data = json.dumps(batch, ensure_ascii=False).encode('utf-8')
        if len(data) > self.max_bytes:
            raise BatchTooLarge(f'batch is {len(data)} bytes, spool cap is {self.max_bytes}')
        if not drop_oldest and self._names() and (
            self.total_bytes() + len(data) > self.max_bytes
        ):
            return False
        name = f'{self._next:012d}.batch'
        temporary = self._path(name + '.tmp')
        try:
            with open(temporary, 'wb') as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self._path(name))
        except OSError:
            logger.exception('Could not write spool file %s', name)
            try:
                os.remove(temporary)
            except OSError:
                pass
            return False
        self._next += 1
        if drop_oldest:
            dropped = False
            while len(self._names()) > 1 and self.total_bytes() > self.max_bytes:
                self._drop_oldest()
                dropped = True
            if dropped:
                self._save_counters()
        return True

    def remove(self, name):
        try:
            os.remove(self._path(name))
        except FileNotFoundError:
            pass

    def unreported_drops(self):
        """Return (batches, events) dropped and not yet reported."""
        return (
            self.dropped_batches - self._reported_batches,
            self.dropped_events - self._reported_events,
        )

    def mark_reported(self, batches, events):
        """Call after the status event is safely queued."""
        self._reported_batches += batches
        self._reported_events += events
        self._save_counters()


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
        Typed: buffer per target, then write batches to the spool every
        ``coalesce_seconds`` or ``coalesce_max_events`` events. Each batch holds
        at most 500 events and fits the indexer message limit
        (``max_message_bytes``, default 1 MiB).

        Timer contract: a quiet plugin sends no more events, so nothing here
        runs. The plugin's own collection loop must call ``service()`` (or
        ``flush_due()``) at least once a second. Without that call, buffered
        events wait until the next submit.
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
        if record_identities is None:
            record_identities = [
                hashlib.sha256(_canonical_json(e).encode('utf-8')).hexdigest()[:16]
                for e in events
            ]
        buffer['identities'].extend(record_identities)
        buffer['cursor'] = cursor
        return self.flush_due()

    def _chunks(self, target, buffer):
        """Split a buffer into (events, identities) chunks that fit the indexer."""
        max_events = min(
            int(self.config.get('coalesce_max_events', DEFAULT_COALESCE_MAX_EVENTS)),
            INDEXER_MAX_BATCH_EVENTS,
        )
        # Room for the agent block, target, cursor, batch id and JSON syntax.
        budget = int(self.config.get('max_message_bytes', INDEXER_MAX_MESSAGE_BYTES)) - (
            4096 + len(target) + len(str(buffer['cursor']))
        )
        chunks, events, identities, size = [], [], [], 0
        for event, identity in zip(buffer['events'], buffer['identities']):
            event_size = len(json.dumps(event, ensure_ascii=False).encode('utf-8')) + 1
            if event_size > budget:
                logger.error('Event of %d bytes is over the message limit, dropped', event_size)
                self.spool.count_dropped(0, 1)
                continue
            if events and (len(events) >= max_events or size + event_size > budget):
                chunks.append((events, identities))
                events, identities, size = [], [], 0
            events.append(event)
            identities.append(identity)
            size += event_size
        if events:
            chunks.append((events, identities))
        return chunks

    def flush_due(self, *, force=False):
        """Write due buffers to the spool. False means the spool is full and
        nothing may be dropped, so the caller should stop reading. Events that
        could not be written stay in the buffer."""
        ok = True
        max_events = min(
            int(self.config.get('coalesce_max_events', DEFAULT_COALESCE_MAX_EVENTS)),
            INDEXER_MAX_BATCH_EVENTS,
        )
        window = float(self.config.get('coalesce_seconds', DEFAULT_COALESCE_SECONDS))
        for target, buffer in list(self._buffers.items()):
            if not buffer['events']:
                self._buffers.pop(target, None)
                continue
            due = (
                force
                or len(buffer['events']) >= max_events
                or self._clock() - buffer['since'] >= window
            )
            if not due:
                continue
            chunks = self._chunks(target, buffer)
            stored_count = 0
            for events, identities in chunks:
                batch = build_batch(
                    agent=self.agent,
                    target=target,
                    cursor=buffer['cursor'],
                    events=events,
                    record_identities=identities,
                )
                try:
                    stored = self.spool.add(batch, drop_oldest=self.spool_drop_oldest)
                except BatchTooLarge:
                    if not self.spool_drop_oldest:
                        raise
                    # Cannot ever fit. Count it and move on rather than stall.
                    logger.error('Batch for %s is larger than the spool cap, dropped', target)
                    self.spool.count_dropped(1, len(events))
                    stored = True
                if not stored:
                    ok = False
                    break
                stored_count += 1
            if stored_count == len(chunks):
                del self._buffers[target]
            else:
                # Keep the chunks that were not written for the next call.
                rest = chunks[stored_count:]
                buffer['events'] = [e for evs, _ in rest for e in evs]
                buffer['identities'] = [i for _, ids in rest for i in ids]
        return ok

    def service(self, *, timeout=30):
        """One tick for a plugin loop: flush due buffers, then send the spool."""
        self.flush_due()
        self.drain_spool(timeout=timeout)

    @property
    def max_batch_age(self):
        """Seconds. Set ``AGENT_MAX_BATCH_AGE`` in days, default 7."""
        days = float(self.config.get('AGENT_MAX_BATCH_AGE', DEFAULT_MAX_BATCH_AGE_DAYS))
        return days * 24 * 3600

    def drain_spool(self, *, timeout=30):
        """Send spooled batches oldest first. Delete each file on ack.

        Batches older than ``max_batch_age`` are dropped and counted with the
        spool drops, unless the plugin never drops (``spool_drop_oldest`` is
        False): its source keeps the data and its replay is safe.
        """
        max_age = self.max_batch_age
        for name, batch in self.spool.pending():
            if self.spool_drop_oldest and self.spool.age(name) >= max_age:
                self.spool.remove(name)
                self.spool.count_dropped(1, len(batch.get('events', [])))
        batches, events = self.spool.unreported_drops()
        if batches or events:
            self.enqueue_batch(collection_status(
                'partial',
                source='agent_spool',
                host=self.agent.get('hostname') or 'localhost',
                error='batches dropped (spool full or older than the maximum age)',
                dropped_batches=batches,
                dropped_events=events,
            ))
            self.spool.mark_reported(batches, events)
        for name, batch in self.spool.pending():
            expires_at = (
                time.time() - self.spool.age(name) + max_age
                if self.spool_drop_oldest else None
            )
            try:
                self.deliver_batch(batch, timeout=timeout, expires_at=expires_at)
            except BatchExpired:
                self.spool.remove(name)
                self.spool.count_dropped(1, len(batch.get('events', [])))
                continue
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

    def deliver_batch(self, batch, *, timeout=30, expires_at=None):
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
                if expires_at is not None and time.time() >= expires_at:
                    raise BatchExpired(f'{target}: batch is older than the maximum age')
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
                    if (
                        acknowledgement is not None
                        and acknowledgement.get('error') == 'busy'
                    ):
                        # The indexer is full. Honour its hint and add jitter
                        # so a fleet does not retry in the same moment.
                        try:
                            hint = float(acknowledgement.get('retry_after', backoff))
                        except (TypeError, ValueError):
                            hint = backoff
                        backoff = max(0.0, min(hint, 60.0)) * random.uniform(1.0, 1.5)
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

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
import uuid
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


def build_batch(
    *, agent, target, cursor, events, record_identities, batch_id=None, created_at=None
):
    """Build the immutable object retained by a plugin until acknowledgement."""
    identity = {
        'target': target,
        'cursor': cursor,
        'record_identities': list(record_identities),
    }
    if batch_id is None:
        batch_id = hashlib.sha256(_canonical_json(identity).encode('utf-8')).hexdigest()
    batch = {
        '_target': target,
        '_agent': dict(agent),
        'agent_id': agent['agent_id'],
        'batch_id': batch_id,
        'cursor': cursor,
        'events': list(events),
    }
    if created_at is not None:
        batch['created_at'] = created_at
    return batch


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


def _is_valid_record(batch):
    """A spool file must hold a full batch, or replay would fail on it later."""
    return (
        isinstance(batch, dict)
        and isinstance(batch.get('batch_id'), str) and batch['batch_id']
        and isinstance(batch.get('_target'), str) and batch['_target']
        and isinstance(batch.get('_agent'), dict)
        and isinstance(batch.get('agent_id'), str)
        and isinstance(batch.get('cursor'), str)
        and isinstance(batch.get('events'), list) and batch['events']
        and type(batch.get('created_at')) in (int, float)
        and 0 < batch['created_at'] <= time.time() + 300
    )


class BatchSpool:
    """Whole batches on disk, one file each, oldest first.

    A file is written to a temporary name and renamed, so a reader never sees
    half a batch. A kill -9 during the write loses only that one batch. A write
    that fails (for example a full disk) changes nothing: pending batches stay
    and the temporary file is removed. Older batches are evicted only after the
    new file is fully written. Byte counts always come from the disk, and
    include quarantined (``.corrupt``) files, which are capped at a quarter of
    the spool. Drop counters live in ``counters.json`` and survive a restart.
    """

    def __init__(self, directory, max_bytes, *, drop_oldest=True):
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
        # A crash between publish and eviction, or a lower cap, can leave the
        # spool over its cap. Never evict a no-drop plugin's backlog.
        self._trim_corrupt()
        if drop_oldest:
            self._evict_to(self.max_bytes)

    def _names(self):
        return sorted(n for n in os.listdir(self.directory) if n.endswith('.batch'))

    def _corrupt_names(self):
        return sorted(n for n in os.listdir(self.directory) if n.endswith('.corrupt'))

    def _path(self, name):
        return os.path.join(self.directory, name)

    def _size(self, names):
        total = 0
        for name in names:
            try:
                total += os.path.getsize(self._path(name))
            except OSError:
                pass
        return total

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
        """Bytes held on disk: live batches plus quarantined files."""
        return self._size(self._names()) + self._size(self._corrupt_names())

    def __len__(self):
        return len(self._names())

    def full(self):
        return self.total_bytes() >= self.max_bytes

    def load(self, name):
        with open(self._path(name), encoding='utf-8') as handle:
            return json.load(handle)

    def _trim_corrupt(self):
        limit = self.max_bytes // 4
        names = self._corrupt_names()
        while names and self._size(names) > limit:
            try:
                os.remove(self._path(names[0]))
            except OSError:
                logger.exception('Could not remove quarantined file %s', names[0])
                break
            names.pop(0)

    def _quarantine(self, name):
        os.replace(self._path(name), self._path(name + '.corrupt'))
        self.corrupt_batches += 1
        logger.error('Corrupt spool file %s in %s, moved aside', name, self.directory)
        self._trim_corrupt()

    def pending(self):
        """Return (name, batch) pairs, oldest first. Bad records are quarantined."""
        result = []
        for name in self._names():
            try:
                batch = self.load(name)
                # Older spool files were published once and never rewritten.
                # Use that original write time on every restart, never "now".
                if isinstance(batch, dict) and 'created_at' not in batch:
                    batch['created_at'] = os.path.getmtime(self._path(name))
            except ValueError:
                self._quarantine(name)
                continue
            if not _is_valid_record(batch):
                self._quarantine(name)
                continue
            result.append((name, batch))
        return result

    def count_dropped(self, batches, events):
        self.dropped_batches += batches
        self.dropped_events += events
        self._save_counters()

    def _drop_oldest(self):
        """Remove the oldest batch. Return False if it could not be removed."""
        name = self._names()[0]
        events = 0
        try:
            events = len(self.load(name).get('events', []))
        except (OSError, ValueError, AttributeError):
            pass
        try:
            os.remove(self._path(name))
        except OSError:
            logger.exception('Could not evict spool file %s', name)
            return False
        self.dropped_batches += 1
        self.dropped_events += events
        return True

    def _evict_to(self, limit):
        """Evict oldest batches until the disk total is at most ``limit``.
        Return False if an eviction failed."""
        dropped = False
        ok = True
        while self._names() and self.total_bytes() > limit:
            if not self._drop_oldest():
                ok = False
                break
            dropped = True
        if dropped:
            self._save_counters()
        return ok

    def add(self, batch, *, drop_oldest=True):
        """Write a batch. Return False when it cannot be stored now.

        Raises BatchTooLarge, before touching anything, when the batch alone is
        bigger than the cap. Publish the new file before evicting older ones
        so a failed write or rename cannot discard pending batches.
        """
        data = json.dumps(batch, ensure_ascii=False).encode('utf-8')
        if len(data) > self.max_bytes:
            raise BatchTooLarge(f'batch is {len(data)} bytes, spool cap is {self.max_bytes}')
        if not drop_oldest and self.total_bytes() + len(data) > self.max_bytes:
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
        if drop_oldest and not self._evict_to(self.max_bytes):
            # No room. Leave the buffer with the caller for retry. If the
            # filesystem also refuses the rollback, propagate the error.
            self.remove(name)
            return False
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
        self.oversize_events = 0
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
                drop_oldest=self.spool_drop_oldest,
            )
        return self._spool

    def submit_events(
        self, target, events, *, cursor, record_identities=None, event_cursors=None
    ):
        """Hand events to delivery. Return False if the caller must stop reading.

        Legacy: put each event on the queue, no acknowledgement.
        Typed: buffer per target, then write batches to the spool every
        ``coalesce_seconds`` or ``coalesce_max_events`` events. Each batch holds
        at most 500 events and fits the indexer message limit exactly as sent.

        ``cursor`` is the position after all of ``events``. If one submit may
        be split into several batches, pass ``event_cursors`` (the position
        after each event) so every batch gets its own cursor. Without it,
        every batch of the submit carries ``cursor``.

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
        cursor = str(cursor)
        if event_cursors is None:
            event_cursors = [cursor] * len(events)
        else:
            event_cursors = [str(c) for c in event_cursors]
            if len(event_cursors) != len(events):
                raise ValueError('event_cursors must have one cursor per event')
        buffer = self._buffers.setdefault(
            target, {'events': [], 'cursors': [], 'since': None}
        )
        if buffer['since'] is None:
            buffer['since'] = self._clock()
        buffer['events'].extend(events)
        buffer['cursors'].extend(event_cursors)
        return self.flush_due()

    def _chunks(self, target, buffer, created_at):
        """Split a buffer into (events, cursors) chunks that fit the indexer.

        Size is measured on the exact text the sender transmits, so multibyte
        text and long cursors are counted as sent.
        """
        from agent.plugins.plugin_process_manager import _batch_envelope

        max_events = min(
            int(self.config.get('coalesce_max_events', DEFAULT_COALESCE_MAX_EVENTS)),
            INDEXER_MAX_BATCH_EVENTS,
        )
        limit = int(self.config.get('max_message_bytes', INDEXER_MAX_MESSAGE_BYTES))
        placeholder = '0' * 32  # batch ids are 32 hex characters

        def envelope_size(cursor, event_texts):
            frame = json.dumps(_batch_envelope({
                'agent_id': self.agent['agent_id'], '_target': target,
                'batch_id': placeholder, 'cursor': cursor,
                'created_at': created_at, 'events': [],
            }))
            # events: [] is two characters; n texts add (n-1) separators of 2.
            return len(frame.encode('utf-8')) - 2 + 2 + sum(
                len(t.encode('utf-8')) for t in event_texts
            ) + 2 * max(0, len(event_texts) - 1)

        chunks, events, cursors, texts = [], [], [], []
        for event, event_cursor in zip(buffer['events'], buffer['cursors']):
            text = json.dumps(event)
            if envelope_size(event_cursor, [text]) > limit:
                logger.error(
                    'Event for %s does not fit one message (%d bytes), skipped',
                    target, len(text.encode('utf-8')),
                )
                self.spool.count_dropped(0, 1)
                self.oversize_events += 1
                continue
            if events and (
                len(events) >= max_events
                or envelope_size(event_cursor, texts + [text]) > limit
            ):
                chunks.append((events, cursors))
                events, cursors, texts = [], [], []
            events.append(event)
            cursors.append(event_cursor)
            texts.append(text)
        if events:
            chunks.append((events, cursors))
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
            created_at = time.time()
            chunks = self._chunks(target, buffer, created_at)
            stored_count = 0
            for events, cursors in chunks:
                # A fresh random id per chunk. It is stored in the file, so a
                # retry or a replay after a restart sends the same id, and two
                # chunks with identical content never share one.
                batch = build_batch(
                    agent=self.agent,
                    target=target,
                    cursor=cursors[-1],
                    events=events,
                    record_identities=[],
                    batch_id=uuid.uuid4().hex,
                    created_at=created_at,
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
                buffer['cursors'] = [c for _, cs in rest for c in cs]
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

    def rewind_target(self, target):
        """Forget the read position of a target so the next collect_once starts
        again from the last acknowledged position. Used when a stale batch is
        dropped but its events are still in the source."""
        self.read_positions.pop(target, None)

    def _expire(self, batch, name=None):
        """Drop a stale batch. A plugin that never drops keeps its events in the
        source, so it rewinds instead of counting a loss."""
        if name is not None:
            self.spool.remove(name)
        if self.spool_drop_oldest:
            self.spool.count_dropped(1, len(batch.get('events', [])))
        else:
            logger.warning(
                'Batch %s for %s is older than the maximum age, dropped and rewound',
                batch.get('batch_id'), batch.get('_target'),
            )
            self.rewind_target(batch['_target'])

    def drain_spool(self, *, timeout=30):
        """Send spooled batches oldest first. Delete each file on ack.

        A batch older than ``AGENT_MAX_BATCH_AGE`` (by its ``created_at``), or
        one the indexer refuses as too old, is dropped. Plugins that drop
        count it; plugins that never drop rewind to their last ack.
        """
        max_age = self.max_batch_age
        for name, batch in self.spool.pending():
            if time.time() - batch['created_at'] >= max_age:
                self._expire(batch, name)
        batches, events = self.spool.unreported_drops()
        if batches or events:
            self.enqueue_batch(collection_status(
                'partial',
                source='agent_spool',
                host=self.agent.get('hostname') or 'localhost',
                error='batches dropped (spool full, too old, or event too large)',
                dropped_batches=batches,
                dropped_events=events,
            ))
            self.spool.mark_reported(batches, events)
        for name, batch in self.spool.pending():
            try:
                self.deliver_batch(batch, timeout=timeout)
            except BatchExpired:
                self._expire(batch, name)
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

    def deliver_batch(self, batch, *, timeout=30):
        target = batch['_target']
        # Stamped once, on the first delivery attempt, and kept across every
        # retry. Spooled batches already carry it.
        batch.setdefault('created_at', time.time())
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
                if time.time() - batch['created_at'] >= self.max_batch_age:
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
                        and acknowledgement.get('error') == 'batch_too_old'
                    ):
                        # Final for this batch only. The target is not poisoned.
                        raise BatchExpired(f'{target}: refused by the indexer as too old')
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

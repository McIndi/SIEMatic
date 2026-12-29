---
title: Known Limitations
---

# Known Limitations

## Search and analytics

- Saved searches do not support declared parameters, version history, or
  per-search export/import. `dumpdata` and `loaddata` operate on broader Django
  project data.
- Cross-database joins are implemented through pandas. Both inputs are
  materialized in application memory, so large joins can be slow and consume
  substantial CPU and memory.
- DataFrame conversions have the same memory constraint. JSON values must be
  stored with numeric types for numeric aggregation.
- Numeric mode can be absent when all values are unique, and text summaries
  show the three most common values.
- Dashboard sharing, versioned export/import, and packaged example dashboards or
  search packs are not provided.

## Agent event delivery

<!-- delivery-limitation:start -->
The four default agent plugins are at-most-once: `sysmon`, `network_security`,
`host_security_posture`, and `windows_event_log`. Expect gaps when the indexer
is slow or restarts, about 40 percent of sysmon metrics in the 3x test at
close-out.
<!-- delivery-limitation:end -->

The indexer does not acknowledge a list of events, so the agent cannot tell
which sent events were not stored and does not resend them. Events not yet sent
can survive a reconnect. The `windows_event_log` plugin saves its position before
delivery, so it can lose events even when the indexer is healthy. The `tail`,
`watchdog`, `linux_schedulers`, `macos_launchd`, and `windows_scheduled_tasks`
plugins have the same limit. See the [Pilot guide](../operations/pilot-guide.md).

### Agent spool settings

Upgrade typed senders before enforcing the indexer age limit. Typed batches
require `created_at` in Unix seconds. The agent uses the original file
modification time for older spool files without this field, so preserve file
times when moving a spool. Expired files follow the normal drop or rewind
policy. A plugin that never drops keeps its backlog when the cap shrinks and
stops accepting more until the backlog drains.

The agent has a disk spool and batching for checkpointed plugins. No shipped
plugin uses it yet, so the limit above still applies. These settings go in the
plugin config.

| Setting | Default | Meaning |
|---------|---------|---------|
| `delivery` | `legacy` | `typed` writes batches to the spool and waits for an ack. `legacy` sends plain events with no ack. |
| `spool_max_bytes` | 52428800 (50 MB) | Size cap for the spool of one plugin. |
| `spool_dir` | `~/.siematic/state/spool/<agent id>/<plugin class>` | Where batch files are kept. |
| `coalesce_seconds` | 10 | Longest wait before a batch is written. Adds up to 10 s of delay. |
| `coalesce_max_events` | 500 | Event count that writes a batch at once. |
| `AGENT_MAX_BATCH_AGE` | 7 | Days. A spooled or retried batch older than this is dropped and counted with the spool drops. `windows_event_log` is exempt: it stops reading instead. |

Each batch holds at most 500 events and fits the indexer message limit (1 MiB
by default, `max_message_bytes`). A plugin must call `service()` or
`flush_due()` at least once a second, so a quiet plugin still sends after 10 s.

At a full spool the agent drops the oldest batch, counts it, and sends one
`collection_status` event (`source` `agent_spool`) with `dropped_batches` and
`dropped_events`. The counts are saved on disk and cleared only after the
status event is queued. A batch larger than the whole spool is counted as
dropped and never evicts older batches. A write that fails, such as a full
disk, keeps the pending batches as they are. A corrupt spool file is moved
aside (`.corrupt`) and the other batches still replay.

A plugin that reads a log which keeps its own history, such as
`windows_event_log`, never drops. It stops reading until the spool has room.

Spooled batches survive an agent restart and are sent again with the same batch
ids. A `kill -9` can lose the one batch being written at that moment.

## Deployment and tenancy

- SIEMatic does not include a worker-node inventory model or database-backed
  coordination for duplicate crawler instances. Operators must partition
  crawler work deliberately.
- Metrics are not bundled. Python logging is available, but operators must
  integrate their own metrics and monitoring stack.
- Object-level permissions through Django Guardian and multi-tenant isolation
  are not implemented. Model permissions and owner-scoped views must not be
  treated as a tenant security boundary.

## Alert subscriptions are configuration-based

Alert recipients and thresholds are configured through crawler settings.
SIEMatic does not provide a database-backed `AlertSubscription` model. It also
does not provide a general database-backed configuration table. Thus, users
cannot manage personal rule or severity subscriptions through the application.

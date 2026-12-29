---
title: Data Retention
---

# Data Retention

`DataRetentionCrawler` deletes events older than a configured number of days.
Treat retention changes as destructive operations. Before you enable a policy,
make sure that its backups, filters, and database aliases are correct.

## Configure a policy

Each policy is a scheduled crawler instance whose `name` is
`data_retention_crawler`:

```python
"30_day_retention_crawler": {
    "name": "data_retention_crawler",
    "enabled": True,
    "type": "scheduled",
    "schedule": "0 2 * * *",
    "retention_days": 30,
    "db_alias": "default",
    "rules": [
        {
            "split_by": "index",
            "deny": ["windows_events", "scheduled_tasks", "watchdog"],
        },
    ],
},
```

`retention_days` defines the cutoff based on event creation time. Rules select
values of the named `split_by` field. `allow` limits deletion to listed values.
`deny` excludes listed values. Use separate named instances for different
retention periods.

The default 30-day rule has no `allow` list. It covers every index except the
ones in `deny`, so indexes you add later, and the agent indexes
`network_security`, `host_security_posture` and `agents`, are deleted after 30
days. The denied indexes have their own shorter rules. If a rule has an `allow`
list, an index that is in no rule's list is never deleted.

Before you enable a policy, reproduce its cutoff and selection as a search.
Examine the matching events. Make sure that no legal hold or incident response
requirement applies. Start with a narrow rule. After deployment, examine
the crawler logs. Then measure the database size. PostgreSQL can require a
vacuum operation before it can reuse the free space.

## Finding preservation

An actionable finding preserves its event. The actionable statuses are `new`,
`acknowledged`, and `in_progress`. The retention crawler skips an event if any
linked finding has one of these statuses.

The terminal statuses are `resolved` and `false_positive`. If all linked
findings are terminal, the event becomes eligible for deletion. The event must
also match the retention cutoff and policy rules. An event without findings is
eligible if it matches the same cutoff and rules.

The retention crawler deletes an eligible event and all findings linked to that
event. It does not delete an event immediately after a status change. The next
applicable retention run deletes the event.

## Batch receipts and sessions

Agents that ship in typed batches leave one receipt row per batch. Each login
leaves one session row. Both tables would grow for ever, so the
`maintenance_crawler` instance cleans them once a day at 03:17.

- It deletes batch receipts older than `BATCH_RECEIPT_RETENTION_DAYS`. The
  default is 30 days.
- It deletes expired sessions.

The indexer uses receipts to recognize retries. It requires a stable
`created_at` timestamp in Unix seconds on every typed batch. It rejects
missing or invalid timestamps and clocks more than five minutes ahead with
`invalid_created_at`. Batches older than `INDEXER_MAX_BATCH_AGE_DAYS`
(default 7) receive a final `batch_too_old` answer, even after pruning.

Upgrade typed senders before the indexer. Enable pruning only after all
indexers enforce the age limit. Use the same limit on every indexer and
crawler. A sender must keep the same timestamp and batch ID on every retry.

- Keep `BATCH_RECEIPT_RETENTION_DAYS` at least 2 times
  `INDEXER_MAX_BATCH_AGE_DAYS`. The defaults, 30 and 7, follow this rule.
- Below 2 times, the crawler logs a warning on each run.
- Below the window plus 1 day, `run_crawlers` refuses to start and
  `prune_batch_receipts` refuses to delete receipts, including manual runs.

The crawler deletes in batches of 5,000 rows, so a large backlog does not lock
the table. Each scheduled crawler instance runs one at a time across all
crawler processes and hosts. If a run is still going when the next one is due,
the new run is skipped. A running crawler renews its lock every third of
`lock_timeout` seconds (default 3600). A lock from a crashed run expires after
that time. Only the run that holds a lock can release it.

To run the clean-up by hand:

```bash
python manage.py prune_batch_receipts --days 30 --settings SIEMatic.settings.crawler
```

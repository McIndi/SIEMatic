---
title: Changelog
---

# Changelog

## Unreleased

- Changed how agent senders reconnect to the indexer. Waits now grow from 2 s
  to 120 s with random jitter, the login request has a 30 s timeout, and a
  sender no longer exits after 5 failed logins. Before, an indexer restart
  made a fleet of agents retry in step on a fixed schedule, and senders that
  gave up were restarted straight away, so the login load never eased. Set
  `reconnect_backoff` (at least 0.5 s) and `reconnect_backoff_max` (at least
  the base, at most 3600 s) in the indexer settings to change the limits. A
  bad value is replaced by the default with a warning. A login that has
  already reached the indexer's login view still finishes its password check
  and session write after the agent gives up on it. This change does not
  alter that.
- Fixed the crawler service so scheduled and daemon plugins start on Python 3.14.
  Child processes import the plugin after Django starts. Before, every run of the
  data retention crawler failed with `AppRegistryNotReady`, so no events were
  deleted.
- Fixed the default 30-day retention rule so it also deletes `network_security`,
  `host_security_posture`, `agents` and any index you add. It now uses a deny
  list for the indexes that have shorter rules instead of an allow list.
- Fixed `failed_login_crawler` so it matches Keycloak `LOGIN_ERROR` events. The
  terms are set with `match_terms`.
- Changed `always_finding_crawler` (a test rule) to ship disabled.
- Set `shm_size` on the database container (default 512 MB, `DATABASE_SHM_SIZE`)
  so large grouped searches no longer run out of shared memory.

- Added a webhook alert plugin (`crawlers.alerting.webhook_alert.WebhookAlert`)
  that POSTs findings as JSON to ticketing or SOAR tools. It supports an
  HMAC-SHA256 signature with the secret read from an environment variable, a
  timeout, three tries with backoff, and a host allow-list. It allows only
  https, refuses private, loopback and link-local addresses unless you allow
  them, and does not follow redirects. Email alerts are unchanged.
- Changed agent plugin restarts to retry forever by default, with an
  exponential backoff (`restart_backoff`, `restart_backoff_max`) and a reset
  after a stable run (`restart_reset_after`). Before, a plugin that failed 3
  times in a row stopped for good, so a source outage of more than a few
  seconds silently ended collection until the agent restarted. `restart`
  now also accepts `True` and `False`, like crawler configuration.
- Added `plugins_alive` to each plugin entry in the agent heartbeat. The
  existing `alive` count includes the sender process, which hid a dead
  collector.
- Fixed the `kube_logs` plugin stalling forever when a container restarted
  and Kubernetes no longer had the previous container's logs. It now emits a
  `partial` collection status that records the gap and continues with the
  current container.
- Made summary date detection configurable through
  `SIEMATIC_SEARCH["SUMMARY_DATE_FORMATS"]`.
- Published the initial public alpha of SIEMatic. This release is early and
  may change without notice; production reliance requires a paid support
  contract (`sales@mcindi.com`).

- Reorganized project documentation into overview, quickstart, operations,
  search and dashboard, developer, reference, history, and changelog sections.
- Added generated search-command, REST API, and scoped Python API references.
- Added CI validation for strict documentation builds and environment-variable
  reference drift.
- Corrected documentation for cross-database joins, saved-search export/import,
  the `dashboarding/` module, Docker Compose commands, and shared container
  health checks.

Release-specific entries will be added when versioned releases are published.

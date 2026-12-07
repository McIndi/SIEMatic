# Threat model

To report a vulnerability, follow the [security policy](https://github.com/McIndi/SIEMatic/security/policy).
This page records what the project protects, what it assumes, and the
known gaps. Update it when the attack surface changes.

SIEMatic ingests and indexes security events from agents and crawlers, then
exposes them through a Django web UI and REST API. The main trust boundaries
today:

- **Agent and indexer connections** authenticate over WebSocket with
  credentials tied to a dedicated account in the `Agent` group
  (`docs/operations/deploying.md`). A compromised agent credential can write
  events but is scoped by that account's group permissions, not full admin
  access.
- **Transport** is expected to run over TLS end-to-end or behind a
  TLS-terminating reverse proxy; `SIEMATIC_TLS_ENABLED` and
  `DJANGO_ALLOWED_HOSTS` must match the deployment topology, or the app
  should be treated as unsafe for anything but local development.
- **Secrets** (`DJANGO_SECRET_KEY`, database and indexer credentials) load
  from environment variables via `.env`, never from source. A leaked `.env`
  or database backup is equivalent to full application compromise and should
  be treated as an incident, not just a rotation.
- **Ingested event data is untrusted input.** Search queries and crawler
  output are user- or agent-supplied and pass through the pipeline search
  language and indexer before display; injection into stored queries or
  rendered dashboards is the main class of concern we watch for in review.
- **Not yet covered:** automated dependency-vulnerability scanning, secret
  scanning, SAST, SBOM generation, and artifact signing are tracked as open
  gaps in `PROJECT_STATUS.md` and `MILESTONES.md` rather than assumed to be
  handled elsewhere.

This note will be revisited as the ingestion surface, authentication model,
or deployment topology changes materially, not on a fixed schedule.

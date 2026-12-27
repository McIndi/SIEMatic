---
title: Troubleshooting
---

# Troubleshooting

## Web interface is unavailable

The supplied mapping exposes the TLS-enabled web service on port 8000. Start
with service state and logs:

```bash
docker compose ps
docker compose logs --tail=200 siematic-web
docker compose port siematic-web 8000
curl -vk https://localhost:8000/accounts/login/
```

Run Django diagnostics inside the web container:

```bash
docker compose exec siematic-web python manage.py check
docker compose exec siematic-web python manage.py showmigrations
```

Common causes include a missing certificate volume or an invalid
`DJANGO_SECRET_KEY`. Other causes include an incomplete `DJANGO_ALLOWED_HOSTS`
or a database connection failure. The connection also fails if you use
`http://` when the supplied Compose service expects `https://`.

For a remote host, connect to its published address or use a temporary tunnel:

```bash
ssh -L 8000:localhost:8000 user@remote-host
```

Then browse to `https://localhost:8000/` locally.

## Agent sends no events

```bash
docker compose logs --tail=200 siematic-agent siematic-indexer
docker compose exec siematic-agent python -c "import os; print(os.getenv('INDEXER_HOSTNAME'), os.getenv('INDEXER_PORT'))"
```

Make sure that the indexer username exists and belongs to the `Agent` group.
Make sure that it matches the agent environment. For TLS,
`INDEXER_CA_BUNDLE` must name a readable
CA or server certificate that verifies the indexer's hostname. Verification is
not disabled when the bundle is absent. The system trust roots are used instead.

### Agents reconnect slowly after an indexer restart

Each agent sender waits between login and connection attempts. The wait grows
from `reconnect_backoff` (default 2 s) to `reconnect_backoff_max` (default
120 s) with random jitter, and the sender never gives up. A base below 0.5 s,
a cap below the base, or a value that is not a finite number is replaced by
the default, and the agent log shows one warning. A cap above 3600 s is
lowered to 3600 s.

A login request that has already reached the indexer's login view finishes its
password check and writes its session, even if the agent has stopped waiting
for it. Back-off lowers the number of such logins. It does not cancel them.

## Crawlers or alerts do not run

```bash
docker compose logs --tail=200 siematic-crawler
docker compose exec siematic-crawler python manage.py run_crawlers --plugin failed_login_crawler
```

Check that the configured crawler instance is enabled, its name matches a
loaded plugin, and a scheduled instance has valid cron syntax. If you use the
default file backend, inspect `sent_emails/`. For a production
backend, make sure that the SMTP variables are correct.

## Container health

Compose runs service-specific health probes for the web and indexer services.
The web probe requests the local login page. The indexer probe connects to its
local TCP port.

The agent and crawler do not expose health endpoints. Compose reports their
process state without a synthetic health value. Inspect their logs and use the
functional checks in the sections above.

## Run the test suite

```bash
docker compose exec siematic-web python manage.py test --settings SIEMatic.settings.web
```

For local development, activate the virtual environment and run the same
management command without Compose.

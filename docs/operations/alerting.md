---
title: Alerting
---

# Alerting

When a crawler creates a finding, it invokes the alerting plugins named in that
crawler instance. SIEMatic includes an email plugin and a generic webhook plugin.

```mermaid
sequenceDiagram
    participant C as Crawler Plugin
    participant F as Finding Service
    participant A as Alert Plugin
    participant E as Email Backend
    participant R as Recipients

    C->>F: create_finding(...)
    F->>F: Check realert_cooldown
    F->>F: Persist finding
    F->>A: Invoke configured alert plugin(s)

    alt File backend (default)
        A->>E: send_mail(...)
        E-->>A: Write message under sent_emails/
    else SMTP backend
        A->>E: send_mail(...)
        E->>R: Deliver via SMTP
        R-->>E: Accepted
        E-->>A: Success
    else Alert plugin error
        A-->>F: Raise/log exception
    end

    A-->>F: Return control
    F-->>C: Finding remains stored
```

## Configure email delivery

Register the plugin and its recipients in `SIEMatic/settings/crawler.py`:

```python
ALERTING_PLUGINS = [
    "crawlers.alerting.email_alert.EmailAlert",
]

ALERTING_CONFIGS = {
    "email_alert": {
        "recipients": ["security@example.com"],
        "from_email": DEFAULT_FROM_EMAIL,
    },
}
```

Enable it on the relevant crawler instance with
`"alerting_plugins": ["email_alert"]`. Recipients are global to that alert
plugin configuration. SIEMatic does not currently provide user-managed alert
subscriptions.

The default email backend writes messages under `sent_emails/`. For SMTP, set
`EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend` and configure
`EMAIL_HOST`, `EMAIL_PORT`, credentials, and exactly one of `EMAIL_USE_TLS` or
`EMAIL_USE_SSL`. Set `DEFAULT_FROM_EMAIL` to an accepted sender.

## Send alerts to a webhook

The webhook plugin POSTs one JSON document per finding to each URL you list.
Use it to feed a ticketing or SOAR tool. Register it next to the email plugin:

```python
ALERTING_PLUGINS = [
    "crawlers.alerting.email_alert.EmailAlert",
    "crawlers.alerting.webhook_alert.WebhookAlert",
]

ALERTING_CONFIGS = {
    "webhook_alert": {
        "urls": ["https://soar.example.com/hooks/siematic"],
        "secret_env": "SIEMATIC_WEBHOOK_SECRET",
        "base_url": "https://siematic.example.com",
        "allowed_hosts": ["soar.example.com"],
    },
}
```

Then add `"webhook_alert"` to `alerting_plugins` on the crawler instance.

| Key | Default | Meaning |
|-----|---------|---------|
| `urls` | none | Destination URLs. Nothing is sent when the list is empty. |
| `secret_env` | none | Name of an environment variable that holds the signing secret. The secret is never stored in settings or the database. |
| `base_url` | none | Public address of the SIEMatic web UI. Used to build the `link` field. |
| `allowed_hosts` | any | If set, only these host names may be called. |
| `timeout` | 10 | Seconds to wait on each socket operation. |
| `attempt_deadline` | 15 | Total seconds one attempt may take. A slow receiver is cut off at this limit. |
| `attempts` | 3 | Tries per URL. |
| `backoff` | 1 | Seconds before the second try. Doubles on each later try. |
| `allow_private_addresses` | `False` | Allow private, loopback and link-local destinations. |
| `allow_insecure_http` | `False` | Allow `http://` URLs. |

### Payload

```json
{
  "finding_id": 42,
  "rule": "Failed login",
  "severity": "high",
  "time": "2026-12-24T09:15:02+00:00",
  "host": "web-01",
  "message": "Failed login detected in event data: ...",
  "link": "https://siematic.example.com/findings/42/",
  "mitre_tactic": null,
  "mitre_technique": null,
  "event": {
    "id": 1001,
    "index": "security",
    "sourcetype": "auth",
    "source": "/var/log/auth.log",
    "fields": {"user": "alice", "src_ip": "203.0.113.7"}
  }
}
```

`message` is cut at 500 characters. `link` is `null` when `base_url` is not
set. `fields` holds the extracted fields of the matched event.

### Signature

When `secret_env` is set, each request carries
`X-SIEMatic-Signature: sha256=<hex>`, the HMAC-SHA256 of the raw request body
with the secret as key. If the variable is named but empty, SIEMatic sends
nothing and logs an error. It does not send unsigned alerts.

### Destination limits

- Only `https://` is allowed, unless `allow_insecure_http` is set.
- SIEMatic resolves the host name once and checks every address in the answer.
  It then connects to the first checked address only, and keeps the original
  name for the `Host` header and the TLS check. A name that changes its answer
  later cannot redirect the connection. Private, loopback, link-local,
  multicast and reserved addresses are refused, as are carrier-grade NAT
  (`100.64.0.0/10`), 6to4, NAT64 and the Azure platform address
  `168.63.129.16`, unless `allow_private_addresses` is set.
- URLs with user information (`user@host`), spaces, backslashes or an invalid
  port are refused.
- An attempt that reaches `attempt_deadline` is cancelled. It cannot connect or
  send after that point, and its open sockets are shut down. Cancelling does
  not interrupt a stalled TLS handshake: the attempt waits for the socket
  `timeout` and then ends with no request sent.
- An attempt that already sent the body and then times out waiting for the
  reply is retried, so a receiver can get the same alert more than once. Treat
  repeats as possible. Deduplicate on `finding_id` in the body (the same value
  ends the `link` URL).
- Redirects are never followed. A 3xx answer counts as a refusal.
- Proxy environment variables are ignored.
- Only the status and headers of the reply are read. The body is never read.
- Timeouts, connection errors, HTTP 429 and HTTP 5xx are retried. Other 4xx
  answers and policy refusals are not.
- Logs name the URL by its position in `urls` (for example `url #1`) and the
  class of the failure (`ReadTimeout`, `HTTP 503`). They never contain the URL,
  the secret or the payload. A log filter also drops any record from the HTTP
  libraries that contains the path or query of a URL in use.

### Example receiver

This small Flask app accepts an alert only when the signature is valid:

```python
import hashlib
import hmac
import os

from flask import Flask, abort, request

app = Flask(__name__)
SECRET = os.environ["SIEMATIC_WEBHOOK_SECRET"].encode()


@app.post("/hooks/siematic")
def siematic():
    expected = "sha256=" + hmac.new(SECRET, request.get_data(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, request.headers.get("X-SIEMatic-Signature", "")):
        abort(401)
    alert = request.get_json()
    print(alert["severity"], alert["rule"], alert["host"], alert["link"])
    return "", 204
```

Set the same `SIEMATIC_WEBHOOK_SECRET` in the environment of the crawler
process. To test against a receiver on your own machine, set
`allow_private_addresses` (and `allow_insecure_http` for plain HTTP) for the
test only.

## Check alert delivery

Use a non-production rule that creates a known finding. Make sure that the
finding and the delivered message exist. Alert exceptions appear in the log and
do not undo finding creation. If a message is absent, inspect the crawler logs.
Make sure that the plugin names, recipients, backend configuration, and finding
cooldown are correct.

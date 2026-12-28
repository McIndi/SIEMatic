---
title: Pilot Guide
---

# Pilot guide

Read this page before you run a pilot. It lists what to expect from event
delivery today.

## Delivery guarantees for the default agent plugins

<!-- delivery-limitation:start -->
The four default agent plugins are at-most-once: `sysmon`, `network_security`,
`host_security_posture`, and `windows_event_log`. Expect gaps when the indexer
is slow or restarts, up to 40 percent of metrics at 3x load.
<!-- delivery-limitation:end -->

At-most-once means the agent sends each event one time and does not wait for
the indexer to confirm it. If the indexer is slow, busy, or down, the event is
lost. The agent does not resend it.

The `windows_event_log` plugin can also lose events when the indexer is
healthy. It saves its position before the indexer has stored the events.

Plugins that use the acknowledged path, such as the Kubernetes shipper, do not
have this limit. See [Run a Kubernetes shipper](../how-to-guides/run-a-kubernetes-shipper.md).

The `tail`, `watchdog`, `linux_schedulers`, `macos_launchd`, and
`windows_scheduled_tasks` plugins also send without confirmation. Treat them
the same way.

See [Known Limitations](../reference/known-limitations.md) for the full list.

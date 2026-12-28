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
is slow or restarts, about 40 percent of sysmon metrics in the 3x test at
close-out.
<!-- delivery-limitation:end -->

At-most-once means the agent sends each event one time and does not wait for
the indexer to confirm it. The risk is events that were already sent but not
stored. For a list of events the indexer sends no acknowledgement, so the agent
cannot tell. It does not resend them. Events that were not yet sent can
survive: the agent keeps an unsent batch and sends it after it reconnects.

The `windows_event_log` plugin can also lose events when the indexer is
healthy. It saves its position before the indexer has stored the events.

Plugins that use the acknowledged path, such as the Kubernetes shipper, do not
have this limit. See [Run a Kubernetes shipper](../how-to-guides/run-a-kubernetes-shipper.md).

The `tail`, `watchdog`, `linux_schedulers`, `macos_launchd`, and
`windows_scheduled_tasks` plugins also send without confirmation. Treat them
the same way.

See [Known Limitations](../reference/known-limitations.md) for the full list.

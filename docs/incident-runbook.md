# M4 · Private observability and one readiness incident

Stage an approved M2/M3 artifact on an M4 **fresh** lab checkout, then enable
monitoring on staging only. Existing pre-M4 PostgreSQL volumes are not adopted
or modified by this command. No monitoring UI, alert webhook or scrape endpoint
is published to the host. The only existing host bind is the staging gateway
on loopback; it still rejects `/metrics`.

```bash
python3 scripts/monitor.py --platform linux/arm64 --docker-socket "$P11_SOCKET"
```

OpenTofu owns each separate internal `ops` bridge. Prometheus, Grafana,
Alertmanager, the fixed readiness probe and the sink join only staging's
operations bridge; API joins it for scraping, while PostgreSQL and Redis do not.
Re-running the same enable command verifies its live topology and reconciles
only the fixed monitoring services if a component has stopped. A marker alone
is never a health check. There are no public notification destinations. The sink retains only the last
16 transitions of one declared alert with sequence, firing/resolved state and
receipt time. Raw payload, labels, addresses and annotations are not logged or
stored. In-memory alert data and local monitoring storage are disposable.
Metrics do not use request or order IDs, raw paths, tenant names or tokens as
labels. Grafana is read-only for anonymous viewers on that private network;
there is no remote or host UI, and no claim of production authentication.

## If P11ReadinessUnavailable fires

1. Confirm the staging release and inspect the fixed loopback `/ready` and
   the private probe. An absent probe is also an alert, not evidence that the
   API was down. Compare the Prometheus `up` target with the readiness gauge.
2. Check recent API requests, error outcomes and latency in the internal
   **Project 11 | Private staging** Grafana dashboard. Traffic includes
   internal health checks. Short-window p95 is illustrative only; it is not
   an SLA. The dashboard API is queried from a member of the private operations
   network by the live verifier.
3. Check Docker health state of staging PostgreSQL and Redis. Avoid touching
   prod-sim or unrelated projects. Do not delete durable storage or clear the
   release transaction journal because of an alert.
4. Restore the identified dependency, confirm `/ready` returns 200, the
   private readiness gauge becomes 1, and the same alert is delivered resolved.
   Capture actual elapsed times from interruption and restoration. An alert
   episode in this lab is not proof of paging latency in production.

## Reproduce the controlled drill

Run the command below only from a new checkout and a dedicated disposable Linux
Docker daemon. The verifier builds a proven release, stages it, enables private
monitoring, interrupts **only its own staging Redis**, measures webhook firing
and resolution, then removes only the resources it created. Restoration is
attempted even if the assertions fail. An existing lab is not an allowed target.

```bash
python3 scripts/verify_m4.py --platform linux/arm64 --docker-socket "$P11_SOCKET" \
  --trivy "$HOME/.local/state/p11-tools/trivy" --work "$HOME/.local/state/p11-m4-drill"
```

The acceptance target is **under two minutes** for both a firing notification
after interruption and a resolved delivery after restoration. The verifier
checks the 503 during the outage, live scraping and HTTP error increase,
private Grafana provisioning, no monitoring publications, and the bounded
metric label contract. It does not test external delivery, full host failure, or
retaining monitoring history after container replacement.

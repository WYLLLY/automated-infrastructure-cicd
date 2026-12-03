# M3 · Staging, explicit promotion and application rollback

This milestone uses the three **disposable** local environments from M1.
Staging and prod-sim must initially be in a fresh checkout with no pre-existing
volumes. M3 refuses to adopt an existing database if it has no active release
record. Dev remains independent. No public target, cloud API, registry push,
deployment credential or production database is supported.

## Run the release

First run the [M2 quality gate](release-gate.md) from this revision; a successful
gate now writes a local receipt only after archive verification, a current
vulnerability scan, actual reload and the non-root HTTP smoke. Use that exact
output for both commands:

```bash
gate="$PWD/artifacts/m3-first-run"
python3 scripts/deploy.py stage --gate "$gate" --platform linux/arm64 \
  --docker-socket "$P11_SOCKET"
archive=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["archive_sha256"])' "$gate/release/manifest.json")
# Review the recorded scan and staging result before authorizing this exact value.
python3 scripts/deploy.py promote --gate "$gate" --platform linux/arm64 \
  --docker-socket "$P11_SOCKET" --approve "$archive"
```

A matching stage record alone is insufficient: the actual staging API, relay
and worker must still run this exact image and staging must pass readiness.
The SHA-256 approval is specific to the archived bytes. The local receipt and
checksum detect mismatches, not malicious tampering by the trusted local
operator. The vulnerability database must still be recent. The test-specific
fixture build affects only the test clone; the product source retains the
pinned upstream application as originally vendored.

The first verified installation provisions the selected environment, starts
its pinned data services and runs the known baseline migration once from that
artifact. Subsequent replacements and rollbacks target only the application
processes and the unchanged gateway configuration. Compose cannot build or
pull the application; the archived known-good image is validated and the
running container IDs are checked. PostgreSQL and Redis containers and the
PostgreSQL volume must be the same before and after each replacement.

This milestone deliberately refuses **any** difference to the supported SQL
files, including seed data, before replacement. Incompatible, additive, data
and destructive migrations are not supported here. The exact loaded image is
inspected in an isolated no-network subprocess before the app may join the
staging or prod-sim networks. This proves the SQL baseline, not that arbitrary
application code is safe. Run only code and artifacts you trust.

A failed app replacement restores the prior archived application automatically
and checks its readiness. A transaction journal is written before the change.
If bootstrap fails, rollback itself fails or the process is interrupted, the
journal is retained and a following deploy is refused. Inspect the scoped
containers and current journal before manually recovering; never delete the
PostgreSQL volume to clear a pending operation. Successful rollback is still
a **failed promotion** and returns a nonzero command exit. This is app rollback,
not point-in-time database recovery or zero downtime.

## Reproduce the live rollback drill

Use a fresh separate checkout, disposable Docker daemon and unused loopback
ports 18112 and 18113. Provide a new owner-controlled directory **outside** the
checkout for the two local gate outputs. The verifier deletes only its own
disposable containers/networks/volumes and refuses a used checkout.

```bash
python3 scripts/verify_m3.py --platform linux/arm64 --docker-socket "$P11_SOCKET" \
  --trivy "$HOME/.local/state/p11-tools/trivy" --work "$HOME/.local/state/p11-m3-drill"
```

The drill builds and scans one good release and one separate synthetic release.
The latter is healthy in staging but deliberately returns 503 in prod-sim.
The runner observes the attempted replacement and restored old app via scoped
Docker start events streamed during replacement (the daemon's finite
historical buffer can drop earlier events), samples the expected HTTP 503
from the actual candidate, and verifies unchanged database/broker IDs and
start times. No migration starts; the pre-promotion reserved order is read
after rollback. It never uses an AWS
account, unrelated Docker environment or network target.

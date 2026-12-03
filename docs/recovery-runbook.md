# M5 · Transaction-consistent backup and isolated restore

This drill uses **synthetic staging only**, with PostgreSQL 17 on a dedicated
local Linux Docker daemon. It creates no paid resource and sends nothing to a
remote backup, registry, or GitHub. Dev is the **only** restore destination.
Restore refuses a pre-existing dev project, network, volume or active release.
Never supply a production dump or data you do not own.

## Export and verify

Stage a successfully gated artifact from this project's [promotion
runbook](promotion-and-rollback.md). Use a new owner-only backup directory
under the ignored checkout scratch area, or an explicitly chosen private
local path with no symlink components:

```bash
bundle="$PWD/artifacts/m5-staging-backup"
python3 scripts/backup.py backup --archive "$bundle" --platform linux/arm64 \
  --docker-socket "$P11_SOCKET"
```

The export uses a PostgreSQL read-only repeatable-read transaction and the
same exported MVCC snapshot for both `pg_dump` and the invariant report.
Concurrent writes after the snapshot do not silently enter one of those
records but not the other. The manifest records a bounded time interval for
the observed snapshot, archive byte count and SHA-256, PostgreSQL major,
exact app release, and six table counts and fingerprints. The ledger here
means the processed-event and idempotency records, not a financial ledger.
The other tables are inventory, orders, outbox, and reservations. Queries
verify stock conservation, matching reservations, and order/event references.
The drill enforces conservative data budgets (20,000 rows per table and a
64 MiB archive cap). Redis contents, cluster roles, credentials and WAL are
not part of the backup. The dump is not encrypted by the CLI; keep it in
owner-only local storage, never commit it, and treat even synthetic record
details as private. OpenTofu state encryption is separate.

## Restore into fresh dev

Use the same exact app gate directory used by staging. An operator authorizes
the exact backup bytes by SHA-256, and the CLI verifies an owner-only private
copy before inspecting or provisioning target Docker resources:

```bash
checksum=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["archive_sha256"])' "$bundle/backup.json")
python3 scripts/backup.py restore --archive "$bundle" --approve "$checksum" \
  --gate "$PWD/artifacts/m3-first-run" --platform linux/arm64 --docker-socket "$P11_SOCKET"
curl --noproxy '*' -fsS http://127.0.0.1:18111/ready
```

Restore starts a fresh ToFu-owned named dev volume and separate networks. It
runs `pg_restore` in one transaction without ownership/ACL imports or a
migration/seed rerun, then verifies all six table fingerprints and consistency
checks before starting the exact previously tested app. The original staging
data and processes are not restoration targets. A failure during provisioning
retains a pending journal and fails closed; inspect that dev project before
retrying. Do not clear the journal by deleting a non-disposable volume. Checksums
detect corruption, not authenticity if someone can also replace the manifest.
`pg_restore` trusts the supplied dump's SQL; restore only locally produced
trusted synthetic archives. The matching app gate must still have recent scan evidence. For an older
backup, the exact recorded image archive may need to be rescanned and pass
startup again before it can be used. Rebuilding with the same tag is not a
substitute for the same archive. The CLI does not automate re-certification of
historical artifacts, arbitrary older environments, version upgrades or WAL/PITR.

## Rehearse and measure

From a clean checkout and an empty disposable daemon, run:

```bash
python3 scripts/verify_m5.py --platform linux/arm64 --docker-socket "$P11_SOCKET" \
  --trivy "$HOME/.local/state/p11-tools/trivy" --work "$HOME/.local/state/p11-m5-drill"
```

The rehearsal writes a reserved order and accepts a second WAITING order with
only its own relay and worker temporarily paused, exports the snapshot, restores
those stage workers, then writes a third order to staging. It first proves a one-byte-corrupt copy and a wrong approval
cannot create a dev container/volume. Correct restore must contain the first
order, replay the WAITING outbox event from empty dev Redis exactly once,
omit the later order, support a new dev order, and leave the source writes
and data identities unchanged. Only the drill's disposable
resources are removed by cleanup.

Local targets: **RPO upper bound ≤ 60 seconds; RTO ≤ 120 seconds**. The RPO
window measures the age of the intentionally taken snapshot at the simulated
incident: lower bound from immediately after snapshot export was observed,
upper bound from immediately before it was requested. RTO starts at restore
invocation and ends after the restored service and both data assertions pass;
it includes target provisioning but not an earlier build, scan or backup.
Report measured times, Docker platform, and residual scanner findings. These
are observed properties of one controlled run, not backup scheduling, replication,
cross-site recovery, or a production recovery guarantee.

# M1 · Local infrastructure

## Requirements and plan

Use Python 3.12+, Ansible Core 2.19, OpenTofu 1.10.8, Docker Engine 28+ with the
Compose plugin, and free loopback ports 18111–18113. The target must be an
explicit rootless Linux daemon or a dedicated disposable Linux VM with the
standard private Docker bridge configuration. Do not select a shared daemon,
a socket forwarded to a remote host, or a daemon configured for direct routing.
Image builds fetch pinned upstream images and locked dependencies; runtime
data consists entirely of generated lab fixtures.

| Owner | Owns | Does not own |
|---|---|---|
| OpenTofu | Environment-specific back/edge Docker networks and PostgreSQL volume; encrypted local state | Containers, OS configuration, application secrets |
| Ansible | The gateway config in the environment's owner-only directory | Docker resources, applications, or host packages |
| Compose | Service lifecycle for DB, broker, migration, API, relay, worker and gateway | Ownership of external networks and the PostgreSQL volume |
| Lab CLI | Environment names, guarded socket, private generated credentials and orchestration | Cloud APIs/billing or production deployment |

Each checkout gets its own project-name namespace. Each environment gets a
different local state, backend and edge bridge, database volume, and generated
credentials. The backend network is internal. Only Nginx joins the env's edge
without the backend; the API joins both. Only Nginx has a host publication,
bound to `127.0.0.1`. Edge is a dedicated default NAT bridge, not a guarantee of
no outbound traffic. Docker daemon administrators and host users are outside
this isolation boundary. None of the three variants is production.

```bash
export P11_SOCKET="unix://${XDG_RUNTIME_DIR}/docker.sock"
python3 scripts/lab.py dev configure
python3 scripts/lab.py dev config-check
python3 scripts/lab.py dev up --docker-socket "$P11_SOCKET"
curl --noproxy '*' -fsS http://127.0.0.1:18111/ready
python3 scripts/lab.py dev down --docker-socket "$P11_SOCKET"
```

The legacy `up` and `down` commands are **unmanaged dev only**. They refuse a
dev with active, pending, restored or monitored state. There is no legacy
lifecycle boundary for staging (18112) or prod-sim (18113); use their verified
[deployment workflow](promotion-and-rollback.md). On a dedicated VM, use its
canonical local Unix socket. A successful unmanaged dev `down` stops only its
Compose project and retains all ToFu-owned resources. Do not reuse ports
concurrently from another checkout.

`.lab/<env>` stores generated configuration and encrypted state, ignored by
Git. Local encryption keys and generated fixture/DB credentials are at
`~/.local/state/project11-lab/<checkout-scope>/<env>` outside the checkout.
Directory permissions are 0700 and credential files are 0600. The passphrase
is forwarded only to the OpenTofu subprocess environment, never printed, and
AES-GCM encryption is enforced with no plaintext fallback. Losing it renders
the encrypted state unreadable. Container admins can inspect synthetic
process credentials; do not put production secrets or data here. Never paste
interpolated Compose configuration or container inspection output into logs.

## Verification

Run the contract suite and the live gate on a **fresh separate checkout**:

```bash
python3 -m unittest discover -s tests -v
python3 scripts/verify_m1.py --docker-socket "$P11_SOCKET"
```

The live verifier uses a separate **verification-only** namespace:
`p11-m1-check-*`, ports 18121–18123, and separate state, credentials, networks
and volumes. It cannot deploy or touch managed staging/prod-sim. It starts
three isolated verification projects, checks network
membership, direct network-level isolation using only the verified lab
addresses, Docker port bindings, private metrics, encrypted state envelopes,
OpenTofu no-drift plans, idempotent Ansible and readiness,
sends one synthetic order, then checks isolation and persistence through
Compose stop/recreate. It attempts to remove only its own disposable set
of containers/networks/volumes. It refuses to run from an already-used checkout
and fails rather than skips when Docker isn't available. OpenTofu mocked plan
tests and Compose config validation complement this check but cannot replace
it. This milestone uses a local build; immutable release promotion is M2–M3.

OpenTofu uses the committed provider lock (install is readonly). If the official
registry cannot deliver a package, use only a local mirror of the pinned
`kreuzwerker/docker` release, verify its signed checksums, and pass the canonical
mirror directory as `--provider-mirror`. OpenTofu still checks package hashes
against the lock. Provider executables and mirrors are not committed.

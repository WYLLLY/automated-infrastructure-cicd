# M2 · Build once, verify, scan and load

Run on a disposable container host as in the [M1 runbook](local-lab.md).
Select only a canonical local Unix socket to an isolated Linux Docker Engine
28+ and its corresponding native platform: `linux/amd64` or `linux/arm64`.
No ports or deployment credentials are used by this gate.

```bash
export P11_SOCKET="unix://${XDG_RUNTIME_DIR}/docker.sock"
python3 scripts/install_trivy.py "$HOME/.local/state/p11-tools"
python3 scripts/ci_gate.py --platform linux/amd64 --docker-socket "$P11_SOCKET" \
  --trivy "$HOME/.local/state/p11-tools/trivy" --out "$PWD/artifacts/m2-first-run"
```

The runner validates Compose for all three environments without starting them,
runs the tests, builds the single native-platform application from committed
source, and saves an archive. The M2 release Dockerfile applies the pinned
Debian libzstd1 correction observed in the initial scan without modifying the
vendored application or the M1 development Dockerfile. Availability of that
exact distribution package is required; bump it deliberately with a fresh
scan if the upstream package repository supersedes it. The manifest distinguishes the SHA-256 of archive
bytes, the embedded config SHA-256, the embedded OCI image-manifest SHA-256
when present, and the engine's observed image ID. Docker's storage backend
can expose the config digest or OCI manifest digest as its ImageID. The
containerd-backed Docker 29.5.2 lab reports the latter; after reload this gate
requires the same observed engine identity. These fields are not a remote
registry reference or a signature, nor a cross-version reproducibility claim. A matching
manifest and archive are integrity evidence, not proof of authenticity if
someone can replace both files. Use local trusted artifacts only. Choose a
canonical, operator-owned output path (this checkout’s ignored `artifacts/`
or an explicitly selected private scratch directory). Paths with symlink
components are refused; this is not a security guarantee against a local
user concurrently replacing directories they can write.

The gate checks that the saved archive, its embedded config, image platform and
tag all match before reloading a private verified copy. It validates image
identity again after loading. It removes the gate's tagged build output first
so the reload is exercised, then starts the precise image by immutable ID and
checks HTTP liveness inside a container with no external network, no host port,
and no writable root filesystem. This tests that image's real server startup,
not database/Redis readiness; the separate M1 suite tests the complete path.

The checksum-pinned Trivy executable scans the exact archive for OS and Python
dependency vulnerabilities. It must fetch and positively verify a current
database; missing, stale or incomplete evidence fails the gate. Fixable
HIGH/CRITICAL findings block it. Unfixed HIGH/CRITICAL findings are listed as
residual risk, not ignored or presented as a vulnerability-free verdict. Only
the sanitized summary is retained. The scan does not run exploit code, inspect
unrelated files, or export secret values. Installation and database refresh
require ordinary download access, not a hosted account or deployment.

`.github/workflows/quality.yml` is an inert CI specification until publication
is authorized; it invokes this same gate without deployment rights or access to
the lab. No hosted run, cloud deployment, signing, or public artifact is
claimed. M3 will handle verified promotion and rollback as a separate milestone.

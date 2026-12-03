# Acceptance and cost boundaries

## Operating envelope

- Use local Linux and an explicitly selected local Docker socket; no remote
  daemon, public bind, hosted database, cloud provisioning or payment account.
- Infrastructure is disposable and environment-scoped. No host paths outside
  the dedicated lab directory may be configured by automation.
- The budget is **€0 incremental spend**, not a claim that hardware, electricity
  or internet are free. Public image and binary downloads can use normal network
  quotas. Hosted CI may later be described as optional, but no paid quota,
  remote action or publication is authorized by this milestone.
- Build from pinned sources and locks; record tool versions, reduced or missing
  evidence, and exact candidate Git trees. No runtime credential in Git, logs,
  Terraform output, or release artifacts.
- Advance a milestone only after behavioral RED, green checks, independent
  review of the exact candidate and verification on local main. Infrastructure
  unavailable is reported explicitly, never counted as a pass or as test RED.

| Milestone | Acceptance |
|---|---|
| M0 | Exact source provenance; ownership and cost boundaries; local Git only. |
| M1 | OpenTofu owns encrypted per-environment state and external networks/volumes; Ansible idempotently configures managed files; Compose starts only those containers; only loopback Nginx ports are published; dev, staging and prod-sim cannot share state or reach one another. Verify live when a suitable Docker runtime is available. |
| M2 | Build once; verify a digest and immutable archive; repeat clean-checkout CI locally without access to lab services. |
| M3 | Deploy one verified release to an explicit environment, validate readiness, and demonstrably roll back a failed candidate. |
| M4 | Private metrics and dashboards with observable health and an explicit alert drill. |
| M5 | Recover a backup into an isolated environment, verify business/data integrity, run final regression and independently review exact local main. Deliver a French walkthrough. |

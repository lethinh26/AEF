# Durable local candidate custody

The trusted scheduler service-worker can seal a first local execution using
`WorkspaceCustody`. The service checks the claimed resource lease, current
authority and provider grant, mission/plan/warrant pins and asset classification.
It freezes the actual canonical Git snapshots, checks permitted changed paths
and matches successful tool permits and provider traces to settled budget
reservations. Modified candidates must have a matching patch permit.
Unresolved reservations, unknown effects, mismatched trace identity and
unaccounted operations deny publication.

The two bounded archives are written to tenant/mission/run-scoped S3 keys
under upload reservations shared with the orphan collector. Publication
requires a fresh authority check, unchanged revision and usage ledger, and
an exact S3 read-back comparison. Artifact metadata, immutable checkpoint
and the EXECUTING -> VERIFYING transition commit together. The workspace
is closed before upload; an interrupted upload must not be retried as a
new execution. Unreferenced objects remain subject to orphan cleanup.

Reloading requires current scheduler identity and resource lease, exact
checkpoint and artifact pins, tenant-scoped metadata, bounded reads, hash
and canonical archive validation and current path constraints. It is
not a general artifact download API.

Local acceptance: the Git/PostgreSQL/S3/Docker integration verifies unresolved
budget denial, durable checkpoint publication, fresh service reload,
cross-tenant denial, tampered-object denial and protected CLI verification
on the reloaded bytes; the source repository remains unchanged. Both
workspace integration variants passed (2026-11-27).

Limits: the test uses fixture gates before EXECUTING, and the protected
verifier result is not yet a persisted READY_TO_DELIVER transition. This
is final candidate custody, not arbitrary-step checkpointing or crash
resume. It supports one local execution with successful reconciled effects
only. Authority locks are held across bounded read-back I/O, so storage
latency and cleanup recovery need operational evaluation. Independent
process supervision, physical stop confirmation, deployment-grade storage
immutability/access controls and external delivery reconciliation remain open.

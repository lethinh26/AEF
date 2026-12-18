# Installed local mission worker

The existing ingestion worker remains unchanged by default. A separate,
explicit local runtime installation can run `python -m aeo_worker
--mission-runtime`. Set `AEO_MISSION_WORKER_MANIFEST_NAME` to the flat name
of an operator-owned read-only document mounted in `/run/secrets`. Missing,
invalid or unsafe installation data prevents startup. Do not enable this
mode in the ordinary observer container or mount a production Docker socket
into an untrusted agent environment.

## Protected configuration

`aeo_worker.mission_runtime.MissionWorkerManifest` is the exact schema.
The manifest binds one tenant and repository asset, separate coordinator,
tool runner (`tool_runner_id`), verifier and protected runner service
identities, one provider ID and an explicit
allowlist of profile digests. The coordinator must be provisioned in the
tenant's current `SchedulerConfig.scheduler_workers`. Provider secret
references are loaded through the existing protected provider manifest;
profile digests must also be present in that manifest. No credential value
is read at composition time. Only the scoped broker resolves a matching
tenant reference during an authorized request.

Operator-installed absolute Git/Docker executable paths, a dedicated
read-only Git object mirror, local daemon, immutable image ID, fixed CLI
entrypoint and case timeout specify the execution profile. The repository
must never be the writable user checkout. The protected oracle mounts
carry the exact approved registrations, current owner authority and raw
test cases matching their registered digests. The loader rejects different
tenant/asset identities, duplicate identities, shared secret/oracle mounts,
wrong runner profiles and changed case inventories. The test code and
expected results are not sent to the model. Each installation has bounded
scope: 1-4 required test criteria, R0/R1, PUBLIC/INTERNAL, single task.

The manifest requires `sandbox_journal_root`: an existing absolute,
private persistent local directory owned by the installed host service,
not the Git mirror, credentials/oracle mount or their parent. On Windows
the operator must provision equivalent private ACLs. No temporary or
unbound execution fallback is used. The optional bounded `public_cases`
list (each with `command_ref` and `case` containing `case_id`, `stdin`,
`stdout`) registers public smoke cases; command references cannot alias
the independent oracle registrations. Without these entries the public
test tool is not exposed. Public execution remains subject to its exact
tool authorization and budget.

`auto_schedule` is false by default: this worker only consumes existing
allocations for its installed asset. When explicitly enabled, the scheduler
configuration must have exactly one mission slot. Automated admission
narrows eligible candidates using the installed asset, durable provider
grant and probe, owner-approved oracle pins and preparation/verification
window. Unsupported candidates remain visible in the immutable decision
snapshot as `config_unavailable`. The ordinary operator scheduler and
readiness check cannot grant a new tool action. The starter must still
claim the real lease and preparation budget and recheck all live pins.

An optional distinct outcome-observer identity enables the scoped baseline
and pending-outcome sweep. Unsupported or unavailable baselines still prevent
starting a mission that requires outcome measurement. After sandbox attestation,
a separate task checks one page of pending outcomes even while a mission runs.
It waits `schedule_seconds` between pages. If a sweep raises, the worker logs
`mission_outcome_sweep_failed` with the exception type and retries the same
cursor on the next pass without interrupting dispatch. Stopping the worker
cancels the task. This is not a separate process or a deployment receipt.

## Runtime and failure semantics

The deterministic run UUID derives from the lease ID and fence. The worker
executes the real native Chat Completions loop via typed tools, durable
authority, one-use permits and Budget Ledger. A separate heartbeat checks
ownership while the model, artifact custody and independent runner work.
The model's completion text is ignored as an artifact or acceptance claim.
Actual Git bytes, settled effects, protected verification and immutable S3
reports are required for the READY_TO_DELIVER transition.
Each actual Docker invocation uses a role-specific custody scope pinned
to the allocated run, tenant, mission, lease and fence. Preparation uses
the coordinator, public smoke tests use the tool runner, and protected
verification uses the independent runner. All use the exact phase and
existing action-specific liveness/budget check before create and start;
the journal records durable intent and exact observed container identity,
exit and removal. See `packages/platform-core/SANDBOX_CUSTODY_INTEGRATION.md`.
This does not certify the worker stopped or release the resource lease.

Failed requests are not blindly retried. A 429 records a BLOCKED mission,
the observed ledger receipt and a review-not-before time ten minutes later;
the worker does not automatically resume or repeat the provider operation.
Lost authority cancels the in-process task and requests reconciliation.
An allocation that fails before claim is fenced if still unclaimed, not if
another worker already owns it. No stop/release/compensation proof is
fabricated. The periodic sweep fences expired ownership. Successful local
execution returns READY_TO_DELIVER, stops the execution heartbeat and
leaves the resource occupied until trusted delivery/reconciliation. This
worker does not publish a branch, create a PR, merge, or deploy.

## Evidence and remaining requirements

Actual disposable PostgreSQL, Git, S3 and Docker integration with controlled
provider protocol: 4 executor scenarios (candidate, 429, mid-request
revocation, missing outcome baseline) plus 23 scheduler tests passed in
one 27-test run. A previous 11-test combined executor/provider/workspace
regression passed before adding automatic admission. The earlier budget
denial was a fixture configuration mismatch (grant allowed six requests,
account cap ten); the test grant was aligned to the existing quota without
relaxing any policy. Seven synthetic installation unit tests passed.

The production HTTPS transport and mounted credential resolver are installed
by the real CLI composition but have not been exercised against live provider
credentials. The tests do not certify physical process termination, container
janitor recovery, distributed workers, process-loss checkpoint resume,
production Docker isolation, actual outcome causality or delivery. A
single service process hosts the logical independent runner in this slice;
deployment-grade independent authentication and isolation remain open.

The subsequent custody wiring extends the existing opt-in executor test
to cover an actual public test permit and separate prep/tool/protected
runner journal chains. With the existing authorized disposable
Git/PostgreSQL/S3/Docker fixture configured, all 34 custody, executor,
workspace, local verified delivery and installation tests passed with no
skips after correcting the Docker inspect Go-template expression. The
worker-loss recovery cases still use controlled daemon state and do not
establish production process termination or arbitrary-step resume.

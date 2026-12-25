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

Set `"native_driver_process": true` in the protected worker manifest and
restart the mission worker to opt in (strict boolean, default `false`).
The installed Python interpreter must be able to launch the packaged
`native_driver_child.py`. This isolated dialogue child is not a sandbox:
the parent retains credentials, provider calls, permits and workspace access.
Each proposed action must match the committed cursor and parent reconstruction.
Only an observed child exit at a confirmed boundary permits one replacement
per supervisor, after checking live lease, receipts, workspace and permit history.
Timeout, corruption, drift or another exit stops execution without fallback.
On startup the same installation also checks for one active mission. Keep the
original private journal directory on local storage across restarts. The
worker must obtain the OS lock on its existing supervisor marker, match the
original lease, plan, oracle registrations and provider, and validate the
checkpoint against the receipts. An interrupted provider call or tool action
with uncertain results requires reconciliation. Never remove an active lock
file to force a restart. Recovery applies to EXECUTING missions without
outcome measurement or draft delivery. It cannot take over an expired lease.
Look for `mission_recovered` or `mission_recovery_unavailable` in worker logs.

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
fabricated. The periodic sweep fences expired ownership. By default, successful local
execution returns READY_TO_DELIVER, stops the execution heartbeat and
leaves the resource occupied until trusted delivery/reconciliation.

## Optional GitHub draft PR

Only enable this on a dedicated worker. By default, a separate publisher
creates the branch. The optional worker publisher is described below.
Add this field to the protected installation manifest (example values only):

```json
{
  "github_draft": {
    "repository": "example/project",
    "repository_id": 123456,
    "token_mount": "project-draft-token"
  }
}
```

1. Provision the same active repository asset for the installation tenant:
   `canonical_ref=https://github.com/example/project`, metadata `provider=github`,
   `external_id=example/project`, integer `github_repository_id=123456`. Run a
   repository sync first: the observer records the numeric ID only for an exact
   canonical match. Independently pin this ID in the manifest. Missing or
   inconsistent identity prevents admission before provider work.
   Do not set `local_pr_fixture` or use a `fixture/` slug.
2. Mount a separate read-only token file under `/run/secrets`. Limit it to
   this repository, metadata/contents read and pull requests write. Never use
   observer, provider or Git credentials. The worker reads it only after a
   permit is issued. This token must not grant branch push, merge or deploy.
3. Use a pull-request mission without outcome measurement, a SHA-1 base and
   `aeo/<mission UUID>` as its dedicated branch. Require human approval for
   `CREATE_PR` in asset policy and allow it in the warrant. Set scheduler
   `lease_seconds` to at least 40 and longer than the verification estimate.
   The review deadline leaves 30 seconds for delivery before the earliest
   mission, lease hard or warrant deadline. Heartbeats
   renew the lease, not the mission or warrant deadline.
4. At WAITING_APPROVAL, inspect `GET /v1/approvals/{decision_id}/review`.
   In the default draft mode, have a separately authorized publisher create and protect
   that branch at the exact `candidate_head`. It must use the sealed baseline
   and candidate with `aeo_platform.local_git_delivery.derive_head`, tenant,
   mission, plan version and verification digest. `CanonicalHead.objects`
   contains the canonical Git objects. Recommitting a patch normally produces
   a different ID. Use the offline handoff below. Do not pre-create the
   branch when using the optional worker publisher.
5. Each reviewer checks paths, diff, base, head and test results and submits
   their own binding and review digests via the approval API. The worker waits
   up to five minutes, subject to earlier deadlines. Missing quorum, rejection
   or revoked authority prevents the write.

After authorization, the worker checks repository identity, both refs and
prior PRs, then attempts at most one draft creation. It accepts only one
independently observed open draft with matching marker, repository and commits.
Only that evidence permits settlement and COMPLETED_WITHOUT_OUTCOME. A lost
response triggers read-only reconciliation, never another POST. For unresolved
intents follow `packages/platform-core/PR_DELIVERY_INTEGRATION.md`. Do not
release capacity without independent shutdown evidence. To disable, stop new
allocations, reconcile in-flight work, remove `github_draft` and its credential,
then restart. This does not undo an existing PR or branch.

### Optional worker publisher (off by default)

Use this **instead of** the offline handoff, not in addition to it.

1. Restrict the GitHub publisher identity to the pinned repository with
   contents write. Enforce branch protections that prevent writes to other
   branches, updates/deletion of mission refs and bypasses. Review workflows
   and secret exposure: a push can trigger Actions before the PR exists.
2. Mount a distinct token file and add `"publisher_token_mount": "project-push-token"`
   inside `github_draft`. Keep the PR, observer, provider and publisher
   credentials separate. Do not pass tokens in URLs, model inputs or Git config files.
3. Grant the execution principal both `publish_branch` and `create_pr` on
   this asset. Include **both** `git.publish_branch_and_create_pr` and
   `git.create_pr` in organization and asset scopes, asset `approval_actions`,
   branch-only mission `permissions.requested_actions` and warrant. A legacy
   PR approval or sandbox `branch_write` is not enough. Use a dedicated
   installation: missing grants block admission rather than falling back.
4. At WAITING_APPROVAL verify repository name and numeric ID, base, candidate
   commit, diff, tests and branch. Approval covers one create-only push and
   one draft PR, never a merge. The worker stages the sealed Git objects in
   a disposable bare repo, not in the operating mirror or a user's checkout.

The worker reads the push credential only after claiming the permit. It checks
repository identity, base, branch absence and PR history, then records
`delivery.github_branch.started` before push. Git requires an absent destination ref.
Only a new-ref result plus GitHub readback permits a draft. Creation and PR
submission are not atomic. If the response is lost, the base moves, or the
PR fails, retain the hold. Inspect the remote refs and PRs read-only and
compare `delivery.github_branch.observed` and the PR audit to the reviewed
pins. Never retry a push, delete a branch or infer no effect from a timeout.
To roll back, pause allocations, reconcile outstanding operations, revoke
the publisher grant and token, remove `publisher_token_mount`, and restart.

### Offline handoff to an authorized publisher

Use an isolated SHA-1 Git clone containing the base, not the worker mirror.
An operator with separate artifact read permissions needs the two sealed
checkpoint `.tar` files and the authenticated review JSON. Match the run,
tenant, mission and plan to the pending decision. The files are stored under
`mission-workspaces/<tenant>/<mission>/<run>/<artifact-id>/<digest-hex>.tar`.
In a trusted Python environment with `aeo_platform` installed, the following
creates **unreferenced objects only** in that clone. Supply `tenant_id` and
`mission_id` as UUIDs and `plan_version` as the approved integer.

```python
import json
import subprocess
from pathlib import Path
from aeo_platform.git_workspace import GitSnapshot
from aeo_platform.local_git_delivery import derive_head

review = json.loads(Path("review.json").read_bytes())
baseline = GitSnapshot.parse(Path("baseline.tar").read_bytes())
candidate = GitSnapshot.parse(Path("candidate.tar").read_bytes())
head = derive_head(baseline, candidate, tenant_id=tenant_id, mission_id=mission_id,
                   plan_version=plan_version, verification_digest=review["verification_digest"])
if (head.oid, head.base, baseline.digest, candidate.digest) != (
    review["candidate_head"], review["base_commit"], review["baseline_digest"], review["artifact_digest"]
):
    raise ValueError("Review does not match the sealed objects")
for expected, raw in head.objects:
    header, body = raw.split(b"\0", 1)
    kind = header.split()[0].decode("ascii")
    actual = subprocess.check_output(["git", "hash-object", "-w", "-t", kind, "--stdin"], input=body)
    if actual.decode("ascii").strip() != expected:
        raise ValueError("Unexpected Git object ID")
```

Use a separate authorized, create-only publication process. If the branch
already exists at a different SHA or the base has moved, do not approve or
force-update. Never mount offline publisher credentials in the worker. A rejected,
expired or blocked delivery can leave the single slot occupied: escalate for
independent stop and ledger reconciliation, not a second dispatch. Automatic
failure settlement and release are not provided by this worker.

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
janitor recovery, distributed workers, recovery after lease expiry,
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

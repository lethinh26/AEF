# Git snapshot workspace and independent Docker CLI verification

Bounded implementation of M-05/M-06/M-07 and acceptance S01/V01. This is
an isolated text-only repository/CLI vertical slice, not a general repository
worktree, arbitrary build runner, production isolation attestation, or PR
delivery service.

## Worker composition

For the first bounded single-task execution, use
`LocalMissionStarter.start(coordinator, binding)` on the allocated scheduler
lease. It checks the current owner-approved protected registry against the
live goal owner, pins required test registrations, claims the lease once,
and claims an actual preparation budget hold before PLANNING. It reads only
the exact local Git commit and runs a fixed benign Docker probe (not repository
code). It checks the lease, budget, authority, provider and plan again before
EXECUTING. Preparation is settled and attributed in the same durable transition
transaction. Missing oracles deny before execution; a failure after preparation
has started requests lease reconciliation and retains unresolved usage.
The preparation trace pins the baseline digest and required test registration
digests for later independent verification. No model-supplied gate facts or
credentials enter preparation. The starter is a trusted service composition,
not a public API, general DAG planner, or worker-supervision loop.

1. The operator provisions a dedicated local Git object mirror for each
   tenant/asset. Create `LocalRepositoryRegistry((LocalRepository(tenant_id,
   asset_id, GitSnapshotLoader(git_executable, object_repository)), ...))`.
   The path is an explicit trusted Git object directory, not a model argument.
   Do not register a host filesystem root or a mirror writable by an agent.
2. Call `await registry.open_workspace(authority, binding)` with the
   authenticated scheduler's binding and the live PostgreSQL runtime authority.
   The exact active warrant supplies the immutable base SHA, not a Git ref.
   Read the commit/tree/blob objects through the operator-installed Git binary;
   validate object hashes, bounds, canonical paths and regular text entries.
   A fresh authority check follows snapshot loading. No checkout, branch
   creation, worktree read, remote fetch, Git filter, hook or repository write.
   The loader rejects alternates, symlinks, gitlinks, executable-mode files,
   non-UTF-8/binary/oversized files, secret-like paths/content and path aliases.
   Use complete local, trusted mirrors without partial-clone dependencies;
   Git protocol access and lazy fetching are disabled.
3. Compose `workspace_tools(workspace, public_tests=...)` with the existing
   `RuntimeToolRegistry` and `create_native_runtime(..., registered_tools=...)`.
   A workspace instance is exclusive to one authenticated run binding; do not
   reuse it across missions, tenants, plan/warrant/policy versions or epochs.
   Supply its initial `base_commit` and `workspace.digest` in the trusted
   runtime context. Only registered tool calls may modify the overlay.
4. Use the trusted `workspace.freeze()` handoff to obtain the immutable baseline
   and candidate archive bytes. Recheck current authority, ACL protected paths,
   changed-file cap and candidate digest before durable artifact storage and
   mission checkpoint/verification transition. No external delivery is made.
   `workspace.close()` denies further use. This process-local ephemeral lease
   must be backed by the scheduler's exclusive durable asset/mission lease in
   production; it cannot provide cross-process lease fencing or restart recovery.

## Typed tools

All tool arguments are closed frozen contracts, carry the pinned base commit
and expected current workspace digest, and reject stale state. All targets bind
actual canonical paths and artifact digest. The existing gateway resolves
fresh mission authority, commits a decision/one-use permit plus budget hold,
atomically claims it, then invokes the adapter and settles the real held
reservation. The adapter checks the request/permit digest, tenant, mission,
principal, epoch, local lock, permit reuse and current execution fence. Invalid
arguments/paths are denied without side effects and produce gateway metadata
traces; explicit alert delivery is not implemented.

| Tool | Behavior |
| --- | --- |
| list_files | Exact optional canonical prefix, bounded file inventory and content hashes |
| read_file | Exact regular text path, bounded line range and file digest |
| search_code | Literal case-sensitive query in canonical prefix; bounded matches |
| apply_patch | One file create/replace/delete with exact file preimage digest (null means absent) and current workspace digest |
| git_diff | Bounded unified text diff against immutable Git baseline, including empty-file add/delete metadata |
| run_tests | Optional operator-registered public CLI smoke test; exact candidate and command ref only |

The patch contract is deliberately structured whole-file editing, not a parser
for arbitrary unified patches. Each mutation constructs a new immutable
canonical snapshot and checks cumulative changed paths, requested path,
protected paths (case insensitive), file/directory aliases and maximum changed
files. There is no path translation to a writable host directory. The diff
is derived from actual Git baseline and candidate bytes using a bounded text
diff, not shell invocation of git diff. Baseline, candidate and oracle digests
are real SHA-256 values, not model assertions. No raw patch/file/test content is
stored by the existing runtime audit ledger.

The data-only tools work in memory: at most 256 regular files, 64 KiB per file,
1 MiB total text, 2 MiB canonical USTAR, 4,096 lines per file, 8,192 characters
per line, 16 path segments and 12,000-byte tool output. Filenames are a strict
portable ASCII subset. Snapshot serialization includes the base SHA and sorted
regular files, fixed metadata and zero timestamps. Parsing never extracts an
untrusted archive and rejects bytes that do not exactly reserialize, including
links, aliases, extra members and trailing data. Secret/PII pattern scanning
supplements trusted classification; it is not universal DLP.

## Actual Docker tests, independent owner oracle

`DockerCLIExecutor.create(docker_executable, daemon, image_id=...,
entrypoint="main.sh")` installs a fixed script-entrypoint profile. Use only
an operator-approved local immutable Alpine/BusyBox-compatible image with no
ambient secrets or implicit volumes; no image pull. A public smoke case is a
separate trusted `PublicTest` pinned to the tenant, asset and authority epoch.
The public test is never acceptance evidence and has no access to hidden
oracles. It uses real Docker execution with polling of the claimed permit fence
and the existing sandbox's timeout/cleanup. The budget quote covers one
bounded attempt (60 seconds for Docker, 2 seconds for in-memory calls).

For the independent verifier worker, install `DockerProtectedRunner` with
the exact current mission/principal/tenant/asset/version/epoch scope, pinned
baseline digest and base commit, independently resolved protected paths and
changed-file cap. Owner approves a `CLIOracle` of 1-8 exact stdin/stdout
assertions via existing `approve_test`; registration pins the complete case
inventory, oracle digest, independent runner/verifier IDs and runner version
(`DockerCLIExecutor.version`, a hash of the immutable image/profile).

Run the existing synchronous `IndependentVerifier.verify(...)` in a dedicated
verifier worker, outside an asyncio event loop. This runner revalidates both
actual archives and cumulative diff against the independent scope. Each case
starts a fresh non-root, capability-dropped, networkless Docker container with
read-only root, tmpfs workspace, no host bind mounts and bounded resources.
The trusted bootstrap checks UID/GID, capabilities, no-new-privileges and
loopback-only networking, verifies the actual candidate archive digest inside
the container, extracts only the host-canonical regular-file archive and runs
the fixed CLI entrypoint. Only candidate bytes and stdin are sent. Expected
outputs, case IDs and test oracle never enter the container. The trusted host
compares actual stdout/exit status, generates the structured report itself,
and the existing verifier independently reconciles case inventory/counts,
receipt identities/versions, timing, report digest and artifact digests.
Repository tests cannot replace or delete the held-out oracle. Candidate
generated files (including links or attempted protected-file edits) are
discarded with the container; no generated workspace files are imported.

`LocalMissionVerifier.verify(coordinator, binding)` integrates this runner
with the durable VERIFYING checkpoint. It checks the live lease, independent
identity, owner and exact preparation pins, reloads both archives from object
storage, reconciles execution usage against the VERIFYING event, and commits
a separate bounded verification budget reservation. The async runner checks
the live fence during each Docker case. It replays the immutable baseline
and tests the candidate against the same protected cases; the baseline replay
is retrospective, not a prospective measurement before editing. Exact raw
structured reports and their evidence records are stored in object storage,
read back and hashed, and appended to the durable checkpoint. Only a valid
positive-count candidate pass with a valid baseline and settled budget can
enter READY_TO_DELIVER. A failed candidate retains evidence without becoming
verified; unknown effects require reconciliation rather than automatic retry.

L1 functional evidence applies only to the exact CLI contract and tested
artifact. It is not L2 security/operational or L3 outcome evidence, and
READY_TO_DELIVER does not itself authorize delivery. The verifier's protected
registry is in-process owner-controlled custody in this slice; independently
authenticated deployed workers, durable oracle administration, cross-process
supervision and recovery, and physical stop observation remain integration
requirements. The Docker sandbox is not a hardened kernel boundary
against hostile multi-tenant code; production must assess image/daemon/kernel
security and stronger isolation, including no ambient secrets and TTL janitor.
No automatic repair loop, arbitrary commands, package installation, network,
live repository connector or PR creation is introduced.

## Local verification

All tests use synthetic fixture repositories. Git fixture commits are created
only under pytest's temporary directory, not the project repository.

```
python -m pytest -q packages/platform-core/tests/test_git_workspace.py packages/platform-core/tests/test_docker_case_verifier.py packages/platform-core/tests/test_workspace_integration.py
```

Docker tests require explicit `AEO_TEST_DOCKER_EXE`,
`AEO_TEST_DOCKER_DAEMON`, `AEO_TEST_SANDBOX_IMAGE` (full existing image ID).
The composed integration test also requires the existing opt-in disposable
migrated PostgreSQL fixture via `AEO_TEST_DATABASE_URL`. Tests cover actual
Git object reads, dirty worktree exclusion, unsafe paths/modes, immutable
preimage and candidate digests, protected changes, actual gateway calls,
real Docker baseline failure, deleted-test failure, repaired-artifact pass,
forged self-report failure, artifact swap/protected-change rejection and
container-generated-file isolation. The combined integration fixture uses
actual durable authorization/permit/budget services with synthetic registered
provider grant and no provider call. No production credentials are used.

The durable integration variant also exercises the real RESERVING -> PLANNING
-> EXECUTING gates, missing-oracle denial, single-use admission, preparation
budget settlement, checkpoint and S3 reload. A missing pinned Docker image
leaves the mission PLANNING, with its started hold retained and resource lease
requiring reconciliation; no execution permit is issued. All three variants
passed against fresh migrations 0001-0015. The expanded four-variant
integration also executes the independent verification gate, persists the
actual S3 report, and rejects a candidate engineered to pass the public smoke
case but fail held-out cases. On the disposable database migrated through
0016, the combined workspace, Docker, independent verifier and report suite
passed 81 tests (395 SQLAlchemy deprecation warnings). This does not prove
physical stop observation or automated resume of an interrupted preparation.

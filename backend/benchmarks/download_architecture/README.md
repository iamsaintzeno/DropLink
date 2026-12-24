# DropLink download architecture benchmark

> **V1 direction, 2026-12-16.** Candidate A is preferred, pending hosted
> acceptance. B remains a reference. C is shelved for V1.
> See the [V1 selection record](V1_SELECTION.md) for the remaining acceptance
> gates. The detailed hosted runbook lives in the private project notes.

This package is isolated from `app.main`; it adds no production download route,
does not start the cleanup worker, and does not change the direct-upload flow.
The local benchmark remains generated/mock-only. Hosted adapters and tests are
separate and require explicit configuration and opt-in.

## Candidates and local mode

- **A — direct signed download:** the benchmark authorization route signs one
  private Storage object and redirects. The browser/client downloads directly.
- **B — streaming gateway:** the route signs the same object and streams it
  from Storage in bounded 64 KiB chunks. It does not buffer the whole object.

Both use the same authorization rule: an active public-code claim, active
transfer, unexpired access, and ownership of the requested item by that
transfer. The local app uses in-memory state and a mocked HTTPX response; it
does not contact PostgreSQL, Supabase, or Render.

Run local checks from `backend/`:

```powershell
.\.venv\Scripts\python.exe -m pytest benchmarks\download_architecture\tests -ra -vv
.\.venv\Scripts\python.exe -m ruff check benchmarks\download_architecture
.\.venv\Scripts\python.exe -m ruff format --check benchmarks\download_architecture
```

The optional loopback workload is generated-data only:

```powershell
# Terminal 1
.\.venv\Scripts\python.exe -m uvicorn benchmarks.download_architecture.app:app --host 127.0.0.1 --port 8010 --no-access-log

# Terminal 2
.\.venv\Scripts\python.exe -m benchmarks.download_architecture.load_client --candidate a --concurrency 1
.\.venv\Scripts\python.exe -m benchmarks.download_architecture.load_client --candidate b --concurrency 1
```

Local timing, memory, CPU, and backpressure results describe Python and
loopback behavior only; they do not predict provider/CDN/Render throughput.
Candidate A's signed URL is a bearer capability: transfer expiry prevents a
new authorized redirect but does not revoke an already-issued URL. Supabase
does not offer per-URL revocation. Object deletion may invalidate access after
propagation, but the benchmark does not claim immediate revocation.

## Hosted authorization adapter

The shared read-only query uses the schema actually present in migrations
0001–0003. It reads `public_code_claims.code`, `claim_state`, and `transfer_id`;
`transfers.id`, `status`, and `expires_at`; and `transfer_items.id`,
`transfer_id`, `storage_key`, `original_filename`, `content_type`, and
`size_bytes`. Migration 0002 changes only the item-total trigger function and
migration 0003 changes only cleanup-job fields. The query materializes one
`clock_timestamp()` value and uses that same timestamp for expiry rejection and
remaining-TTL calculation.

The benchmark PostgreSQL role must have `CONNECT`, `USAGE` on schema `droplink`,
and `SELECT` on those three tables only. It must have no elevated role flags,
database or schema `CREATE`, or table `INSERT`, `UPDATE`, `DELETE`, or
`TRUNCATE` privileges. Each authorization query uses a read-only transaction.
Candidate A and B call this same adapter and receive only download metadata.
Signed download lifetime is `min(300 seconds, floor(remaining TTL) - 30
seconds)`.

The signing-only Storage adapter creates signed download URLs and verifies the
bucket metadata reports `public=false`. It has no object deletion operation.
Candidate B uses a separate HTTPX client without benchmark credentials and
closes its upstream response on normal completion, cancellation, disconnect,
timeout/error, and response-construction failure.

## Hosted configuration contract

No production fallback is permitted. Hosted configuration is required and
startup fails closed if it is absent or mismatched. Configure these only after
separate owner approval and dashboard confirmation:

- Service: `DROPLINK_BENCHMARK_ENABLED`, `DROPLINK_BENCHMARK_AUTH_TOKEN`
- Supabase: `DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF`,
  `DROPLINK_BENCHMARK_SUPABASE_URL`,
  `DROPLINK_BENCHMARK_SERVICE_ROLE_KEY`, `DROPLINK_BENCHMARK_BUCKET`
- Database: `DROPLINK_BENCHMARK_DATABASE_URL`,
  `DROPLINK_BENCHMARK_DATABASE_HOST`, `DROPLINK_BENCHMARK_DATABASE_PORT`,
  `DROPLINK_BENCHMARK_DATABASE_NAME`, `DROPLINK_BENCHMARK_DATABASE_USER`,
  `DROPLINK_BENCHMARK_DATABASE_ROLE`
- Main fixture: `DROPLINK_BENCHMARK_FIXTURE_CODE`,
  `DROPLINK_BENCHMARK_FIXTURE_TRANSFER_ID`,
  `DROPLINK_BENCHMARK_FIXTURE_FILE_ID`,
  `DROPLINK_BENCHMARK_FIXTURE_OBJECT_KEY`,
  `DROPLINK_BENCHMARK_FIXTURE_SIZE_BYTES`,
  `DROPLINK_BENCHMARK_FIXTURE_SHA256`
- Candidate A expiry fixture: `DROPLINK_BENCHMARK_EXPIRY_A_CODE`,
  `DROPLINK_BENCHMARK_EXPIRY_A_TRANSFER_ID`,
  `DROPLINK_BENCHMARK_EXPIRY_A_FILE_ID`,
  `DROPLINK_BENCHMARK_EXPIRY_A_OBJECT_KEY`,
  `DROPLINK_BENCHMARK_EXPIRY_A_EXPIRES_AT`,
  `DROPLINK_BENCHMARK_EXPIRY_A_SHA256`
- Candidate B expiry fixture: corresponding `DROPLINK_BENCHMARK_EXPIRY_B_*`
  fields (`CODE`, `TRANSFER_ID`, `FILE_ID`, `OBJECT_KEY`, `EXPIRES_AT`, `SHA256`)
- Hosted client/test only: `DROPLINK_RUN_HOSTED_BENCHMARK`,
  `DROPLINK_RUN_HOSTED_BENCHMARK_TESTS`,
  `DROPLINK_BENCHMARK_EXPECTED_TARGET_URL`,
  `DROPLINK_BENCHMARK_TEST_TARGET_URL`,
  `DROPLINK_BENCHMARK_CONFIRM_TARGET`, `DROPLINK_BENCHMARK_EXPIRY_RUN_ID`

Database identity checks distinguish the pooler login (`DATABASE_USER`, for
example `benchmark_reader.<expected-project-ref>`) from the PostgreSQL role
(`DATABASE_ROLE`, for example `benchmark_reader`). Both use the benchmark
variable prefix above. The login must equal the role plus the exact project
suffix. Startup compares SQL `current_user` and `session_user` with the role,
not with the pooler routing login; it also checks database name and server port.
Actual pooler role mapping still requires later hosted verification.

The URI must match the exact configured hostname, port 5432, database and login,
include a password, and contain only one query parameter: `sslmode=verify-full`.
Duplicate, encoded override, multi-host, service, hostaddr and custom options
are rejected. libpq's parsed parameters are checked before connecting; effective
connection parameters are checked before any authorization SQL. No DNS peer-IP
match is required. Ambient `PG*` environment settings are rejected by name,
without reading or logging their values. Do not provide them to this service.
The trusted connection options enforce default read-only transactions and a
10-second statement timeout; authorization also explicitly sets its transaction
read-only. The usual libpq trusted-root certificate setup is still required for
`verify-full` and must be confirmed during the separately approved hosted setup.

Startup rejects elevated role flags, role memberships, schema/database creation,
user-table write/reference/trigger permissions, sequence permissions, and SELECT
on user tables outside the three authorization tables. System catalogs remain
readable as PostgreSQL normally permits. These are mocked local checks until
the dedicated role's real effective grants are verified. Supabase URL and
service-role JWT project claims must match the expected development project,
and startup confirms the fixed `droplink-benchmark` bucket is private. Settings
representations omit authentication tokens, service keys and database URLs;
all three fixture checksums require 64 hexadecimal characters. No secret values
should appear in logs, responses or client output.

The bucket must be private and in the isolated development project. Fixtures
must be three distinct benchmark-only transfers with random public codes,
transfer IDs, file IDs, and exact generated-format object keys. Each object is
exactly 50,000,000 bytes. Never use a real student transfer, code, or file.

## Render service

Use a dedicated Render Web Service; do not assume the existing API service
configuration applies:

- Root directory: `backend`
- Build: `python -m pip install .`
- Start: `uvicorn benchmarks.download_architecture.hosted_app:app --host 0.0.0.0 --port $PORT --workers 1 --no-access-log`
- Python: 3.11 or newer
- Instances/workers: exactly one instance and one worker for the first run

The repository's package discovery installs `app*`; the benchmark package is
loaded from Render's checked-out source tree at the service root. This design
does not modify packaging or deployment configuration. Confirm source checkout,
Python version, and runtime configuration in the dashboard before deployment.

Every exposed route, including health, budget, expiry, and metrics, requires
benchmark authentication. OpenAPI/docs are disabled. Access logs must remain
off so redirect locations cannot enter logs. Process-local counters are only
defense in depth, not a global quota. Prevent simultaneous runs operationally;
the local client lock only prevents overlap on the same machine.

## Hosted load protocol and budget

`hosted_load_client` is opt-in. It requires
`DROPLINK_RUN_HOSTED_BENCHMARK=1`, a configured exact expected HTTPS target, and
an explicit confirmation string matching that target. It also requires
`--run-id` (a UUID); use the same ID for the sequential A and B invocations.
The Render process admits only its first run ID until restarted and rejects a
different ID. This in-memory gate cannot coordinate multiple instances or
survive a restart. Candidate A location
must match the exact Supabase HTTPS origin, private bucket, and complete object
path. Redirects are not followed automatically, and the benchmark bearer token
is never sent to Supabase. The client uses no automatic retries.

Run A and B sequentially. Each candidate's sweep is exactly 1 + 10 + 15 = 26
download attempts. The goal is 26 complete, checksum-verified downloads. Any
failed or partial attempt consumes its slot and aborts that candidate; no retry
is allowed. Denied authorization and non-download operational requests do not
cause Storage downloads. The maximum payload reservation per candidate is
26 × 50,000,000 = 1,300,000,000 bytes.

The main sweep estimates 1.3 GB Supabase egress per candidate, 2.6 GB total,
and about 1.3 GB Render egress for Candidate B. HTTP overhead and failed/partial
downloads can add traffic. The separate expiry checks consume one additional
fixture download per candidate; include them in the approved budget. They use
the same process run gate, so `DROPLINK_BENCHMARK_EXPIRY_RUN_ID` must match the
run ID used for the A/B sweep unless the single service is deliberately
restarted between phases. Run expiry checks sequentially, once per candidate.
Check current free-tier quotas and usage before proceeding. Render Free Service
sleep can delay or interrupt this work.

## Separate expiry-crossing checks

These checks are separate from the concurrency sweep and use the dedicated A
and B expiry fixtures, each with a known active `expires_at` close enough to
the test window. The test verifies that the request starts before expiry and
that the signed download URL lifetime ends before transfer expiry. It opens
the file response before expiry, holds that response open until after both
deadlines, then consumes and checksum-verifies the remaining bytes. A fresh
download request after transfer expiry must return the unavailable response.
Candidate B additionally must report the upstream response closed after the
already-open stream completes. The controlled wait is limited to six minutes.
This tests observed behavior; it does not guarantee provider behavior for all
in-flight downloads or arbitrary request durations.

`test_hosted_benchmark.py` skips unless
`DROPLINK_RUN_HOSTED_BENCHMARK_TESTS=1`. When enabled, it requires the exact
configured target and a separate exact confirmation before making requests.
Without the opt-in, normal pytest collection and execution make no hosted
requests.

## Fixture approval, provisioning, and cleanup

Provisioning, read-only hosted checks, and cleanup are separate operations.
No SQL fixture script is automatically run and tests never create or remove
hosted records or objects. Owner approval is required before any provisioning
SQL or Storage mutation. Provision only the three exact fixture transfers and
objects in the development project. Cleanup must use the exact configured
transfer IDs, codes, file IDs, and object keys; perform a read-only preflight,
delete only those approved fixture objects/records, and verify exact absence.
Never run broad table or bucket cleanup. No hosted operation was performed as
part of this implementation.


## Resource protection and reservation ownership

Each successful download reservation returns an ownership handle. All response,
body, cancellation and error paths share its idempotent release; the active
counter is decremented once rather than clamped. Upstream close and release are
shielded from ASGI cancellation. Full ASGI overlap regressions cover completion,
disconnect, task cancellation, upstream failure and failure before response
start. Request admission and download reservations are separate controls.

Every authenticated HTTP request, including metrics, health and budget reads,
passes admission before database authorization: at most 120 requests per rolling
60 seconds, 32 admitted concurrent requests, and 256 admitted requests per
process lifetime. Excess requests return 429 before database authorization or
new timing records. Unauthorized requests do not query the database or consume
download slots. Timing retention evicts the oldest record at a fixed cap of
128; old metric IDs can therefore return 404. Authorization checks that pass
admission but fail lookup still consume request admission, not download slots.

The unchanged A/B sweep needs 52 download authorizations plus 52 metrics reads
(104 requests). The separately controlled expiry checks and a few operational
reads fit within the initial 120-request allowance. Avoid automatic health or
metrics polling; extra requests also count. A failed/partial download still
consumes its download-attempt slot and aborts that candidate without retries.

These are process-local protections, not global quotas. Use exactly one Render
instance and worker with one trusted operator. Restarting resets admission and
run state; two clients reusing the same run ID are not globally coordinated.
Candidate A's server slot covers signing only; its trusted load client controls
actual download concurrency. Issued signed URLs can be replayed directly outside
the service, so server byte reservations cannot prevent replay egress. Candidate
A's client and expiry checks now require `DROPLINK_BENCHMARK_EXPECTED_PROJECT_REF`
and validate the exact project HTTPS origin, fixed benchmark bucket and complete
object path before Storage requests. Benchmark credentials are never forwarded.

Local verification must explicitly disable hosted modes. From `backend/`:

```powershell
$env:DROPLINK_RUN_SUPABASE_INTEGRATION='0'
$env:DROPLINK_RUN_HOSTED_BENCHMARK='0'
$env:DROPLINK_RUN_HOSTED_BENCHMARK_TESTS='0'
.\.venv\Scripts\python.exe -m pytest benchmarks\download_architecture\tests -ra
.\.venv\Scripts\python.exe -m pytest -p no:cacheprovider -ra
```

The second command follows `testpaths = ["tests"]` and does not collect benchmark
tests; run both. Local mocks cannot verify actual TLS trust, PostgreSQL pooler
routing, SQL privilege behavior, private Storage policy, Render instance limits,
provider egress quotas or download behavior across real expiry.

Download concurrency, attempt and byte limits are checked atomically before a
successful reservation changes counters. A concurrency/budget rejection consumes
no download attempt or reserved bytes, while its general request admission still
counts. Once reserved, signing/streaming failure or cancellation retains the
attempt and byte consumption; only its concurrency slot is released.


## Milestone 3.2 resource measurement and hosted preparation

The hosted service starts the existing ProcessSampler after identity validation
and stops/awaits its task on lifespan shutdown. It keeps only running totals
and a sampled peak, not a time-series history. Authenticated GET
`/__benchmark__/process` reports baseline/current/peak process RSS, growth
(max(0, sampled peak - baseline)), process CPU seconds, elapsed wall seconds,
CPU utilization (`100 * process CPU seconds / elapsed wall seconds`, one-core
basis), and the 0.05-second sampling interval. CPU utilization can exceed 100%
with parallel CPU use and is not the container's CPU allocation. Measurement
includes sampler/request overhead and any other work in the same process.
The sampled RSS peak is not an absolute memory maximum: brief peaks can be
missed. Local mock timings/resources do not predict hosted throughput.

Authenticated POST `/__benchmark__/process/reset`, with the admitted run ID,
sets a fresh baseline between candidate sweeps; it refuses resets while gateway
streams are active. Reset once before each candidate and fetch the snapshot
after its final download. Candidate A direct downloads cannot be observed by
the server, so the trusted operator must wait for the client sweep to finish
before resetting. These operational requests consume general request admission,
but not download attempts. Four added resource requests leave the unchanged
104-request main sweep within the 120-request rolling-minute allowance.

Container limits are best effort. Linux cgroup v2 membership/mount information
is used to report the tightest visible ancestor memory limit and CPU quota
(quota/period, in cores). CPU affinity count is separately reported where
available; it is not a guaranteed CPU allocation. Unsupported cgroup v1,
missing/malformed files and invisible host ancestor limits remain unknown.
A null limit does not mean unlimited. Limits are captured once at startup;
recheck after changing service allocation. No Render allocation is inferred
from development-machine measurements.

On PostgreSQL 17+, startup runs a separate read-only MAINTAIN privilege inquiry;
older servers never receive that privilege keyword. Existing comma-separated
privilege arguments retain ANY semantics. Direct/indirect role memberships
remain disallowed by the existing guard. Real server/version/role compatibility
still requires hosted verification; mocks are not PostgreSQL execution evidence.

### Dedicated source-checkout deployment contract

- Service root: `backend`, retaining the complete source checkout.
- Build: `python -m pip install .`
- Start: `python -m uvicorn benchmarks.download_architecture.hosted_app:app --host 0.0.0.0 --port $PORT --workers 1 --no-access-log`
- Runtime: Python >=3.11,<4 per pyproject; local verification uses the installed
  interpreter. Select and verify the dedicated service's exact runtime later.
- Exactly one instance and one worker. No reload, app.main import or cleanup worker.
- Set only the dedicated benchmark variables listed in the configuration contract,
  including DATABASE_ROLE. No production fallback, ambient PG* options or secrets
  in commands. Every application endpoint requires benchmark bearer authentication.
- Startup checks database target/TLS/role privileges, project key identity and
  private benchmark bucket before measurement or downloads are served.

Setuptools still discovers only app*. The benchmark is imported from the service
root's source checkout, not from the installed production wheel. Local import and
mocked lifespan tests demonstrate that path; the real Render build/start and
identity checks remain unverified. Do not point this service at production.

One complete A/B sweep transfers 2.6 GB of fixture payload from Supabase and
1.3 GB from Render for Candidate B. Separate expiry checks add 0.1 GB Supabase
and 0.05 GB Render payload. Three 50,000,000-byte fixtures occupy 150 MB before
provider overhead. Headers, failed partial attempts and signed-URL replay can
add egress; counters do not globally cap provider traffic.

Before hosted preparation: obtain owner approval separately for provisioning,
deployment, hosted checks and exact fixture cleanup. Verify dedicated project,
private bucket limits, minimal read-only role/MAINTAIN behavior, TLS trust,
fixture checksums, exact Render root/runtime/commands/instance count, and current
free-tier storage/egress headroom. Record the expected target and project identity.
No fixture provisioning or cleanup is performed by the benchmark app.

Abort a run on identity/auth/checksum mismatch, any failed/partial download,
unexpected redirect, exhausted request/byte budget, multiple workers/runs,
unknown or inadequate approved quota headroom, unacceptable measured memory/CPU,
or a service restart/sleep that invalidates the measurement. Do not retry a
failed sweep automatically. Record resource thresholds during hosted preflight;
this milestone does not invent Render capacity or production pass/fail thresholds.

Operational kill switch: stop the trusted load client, then suspend/stop the
dedicated benchmark service in Render. Set DROPLINK_BENCHMARK_ENABLED=false before
any restart (configuration is read at startup). Already-issued direct signed URLs
remain bearer capabilities until their own expiry; stopping Render does not revoke
them or stop an already-open direct Storage download. Account for that residual
traffic. Fixture deletion requires separate explicit approval and exact scoping.

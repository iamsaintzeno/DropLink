# DropLink V1 download decision • 16 December 2026

**Prioritize Candidate A for V1.** FastAPI authorizes each item and redirects
the browser to private Supabase Storage. Keep B as a reference. C is shelved
for delivery and security-verification cost. Its feasibility remains open.
No final C attempt, new architecture or hosted sweep is planned. Production
selection awaits the evidence below. No transfer API is live in this package.

## What the evidence supports

Both candidates use the same hosted metadata query in [hosted_adapters.py](hosted_adapters.py).
It binds an active claim to an active, unexpired transfer and the requested
file with one database timestamp. [hosted_app.py](hosted_app.py) then signs
separately. The benchmark's fixture restrictions and bearer controls are
experimental. Keep them out of production.

| Candidate | Delivery | Cancellation boundary | V1 trade-off |
|---|---|---|---|
| A | Benchmark returns a 307. Storage serves bytes to the browser. | Reject new authorizations. A copied URL may still work. | Keeps file bytes off Render, reduces backend work and matches the browser-direct contract. |
| B | HTTPX streams the signed object through FastAPI in 64 KiB chunks. | Hides the Storage URL. The current gateway checks at start only and does not terminate a stream on creator deletion. | Adds a second payload leg, open connections, failure handling and Render egress. |

Local mock smoke check on 2026-12-16, one generated file per candidate,
concurrency one, A then B in the same loopback process. Both byte counts and
checksums matched. The local default is 50 MiB. Hosted benchmark fixtures are
specified as 50,000,000 bytes. These are different limits.

| Candidate | Bytes | First byte | Total | Client MiB/s |
|---|---:|---:|---:|---:|
| A | 52,428,800 | 10.2 ms | 195.3 ms | 256.02 |
| B | 52,428,800 | 4.4 ms | 202.2 ms | 247.30 |

The small timing differences cannot rank hosted performance. No saved hosted
A/B sweep result was found in the checkout or tracked file history. The
protocol's 26 downloads per candidate and 2.6 GB combined Supabase payload
are plans. B would also send about 1.3 GB through Render. Avoid spending that
quota on a comparison that cannot settle revocation or idle cleanup.

Offline regression results were 119 A/B passes with two hosted cases skipped
and 95 backend passes with eight Supabase integration cases skipped. One
Starlette test-client deprecation warning occurred. These runs did not exercise
hosted cancellation, cache propagation, migrations, worker scheduling or devices.

## Precisely what cancellation means

- Treat the committed unavailable transition as the cutoff for new metadata
  and download authorizations. Check the active claim, transfer, file ownership,
  deletion state and database expiry every time. Require the creator capability
  for cancellation. A public code is only a locator.
- The benchmark reads and signs in separate steps. Before releasing a URL,
  serialize the final authorization decision with cancellation on the same
  transfer and recheck expiry, identity and remaining lifetime. Discard a
  result that lost the race. Count only successful authorizations. A previously
  authorized response may arrive after cancellation. Test both orderings.
- [The Storage helper](../../app/storage/client.py) requests
  `min(300, floor(remaining_ttl_seconds) - 30)` seconds. Reject values at or
  below zero. At 90 seconds left the maximum is 60 seconds. At less than 31
  seconds, issue nothing. Account for signing latency and clock skew so a
  stale lifetime cannot cross transfer expiry. Keep redirects and API responses
  non-cacheable. Never log the destination, token or query string.
- A link issued just before cancellation can still permit new Storage requests
  for **up to the remaining signed lifetime, at most five minutes from issuance**.
  Cancellation does not restart that clock. Supabase provides no individual
  URL revocation. Prompt object deletion helps, but cache behavior and
  propagation need verification. A token deadline cannot recall saved copies
  or guarantee termination of an open response. Test warm and cold caches,
  fresh requests after token expiry and a stream crossing the deadline.
  [Signed links](https://supabase.com/docs/guides/storage/serving/downloads)
  and [Smart CDN caching](https://supabase.com/docs/guides/storage/cdn/smart-cdn)
  describe distinct mechanisms. Do not assume a paid CDN feature on Free.

Suggested product copy for later integration

> New downloads through DropLink are blocked. A download link already issued
> may still work for up to five minutes from when it was created. Downloads
> in progress may finish. Files already saved cannot be recalled.

Report cleanup separately as pending or verified. Never promise immediate
physical removal or erasure of backups.

## Shortest safe Phase 3 closeout

**Hosted Phase 3 acceptance is pending.** Use the private execution checklist
for one bounded Candidate A run. Verify private Storage, exact-object access,
signed-link expiry, and transactional cleanup recovery. Exercise one 50 MiB
(52,428,800-byte) round trip at the existing per-file and aggregate boundary.
If the provider rejects that size, record the blocker and review the limit.
Keep unattended cleanup during host inactivity as a separate release gate.

Verify public download authorization races and implement the scheduler in later
product phases. Require unattended recovery and real bidirectional device tests
before launch. Preserve anonymous transfers, six-character codes, QR, server
validation, rate limits, safe filenames, real progress and honest errors.
Pilot with disposable files and consent. Measure successful completion,
time to first transfer and failure reasons without collecting file contents,
names, codes, tokens or signed links.

# NeoErmac snapshot pilot validation (#87)

> **Historical only.** The [December 17 decision](https://github.com/KKnFinite/NeoApps/issues/87)
> cancelled Data Delivery and superseded all pilot approvals. Use canonical direct reads.
> Follow the [current release procedure](deployment/render.md) for ordinary releases.
> Any future pilot requires a new plan and measured net savings.

The [December 3 readiness decision and soak](neoermac-readiness-87.md) follow the earlier trials below.

## Follow-up — CPU, publication races, and unattended restart

**HOLD for production.** The follow-up passed the 100-viewer CPU target under both a visible edit and a sustained write burst. Existing database-writer coverage, retention governance, and a production-shaped soak remain rollout gates.

The same two-worker, two-thread Gunicorn setup used a verified 0.5-core CPU quota and 512 MiB memory limit. Each run used 100 viewers at the existing five-second refresh cadence across the four Ermac screens, for 120 seconds. A single visible edit changed the actual flight number. For churn, one writer committed 90 visible edits while viewers refreshed, then the driver verified that the final marker reached the affected screens. Both workloads used the 5-second minimum rebuild interval.

| Workload | HTTP 200 / total | CPU of cap | Peak RAM | HTTP p95 | All SQL | Operational SQL | Publications | PostgreSQL wire | Last matching edit response |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| One visible edit | 2,400 / 2,400 | 41.6% | 252.7 MiB | 1.29 s | 19,484 | 224 | 24 | 51.11 MiB | 2.04 s |
| One visible edit, repeat | 2,400 / 2,400 | 51.9% | 253.8 MiB | 1.71 s | 19,484 | 224 | 24 | 51.12 MiB | 2.75 s |
| 90 visible commits | 2,400 / 2,400 | 58.2% | 254.5 MiB | 2.20 s | 20,613 | 1,044 | 112 | 57.69 MiB | 8.84 s |

The final implementation also ran a 60-second confirmation with 40 visible commits, including the additional lifecycle check immediately after atomic replacement. It recorded 1,200 HTTP 200 responses, zero pending responses, 52.5% CPU, 253.5 MiB peak RAM, and 3.01 s HTTP p95. The last of the same 51 viewers received the marker in 10.51 s. It used 10,311 SQL statements, including 524 operational statements, 57 publications and 28.86 MiB of PostgreSQL wire traffic.

Each 120-second trial made 2,400 checkouts with four physical database connections and delivered the final visible edit to 51 affected viewers. The burst response time includes the rebuild interval, browser refresh cadence and request queue. Each worker retains at most 4 MiB of decoded data, or 8 MiB across the tested workers. No authentication, permission, supervision or settings query was skipped or cached across requests. These are local application measurements.

The race that previously returned a temporary 503 is now handled by serving the coherent committed projection under its original publish marker and leaving the newer dirty marker pending. A lifecycle invalidation or lock contention defers the frame with an explicit pending response and keeps the existing cadence. Storage and integrity errors can still produce a 503. The burst had no 503s and no pending responses. Deterministic tests forced both the ordinary and lifecycle races, including a reopen immediately after file replacement, and verified cutoff and cache coherence.

Disposable PostgreSQL stood in for Neon while every prior worker exited and the next process started with an empty local cache. The archive worker's startup path recovered both overdue grace and overdue manual reopen. It wrote exactly one transition and capsule per final generation, with zero viewer requests. The pre-deadline boot armed one timer. The off-Sort boot armed none. Metadata discovery ran once per worker, and the normal archive path reused its startup database checkout. Finalized replay continues to use the durable capsule.

The background and Ermac regression run passed 55 Python tests and four subtests. The full pilot run passed 14 Python tests, including authenticated desktop Chromium and mobile WebKit on all four screens. Four focused restart and publication checks passed again after the last lifecycle and publication safeguards. All 49 focused JavaScript tests passed.

## Prior sustained comparison

### Decision

**HOLD for production.** The sustained pilot reduced PostgreSQL statements and wire bytes. Peak RAM stayed below 400 MiB, but the latest 100-viewer runs reached 70.1% and 78.7% of the CPU allocation against a target below 70%. A production canary also needs reviewed writer coverage, quiescent full-instance recovery, an approved migration and retention contract, and resolution of temporary contention responses in the burst tests.

### Sustained Linux/Gunicorn comparison

Ubuntu 24.04 under WSL2, Gunicorn 26.0.0 with two gthread workers and two threads per worker, local PostgreSQL 16, and separate app-only cgroup v2 scopes. Every scope verified a 0.5-core quota and 512 MiB limit. The database, load generator and TCP wire relay ran outside those limits. Render's TLS, proxy and other production processes were outside the test.

Each condition ran for 60 seconds at the existing five-second screen cadence with staggered viewers. Both variants used 60 departures, 24 canonically assigned Building Lineup slots, PURE/MIX pull plans, 20 outstanding ULD requests across two doors, a midnight-spanning Sort and ten authenticated fixtures with edit/watch scope. One R-LC change at 30 seconds changed source revision evidence without changing Ermac's visible workset. All 2,232 requests per variant returned HTTP 200. The matrix used the pilot's ten-second demand revalidation and 30-second projection check. The throttle and visible-edits trials below exercised the subsequent scoped-hint implementation.

| Viewers | HTTP per variant | All SQL | Operational SQL | Pool checkouts | PostgreSQL wire MiB | HTTP body MiB |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 12 | 108 → 131 | 22 → 26 | 12 → 12 | 0.34 → 0.41 | 0.04 → 0.02 |
| 10 | 120 | 1,122 → 1,171 | 216 → 162 | 120 → 120 | 3.77 → 3.51 | 0.71 → 0.57 |
| 25 | 300 | 2,844 → 2,681 | 550 → 204 | 300 → 300 | 9.60 → 7.51 | 1.98 → 1.63 |
| 50 | 600 | 5,682 → 5,075 | 1,096 → 208 | 600 → 600 | 19.21 → 13.67 | 3.96 → 3.26 |
| 100 | 1,200 | 11,400 → 9,887 | 2,200 → 208 | 1,200 → 1,200 | 38.59 → 26.05 | 8.14 → 6.70 |

| Viewers | CPU of allocation | Mean cgroup MiB | Peak cgroup MiB | HTTP p95 ms | Pilot publications |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 3.1% → 3.2% | 230.2 → 232.1 | 238.1 → 238.7 | 851 → 877 | 4 |
| 10 | 7.9% → 8.9% | 241.9 → 242.3 | 247.1 → 248.1 | 1,557 → 2,000 | 28 |
| 25 | 18.6% → 19.0% | 242.9 → 244.5 | 248.3 → 251.1 | 2,603 → 2,464 | 35 |
| 50 | 36.4% → 32.7% | 243.1 → 244.0 | 248.3 → 250.3 | 3,435 → 2,125 | 36 |
| 100 | 87.3% → 63.4% | 243.8 → 245.7 | 249.1 → 251.7 | 5,670 → 3,575 | 36 |

Values run from direct baseline to pilot. Operational SQL classification uses the actual source tables. The wire tally includes PostgreSQL protocol bytes in both directions. HTTP bytes count response bodies. The p95 includes the cold round. CPU is cgroup CPU time divided by the 0.5-core quota. Mean memory samples include the whole application cgroup, with all Gunicorn processes and charged file pages.

At 100 viewers, total SQL fell 13.3%, operational SQL 90.5%, PostgreSQL wire 32.5%, and HTTP body bytes 17.6%. If the revision-only edit produced no visible change, the pilot also avoided a redundant body. Live HTTP request count stayed the same. The checkout regression in the earlier Windows proof was removed. This Linux run opened four physical database connections per arm at 100 viewers and made exactly one checkout per counted HTTP request. Reusing the request's checkout avoids the extra independent publisher transaction.

Warm sampled Upcoming Pulls, Building Lineup, View Outbound and Door View reads ran zero operational-table statements. The earlier unchanged-round regression came from 7–8 per-viewer scope/authorization/settings statements plus repeated per-cohort revision validation at the five-second expiry. In the sustained 100-viewer run, unchanged baseline rounds ran 850 statements. Pilot rounds ran 800–836, including 0–24 operational statements. A focused SQL trace found 8→8 statements on Upcoming, 8→7 on Lineup, 8→7 on Outbound and 10→10 on Door after removing the baseline's operational revision check. Upcoming spends the replacement read on fresh edit permission. Door spends it on current supervision. Door also owns a second current-Sort query under its ULD scope rules. No access decisions cross request boundaries. Total SQL still rose at 1 and 10 viewers where fixed publication work dominates.

The largest paired cgroup peak increase was about 2.8 MiB. The largest pilot peak was 251.7 MiB. Six live files occupied about 0.49 MiB at 100 viewers. The application process budgets passed this local workload. The paired RSS/cgroup difference cannot isolate all snapshot-specific allocation, and a worst-size durable replay plus full production background work remains to be measured. These measurements do not establish Neon compute or billed-dollar savings.

### Freshness and rebuild candidates

A separate current-code probe used a visible outbound flight-number change and validated the actual new value in the response. At 1 viewer the slowest matching response arrived at 0.080 s on baseline and 0.104 s on pilot. At 100 viewers, 51 responses on the affected views carried the changed value in both trials. The slowest matching response was 6.460 s on baseline and 3.495 s on pilot. These tests timed an edit immediately before an actual scheduled request wave. Arbitrary edit timing adds up to one client interval, and hintless writers can add the demand-reconciliation bound.

The candidate burst trial ran for 30 seconds with 25 viewers across all four screens and 16 commits over consecutive seconds. The same 150 HTTP requests ran per candidate. An interval expires from the last successful publication, even through continued writes.

| Minimum rebuild interval | Publications | All SQL | Operational SQL | PostgreSQL wire MiB | HTTP 503 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 s | 30 | 1,564 | 287 | 5.38 | 1 |
| 5 s | 23 | 1,484 | 224 | 4.86 | 1 |
| 10 s | 17 | 1,399 | 157 | 4.33 | 0 |
| 15 s | 12 | 1,342 | 112 | 3.97 | 0 |

Five seconds remains a reasonable candidate for a follow-up, with lower publication cost than one second and a shorter configured delay than ten or fifteen. Each of the 1- and 5-second trials returned one 503 because a commit changed the hint during publication. Preserve atomic publish-on-stable-evidence and prove recovery under sustained churn before approving an interval. The trial does not choose a production default.

### Current-code 100-viewer recheck

Two further 60-second capped runs used the actual visible flight-number edit at the midpoint. The 5-second minimum reduced rebuilds and SQL, but the observed CPU increased in this repeat. Both runs returned HTTP 200 for all 1,200 requests and made 1,200 checkouts across four physical connections.

| Candidate | All SQL | Operational SQL | Publications | DB wire MiB | CPU of cap | Peak MiB | HTTP p95 ms | Latest matching edit response |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Scoped hints, ten-second passive revalidation | 9,910 | 208 | 36 | 26.05 | 70.1% | 251.9 | 5,153 | 3.06 s |
| Scoped hints, 5-second minimum, 30-second passive check | 9,755 | 121 | 13 | 25.63 | 78.7% | 252.5 | 3,899 | 4.30 s |

The earliest sustained pilot was below the CPU target at 63.4% with an edit that changed revision evidence only. A visible change produces additional encoding and viewer delivery work. These short repeats do not attribute the CPU difference solely to settings or to a particular process. Repeat both workloads under a longer soak before accepting a default.

### Functional evidence

- Disposable PostgreSQL exercised canonical lineup membership, missing materialization, ignored off-lineup / outstanding ULD work, cancelled and empty sets, qualification loss and grace reset, holds expiring eligible and ineligible, stale scopes and competing reopen requests.
- Authenticated desktop Chromium and mobile WebKit visited Upcoming Pulls, Building Lineup, View Outbound and Door View. Each stopped after its final frame and stayed frozen through hidden/visible and resume events. Explicit reload discovered live state. Both browsers exercised the period form and REOPEN NODE. The physical-close check recorded zero automatic state requests.
- A fresh worker with an empty local directory re-armed a pending deadline from persisted state after one authorized in-window request. The one-shot committed the final snapshot with no subsequent viewer request. Recoverability was also checked with a fresh worker and empty local directory. Prior authorized snapshots replayed byte-for-byte after archiving and changing the source records, including a simulated next-day reload. Frozen Door payloads retain current requester/supervision filtering and reject revoked access. Failure of durable capture rolls back the transition.
- The focused pilot suite passed 11 tests plus two browser-engine subtests. The focused JavaScript suite passed 49 tests, including existing draft, autosave, integrity and physical-window behavior. The broader Python run passed 169 tests and 106 subtests, with one skip and one baseline failure. Attendance GET used 22 counted SELECTs against its 21-query budget. The identical failure reproduced on the starting main SHA `378b48be`. See the architecture for permission requirements, bounds and proposed schema.

### Remaining rollout gates

1. Map every relevant ORM and independent/bulk producer to a consistent publication fence. Review how to avoid transient 503s under write bursts without creating an unbounded rebuild or stale privileged delivery.
2. Recover pending deadlines after a fully quiescent instance restart without a new off-Sort wake or recurring check. The pilot recovers the timer on authorized in-window demand or a committed write. Approve schema retention, immutable DB privileges, historical UI, decoder evolution and archive handoff.
3. Approve the proposed session/scope checks and candidate settings, then run a production-shaped soak including background work, multiple active scopes, full-size final artifacts and rollback. Roll back via the canonical direct handlers, keeping durable receipts and operational source records. Only an explicitly approved Ermac canary should follow. Other nodes need their own eligibility and authorization review.

The [initial Windows proof](https://github.com/KKnFinite/NeoApps/blob/fe4393918816f1e68c2f60ca5619fd050c5cbb55/docs/neoermac-snapshot-pilot-results-87.md) remains useful as a historical comparison.

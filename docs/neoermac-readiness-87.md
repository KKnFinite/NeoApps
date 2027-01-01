# Ermac pilot readiness, December 3

> **Historical only.** The [December 17 decision](https://github.com/KKnFinite/NeoApps/issues/87)
> cancelled Data Delivery and superseded all pilot approvals. Use canonical direct reads.
> Follow the [current release procedure](deployment/render.md) for ordinary releases.
> Any future pilot requires a new plan and measured net savings.

The final recommendation is **GO for separately authorized staged Ermac commissioning**. The [writer and cutoff release decision](neoermac-writer-contract-87.md) records the all-screen results, single-host requirements and immediate rollback. Production remains on canonical direct reads. The remaining sections retain the earlier trial evidence.

The historical results below use production main `2dde1a52d6dd68d31836f0dea7a829561686b707` as the canonical control and describe the draft before the revised policy.

## Release gate

The disposable gate in `scripts/check_neoermac_silent_commit.py` establishes a live four-flight lineup. A separate PostgreSQL transaction sets every required R-LC, commits and exits. The existing worker remains alive and receives no viewer request. It has zero armed transitions and the durable state still reads `live` with a null deadline. At the simulated 15-minute boundary, the first authorized demand starts a fresh grace. The gate exits 1.

A second arm kills a participating writer process immediately after its successful PostgreSQL commit, at the call that would arm the deadline. Its grace deadline survives in PostgreSQL. A separate worker that had already completed startup recovery has zero armed transitions, even when its existing archive work invokes recovery again. The first viewer request after expiry finalizes correctly, but unattended capture was missed. These are two separate failing assertions about delivery timing. Neither case lost an operational record.

A third arm changed the Night Sort close to 00:18 in a separate PostgreSQL transaction. At 00:31, the previously armed callback checked out **one database connection** before recognizing the new close. The lifecycle generation was unchanged and no final capsule was written. The same timeline change through the participating application writer produced **zero** callback checkouts. This third release check fails the strict off-hours activity requirement independently of the two unattended completion cases.

The database trigger makes that commit visible to subsequent readers. The idle application process needs a wake-up to qualify the work, record the original deadline and capture the final generation at expiry. Startup recovery can re-arm an already recorded deadline. A commit followed by loss of the only process owning a timer also needs an independent handoff. Until the zero-viewer gate passes, keep canonical direct reads for the Sort. A periodic check or a longer grace would change the agreed behavior. Issue #87 also rules out a permanent database listener. A passing future solution must date eligibility from the qualifying commit and produce exactly one durable final generation by the deadline with no waiting viewer, including after the writer exits.

## Gate results

| Gate | Disposable evidence | Disposition |
| --- | --- | --- |
| Lineup authority | A current operation retained a departure after its master was deactivated for future Sorts. The old pilot qualified prematurely. The fix evaluates materialized missions first and consults the master schedule/removal receipts only for missing missions. Tests cover missing R-LC, missing materialization, explicit retirement, cancellations, empty work and off-lineup work. | Pass |
| Grace and manual reopening | A delayed callback previously finalized a flight that first qualified **after** an ineligible reopen hold had expired. The corrected path starts a full grace. The hold still finalizes on expiry when already eligible. Other checks exercise period changes, protected reopening, rejected concurrent/stale requests, Operator denial, Simulator acceptance and audited identity. | Pass for participating writers |
| Publication and concurrency | Sixteen source relations have scoped statement triggers for insert, update, delete and truncate. Independent writes to all sixteen changed their expected scope. Tests cover rollback, competing transactions, source rekeys, uncommitted data, bulk writes, restored R-LC and denied access. The durable source revision rides the existing authorized operation lookup. Live rebuilds coalesce from the last publication; finalized or expiring evidence bypasses ordinary throttling. | Pass for demand delivery. Unattended external qualification remains blocked |
| Physical hours | Chromium and WebKit stop at configured physical close. A different worker's schedule change through the application cancels the old callback before checkout. After an independent SQL schedule change, the old callback made one checkout before recognizing the new window and making no finalization write. | Browser and application-writer checks pass. Independent schedule change fails the off-hours gate |
| Durable recovery and retention | A fresh worker and empty cache recover committed grace/hold deadlines during existing archive startup. A failed startup lookup is retried on the next existing archive invocation. A dump of the disposable database was restored to a second database. Audit, compressed capsules, mission-to-master identity and all four authorized replay responses matched. Near-limit payload, digest, trailing-data and decoder failures were tested. | Pass for saved deadlines and tested archives |
| Migration and rollback | The migration is explicit, transactional and uses a three-second lock timeout. It refuses incompatible existing layouts and can upgrade/reapply the previous pilot schema while retaining evidence. An active writer forced a lock timeout without a partial upgrade. The runtime-role test exercised an ordinary mission write while denying update/delete/truncate of retained evidence. | Pass in disposable PostgreSQL. Production migration and grants remain unapproved |

## Writer scope

| Source | Publication scope |
| --- | --- |
| Sort missions, Google mission links, parking assignments, NeoRain mission overrides, finalization state | Operation |
| Sort operation | Operation, under its gateway transaction lock |
| Master schedule, Ermac building lineup, tail states, Sort Matrix, timeline settings and per-Sort timeline settings, gateway | Gateway |
| Ermac door pulls, ULD requests, Sektor On The Way events | Operation when assigned; gateway for unscoped records |

The triggers use both transition relations on updates. File notifications accelerate delivery. Independently committed data changes the database revision even when no process writes a file. Permission, session and door-supervision decisions remain request-local. A flight-number edit dirties display data without re-running the lineup/R-LC qualification. A warm viewer's existing operation lookup includes two indexed scope-revision probes. PostgreSQL performs those probes and trigger operations internally. The client SQL count measures statements sent to the database.

Two independent commits can clear and restore the exact same R-LC, or unresolve and restore a populated lineup slot, before the next reader. Both used to leave the old grace deadline eligible for premature finalization. Deferred triggers now record an observed break in continuity. A single transaction that restores its own original state leaves grace intact. These witnessed cases do not establish unattended finalization for every out-of-process writer.

## Immediate rollback

In the disposable pilot, create an empty `.canonical-direct` file in the configured **private pilot directory**. Two already-running Gunicorn workers on the same host then served the canonical handlers on all four state URLs, without redeployment, changes to missions, or changes to the audit ledger. Queued callbacks check the switch before opening a database session. Tabs already frozen on a final packet require explicit reload/navigation to resume direct delivery. This read-path switch retains the pilot tables and their write triggers. Losing the host's private filesystem requires re-establishing any local switch. The draft's pilot entry point requires a test application.

The immutable test records have no automatic deletion policy. The history index exposes recent receipts while generation-specific URLs can replay older evidence. Retention duration, production grants and default intervals remain owner decisions. The proposed 15-minute grace and five-second minimum rebuild are trial settings. The minimum rebuild interval is still configured in the disposable application. The proposed MotherBrain Data Delivery setting has not been commissioned.

## Regression checks

Fourteen disposable PostgreSQL readiness tests passed. The Ermac snapshot, PostgreSQL concurrency, flight identity and shared deadline suites passed 73 tests. The signed-in browser coverage exercised all four screens in desktop Chromium and mobile WebKit. After the last lineup-trigger change, the 17 snapshot tests, including both browsers, passed again. The focused JavaScript suites passed 49 tests. The separate release-gate command exited 1, reproducing both unattended deadline failures and the independent physical-close failure.

One existing Attendance GET query-budget assertion counted 22 SELECTs against a limit of 21. It reproduced on both the draft and an untouched checkout of `2dde1a52`. The PostgreSQL restore test requires the PostgreSQL client executables; it passed on Linux. No live data or production database connection was used.

## Soak method

Each measured arm used a fresh disposable PostgreSQL 16 schema, two Gunicorn workers with two threads each, a verified cgroup v2 quota of 0.5 CPU and a 512 MiB memory limit. The local database, TCP relays and load generator ran outside the service quota. The fixture had 60 departures, 24 lineup slots, 20 ULD requests and ten accounts. One hundred authenticated viewers requested the four screens on staggered five-second intervals for ten minutes. The CPU and memory figures include the whole service cgroup.

The mixed-write control ran the application from the exact `2dde1a52` Git tree, with four disposable fixture/instrumentation files supplied by the draft. No pilot migrations or application hooks ran in that control. The matched pilot used `46a7fd4a`, a five-second minimum rebuild interval and the database fence. Each arm included 300 visible or operational commits and one execution of the existing archive planner in the measured service. An additional pair isolated visible flight-number churn alone. An explicit two-process rollback check ran after measurement.

Separate TCP relays counted bytes in each direction for PostgreSQL and loopback HTTP. HTTP wire totals include headers and the benchmark's diagnostic headers. Response-body bytes are reported separately. Neither relay measures production TLS, CDN compression, Neon CU-hours or invoiced transfer. This is a ten-minute load test with one writer stream and overlapping viewers. Separate transaction tests exercised competing writers. Whole-Sort resource drift and database-server CPU remain unmeasured.

The mixed workload uses `scripts/benchmark_neoermac_linux.py` with `--viewers 100 --seconds 600 --burst --burst-edits 300 --display-edit --service-writers --mixed-writes --rebuild-intervals 5` and one of `--baseline-only` or `--pilot-only`. The four control-only additions were the benchmark script, its existing wire-relay helper, the fixture module and the detached file-store helper instrumented by the benchmark.

## Matched 100-viewer results

| Measurement | Direct on main | Draft pilot | Relative change |
| --- | ---: | ---: | ---: |
| Application → PostgreSQL | 255.03 MiB | 152.90 MiB | −40.0% |
| PostgreSQL → application | 404.58 MiB | 127.00 MiB | −68.6% |
| Database, both directions | 659.61 MiB | 279.90 MiB | −57.6% |
| Application → HTTP clients, headers and bodies | 135.45 MiB | 79.39 MiB | −41.4% |
| HTTP clients → application, headers and bodies | 12.72 MiB | 12.26 MiB | −3.6% |
| Viewer response bodies | 128.39 MiB | 72.37 MiB | −43.6% |
| Viewer SQL statements | 144,000 | 100,423 | −30.3% |
| Writer and archive planner SQL statements | 1,502 | 2,208 | +47.0% |
| All client SQL statements | 145,502 | 102,631 | −29.5% |
| SQL statements referencing selected operational tables | 47,721 | 3,883 | −91.9% |
| Other client SQL statements | 97,781 | 98,748 | +1.0% |
| Viewer pool checkouts | 12,000 | 12,000 | 0% |
| Writer and planner pool checkouts | 301 | 301 | 0% |
| Application CPU time | 118.66 s | 76.04 s | −35.9% |
| Mean application CPU, % of 0.5 CPU quota | 39.6% | 25.3% | −35.9% |
| Mean service memory | 259.81 MiB | 263.98 MiB | +1.6% |
| Peak service memory | 261.91 MiB | 265.79 MiB | +1.5% |
| HTTP p95 latency | 1481 ms | 337 ms | −77.2% |
| Time until last affected viewer received the final visible edit | 3.21 s | 6.86 s | +113.9% |
| Distinct viewers receiving that edit | 51 | 51 | 0% |
| Publication-pending viewer responses | 0 | 0 | — |
| Snapshot publications during measured viewer requests | 0 | 420 | — |

All **12,000 viewer requests in each arm** returned HTTP 200. Each arm committed 224 ordinary visible flight edits, one final visible flight marker, 30 R-LC changes, 30 ULD changes and 15 lineup changes. The archive planner ran once in each arm.

In the final two minutes the 2,400 direct viewer requests and 2,400 pilot viewer requests returned 0 and 0 changed payloads respectively. Operational-table statements fell from **2,400 to 176**. Total viewer SQL was 20,400 and 19,436 respectively. Quiet viewer response bodies rose from 854,400 to 1,324,800 bytes as the pilot returns lifecycle and evidence metadata. Twenty-four snapshots were published in that quiet interval. The maintained revision is checked inside the scoped selection query even on a warm hit. The client-statement classification omits SQL executed inside database triggers.

Writers and the archive checkpoint accounted for 1,502 statements on main and 2,208 on the draft. The final marker reached 51 affected viewers on main and 51 with the pilot. Publication throttling, refresh cadence and queuing all contribute to the end-to-end delay.

Against the draft targets of under 70% sustained CPU, under 400 MiB sustained RAM and at most 32 MiB additional snapshot memory, the service averaged 25.3% of its CPU quota and peaked at 265.79 MiB. The mean memory difference was 4.17 MiB, and difference between observed peaks was 3.88 MiB. Whole-service memory includes more than snapshot memory.

The earlier 10-minute flight-number-only pair also served 12,000 successful viewer requests per arm. Direct/pilot application → PostgreSQL was 253.84/152.35 MiB, SQL was 144,689/101,922, and CPU was 40.2%/25.8% of quota. This earlier pair used pilot code before the final lineup-continuity change. The matched mixed-write comparison above is the release evidence.

The [measurement receipt](neoermac-readiness-87-results.json) includes exact byte counts, action counts, all 120 rounds per arm, the two-worker rollback result and the unattended release gates.

## Production cost context

The December 3 bandwidth investigation for [issue #29](https://github.com/KKnFinite/NeoApps/issues/29) measured **22.30 MiB and 17.04 MiB** from the Ermac borrower to PostgreSQL on the two sampled Night Sorts, averaging **19.67 MiB per Sort**. This borrower accounted for **0.93% of all Render outbound**. The database returned **0.105 GiB** to the application across those two Sorts. Authentication and shared routes can be attributed to other borrowers. The production meter cannot retrospectively split these totals among Ermac state URLs.

These production volumes put a ceiling on savings attributable to this measured borrower. The 100-viewer fixture measures how shared delivery scales under contention. Actual production savings would require pre/post measurements at comparable viewer load, edit rate and physical Sort duration. The pilot has accrued no billed savings in production.

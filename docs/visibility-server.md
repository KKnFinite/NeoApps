# Server work and screen visibility (#293)

## Idle request audit (#270)

Use the [screen matrix](visible-screens.md) and the live screen registry together.
Only operational routes or explicitly current report templates get a shared
network window. Local form and visibility helpers still run without one.
Quick Fuel needs a window to resume an interrupted calculation but renews its
CSRF token on demand. Sessions, unsafe methods and authorization remain checked.

| Surface | Scheduled work while eligible | Cost and purpose |
| --- | --- | --- |
| Portal, Gateway, static homes, Accounts, Staffing, configuration, references, historical reports | None after initial load | Navigation preference is a one-time action. Service worker handles requests, animations stay local. |
| MotherBrain planning/parking, Sektor, Ermac, Scorpion, Rain, SubZero live views | Existing per-screen revision or state cadence, typically configurable off or 5/10/15/30/60 s. Driver Routing has a 1.5 s signal. | Scoped state and authorization. Unchanged revisions avoid full redraws. Current Rain reports share one response. |
| Raiden, DUCC TV, Reptile workspaces | 30 s defaults | State or revision, no new provider loop. Reptile Settings no longer fetches state every 30 s. |
| Authorized Flight API review, parking operation and arrival/departure boards | Existing provider schedule and budget | Status/claim and only due lookups. Removed from the selector, rules, Manage Sort, operation and mission detail. |
| Shared Google driver on operational consumers below | Immediate then 55–65 s | Existing database lease. A not-due POST previously measured five SELECTs and one checkout below. Provider calls are shared. |
| Live session protection | Before expiry (115 min at two-hour TTL) | Same-session token. Passive forms renew on use. |
| Existing archive worker | Deadlines and physical-window safety scan | Browser-independent staffing J3 at creation/open, P23 at 00:30/01:30/02:30, scheduled publishing and shared METAR remain independently gated. Retention and recovery keep their own deadlines. No added jobs. |

Controlled authenticated Chromium against local fixtures, baseline 3811abdb.
Force eligible preflight and a 20-minute physical window, midpoint jitter, stub
successful heartbeat and unchanged Reptile state. Advance 19 steps of 30.5 s.
Per visible tab, Gateway and the four static MotherBrain, Sektor, Scorpion and
Ermac homes each went from 10 Google POSTs to zero. Check the actual landing
page on mobile because desktop may redirect to live boards. Reptile Settings
went from 19 state GETs to zero. Portal stayed at zero. Dispatch retained 10
Google POSTs and Simulator retained 19 state GETs. Hidden for 125 s and after
close for 120 s each yielded zero. Live screens resumed on wake. These are
request counts, not provider or billing savings. Reload old tabs to adopt
the new markup. If the last visible operational consumer closes, viewer-driven
imports wait for an eligible consumer as before.

## Consumers, cutoff and handoff

* The existing MotherBrain Google driver is shared. Operational MotherBrain,
  Ermac, Sektor, Scorpion and Rain outbound can request a refresh for the same
  gateway. Other readers benefit through canonical mission data. Settings, historical
  or finalized views, vendor administration, Gateway Matrix, Master Schedule,
  timeline administration and the Flight API Test no longer drive this preflight.
  There is no new driver for other nodes. A client hiding stops only its own
  future attempts. The next eligible visible client can use the existing shared
  due check and claim. Simultaneous clients do not each call Google.
* Google still requires the existing gateway, integration, physical Night window,
  authorization, CSRF and lease checks. Preserve an import already in flight,
  canonical commit and receipt, and independent Rain handling. A stale claim
  expires through existing recovery. A new viewer obtains the saved state and
  checks eligibility again. Hiding a screen never cancels a submitted mutation.
  No new server heartbeat, presence table or recurring scheduler was added.
* Flight API automatic checks are also client-driven. The server checks explicit
  physical hours in gateway time with an exclusive close. Missing or invalid
  windows, archived operations and gateway mismatches fail closed. Initial and
  subsequent status include the physical deadline when eligible. Existing provider,
  schedule, interval, budget and claim checks remain. Manual lookups keep their
  wider lookup behavior. Neither this driver nor the Google heartbeat has an
  independent server polling loop when no client drives it.
* Reload pre-release tabs once. Older Google v2 and Flight API 20260813-1 clients
  receive the existing HTTP 410 stop signal before a database checkout. The
  updated clients use v3 and 20261215-1 respectively. Deploy or roll back
  server and client changes together, then reload. No schema or receipt changes.

## Work independent of screens

One hidden client cannot establish whether other browsers, devices, TV displays
or downstream consumers need data. There is no reliable last-viewer signal.
Keep existing Gunicorn startup, calendar and committed-change hints, due dates and
physical-window safety scans. Memory clock checks do not imply database traffic.
Outside the physical window there is no periodic discovery scan for live data.
Startup, explicit changes, close, retention and recovery deadlines can still
require independent work.

| Work | Why it remains independent |
|---|---|
| Shared KRFD METAR | Raiden and SubZero need a fresh first view. Cold start and :10, :25, :40, :55 slots within configured hours use the shared cache. Weather-only wakes need no SQL. |
| Load/Unload J3 and P23 | One creation or opening observation and three local one-minute slots at 00:30, 01:30 and 02:30. Skipped payroll and worked counts cannot be reconstructed from a later value. Keep switches, claim deduplication and receipts. |
| Staffing Hours Log and optional Raiden M23 publisher | External consumers do not need a NeoApps tab. Preserve durable pending changes, leases, readback, retries and window restrictions. Hours Log backs off from 30 seconds up to ten minutes. The optional five-minute mirror has 5/10/20/30-minute failure backoff. |
| Staffing history, purge and deleted-employee recovery | Sealing history, retention and exact expiry cannot depend on a viewer. Preserve commit hints, restart recovery and independent deadlines. |
| Suspended consumers | No activation of SPEAR, FROST, the Ermac pilot or SubZero archive. Skip mission and parking wake hints when all archive consumers are disabled. Skip model-specific hints for disabled consumers. Retain Sort, calendar, integration and recovery changes and any already staged outbox hint across flushes. |

## Local cost evidence

Disposable PostgreSQL on loopback, no production traffic. A deterministic
`DeadlinePostgresTest.simulate` clock starts at 2026-12-16 03:00 UTC, RFD
Night 21:00 Central, with a cold shared weather cache, one gateway, no viewers,
and separate recovery and archive timers. Providers were test doubles. Optional
publishers, history and suspended consumers were off for this comparison.
Compare the after-flush handler from `c6a2c82e` with this change under the same
fixture. Count SQLAlchemy statements and checkouts, and sum PostgreSQL protocol
bytes in each direction with a loopback relay including NullPool connection
setup. These are scenario measurements, not production usage or billing.

| One simulated hour | Worker DB wakes | SELECT | UPDATE | Checkouts | App to DB bytes | DB to app bytes |
|---|---:|---:|---:|---:|---:|---:|
| Open, idle, both versions | 12 | 30 | 0 | 12 | 14,220 | 13,236 |
| Open, 12 edits, before | 24 | 114 | 12 | 36 | 104,412 | 87,161 |
| Open, 12 edits, after | 12 | 90 | 12 | 24 | 91,416 | 74,291 |
| Closed, one manual edit, before | 3 | 12 | 1 | 4 | 9,886 | 8,349 |
| Closed, one manual edit, after | 2 | 10 | 1 | 3 | 8,803 | 7,277 |

The first committed mission ETA edit is at +75 seconds, then every 300 seconds
in the open workload. Counts include those edits. The closed fixture starts nine
hours after opening. The two remaining closed wakes are startup. An idle twelve-hour
closed test then remains database-free for 43,190 seconds. The idle open gap is
600 seconds. Both open versions make five weather fixture calls including the
cold start. Neither closed version makes a weather call.

Separate single-invocation fixtures below include their own setup-dependent work
inside the measured call. Do not add them together to estimate a running Sort.
Statement counts describe executions, including zero-row deletes. Provider
calls below use local doubles.

| Invocation | SELECT | Other SQL | Checkouts | DB to app bytes |
|---|---:|---|---:|---:|
| Recovery, empty | 3 | none | 1 | 1,134 |
| Recovery, one due | 8 | savepoint, release, UPDATE, INSERT | 2 | 3,204 |
| Staffing history and purge safety pass, no enrolled baseline | 8 | 3 DELETE | 2 | 2,267 |
| Deadline planning with history, readers and publishers enabled | 14 | none | 1 | 13,849 |
| J3 or P23 due, one read | 5 | 2 UPDATE | 3 | 2,292 / 3,292 |
| Duplicate slot, no read | 1 | none | 1 | 1,264 |
| Hours Log, one employee, write and readback | 5 | INSERT, 2 UPDATE | 4 | 7,357 |
| Hours Log clean next-deadline check | 1 | none | 1 | 815 |
| Optional M23, one HERE, read/write/read | 21 | INSERT, 2 UPDATE | 4 | 23,723 |
| Optional M23 unchanged, no provider call | 21 | INSERT, 2 UPDATE | 4 | 23,852 |
| Google primary due, empty MotherBrain and Rain results | 23 | INSERT, 2 UPDATE | 3 | 22,537 |
| Google duplicate before due, no provider call | 5 | none | 1 | 3,426 |

Focused checks passed on disposable PostgreSQL for nine deadline tests, four
staffing acquisition tests and four Hours Log tests. Eighteen additional local
checks covered clock and wake gating, shell metadata, HTTP protocol retirement,
CSRF and flight eligibility. The PostgreSQL-backed Chromium/WebKit open-tab
cutoff and withdrawn-schedule regression also passed.

## Refresh safeguards

[#370](https://github.com/KKnFinite/NeoApps/pull/370) and [#371](https://github.com/KKnFinite/NeoApps/pull/371)
addressed repeated requests and rate-limit collisions. Door View uses the initial
rendered revision when present. Scorpion revision checks and Raiden respect the
server floor on quick returns. Keep the configured intervals and physical Sort
gates. The [browser comparison](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7973380453)
measured 11 to 8 requests and 6 to 0 rejections per engine. Compare production
results under equivalent demand before attributing savings.

## Shared weather and safety scans

[Issue #297](https://github.com/KKnFinite/NeoApps/issues/297) tracks this assessment under
[#270](https://github.com/KKnFinite/NeoApps/issues/270). The [later comparison](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7821777846)
found no repeat of the earlier closed-hours pattern in the sampled interval.
Keep the shared schedule and independent deadlines while the audit continues.

Evaluate demand-aware shared KRFD weather and cheaper safety scans. Measure
no-consumer periods from existing authorized traffic. Prove immediate first-view
freshness after idle, two simultaneous consumers, clock changes and restart
recovery. Investigate reusing unchanged shared lookups without losing exact
staffing slots, expiry, leases, outbox delivery or permission checks. Require
before/after database and provider counts, zero new presence writes or heartbeat
polls and no pilot activation.

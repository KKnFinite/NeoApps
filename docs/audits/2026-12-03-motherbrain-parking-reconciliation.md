# MotherBrain parking reconciliation · December 3, 2026

**Ready for release review.** The 58-mission, 29-tail unchanged import sent 70.0% fewer application-to-PostgreSQL bytes. At the observed import frequency the fully parked fixture projects to 542 MiB saved per Night Sort. Heavy concurrent activity reduced that to 437 MiB. A mixed-workload estimate gives 375 MiB, below the 428 MiB target but worth an estimated $1.10–$1.21 per overage month. Production verification and billing remain pending. [Issue #29 baseline](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7389894318)

## Change and safety

The importer previously sent each populated parking cell through a one-row batch. An unchanged 58-row import rebuilt the entire Sort's physical parking state, evaluated rules and synchronized alerts 58 times.

The first parking row still runs the canonical placement, validation and alert synchronization. A four-column query then reads the effective placements for this operation. For subsequent rows the importer flushes pending changes and checks the PostgreSQL transaction snapshot before reusing that result for an exact placement. Both sheets share it in their original row order. A different placement, a changed database snapshot, a local write affecting the result, or a savepoint rollback forces fresh validation. Only sheet-link metadata updates are exempted. A lone secondary slot is checked against the primary slot to which native parking promotes it. Malformed and orphaned placements use the full path. This optimization runs on PostgreSQL 13 or later.

Changes still pass through the existing placement and conflict routines at the point they occur. For example, if an inbound row creates a blocked-position alert and the outbound row resolves it, the inactive alert remains in history. The lifetime of the reused result ends with this import, including on failure. Authorization, import leases, row savepoints, polling configuration and the physical Sort-hour gates retain their existing code paths.

## Disposable PostgreSQL measurements

Baseline was `da4d94ea19dd31aa04cb5bf6e235923f08e8c798`. The full import ran with 29 arrivals, 29 departures, 29 shared physical tails, an isolated PostgreSQL 18 schema and a fixture Google reader. Each trial used real transactions. Values below are medians of three untraced trials. A fourth independent run measured peak Python allocations. A loopback TCP relay counted PostgreSQL protocol bytes in both directions, excluding TLS and IP overhead. Application process CPU includes the relay. Database CPU is user plus system time on the importing PostgreSQL backend and has limited timer resolution. [All 72 trial records](2026-12-03-parking-reconciliation-trials.csv)

| Import scenario | SQL statements, before → after | App → DB bytes, before → after | Elapsed ms, before → after |
|---|---:|---:|---:|
| No parking cells | 437 → 437 | 560,863 → 560,863 | 291 → 261 |
| 15 of 29 tails parked | 887 → 483 | 1,288,963 → 587,561 | 579 → 285 |
| Fully parked, unchanged | 1,307 → 511 | 1,968,557 → 589,689 | 1,054 → 284 |
| One real move | 1,310 → 514 | 1,969,903 → 591,035 | 1,042 → 298 |
| Conflict created and cleared in one import | 1,311 → 531 | 1,971,369 → 616,919 | 978 → 308 |
| Blocked position still occupied | 1,309 → 513 | 1,969,167 → 590,299 | 936 → 289 |
| Concurrent manual note and rule change | 1,308 → 528 | 1,968,690 → 614,240 | 937 → 310 |
| 11 unrelated external commits during import | 1,307 → 687 | 1,968,557 → 858,287 | 951 → 424 |
| All 29 tails move | 1,387 → 1,039 | 2,012,198 → 1,317,034 | 1,047 → 712 |

On the fully parked unchanged import, SQL statement text fell from 1,960,604 to 586,512 bytes. DB → app bytes fell from 8,122,398 to 1,778,005. Application CPU fell from 796.9 to 234.4 ms, PostgreSQL backend CPU from 234.4 to 62.5 ms, and peak traced Python allocations from 2,255,490 to 1,776,114 bytes. Only app → DB savings enter the Render cost calculation.

All 36 paired trials produced matching fingerprints of assignment identity and placement, notes, HOT and operator attribution, mission identities and statuses, and active and inactive alerts including acknowledgments and messages. All 58 source rows applied in each trial. The focused suites passed 156 tests. They include real separate-session manual writes, preservation of attribution and timestamps on unchanged assignments, duplicate workers, stale manual edits, transient conflicts, rollback inside a row, lease failure, and a changed arrival estimate that affects a shared parking position. The code adds no background work.

## Production calibration and release threshold

The December 1 and 2 RFD Night Sorts recorded 414 and 411 MotherBrain reader responses, averaging 412.5 per Sort. A reader response alone cannot identify parking density. To check representativeness, we used existing Render logs for three half-hour periods in each Sort (04:30, 06:30 and 08:30 UTC on December 2 and 3). We paired consecutive meter checkpoints from the same instance and worker. Of 29 complete intervals, 17 had matching full-size HTTP outcomes and Sheets reads, exclusively recognizable poll responses, and no other observed MotherBrain routes. These contained 84 full-size responses, 892 short responses and 175,799,434 metered app → DB bytes.

On the signed-in disposable poll route a not-due request used 8,656 outbound database bytes before and after. Subtracting that cost for the 892 short responses gives an estimated 2,000,932 bytes per due production import (individual intervals 1.93–2.07 MB). On the same authenticated route, baseline fully parked imports used 1,960,781 bytes and half-parked imports used 1,281,187. The corresponding candidate measurements were 630,749 and 628,621. The sample supports using a substantially parked fixture. Historical telemetry does not identify the exact number of parked tails or competing commits on each poll.

| Scenario at 412.5 reads per Sort | MiB avoided per Sort | Render overage avoided at 20–22 Sorts/month |
|---|---:|---:|
| Stable, fully parked | 542 | $1.59–$1.75 |
| Fully parked, 11 unrelated commits per import | 437 | $1.28–$1.41 |
| Half parked, signed-in route | 257 | $0.75–$0.83 |
| All 29 tails move on every import | 273 | $0.80–$0.88 |
| Planning assumption of 80% busy fully parked, 10% half parked, 10% zero benefit | 375 | $1.10–$1.21 |

The dollar estimate uses the public-internet overage rate of $0.15/GB and conservatively counts 1,024 MiB per billing GB. It depends on exceeding the included workspace bandwidth. November evidence recorded $3.75 of accrued bandwidth charges. Months with sufficient unused allowance could save $0. Neither Neon compute nor return traffic is credited as a cash saving. [Render outbound bandwidth](https://render.com/docs/outbound-bandwidth) · [November billing evidence](2026-11-22-neoapps-audit-closure.md)

**Release decision:** the cost and functional gates support owner review. Following an approved deployment, compare the existing MotherBrain outbound meter over equivalent physical Sort windows and normalize by due reader count. Compare alert and import failure rates against baseline. A parking discrepancy, missing alert transition or lost manual edit warrants reverting this application commit through the existing release process. No data migration or configuration rollback is required.

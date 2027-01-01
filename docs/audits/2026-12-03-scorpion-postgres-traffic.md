# NeoScorpion PostgreSQL traffic, issue 29

> **Historical baseline.** [#181](https://github.com/KKnFinite/NeoApps/pull/181) shipped parking reconciliation.
> [#334](https://github.com/KKnFinite/NeoApps/pull/334), [#335](https://github.com/KKnFinite/NeoApps/pull/335)
> and [#336](https://github.com/KKnFinite/NeoApps/pull/336) reduced database reads.
> The estimates below reflect the original workloads. See [#270](https://github.com/KKnFinite/NeoApps/issues/270)
> for subsequent measurements and billing limitations.

**Recommendation: hold the Scorpion cost release.** Render measured **419.59 MiB per Night Sort** from Scorpion to PostgreSQL. Dispatch live panels are the largest identified source. Repeating long SQL statements accounts for substantially more outbound traffic than reading an identical answer twice within an HTTP request. The strongest local experiment projects **$0.74–$0.98/month** at marginal Render pricing under the project's conservative billing convention, even assuming warmed database connections. Production evidence does not establish additional Neon compute savings. Investigation revision `2dde1a52d6dd68d31836f0dea7a829561686b707`.

## Production evidence

| RFD Night opening, Central | Scorpion → PostgreSQL, bytes | PostgreSQL → Scorpion, bytes | Pool check-ins |
|---|---:|---:|---:|
| December 1 | 447,604,205 | 5,556,521,043 | 9,448 |
| December 2 | 432,340,228 | 5,588,187,349 | 7,841 |

Re-aggregated unique retained Render `postgres_transfer` entries for 03:00–11:00 UTC on each closing date. These are socket counts attributed to the borrower blueprint. A check-in is a connection return. It does not identify a new connection, a SQL query or a browser. Five-minute log flushes and worker exits limit exact window attribution. Across both Sorts, 10.379 GiB flowed **into** Render from PostgreSQL. Only the opposite direction contributes to the Render egress estimates below. Vendor-portal and background borrowers belong to separate buckets. SPEAR also runs *within* the Dispatch panel and selected save paths. Its separate archive destination recorded 419,457 outbound body bytes across both Sorts and is excluded here. [Existing endpoint counts and traffic evidence](2026-12-03-night-sort-bandwidth.md)

## Which requests drive it?

Successful requests are observed counts for **both** Sorts. The final column is **modeled per Sort** by multiplying half the two-night counts by measured disposable database bytes. Production's meter cannot assign socket bytes to individual URLs. The fixture has 29 departures, 29 matching arrivals, 17 assignments and 256 prior physical visits. Each local HTTP request rechecks application scope and uses the actual Flask route and service. SQL counts are application statements. Wire bytes include PostgreSQL protocol traffic in both directions without TLS.

| Request | Production HTTP 200s | SQL/request | App → DB bytes/request | DB → app bytes/request | Modeled outbound MiB/Sort |
|---|---:|---:|---:|---:|---:|
| Dispatch live panel, critical / SPEAR-only / ordinary unchanged / after one aircraft changes | 2,821 **combined** | 50 / 54 / 66 / 68 | 89,007 / 108,523 / 118,870 / 123,209 | 120,659 / 328,609 / 335,194 / 337,648 | 119.73–165.74 |
| Fueler saves one assignment | 682 | 78 | 132,207 | 334,644 | 42.99 |
| Dispatch revision | 7,298 | 11 | 9,821 | 10,004 | 34.18 |
| Fueler live panel | 834 | 41 | 77,212 | 174,196 | 30.71 |
| Fueler initial page | 265 | 54 | 85,630 | 185,301 | 10.82 |
| Fueling Board live panel | 293 | 40 | 76,490 | 174,033 | 10.69 |
| Dispatch initial page | 118 | 80 | 131,382 | 348,062 | 7.39 |
| Fueler revision | 1,360 | 9 | 8,810 | 5,611 | 5.71 |
| Dispatcher opens one fuel entry | 144 | 41 | 64,480 | 163,782 | 4.43 |
| Dispatch changes required pounds on one flight | 176 | 27 | 44,546 | 33,699 | 3.74 |
| Fueling Board initial page | 63 | 54 | 85,057 | 185,192 | 2.56 |
| Fueling Board revision | 518 | 8 | 7,846 | 5,510 | 1.94 |

The 14,572 observed successes are counted once each. The Dispatch access log omits panel mode, client fingerprints and physical database connection identifiers. Changing all panel weights from critical to changed changes the 256-history baseline estimate from **274.88 to 320.88 MiB/Sort**, leaving **98.71–144.71 MiB** of the production total unexplained by this replay. That difference can include other routes, failures, larger inputs, connection setup and fixture mismatch. It is not a measured pool of removable traffic. Assignment resubmission was exercised locally but left unweighted because its observed mix of no-change and reassignment actions is unknown. [Machine-readable measurements](2026-12-03-scorpion-postgres-benchmarks.csv)

## Repeated SQL and whole-Sort work

The ranking below weights actual statement lengths by route frequency, assigning all panel hits to the ordinary panel for this comparison only. SQL is grouped by the first table referenced, so a join is counted once.

| Primary SQL table | MiB of statement text per modeled Sort | What drives it |
|---|---:|---|
| Fuel work states | 53.98 | Current physical work, participation and inventory across visible and competing assignments |
| Fuel assignments | 33.63 | Wide assignment/mission/fueler/truck joins across the Sort |
| Sort missions | 30.35 | Dispatch departures, matching arrivals and revision evidence |
| Sort operations | 20.84 | Resolving the operation for the authorized gateway and time |
| Fueling events | 20.81 | Performance observations, participant evidence and related reads |
| Users / Scorpion settings / account authorization state | 11.41 / 10.25 / 9.78 | Login, gateway configuration and role-sensitive reads |

* **Dispatch.** A warm ordinary panel reads 29 departures × 104 columns, 17 assignments × 133 joined columns, 29 arrivals × 58 columns, and a 98-column joined work-state result. The respective statement lengths were 8,758, 11,261, 4,833 and 8,797 bytes. Cold and warm fingerprints both use 66 statements and 118,870 outbound bytes. Fingerprints save browser HTML after the authorized projection is built. Changing one aircraft still reads the Sort. The current ordinary/critical dual rendering already shares its core context. [Dispatch context](../../app/services/neoscorpion.py) · [Panel mode selection and post-save responses](../../app/neonodes/neoscorpion/routes.py)
* **Fueler and Fueling Board.** Even an individual Dispatcher fuel entry uses the shared Fueler context. It reads the 17 assignments before filtering the visible mission, and loads physical work, parking, inbound evidence and history. Other aircraft can own the same truck or a prior physical visit. Removing their evidence would give incorrect availability. A Fueler save commits, then reads again to return the current authorized form. Of 20,317 bytes of byte-identical repeated reads on that POST, only **2,618** repeated within a single transaction. An ordinary Dispatch panel repeated 1,487 bytes. Critical, SPEAR-only, Fueler-panel, Board-panel and revision requests had **zero** byte-identical duplicate SELECTs in the measured fixture. [Fueler context and truck ownership](../../app/services/neoscorpion.py)
* **SPEAR and performance history.** The two participation queries send assignment/cycle keys to PostgreSQL multiple times to find peers, including peers outside the original report window. At 256 historical visits they account for 15.78 MiB of weighted statement text; at 1,024 they become the **largest helper at 49.15 MiB**. From zero to 256 to 1,024 visits the ordinary panel's return traffic rises from 143,504 to 335,194 to 909,110 bytes. Its outbound traffic rises from 109,718 to 118,870 to 138,197 bytes. On the Fueler panel the outbound query size stays around 77,212 bytes while the result grows to 364,757 bytes. The gateway-level learning inputs, current-Sort performance statistics and resource-history window have different eligibility rules. The local visits carry synthetic markers. [Participation queries](../../app/services/neoscorpion_participation.py) · [Observation provenance](../../app/services/neoscorpion_prof.py) · [Resource history](../../app/services/neoscorpion_resource_timing.py)
* **Unchanged revisions.** Dispatch does not build a full panel on a revision GET. It resolves the current operation, reads the authenticated scope and obtains a stable fingerprint that includes 29 × 12 arrival/tail-change values in this fixture. The largest statement texts were operation resolution (2,721 bytes), scoped authorization (1,469), mission evidence (1,344), user (1,243) and timeline (1,157). A fueling revision alone misses MotherBrain changes. Fueler already reads remaining departures and the fueling revision in one statement. Omitting authorization or replacing the digest with the latest timestamp would compromise existing behavior. [Revision computations](../../app/services/neoscorpion.py)

## Disposable experiments

1. **Reuse a departure already loaded in Dispatch.** Omitting the duplicate mission eager join from the assignment query within a single request saved **5,016 outbound and approximately 11,398 return bytes per affected panel**. Across eligible panels and initial Dispatch loads the modeled benefit is **7.03 MiB/Sort, about $0.02/month**. Statement count stayed flat. The experiment does not prove that changing the existing re-read under concurrent edits is safe. The return is too small to justify a standalone release.
2. **Broad arrival field deferral.** Rejected. SPEAR's input digest inspects mapped scalar columns. Deferring them triggered **1,305 extra scalar reads** across 29 matching arrivals, 45 per aircraft. The SPEAR-only route rose from **54 to 1,357 statements** and from **108,523 to 292,882 outbound bytes**; the request incurred a net increase of 1,303 statements. This regression belongs to the prototype. [Fields included in the SPEAR input digest](../../app/services/neoscorpion_spear_replanning.py)
3. **Send the same SELECT text once per database session.** A benchmark-only bounded prepared-statement experiment registered repeated read shapes on second use and still executed the queries with the current parameters every time. With warm reuse, a 256-history ordinary panel fell from **118,870 to 8,814 bytes** and an unchanged Dispatch revision from **9,821 to 623**. The server still returned the full current results. A separate 48-request workload of 36 revisions and 12 ordinary panels measured the cost of losing the connection, including re-registration. [PostgreSQL prepared statement lifetime and plan selection](https://www.postgresql.org/docs/18/sql-prepare.html)

| Replace the physical connection every | Baseline outbound bytes | Prepared outbound bytes | Reduction |
|---|---:|---:|---:|
| 1 request | 1,792,015 | 1,780,932 | 0.62% |
| 5 requests | 1,781,596 | 1,550,402 | 12.98% |
| 20 requests | 1,780,476 | 811,929 | 54.40% |
| 48 requests | 1,780,156 | 360,446 | 79.75% |

In the 1,024-visit run, 54 warmed requests per variant used **1,406.25 ms baseline / 1,062.50 ms prepared** of PostgreSQL backend CPU and **5.95 / 5.55 seconds** aggregate elapsed time. CPU was sampled from the same disposable PostgreSQL backend before and after each request, outside the wire counters. The Windows CPU clock has coarse resolution. Build order, planner state and fixture size limit timing conclusions. Backend CPU seconds do not establish billable Neon CU-hours.

## Original release assessment

Applying the actual route counts to warm prepared reads yields **253.95–292.26 MiB/Sort** with 256 historical visits and **256.59–304.19 MiB/Sort** with 1,024. These are conditional scenarios, not production confidence intervals. The high end assumes every panel follows the changed-aircraft path and that connections retain their prepared statements. The low end assumes all panels are critical. Connection churn can push actual savings substantially below either scenario. No savings have been realized.

At 20–22 Sorts/month and $0.15/public overage GB, reaching $1 requires **341.33–310.30 MiB/Sort** under the existing 1,024 MiB/GB convention. A decimal billing GB puts the overall optimistic range at **$0.80–$1.05**. Even that upper figure depends on 22 Sorts, the large fixture and near-perfect reuse. The previous browser-fingerprint experiment modeled at most 24.1 additional MiB if *every* panel followed the affected HTML sequence; production frequency was unavailable. Its maximum cannot be added to an incompatible all-critical or all-changed scenario as proven savings. November's paid Neon invoice recorded 166.857222 CU-hours at $0.106 and 121.181663 GB of public transfer billed at $0. No measurable reduction in active time or autoscaling has been established for this work. [Render billing categories](https://render.com/docs/outbound-bandwidth)

**Implementation recommendation.** Defer the broad prepared-statement change and the isolated join change. If comparable retained telemetry establishes the break-even workload, the first application change to validate is a narrower response after a single Fueler save. Keep the write, optimistic checks and fresh post-commit read; hydrate the selected authorized physical visit and fetch only the Sort-wide occupancy, historical ownership and totals that its controls depend on. Compare field values and rendered permissions against the existing implementation during competing truck assignments, reopened work, UPLIFT, historical visits and concurrent saves. Measure it independently from prepared statements to avoid double counting. If transport work is reconsidered, require bounded per-connection state, clean handling of rollback, connection replacement and schema changes, and equivalent query plans. Do not extend connection lifetimes to manufacture savings. Neither experiment requires a change to refresh cadence or SPEAR scheduling.

## Reproduction record

**36 focused regression tests passed** on the investigation commit. The 15 disposable PostgreSQL Dispatch tests cover simultaneous readers, fuel and inventory evidence, tail and arrival changes, stale Sorts and permission revocation. The 21 JavaScript tests cover Dispatch/SPEAR refresh behavior, draft protection, Fueler/Board updates and the physical Sort close gate.

Four completed benchmark series ran on loopback PostgreSQL using the repository's authenticated Dispatch delta fixture and independent Flask request contexts. Their 1,124 recorded HTTP responses all returned 200. The harness additionally checked successful JSON, changed mission output, selected assignment identity, the saved note and exact pounds on the changed fuel autosave where applicable. HTTP success and these assertions are benchmark evidence, not full release certification. The CSV reports medians excluding the first trial. Series r2 has zero historical visits, r3 tests field deferral at 256, r6 isolates join reuse and connection churn at 256, and r7 tests 1,024 with measured backend CPU. The local wire relay excludes TLS and IP headers. Runtime and CPU include local instrumentation overhead. No production connection, operational mutation or new telemetry was needed to run these benchmarks.

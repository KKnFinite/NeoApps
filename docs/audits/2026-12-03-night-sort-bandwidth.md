# Issue 29 · RFD Night bandwidth decisions, December 3, 2026

> **Historical baseline.** [#181](https://github.com/KKnFinite/NeoApps/pull/181) shipped parking reconciliation.
> [#334](https://github.com/KKnFinite/NeoApps/pull/334), [#335](https://github.com/KKnFinite/NeoApps/pull/335)
> and [#336](https://github.com/KKnFinite/NeoApps/pull/336) reduced database reads.
> The estimates below reflect the original workloads. See [#270](https://github.com/KKnFinite/NeoApps/issues/270)
> for subsequent measurements and billing limitations.

**First candidate for approval: MotherBrain parking reconciliation.** The repeated whole-Sort checks plus a reduction in assignment reads model to 428 MiB per Sort and $1.25–$1.38 per month. The Scorpion panel resend is reproducible, but all client HTTP traffic combined accounts for only 16.8% of the total. The 75% overall target remains unproven. [Ranked endpoint export](2026-12-03-night-sort-endpoints.csv) · [Issue 29 findings](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7389894318)

**Review baseline** `da4d94ea19dd31aa04cb5bf6e235923f08e8c798`. RFD Night opened at 21:00 Central on December 1 and December 2 and closed at 05:00 the following morning. Each observation covers [03:00, 11:00) UTC on the closing date. Production sources are existing Render metrics and retained logs. Reproduction uses local disposable fixtures.

## What Render counted

| Sort opening date | HTTP responses, including static (MiB) | Service-initiated public traffic (MiB) | Total (MiB) | Edge requests |
|---|---:|---:|---:|---:|
| Dec 1 | 372.91 | 1,793.33 | 2,166.23 | 60,123 |
| Dec 2 | 335.81 | 1,718.26 | 2,054.06 | 50,179 |
| Both | 708.72 | 3,511.59 | 4,220.30 | 110,302 |

Totals use the service metric. The two source columns are sums of the dashboard’s rounded hourly values. Its WebSocket and Private Link categories showed zero at displayed precision. Render labels the metric MB. Nine small hourly samples converted back to whole bytes at 1,048,576 bytes per unit within float rounding, so this report uses MiB for comparisons with socket bytes. Dollar scenarios below assume 1,024 MiB per billing GB. The public rate is $0.15 per overage GB. A decimal billing GB would make the dollar estimates about 7% higher. [Render metric definitions](https://render.com/docs/service-metrics) · [Render billing](https://render.com/docs/outbound-bandwidth)

| Hour ending, UTC | Dec 2 HTTP MiB | Dec 2 service MiB | Dec 3 HTTP MiB | Dec 3 service MiB |
|---|---:|---:|---:|---:|
| 04:00 | 24.24 | 193.12 | 44.88 | 199.76 |
| 05:00 | 103.83 | 344.29 | 77.40 | 295.08 |
| 06:00 | 106.37 | 330.87 | 98.00 | 341.00 |
| 07:00 | 92.06 | 385.29 | 78.19 | 352.41 |
| 08:00 | 28.61 | 245.10 | 34.24 | 268.02 |
| 09:00 | 5.34 | 156.50 | 2.97 | 139.00 |
| 10:00 | 7.79 | 135.31 | 0.13 | 121.98 |
| 11:00 | 4.67 | 2.85 | 0.00 | 1.01 |

**Browser and programmatic HTTP clients together accounted for 16.79%**. Static downloads are included in that figure. Removing every HTTP response body would still leave most of the transfer. Going from 2,110.15 to **527.54 MiB per Sort** requires saving 1,582.61 MiB. At 20–22 comparable Sorts per month the marginal value of meeting that target is **$4.64–$5.10/month**. There is no measured billing change in this review.

## Database transfer by borrower

The existing PostgreSQL socket meter attributed **3,405,459,005 bytes** from the application to the database across the two Sorts (3,247.70 MiB). This is about **77.0% of total Render outbound** and **92.5% of service-initiated traffic**. Remaining service-initiated transfer is approximately **263.89 MiB** across both Sorts. This difference includes other destinations, packet accounting and timing differences. It cannot all be assigned to an API. The separately reported PostgreSQL result traffic travels into Render and can matter to Neon transfer charges. Counting those results again as Render outbound would double count traffic in the wrong direction.

| Node or service | Dec 1 app → DB MiB | Dec 2 app → DB MiB | Share of all Render outbound | DB → app GiB, both | Pool returns, both |
|---|---:|---:|---:|---:|---:|
| neomotherbrain | 795.09 | 824.40 | 38.37% | 7.657 | 10,898 |
| neoscorpion | 426.87 | 412.31 | 19.88% | 10.379 | 17,289 |
| neosektor | 239.33 | 190.98 | 10.20% | 0.318 | 32,206 |
| background | 49.02 | 54.51 | 2.45% | 0.195 | 10,234 |
| neoraiden | 55.39 | 45.08 | 2.38% | 0.493 | 1,316 |
| shared | 42.45 | 7.11 | 1.17% | 0.144 | 2,732 |
| neosubzero | 8.12 | 34.44 | 1.01% | 0.069 | 1,389 |
| neoermac | 22.30 | 17.04 | 0.93% | 0.105 | 1,338 |
| neorain | 12.21 | 3.96 | 0.38% | 0.060 | 452 |
| neostaffing | 3.94 | 3.16 | 0.17% | 0.017 | 261 |
| NeoGateway | — | — | — | — | — |

NeoGateway had no separate borrower bucket in these samples. Auth, portal and other blueprints can fall under shared. Borrower labels are assigned on checkout. Five-minute summaries are emitted on check-in, so some bytes cross window boundaries or stay unreported on worker exit. Connection setup and pre-ping are included. Neither this meter nor Render exposes PostgreSQL socket bytes per HTTP endpoint retrospectively. The node and route rankings use separate units. [Passive meter](../../app/services/database_transfer.py)

## Disposable reproductions

| Request and fixture | SQL statements | SQL statement text bytes sent | Response bytes before compression | gzip bytes |
|---|---:|---:|---:|---:|
| MotherBrain initial import, 29 inbound + 29 outbound | 650 | 740,145 | 188 | 124 |
| Same early heartbeat, lease says not due | 5 | 4,597 | 21 | 41 |
| Same source, next due import | 437 | 558,130 | 188 | 124 |
| Scorpion panel, 29 departures, cold fingerprints | 61 | 105,421 | 474,521 | 22,544 |
| Same panel, valid warm fingerprints | 61 | 105,421 | 10,197 | 2,570 |
| Same panel, one changed tail | 64 | 111,187 | 62,601 | 11,034 |
| Unchanged critical-only response | 47 | 84,792 | 1,316 | 528 |

MotherBrain numbers measure the poll-execution service with isolated Google doubles. Response bytes for those three rows describe the service result serialized by the fixture. Scorpion uses authenticated Flask requests. SQL counts include transaction control. The statement sizes come from psycopg2 after parameter binding and exclude the TCP/TLS protocol and result rows. Fixture gzip is level 6. An independent live edge check confirmed actual identity/gzip/Brotli body sizes of **5,389 / 1,831 / 1,821** bytes on a JS asset and **10,630 / 2,953 / 2,853** bytes on the login page. Both used content negotiation. Historical signed-in endpoint bytes cannot be derived by applying either compression ratio to every route.

On the identical due import, statements selecting missions accounted for 297,964 bytes, tail state 140,766, native overrides 39,054 and parking 34,771. Two directions already prefetch mission and sheet-link dictionaries. Each row still goes through savepoint isolation, the outbound identity lock, source-authority checks and parking reconciliation. A hash of Google inputs alone could miss a concurrent local edit. [Import path](../../app/services/google_motherbrain_live_missions.py)

Scorpion already transmits reusable mission references. It renders and hashes the authorized fragments before deciding what HTML to omit. A changed mission can carry controls and details, and an empty or invalid client manifest cannot reuse old markup. Transporting a warm panel used 89% fewer compressed bytes than a cold one in this fixture while sending exactly the same amount of SQL. The access log omits query flags and fingerprint headers, so a large response alone cannot tell us whether the cause was a cold client, a legitimate large change or a fallback. [Server fragments](../../app/services/neoscorpion_dispatch_fragments.py) · [Browser update selection](../../app/static/js/neoscorpion_fuel_dispatch_live.js)

Raiden returned 161,391 raw / 6,657 gzip bytes for its complete changed 52-mission state. A repeat with its ETag returned 304 and zero body bytes. The fixture rendered 78 mission rows for 52 distinct missions. One arrival row alone was 294 gzip bytes. SubZero's authenticated 29-aircraft Outbound page was 180,462 raw / 13,152 gzip bytes, and Pretreat was 406,277 / 16,543. One aircraft’s markup was 1,198 and 2,105 gzip bytes, respectively. These row-only sizes omit order, removals, permissions, summary changes and fallback metadata. They indicate a design opportunity rather than measured production savings. These HTML-only comparisons used the apps' in-memory fixtures. [Raiden state route](../../app/neonodes/neoraiden/routes.py) · [SubZero workspace reconciliation](../../app/static/js/neosubzero_operations.js)

## Why unchanged parking and Dispatch still cost bandwidth

An additional 58-mission PostgreSQL replay set a valid parking location on every inbound and outbound source row, using the same 29 physical tails. Introducing the locations required 1,381 statements and 1,996,705 statement bytes. Re-reading identical values twice required **1,307 statements and 1,960,604 bytes per import** on both runs. All 58 mission rows applied. The heavier fixture explains why empty-parking measurements understate this path.

| During one identical parked import | Calls | Statements | App → DB query text bytes |
|---|---:|---:|---:|
| Assign or verify an individual tail and lane | 58 | 348 | 596,535 |
| Rebuild all tail rows for physical validation | 58 | 232 | 511,850 |
| Re-evaluate physical parking rules | 58 | 174 | 218,660 |
| Reconcile parking alerts | 58 | 58 | 73,486 |
| Rest of the import, including row savepoints | — | 495 | 560,073 |

The importer passes one parking row to a batch helper, which rebuilds the full tail list and validates and reconciles the entire Sort after every call. The last three repeated helpers account for 803,996 bytes. Doing those checks once on this unchanged fixture would avoid approximately **790,134 statement bytes per due import**, before protocol overhead. This is a computational estimate from the existing call trace. Repeating the whole import also showed that the existing unchanged-assignment protection still performs its integrity checks. [Parking import implementation](../../app/services/google_motherbrain_parking.py) · [Assignment and occupancy checks](../../app/services/parking_plan.py)

A signed-in Chromium replay isolated a second source of transfer. All 29 mission identities and fuel values stayed fixed. Each ordinary revision in this experiment advanced only the synthetic Sort revision.

| Actual browser sequence | Reusable panel fingerprints sent | Raw response bytes | gzip equivalent |
|---|---:|---:|---:|
| Ordinary update after opening Dispatch | 32 | 10,197 | 2,575 |
| Timed SPEAR refresh | 0 SPEAR fingerprints, 61 SPEAR pieces returned | 32,432 | 3,927 |
| Next ordinary update | 1 | 461,789 | 20,491 |
| Following ordinary update | 32 | 10,197 | 2,574 |

Applying an operational panel clears the SPEAR fingerprints. The next timed SPEAR response consequently supplies child regions again. On replacement the client invalidates the parent mission and truck fingerprints, even for otherwise identical aircraft. The next ordinary revision has almost nothing it can safely reuse. This is a demonstrated reason for recurring large panels. Historical route logs combine all modes, so the exact production frequency of this sequence is unknown. The existing fragment limit was not reached in the reproduction. [Browser invalidation and refresh](../../app/static/js/neoscorpion_fuel_dispatch_live.js) · [Fragment ownership](../../app/services/neoscorpion_dispatch_fragments.py)

## Workload and verification boundaries

Render completed **six deployments during the first window and seven during the second**. The last release in the second Sort was `da4d94ea` at 08:44 UTC. Treat these two Sorts as a workload baseline spanning several revisions. Neither traffic from cold sessions nor transfer caused by individual releases can be isolated retrospectively. Use equal display-hours, active missions, dispatch actions, due imports and deployment counts for the eventual comparison.

The scope, cadence and draft-handling JavaScript suites passed **30/30**. They cover revision sharing and isolation, Raiden refresh and retry behavior, Scorpion operational versus SPEAR refresh, and DUCC draft/conflict behavior. The additional local Chromium sequence and PostgreSQL measurements completed successfully. No production operational records were used for testing. No release or scheduling change was made. November's existing invoice evidence lists 121.18 GB of Neon public transfer with a $0 transfer charge. A reduction in Render outbound or SQL text alone does not establish Neon compute-hour savings.

## Endpoint ranking and the static-asset gap

The complete export covers **110,355 Gunicorn access records**, including every page of app logs for both windows. It distinguishes 186 observed method/route combinations and lists the 332 current URL templates with zero observed records. The 503 current Flask URL templates were checked against those records. Unmatched requests have their own bucket. The edge counted 110,302 requests. Edge and origin populations differ by 53 net requests, so the two counts are reported independently. [Complete endpoint ranking with per-Sort counts, bytes, status and size distribution](2026-12-03-night-sort-endpoints.csv)

| Origin body rank | HTTP group | Requests, both | Dec 1 origin MiB | Dec 2 origin MiB | Both origin MiB |
|---:|---|---:|---:|---:|---:|
| 1 | Scorpion | 16,604 | 353.12 | 326.57 | 679.69 |
| 2 | Raiden | 1,355 | 88.13 | 75.63 | 163.76 |
| 3 | SubZero | 1,310 | 17.11 | 73.79 | 90.90 |
| 4 | Sektor | 33,124 | 32.42 | 28.26 | 60.68 |
| 5 | Rain | 436 | 38.24 | 14.22 | 52.46 |
| 6 | Ermac | 1,353 | 29.42 | 21.99 | 51.42 |
| 7 | Staffing | 257 | 6.76 | 4.17 | 10.94 |
| 8 | Shared / account | 2,075 | 4.89 | 2.72 | 7.61 |
| 9 | MotherBrain | 9,398 | 2.16 | 3.61 | 5.77 |
| 10 | NeoGateway / portal | 208 | 2.85 | 1.50 | 4.34 |
| 11 | Static and PWA | 44,186 | 2.06 | 1.59 | 3.65 |
| 12 | Unmatched | 36 | 0.00 | 0.00 | 0.01 |
| 13 | Health | 13 | 0.00 | 0.00 | 0.00 |

| Rank | Endpoint | Requests, both | Origin MiB | Responses ≥256 KiB |
|---:|---|---:|---:|---:|
| 1 | GET `/neoscorpion/fuel-dispatch/live-panel` | 2,821 | 531.79 | 638 |
| 2 | GET `/neoraiden/state` | 1,314 | 156.62 | 0 |
| 3 | GET `/neosubzero/operations` | 277 | 88.20 | 125 |
| 4 | GET `/neoscorpion/fuel-dispatch` | 131 | 75.96 | 118 |
| 5 | GET `/neoermac/door-view/state` | 717 | 24.31 | 0 |
| 6 | GET `/neorain/inbound/revision` | 260 | 22.24 | 77 |
| 7 | GET `/neoermac/door-view` | 259 | 20.55 | 0 |
| 8 | GET `/neosektor/ballmat/state` | 6,864 | 15.41 | 0 |
| 9 | POST `/neoscorpion/fueler/assignments/<int:assignment_id>` | 686 | 12.65 | 0 |
| 10 | GET `/neoscorpion/fueler` | 322 | 12.52 | 0 |
| 11 | GET `/neorain/inbound` | 37 | 12.24 | 37 |
| 12 | GET `/neoscorpion/fueler/live-panel` | 834 | 9.19 | 0 |

Scorpion's live-panel route returned HTTP 200 on all 2,821 requests. Of those, 2,178 were at least 64 KiB at the origin, including 638 at least 256 KiB. Raiden state returned 924 full boards, 387 empty 304s and three 429s. Its changed board is the unit to target. SubZero Operations returned 277 pages, 125 at least 256 KiB. Its current browser fetches a complete HTML document and extracts the workspace. This is a transfer cost even when navigation never occurs. DUCC accounted for only four UCC GETs and three revision checks here.

**Static file bytes are missing from the historical origin measurement.** The generic static route logged 39,670 requests: 19,139 HTTP 200s, 20,418 HTTP 304s and 113 HTTP 404s. The successful responses recorded zero body bytes, and the 23,391 logged bytes match the error bodies. Gunicorn also groups every static filename under one route. Render returned no per-request edge logs in a busy test interval. Its HTTP bandwidth metric lacks a path dimension. Consequently the precise compressed ranking of all routes, static versus dynamic wire totals, and database bytes per endpoint are unavailable retrospectively. The table's static/PWA bytes chiefly measure service-worker and manifest responses. Billing for static files is already included in the 708.72 MiB HTTP column above. A verified live `neoraiden.js` download delivered 1,821 Brotli bytes.

For a follow-up measurement, capture encoded bytes on an existing authorized desktop/mobile session using a local browser trace that retains only template/asset type and byte counts. Compare first and repeat loads. Any approved diagnostic should add counters only to existing requests, exclude headers, identities, bodies and query strings, and avoid sending a browser beacon. Static is the largest unknown within HTTP. The service worker uses network-first fetching with a cached fallback, and the server already marks the configured versioned assets immutable. Leave operational pages and sensitive responses out of any asset-cache proposal.

## External integrations

| Existing transport meter | Dec 1 | Dec 2 | Counted outbound body, both |
|---|---:|---:|---:|
| MotherBrain mission Sheets reads | 414 responses | 411 responses | 0 bytes |
| Staffing Hours Log observed sessions | 24 responses | No emitted summary | 0 bytes in the captured summaries |
| FROST archive | 257 requests | 278 requests | 14,747,502 bytes |
| SPEAR archive | 510 requests | 699 requests | 419,457 bytes |

The 849 Sheets responses lacked declared response-body lengths. A zero-length request body still has a URL, authentication and protocol overhead. These counters cannot establish every Hours Log write or its success. The archive meters counted 15,650,638 incoming body bytes across both categories. Their outbound bodies account for **14.46 MiB**. After subtracting those declared bodies from the approximate non-PostgreSQL service remainder, **249.43 MiB remains unassigned**, including TLS/protocol differences, unmetered provider requests and boundary skew. Flight API and weather traffic do not have complete destination wire metering here. Downloaded weather and database results are inbound to Render. No saving is assigned to retiring any integration. [Archive meter](../../app/services/archive_transfer_diagnostics.py) · [Sheets meter](../../app/services/google_diagnostic_transport.py)

## Original proposals and estimates

Estimates use 20–22 comparable Sorts/month at marginal overage pricing. At 20 Sorts a change needs to remove **341.33 MiB/Sort** to exceed $1/month. At 22 it needs **310.30 MiB/Sort**. The historical invoice cannot establish the realized value of a future change.

| Priority | Proposed change | Volume model per Sort | Marginal monthly savings |
|---|---|---:|---:|
| 1 | MotherBrain unchanged parking import. Reuse verified transaction-local parking inputs and perform whole-Sort reconciliation once when all effective placements and dependencies are unchanged. | At the observed 412.5 Sheets sessions/Sort, eliminating 57 repeated checks on the measured fixture would avoid **311 MiB**. Also eliminating half the measured assignment-query bytes would bring this to **428 MiB**. | **$0.91–$1.00** for final checks alone. **$1.25–$1.38** for the combined candidate. |
| 2 | Scorpion database reads. Select the fields needed by each authorized refresh mode. Reuse request-local state and short-circuit only against a complete, server-verified generation. | Cold and warm fixtures each sent 105,421 statement bytes. Halving the **entire** Scorpion DB bucket would save **210 MiB**. A 75% node-wide cut would save **315 MiB**. Route-only savings could be substantially lower. | **$0.61–$0.68** at 50%. **$0.92–$1.01** at 75%. Treat those as node-level targets until a route replay supports them. |
| 3 | Scorpion browser. Preserve distinct operational and recommendation fingerprints across successful swaps. Refresh just the changed child and refresh signed action references. | Reproduced difference **17,916 gzip bytes** per affected follow-up panel. Even applying it to every observed panel gives **24.1 MiB/Sort** at this fixture size. Actual eligible frequency is lower. | **Up to $0.07–$0.08** in that scenario. Worth pairing with the Scorpion database work. |
| 4 | Sektor. Profile the authenticated version lookup and shared scope reads on existing requests. Do not relax rate limits or slow routing updates. | Driver Routing version produced 16,613 small responses. A hypothetical 50% cut across **all** Sektor DB egress saves **108 MiB/Sort**. | **$0.32–$0.35** at 50%. Sektor's entire measured database bucket is worth at most **$0.63–$0.69**. |
| 5 | Raiden changed-state replies. Carry changed mission IDs, removals, ordering and overview deltas with an authorized full-board fallback. | At 462 changed boards/Sort, substituting a single departure's 554 gzip bytes for the 6,657-byte fixture board would save **2.69 MiB/Sort** before metadata. The 387 existing 304s already have no body. | **About $0.008–$0.009** in this scenario. |
| 6 | SubZero Operations. Piggyback changed aircraft, shared ramp/order and permission state on the existing refresh. Use the full workspace on scope or Sort changes. | Assuming *every* one of the 277 Operations GETs could use one changed row yields **1.58–1.91 MiB/Sort**, using Outbound and Pretreat fixture sizes. Initial loads still need the page. | **Under $0.01** in this scenario. |
| Measure first | Static assets. Establish warm/cold encoded transfer by asset and whether the same immutable content is repeatedly requested. | All client HTTP including static averaged **354.36 MiB/Sort**. Even saving half of *all HTTP* saves just **177.18 MiB/Sort**. | **$0.52–$0.57** at half. Static alone has no supportable dollar estimate yet. |

The parking calculation treats each metered mission-reader session as an import of the local fixture's size and parking density. Actual sheet mixes, manual reads, failures and changed placements can reduce that yield. The second part of the estimate is a sensitivity assumption, not an implemented result. First compare a candidate with identical input, mixed changes, swaps, rule edits and conflicts on disposable PostgreSQL. Count the retained placements, revisions, alert history and SQL bytes. Keep per-row error isolation, lock/recheck behavior, source precedence and the original changed-row path until equivalence is demonstrated.

For Scorpion, measure full, critical and SPEAR-only modes separately. Discard an old fingerprint on any unverified content, authorization, gateway or Sort change. Validate fuel edits from two operators, drafts during refresh, truck and mission identity, post-save immediacy, key ordering and reconnect fallback. Avoid a cache shared across users. The Scorpion two estimates affect distinct network directions at Render, but a production replay must establish that the same traffic has not been counted twice within either estimate.

For the smaller nodes, Rain already checks a revision and updates the board in place. Its inbound revision returned 77 large origin bodies. Ermac Door View returns an unchanged response before constructing operational state, while its changed responses still carry door and pull data. Staffing attendance accounted for 14 page GETs. Gateway and shared account routes had much smaller origin volume. None has a demonstrated standalone $1/month change. Preserve role-specific data, canonical mission IDs and immediate saves. The background workers sent 51.76 MiB/Sort on average, worth at most $0.17/month of Render transfer even if eliminated entirely. Recovery and archive scheduling are outside the proposed changes.

**Decision on 75%.** Cutting all HTTP by half would still require cutting **86.5% of all measured database-bound bytes** to reach 75% overall, at unchanged residual traffic. Even halving the entire MotherBrain and Scorpion database buckets plus halving all HTTP would save about **792 MiB/Sort (37.5%)**. Start with the parked-import fixture and measure render-to-database bytes, rather than committing to a 75% outcome without evidence. Gate any later release on equivalent-workload byte reductions, immediate authorized reads and saves, correct concurrency and drafts, and zero automatic requests before opening, at/after physical close, on wake or during retry. Preserve refresh intervals. Recheck with existing passive counters after two comparable Sorts and separate billing from the technical result.

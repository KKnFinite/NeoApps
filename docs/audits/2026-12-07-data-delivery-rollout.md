# NeoApps Data Delivery pilot and expansion

[Issue #87](https://github.com/KKnFinite/NeoApps/issues/87) was cancelled on December 17.
This historical record preserves the December 7 preflight and cost comparisons.
The earlier activation and expansion instructions are superseded. Use canonical
direct reads. The [task register](../task-register.md) tracks current work.

## December 7 Ermac preflight

The planned window was December 7 at 21:00 through December 8 at 05:00 Central.
The following observations describe the preflight only.

| Gate | Verified at Sunday preflight |
| --- | --- |
| Production release | `b5b96c4201d0c24ab612d05e6b275857ef44ea21` on Render. Matching PostgreSQL release receipt and HTTP 200 health. AutoDeploy waits for CI. Render pre-deploy verifies the receipt read-only. |
| Process ownership | One Starter instance with two Gunicorn workers. Both deadline peers and shared private directories passed the on-host verifier. One scheduler lock was held. The operational identity is restricted and migration credentials are absent from the Gunicorn processes. The preceding commissioning verified the separate archive identity and exact grants. |
| Activation and rollback controls | Shared service-owned marker directory is writable, `.canonical-direct` is present, and `.snapshot-enabled` is absent. There are zero lifecycle states, transitions and capsules. Production still serves direct reads. |
| Effective settings | Five-second minimum between demand-driven snapshot rebuilds. Fifteen minutes for qualifying grace and protected reopen. Existing screen intervals in seconds are Upcoming Pulls 15, Building Lineup 60, View Outbound 30, and Door View 30. The 30-second unchanged-projection reuse bound is separate from these settings. |
| Capacity | Sunday five-minute samples on the commissioned host ranged from 330.7 to 343.5 MiB on a 512 MiB limit. Peak observed CPU was 0.00132 cores in that idle interval. These samples measured idle headroom only. |

## Cost comparison

| Existing control metric | November 30 Night | December 3 Night |
| --- | ---: | ---: |
| Missions | 61 | 57 |
| Ermac app to PostgreSQL, MiB | 21.4 | 25.3 |
| Ermac PostgreSQL to app, MiB | 61.7 | 68.8 |
| Ermac connection check-ins | 741 | 887 |
| Ermac successful GETs (200 or 304) | 506 | 615 |
| Ermac successful origin bodies, MiB | 24.34 | 29.14 |
| Ermac successful GET p95 | 172.6 ms | 167.6 ms |
| Render outbound, provider MB | 2,155.27 | 1,458.64 |

November 30 matched the weekday. December 3 reflected the MotherBrain parking change.
The December 6 worker change also affects comparability. Origin response bodies are before edge compression. PostgreSQL replies travel into Render and are distinct from its outbound costs. The pool meter counts check-ins. Historical exact SQL counts and client paint times are unavailable. Hourly project CU-hours still need a usable provider export. Do not infer compute or bill savings from a query count.

The existing two-worker disposable workload reduced operational SQL by 86.1%, app-to-PostgreSQL traffic by 37.5% and PostgreSQL replies by 63.7%, with unchanged checkouts. Its last affected viewer received a changed row 1.27 seconds later. These results informed the original pilot decision. These figures are local evidence and cannot be multiplied by other nodes' traffic as if measured for those nodes.

## Historical sensitivity estimate

As a sensitivity check, a 25% reduction across the three measured December 3 priority DB buckets would remove about **205 MiB per comparable Sort**. At 17–18 RFD Night Sorts per month and the audit's $0.15 per marginal overage GB convention, that is roughly **$0.51–$0.54 per month** in Render transfer, if all saved bytes were billable. This is a scenario, not a validated projection. Capture each package's marginal effect on the same workload before combining it. Never add query-text compression to projection savings for statements the projection already removed. Estimate Neon compute separately only after comparing actual CU-hours and wake-ups. Billing allowances can make the cash saving zero.

### Evidence

- [Production commissioning receipt](https://github.com/KKnFinite/NeoApps/issues/87#issuecomment-7467875796)
- [Production commissioning and rollback runbook](https://github.com/KKnFinite/NeoApps/blob/b5b96c4201d0c24ab612d05e6b275857ef44ea21/docs/neoermac-production-commissioning-87.md)
- [Prior workload and lifecycle evidence](https://github.com/KKnFinite/NeoApps/blob/b5b96c4201d0c24ab612d05e6b275857ef44ea21/docs/neoermac-writer-contract-87.md)
- [December 1–2 bandwidth and endpoint evidence](2026-12-03-night-sort-bandwidth.md)
- [Scorpion route and database experiments](2026-12-03-scorpion-postgres-traffic.md)

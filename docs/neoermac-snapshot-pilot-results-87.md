# NeoErmac snapshot pilot validation (#87)

## Decision

**HOLD production activation.** The prototype reduces repeated operational database work at larger viewer counts. Keep the read/write authority on Neon and keep this branch isolated. Before activation, agree on the historical final packet and archive contract, confirm the completion policy, and repeat the benchmark with production-like workers and a populated Door/ULD workload.

## Method

- One isolated Windows WSGI application process with four request threads. The Windows Job Object capped the process at approximately half a logical CPU and 512 MiB of job memory. PostgreSQL and the loopback HTTP driver ran outside that cap. This measures the application, separate from Render's Linux process model, TLS, proxy, and existing background worker overhead. [Windows Job Object CPU limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_cpu_rate_control_information) · [Windows Job Object memory limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information)
- Same disposable PostgreSQL schema, one midnight-spanning Sort, 60 departures, 10 synthetic authenticated accounts, and the same screen/role distribution for direct baseline reads and the pilot. The one-viewer tier used Upcoming Pulls. Other tiers rotated among all four screens. Each tier issued four waves at a five-second target cadence, with one committed flight-number edit before wave three. A wave joined all in-flight HTTP calls before starting the next. This sample is a burst comparison, with limited populated lineup and ULD activity.
- Clients sent the established revision, common lookup version and row manifest where the browser would fit it within its request-line budget. HTTP bytes are response-body bytes. A TCP relay counted PostgreSQL bytes in both directions, including protocol traffic. SQL statement classification matches operational table names. It separates this work from residual authorization, current operation and refresh-setting reads without treating the latter as free.
- CPU is application process CPU divided by wall time and the CPU cap. RAM is process peak working set, inclusive of both publisher and viewer handling. Snapshot files are reported separately from RAM, so a small disk footprint does not prove per-snapshot heap use. Freshness is the slowest observed changed-revision response after the committed edit among responses in the measured waves.

## Measured results

All 744 requests per variant returned HTTP 200. Arrows show baseline → pilot. Each tier had an equal number of HTTP requests on both variants.

| Viewers | Requests per variant | SQL | Projection SQL | PostgreSQL wire MiB | HTTP body MiB | p95 ms | CPU of cap | Peak app MiB | Pilot file publications |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 4 | 42 → 56 | 12 → 12 | 0.16 → 0.19 | 0.004 → 0.003 | 528 → 819 | 5.8% → 7.5% | 149.0 → 149.7 | 2 |
| 10 | 40 | 440 → 462 | 126 → 66 | 1.77 → 1.48 | 0.479 → 0.434 | 1,396 → 1,122 | 17.2% → 15.3% | 172.6 → 163.9 | 11 |
| 25 | 100 | 1,122 → 1,040 | 324 → 90 | 4.50 → 3.03 | 1.334 → 1.243 | 1,566 → 1,619 | 28.3% → 26.9% | 162.8 → 163.2 | 17 |
| 50 | 200 | 2,240 → 1,924 | 646 → 94 | 9.00 → 5.33 | 2.695 → 2.500 | 2,599 → 2,204 | 49.1% → 42.6% | 172.6 → 166.3 | 19 |
| 100 | 400 | 4,500 → 3,706 | 1,300 → 104 | 18.08 → 9.96 | 5.540 → 5.166 | 4,392 → 2,965 | 85.8% → 66.7% | 164.0 → 167.7 | 24 |

At 100 viewers, projection SQL fell by 92% and total SQL by 17.6%. PostgreSQL wire traffic fell by 44.9%. Unchanged rounds used 850 → 911 total statements, including 100 → 12 projection statements. The shared validations account for the pilot's remaining projection statements. The cold/changed rounds explain the overall SQL improvement.

There were 400 → 424 connection checkouts and 4 → 5 physical connection opens. Authorization and scope reads still occur per viewer. The publisher briefly uses a separate connection for its read-only transaction. Six files occupied 390,001 bytes at end of trial. Peak app memory changed by +3.6 MiB. The highest pilot working-set peak across all tiers was 167.7 MiB. The largest paired increase in process peak was +3.6 MiB. The short test cannot establish a sustained 400 MiB ceiling or isolate snapshot-specific heap use.

The latest changed response arrived 4.02 s after the edit on baseline and 2.59 s on the pilot. The baseline returned 100 changed responses in that wave, including unchanged screen contents. The pilot returned 25 changed responses on the affected View Outbound screen. This timing measures response arrival after the test edit, not worst-case display freshness. Missed hints use five-second demand revalidation and a 30-second forced projection for unchanged source fingerprints. Actual exposure is those bounds plus the viewer cadence and load/queue delay. Cap usage was 66.7% in this 100-viewer burst. An earlier exploratory 100-viewer run consumed about 86% of the cap with a different load setup. A longer production-like run is required for the sustained CPU gate.

At one viewer, the pilot increased total SQL. Small-cohort revalidation and authorization costs can exceed the work saved. The pilot's benefit at higher concurrency is concentrated in cold and changed reads, not request elimination during live operation. Finalized browser tabs are the part that stop requesting altogether.

## Functional evidence

- Authenticated Chromium desktop and mobile WebKit exercised Upcoming Pulls, Building Lineup, View Outbound and Door View. All four received a final packet, stopped state requests, stayed frozen through visibility/resume and a subsequent committed change, and discovered reopening on explicit reload. Browser tests began inside the previous evening's Sort and observed zero automatic state requests after the physical closing boundary. The JavaScript controller test also covers overlapping Gateway windows.
- PostgreSQL tests covered complete and empty candidate sets, an added mission, cancellation, a cleared milestone, missing Master materialization, outstanding ULD demand, stale operation scope, gateway isolation, rollback, and recovery after a lost file or an independent SQL write without an ORM hint. Warm View Outbound reads were checked for zero projection-table SQL. Independent processes reused and invalidated the same private file.
- An unauthorized/revoked Door request could not read a warm snapshot. Two viewers with the same door scope did not receive each other's private outside-scope ULD activity. Two editor sessions received distinct session CSRF form tokens, with neither token stored in the shared Upcoming Pulls file.
- Focused JavaScript suite passed 45 tests. Two independent SQL budget expectations also failed on the starting main SHA: Lineup unchanged measured 7 SELECTs against an exact expectation of 8, and Attendance GET measured 22 against a cap of 21. They were left out of scope.

## Design gates before a production canary

1. Agree on how a missing departed/no-return milestone, canceled last flight, missing materialized Master departure, and outstanding pull or ULD work affect finality. Current choices are conservative, and a missing required time keeps the pilot live. A canceled final flight can make the workset empty.
2. Have MotherBrain record and authorize node-scoped lifecycle transitions and durable finalized data using an approved archive design. Preserve the exact final artifact through rollover, worker death and deployment. A manual read of an eligible current Sort and a browser holding its received packet work today. The prototype deliberately leaves historic replay of the exact final artifact unfinished.
3. Repeat demand, performance and recovery tests under the Render-like Linux/Gunicorn worker layout with real lineup complexity, multiple sorts and a longer continuous run. Check the authorization and scope path first where warm residual SQL or CPU remains material. Consider sharing more revision work behind the same authorization boundary rather than caching grants.
4. If approved, use one Ermac canary with a rollback to existing authorized state handlers and live-update settings. Keep other nodes on their current paths until each authorization mask and completion predicate is approved. Do not derive Neon-billed savings from these loopback measurements.

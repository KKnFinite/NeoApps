# NeoApps data delivery and node finalization (#87)

Status: isolated design and NeoErmac prototype. Production decision: HOLD pending owner approval and the gates below.

## Authority and read inventory

| Surface | Canonical operational inputs | Authorization / presentation boundary |
| --- | --- | --- |
| Ermac Upcoming Pulls | Sort departures, Master Schedule, Building Lineup, Door Pull evidence, parking | Node/view permission, editable/read-only markup, existing receipt and draft handling |
| Building Lineup | Gateway lineup, departure choices and planned pull times, effective Sort | Node/view/edit permission, shared read payload, existing versioned save and common lookup delta |
| View Outbound | Sort departures and arrivals, schedules, tail presence, parking, lineup and pull completion | Node/view permission, canonical mission keys and existing row delta |
| Door View | Selected and supervised doors, lineup and pull evidence, ULD demand and On The Way events | Fresh supervision and edit permission, selected-door view plus private requester-specific ULD activity |
| MotherBrain | Sort creation, current-window selection, missions, parking, imports and cancellation; departure milestones also originate in Rain and other operational writers | Scope authority stays at existing entry points. MotherBrain owns lifecycle coordination; each node supplies a completion policy. |
| Raiden, Rain, Scorpion, SubZero, Sektor, Staffing | Shared missions and physical tails, parking, verified fuel and visits, treatments, CAN/ULD and staffing/attendance respectively | Require independently approved authorization shapes. Rain Load Planner rows depend on fresh staffing identity and assignment. Do not reuse full Rain projections for that workspace. |

Existing state routes authenticate before reading operational state. The lightweight request policy combines gateway/node authority and current operation resolution, but a no-change response still computes a database revision. The browser refresh controller uses the configured physical windows. Existing archive and security workers run independently. Explicit editing, form validation, CSRF, version checks, and retention continue through their existing authorities.

## Publication and delivery

- Scope by gateway, canonical operation (including Sort date and name), node, screen, and effective presentation/authorization inputs. A content version is an opaque validator, never an authorization token. Use request-independent sanitized data plus the existing delta encoders. Keep session, CSRF, draft state and authorization outside the file.
- The pilot uses bounded private files on the application host, with a same-filesystem atomic replacement and OS advisory lock. A memory-only dictionary would duplicate across workers and lose cross-worker coalescing. A bounded memory front cache adds invalidation work and is deferred. No Redis, persistent disk, public static directory, or separate instance.
- Fresh authentication, session revocation, gateway and action authorization run before a lookup. Door supervision is resolved for the request. Do not write a broader payload to the wire even when the internal publisher can see it. Private/no-store on pilot responses. Archive access must pass independent authorization.
- An ORM post-commit hint invalidates the instance's private Ermac cache. Demand revalidates existing revision inputs after five seconds and reprojects after at most 30 seconds of active demand even if the database revision is unchanged. This catches an independent writer that omits both the hint and a revision timestamp. With continued viewing, the projection bound still includes request and queue time. An idle cache never opens a connection. File loss is recoverable by reading Neon during the next authorized open-window request. An older delivered final packet remains frozen until a manual read.
- The publisher starts a fresh read-only PostgreSQL repeatable-read transaction after taking the file lock. The viewer's authorization transaction remains separate. The store discards an inconsistent build if the commit hint moves while publishing and times out contention in about three seconds. Size or storage failures return unavailable without multiplying fallbacks by viewer count. The store limits each entry to 512 KiB and retained files to 16 MiB. Active request allocations need separate measurement.
- Upcoming Pulls shares editor/watch markup by permission and binds form tokens in the viewer's own request. Building Lineup keeps the lookup delta. View Outbound keeps canonical mission-row deltas. Door View shares selected/supervised-door presentation by current scope and filters its private ULD ownership envelope before both the response and its revision hash. No live session token enters the snapshot files. Unauthorized callers cannot read a newer packet. Already rendered content remains in their browser.

## Lifecycle and reopening

- Pilot eligibility: at least one canonical applicable departure with a recorded Ramp Load Complete for every member. Ignore explicit cancellations and committed retirement/removal. Keep other departed/no-return or unscheduled missions in the candidate set. A missing mission from the current Master plan, open pull work or unresolved ULD demand/On The Way can hold finalization. These outstanding-work rules are conservative proposals for owner approval.
- Open clients consume the final packet and disable their existing controller. They remain frozen through hidden/visible and resume transitions. Reopening is discovered on explicit authorized navigation/reload, or on an authorized active screen that has never received a final packet. Recommend explicit refresh over a separate notification channel. No disconnected browser can receive a reopening signal. Reopened drafts retain existing write safeguards.
- A committed mission addition, correction, removed milestone, new work, or restored mission can reopen the node independently during eligible Sort hours. The Ermac state request carries the operation ID and the browser keeps its exact physical closing boundary even if another Gateway window overlaps. Existing archival remains authoritative. The still-current Sort can be read on manual navigation, and an open tab retains its received final packet. Replay of that exact Ermac packet after turnover, archive, or cache loss is unfinished. Production needs a durable, authorized receipt/archive contract rather than a reconstruction using today's Door Lineup.
- Cancellation of the last applicable mission returns to no-work rather than finalizing from an empty set. Reopening exceptional historical cases, the treatment of historical departed missions with missing milestones, exact outstanding-work policy, and how the owner wants to signal reopen are approval questions.

## Production gates and rollout

Run disposable PostgreSQL, authenticated browsers and resource-capped load comparisons first. Confirm authorization and revocation across workers, active versus frozen viewers, stale refresh, restart, missed hints, rollback, archive and midnight overlap. Keep the workload, cadence, viewer count and payload scope equivalent. Render hourly samples are context only. Compare CPU, memory, latency and database work with production-like workers before a GO; report unresolved gaps instead of inferring billed savings.

Follow with an explicitly approved Ermac canary with an immediate route-level return to canonical direct reads, then repeat by node. A rollback never rolls back a business mutation or changes archive evidence. Project operational, auth and runtime memory metrics separately. Existing 0.5 CPU and 512 MiB are the provisioning ceiling. Targets are additional snapshot memory at most 32 MiB, sustained total below 400 MiB, and sustained CPU below 70% of the CPU allocation.


## Run the isolated proof

With a loopback disposable PostgreSQL database named neoermac_test_*, set NEOERMAC_TEST_POSTGRES_URL and run:

```text
python -m pytest -q tests/test_neoermac_snapshot_pilot.py tests/test_neoermac_postgres.py
node --test tests/js/live_updates_inactivity.test.js tests/js/neoermac_upcoming_pulls.test.js tests/js/neoermac_outbound_transport.test.js tests/js/neoermac_live_integrity.test.js
python scripts/benchmark_neoermac_snapshot.py --output instance/neoermac-87/measurements.json
```

The fixture enables the prototype only on its isolated testing application. Browser checks require installed Playwright Chromium and WebKit. The capped benchmark uses a Windows Job Object. The independent database server and HTTP load generator stay outside that job.

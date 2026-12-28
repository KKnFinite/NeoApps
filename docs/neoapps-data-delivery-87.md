# NeoApps data delivery and node finalization (#87)

> **Historical only.** The [December 17 decision](https://github.com/KKnFinite/NeoApps/issues/87)
> cancelled Data Delivery and superseded all pilot approvals. Use canonical direct reads.
> Follow the [current release procedure](deployment/render.md) for ordinary releases.
> Any future pilot requires a new plan and measured net savings.

The reviewed Ermac candidate is ready for a separately authorized single-instance pilot. See the [current commissioning decision and rollback](neoermac-writer-contract-87.md). The design history below covers the original isolated prototype.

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
- Private files remain shared across workers, with atomic replacement and an OS advisory lock. Each worker keeps up to 4 MiB of decoded entries, counting retained Python object sizes and entry overhead. A hit checks the file's identity against the shared directory, so replacement or eviction by a peer invalidates the memo. The tested two-worker configuration budgets 8 MiB of retained decoded entries. Fresh viewer authorization happens before every memo lookup.
- Fresh authentication, session revocation, gateway and action authorization run before a lookup. Door supervision is resolved for the request. Do not write a broader payload to the wire even when the internal publisher can see it. Private/no-store on pilot responses. Archive access must pass independent authorization.
- Committed ORM changes use a Gateway-scoped dirty hint. A separate lifecycle hint bypasses the coalescing interval. Authenticated demand is the only routine publisher. A hold uses the last successful publication time so continuous writes cannot postpone the first eligible rebuild. The sustained comparison uses ten-second passive revision revalidation and a 30-second full-projection check. The candidate sweep uses a configurable 1/5/10/15-second minimum between dirty rebuilds and a 30-second passive demand check. Five seconds is provisional. A missed hint can be visible later by one actual screen interval plus queue and processing time.
- A publisher reuses the authorization request's PostgreSQL checkout and takes a Gateway/node transaction advisory gate. Observed application writers use that gate before committing source changes. The filesystem lock coalesces Gunicorn processes. An ordinary commit racing a publish leaves the previous hint on the coherent packet, so the next eligible demand still rebuilds. A lifecycle or global hint change before the packet is returned suppresses delivery. The response keeps the viewer's existing revision and cadence with an explicit pending flag, so a stale final frame cannot stop that viewer. Unavailable storage, integrity and size errors retain their existing failure behavior. Warm reads avoid operational SQL and still resolve current authorization, window and screen cadence on each request. Never cache permission grants across requests. The store budgets 512 KiB per live entry and 16 MiB on disk. File size does not measure peak memory.
- Upcoming Pulls shares editor/watch markup by permission and binds form tokens in the viewer's own request. Building Lineup keeps the lookup delta. View Outbound keeps canonical mission-row deltas. Door View prehashes the shared presentation and each ULD record at publication. Every request uses current supervision and ownership to select which record hashes and payloads participate. A hidden record cannot change the viewer's revision, and unchanged requests skip payload assembly. No live session token enters the snapshot files. Unauthorized callers cannot read a newer packet. Already rendered content remains in their browser.

## Lifecycle and reopening

| State | Entry and exit |
| --- | --- |
| Live | No qualified workset, or a reopen hold expired while ineligible. The next qualified workset starts a full grace. |
| Grace | At least one active lineup departure is required. Every required departure has R-LC. Loss of qualification cancels the deadline. When the captured deadline expires, an authoritative read must still qualify before sealing. |
| Finalized | Persist the receipt, audit transition and exact final projection atomically. Stop operational refresh on each screen once its client receives the final packet. A committed required R-LC removal or a missing added lineup mission invalidates the state. Changes to complete required evidence enter a fresh grace. |
| Reopened | A fresh effective Simulator-or-higher Ermac grant, Settings permission, CSRF, exact current Sort and expected generation are required. Remain live for the entire captured period. At expiry, seal immediately if eligible, or revert to live if pending. |

Qualification follows the canonical Master ID in each effective Building Lineup slot to the same Gateway/Sort departure. A scheduled assigned Master without a current materialized flight blocks. Unresolved lineup identities block rather than matching by destination. Cancelled or retired/removed missions and departures outside the lineup are ignored. An empty workset stays live. PURE/MIX, pull tasks and ULD work are neither modified nor consulted as blockers.

Settings offer 5, 10, 15, 30, 45 and 60 minutes, with provisional default 15 minutes. Updates preserve deadlines already in progress. The actor and next-generation guards apply only to the manual reopen. They do not grant new edits. Frozen tabs discover reopen on authorized navigation/reload, with no hidden polling, visibility wake-up or long-lived socket. All automatic paths are bounded by the operation's physical close, including reopened holds. Existing archive and security workers retain their own responsibilities.

### Proposed Neon persistence

| Pilot table | Scope and stored evidence |
| --- | --- |
| `node_finalization_pilot_settings` | Gateway, node, Sort type. Minutes, actor and saved UTC time. |
| `node_finalization_pilot_state` | Operation and independently managed node, with Gateway guard. Phase, generation, qualification time, effective deadline, physical opening and closing bounds, current completion evidence and final generation pointer. |
| `node_finalization_pilot_audit` | Operation, node and transition generation. From/to, reason, actor for manual actions, authoritative UTC clock, relevant mission IDs and R-LC values. |
| `node_finalization_pilot_capsules` | Gateway/operation/node/generation, independent Sort date/type, timestamp, codec and integrity checksum. Compressed immutable projection for the four Ermac screens, bounded to 1 MiB stored and 8 MiB decoded per generation. |

The proposal uses separate SQLAlchemy metadata created explicitly by the disposable fixture. It is excluded from application bootstrap. Capsule publication and state/audit writes share a PostgreSQL transaction. Archive/rollover and Render's ephemeral file lifecycle do not affect prior capsule bytes. Archive links reauthorize the current Gateway, screen, session and Door supervision or requester ownership for each view. Historical payloads compare byte-for-byte for an unchanged authorized viewer. Replaying old bytes uses a versioned decoder and signaled integrity failure. Read-only envelopes stay private, and recipient-specific ULD grants are evaluated before serialization.

The pilot arms a bounded one-shot after an in-window write, authorized demand, or worker startup. The existing archive worker's first successful plan provides the startup handoff using the same database checkout. An isolated worker uses that startup path with a single metadata read and no archive jobs. The query picks only pending grace/reopen deadlines inside their persisted physical interval, skips closed or archived operations, and never recurs during the worker lifetime. An overdue eligible deadline runs once immediately. The callback rechecks the canonical physical window and durable deadline under the scope gate, so competing workers cannot seal twice. No file in Render's ephemeral directory is necessary for startup recovery. At physical close, the timer fences out data publication and artifact capture. Authorized demand remains a recovery path for an interrupted publication.

Hold until non-ORM writer coverage, immutable DB roles and retention, and the production archive handoff and resources are approved. The disposable tests use independent worker processes with the same PostgreSQL ledger, empty local directories and zero viewer requests. The planned production handoff reuses the archive checkout, avoiding a separate off-Sort Neon wake.

### Rebuild throttle settings proposal

MotherBrain Data Delivery settings should own the Gateway/node interval and bounds, independent of the authoritative Ermac refresh cadence and finalization period. Read an immutable configuration generation during existing settings resolution or publish it alongside the local dirty hint. Fresh auth, session revocation, scope checks, operation changes and a verified final packet bypass any stale delivery assumptions. The pilot exposes the candidate interval only through disposable benchmark configuration. Production Settings UI, compare-and-set configuration publication, operation-specific hints, writer coverage and cross-cohort back-pressure need review before rollout.

## Production gates and rollout

Run disposable PostgreSQL, authenticated browsers and resource-capped load comparisons first. Confirm authorization and revocation across workers, active versus frozen viewers, stale refresh, restart, missed hints, rollback, archive and midnight overlap. Keep the workload, cadence, viewer count and payload scope equivalent. Render hourly samples are context only. Compare CPU, memory, latency and database work with production-like workers before a GO; report unresolved gaps instead of inferring billed savings.

Follow with an explicitly approved Ermac canary with an immediate route-level return to canonical direct reads, then repeat by node. A rollback never rolls back a business mutation or changes archive evidence. Project operational, auth and runtime memory metrics separately. Existing 0.5 CPU and 512 MiB are the provisioning ceiling. Targets are additional snapshot memory at most 32 MiB, sustained total below 400 MiB, and sustained CPU below 70% of the CPU allocation.


## Run the isolated proof

With a loopback disposable PostgreSQL database named neoermac_test_*, set NEOERMAC_TEST_POSTGRES_URL and run:

```text
python -m pytest -q tests/test_neoermac_snapshot_pilot.py tests/test_neoermac_postgres.py
node --test tests/js/live_updates_inactivity.test.js tests/js/neoermac_upcoming_pulls.test.js tests/js/neoermac_outbound_transport.test.js tests/js/neoermac_live_integrity.test.js
python scripts/benchmark_neoermac_linux.py --output instance/neoermac-87/linux-sustained.json
python scripts/benchmark_neoermac_linux.py --output instance/neoermac-87/linux-throttle.json --pilot-only --viewers 25 --seconds 30 --burst --rebuild-intervals 1 5 10 15
python scripts/benchmark_neoermac_linux.py --output instance/neoermac-87/linux-followup-visible.json --pilot-only --viewers 100 --seconds 120 --display-edit --rebuild-intervals 5
python scripts/benchmark_neoermac_linux.py --output instance/neoermac-87/linux-followup-burst.json --pilot-only --viewers 100 --seconds 120 --burst --burst-edits 90 --display-edit --rebuild-intervals 5
```

The fixture enables the prototype only on its isolated testing application. Browser checks require installed Playwright Chromium and WebKit. The Linux benchmark requires permission to launch a systemd cgroup v2 scope. Gunicorn alone runs under the 0.5 CPU / 512 MiB quota. The loopback PostgreSQL server, database wire relay and load generator run outside that scope.

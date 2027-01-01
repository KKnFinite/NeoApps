# Ermac writer coordination and deadline ownership

> **Historical only.** The [December 17 decision](https://github.com/KKnFinite/NeoApps/issues/87)
> cancelled Data Delivery and superseded all pilot approvals. Use canonical direct reads.
> Follow the [current release procedure](deployment/render.md) for ordinary releases.
> Any future pilot requires a new plan and measured net savings.

**Recommendation on main `39ee3316` — GO for a staged NeoErmac pilot on the existing single instance, subject to separate owner authorization.** Production continues on canonical direct reads. This decision covers Upcoming Pulls, Building Lineup, View Outbound and Door View.

### Physical close and operational continuity

Signed-in desktop Chromium and mobile WebKit exercised all four screens. At the advertised close, no automatic request left either browser. After a committed, unexpected earlier close, each screen issued at most one stale request. The application rejected it before authentication could check out PostgreSQL. The response contained only the stop instruction. Visibility changes, page-show and advancing the tab clock a further minute produced no retry. Each screen kept its configured interval.

The expanded checks reproduced a Door View retry during an in-flight save and overlapping Upcoming Pulls reads on blur. The cutoff now takes precedence over a pending save response, and Upcoming Pulls shares an in-flight read without losing a later edit. The existing authorized MotherBrain import heartbeat also continues when Ermac is the only open screen. The screen serializes its scoped automatic state, import and CSRF-renewal requests and honors the earliest returned cutoff. Manual edits and manual token renewal keep their existing paths. Integration tests used a provider double.

### Commissioning and immediate rollback

1. Between Sorts, verify that all lifecycle-critical writers and both Gunicorn workers use the same private host directory. Drain overlapping old instances and reopen legacy screens. Verify the actual database grant inventory, the trusted writer identity and the separately authorized archive appender. Independent maintenance requires quiescing coordinated writers first. Multiple writable hosts with independent filesystems are outside this design.
2. After explicit authorization, install the transactional pilot schema and bind the reviewed coordinator role. Keep direct reads during this step. The migration must succeed before enabling the application profile. Set `NEOERMAC_COORDINATED_PILOT` only for this commissioned service. Test mode stays off. No positive marker means canonical reads.
3. Verify host sharing, permission checks and configuration, then enable the Ermac pilot with `.snapshot-enabled` in the service-owned mode-0700 directory. Host loss or uncertain deadline ownership suspends optional capture. The next permitted work can record the missed deadline. A new host starts in direct mode.
4. To roll back immediately, create `.canonical-direct` in that directory or withdraw `.snapshot-enabled`. The same workers serve canonical reads on their next request. Keep the coordinated physical-cutoff guard and durable evidence in place. Historical capsules remain readable under their existing permissions. If commissioning cannot establish the writer boundary, leave production on direct reads.

### Validation on the integrated branch

- **157 distinct Python tests passed.** These cover Linux/PostgreSQL writer coordination, finalization and background deadlines, publication across 16 registered source relations, migration locking and restore, four signed-in browser screens, MotherBrain integration, CSRF and the merged Staffing/account behavior. The release profile ran with application testing mode disabled in the independent writer/worker processes. A default-off, non-testing release served all four screens and their state endpoints on an unmigrated database, with zero queries referencing the pilot schema.
- **96 focused JavaScript checks passed.** These include the three possible first requests after an unexpected cutoff, a shared token renewal racing a manual save, and preservation of drafts and request order. Compilation and Git whitespace checks passed.
- A separate four-test draft fixture had two passes and two failures on both pristine main and this candidate. The failing cases extract snippets from the SubZero treatment controller. That controller and the fixtures are identical across the two revisions. This pilot leaves those SubZero cases unresolved.

### Matched comparison against current main

Both ten-minute runs used 100 viewers, 60 departures, ten accounts, two Gunicorn workers and a 0.5 CPU / 512 MiB service limit. Each run returned 12,000 successful state responses, committed 300 edits and completed one archive checkpoint. The baseline was the production main Git tree `39ee3316` plus four detached measurement/fixture files. The pilot workload used `85893df7`. Subsequent changes addressed browser token renewal, a local heartbeat stop check and test coverage. The request generator does not execute browser JavaScript. Signed-in browser checks exercised those changes separately.

| Measured locally | Direct on current main | Coordinated pilot | Change |
| --- | ---: | ---: | ---: |
| SQL sent to PostgreSQL | 252.91 MiB | 157.99 MiB | -37.5% |
| PostgreSQL replies | 397.01 MiB | 144.08 MiB | -63.7% |
| Browser response traffic | 132.18 MiB | 86.30 MiB | -34.7% |
| Browser request traffic | 12.72 MiB | 13.90 MiB | 9.3% |
| All SQL statements | 144,425 | 106,499 | -26.3% |
| Operational SQL statements | 46,822 | 6,509 | -86.1% |
| Database checkouts | 12,301 | 12,301 | 0.0% |
| Application CPU | 115.75 s | 85.32 s | -26.3% |
| Peak service memory | 262.63 MiB | 267.99 MiB | 2.0% |
| HTTP p95 | 1437 ms | 641 ms | -55.4% |
| Last affected viewer received the final edit | 2.91 s | 4.18 s | 43.6% |

Combined application/database traffic fell **53.5%**. All 51 affected viewers received the final change in each run. The pilot kept the same connection checkout count, used 5.36 MiB more peak memory and delivered the last changed row 1.27 seconds later. The measurements cover application CPU and local TCP traffic. Production CU-hours, billed transfer and dollar savings remain unmeasured.

### Earlier evidence

The following December 3 results predate the final browser exception. The newer signed-in checks above and the latest counters in the [measurement receipt](neoermac-readiness-87-results.json) supersede the earlier release decision.

## December 3 decision under the approved priority order

| Condition | Implemented behavior | Evidence |
| --- | --- | --- |
| Last applicable R-LC saves while the second worker is unavailable | The employee’s save, suspended lifecycle and audit commit together. The four screens serve current canonical data. | Four of four R-LCs persisted. Upcoming Pulls, Building Lineup, View Outbound and Door View retained separately configured 5, 10, 15 and 30 second intervals. |
| Normal deadline with no viewers | A second process arms a one-shot before commit. Finalization also needs the committed generation and a local confirmation written after SQL commit. Concurrent callbacks serialize final capture. | Writer exit, two timer owners, worker replacement, aborted business transaction and delayed acknowledgement exercised on local PostgreSQL. A four-minute delay at commit extended the earliest capture by four minutes. Removing confirmation prevented capture. |
| Runtime or independent writer | In a bound database, checked-in application writes coordinate through the normal commit hook. PostgreSQL verifies membership for critical changes and checks the handoff at commit. An unbound pilot database cannot authorize an automatic finalization. | Separate non-owning logins exercised ordinary status/tail writes, denied critical writes, an omitted coordinator handoff, successful coordinated R-LC and physical clock changes. Reinstall retained the binding. |
| Physical hours change or commit outcome becomes uncertain | Keep the intersection of old and proposed hours. Only a confirmed window can admit a timer. A newly verified manual view after host loss can restore canonical reads without granting an orphaned timer permission to run. | Two real timer processes raced confirmed shortening, rollback and loss of the SQL commit reply. Shortening and the unknown outcome each yielded zero callback checkouts. |
| A deadline is missed | Keep the original deadline and generation. Append one missed-finalization receipt during an existing permitted request or lifecycle transaction. Record both due time and detection time. | Duplicate reads produced one receipt and zero final capsules. A previous Sort’s orphaned deadline remained untouched outside hours and settled during the next authorized Sort. |
| A worker loses its snapshot store or an operator invokes immediate rollback | Operational reads use the canonical handlers. Ordinary saves still commit. Signed per-screen scope preserves the physical cutoff on an already-open tab. | The disposable workload exercises all four screens on both running workers and verifies the same worker identities across rollback. |
| A correction leaves the lineup qualified after finalization | A current screen uses the committed source revision when a viewer returns. The historical viewer keeps serving the sealed generation. The finalized screen stays quiet. | Correcting the synthetic flight number previously returned `changed=false` and left the old number on screen. The current response now contains the corrected number, the same finalization generation and disabled refresh. The archived response matched its original content. |

The original wire-level check detected one request after an unannounced early close. The owner subsequently accepted one data-free rejection per previously open screen, with zero PostgreSQL checkouts and no retries. Immediate physical closure remains authoritative.

The Windows browser fixture uses signed-in sessions and a real PostgreSQL schedule commit. An in-memory host permit receives the window from the application's commit hook. The separate Linux tests exercise the physical permit files, socket handoff, independent database identities, process death and simultaneous workers. Database checkout counters and browser HTTP requests are measured independently.

### Regression results

| Check | Result |
| --- | --- |
| Linux and disposable PostgreSQL 16, writer coordination, publication fencing and background deadlines | 61 passed |
| Disposable PostgreSQL snapshot and uncertainty suites, including signed-in desktop Chromium and phone WebKit | 23 passed |
| JavaScript refresh controllers, draft handling and four Ermac screen transports | 49 passed |
| Additional strict wire gate after an unannounced close | Failed in both engines. One request, zero database checkouts and zero operational payloads per engine. Advancing the tab clock another minute produced zero retries. |
| Source compilation and Git whitespace checks | Passed |

To repeat the checks, use a local disposable database named `neoermac_test_*` in `NEOERMAC_TEST_POSTGRES_URL`. Run `tests.test_neoermac_writer_coordination`, `tests.test_neoermac_publication_fence` and `tests.test_background_deadlines` on Linux. Run `tests.test_neoermac_snapshot_pilot` and `tests.test_neoermac_uncertainty` with Chromium and WebKit. The browser gate enforces the approved cutoff directly.

The regression cases and instrumentation are available in the [independent-worker tests](../tests/test_neoermac_writer_coordination.py), [browser and uncertainty tests](../tests/test_neoermac_uncertainty.py) and [Linux benchmark](../scripts/benchmark_neoermac_linux.py).

**Commissioning boundary.** Binding a dedicated non-login role is an explicit migration step. Authorized DBA maintenance, effective grants, external writer routing and custody of the coordinator login need verification before any production activation. The commit check detects omitted coordination by a trusted writer. A database owner or person controlling the coordinator credential remains trusted. A failed pre-commit cutoff fence can prevent a physical-clock edit from committing when old callbacks could still be admitted. Rebuilding an unavailable snapshot takes lower priority than preserving these boundaries. The local benchmark measures HTTP/SQL/CPU savings separately from these failure cases.

### Resource comparison at implementation commit `342e157b`

The ten-minute disposable trial served all 12,000 authenticated STATE requests, completed 300 mixed writes and ran one archive checkpoint. Two Gunicorn workers shared a 0.5 CPU / 512 MiB limit. The 100 viewers used the real signed operation scope. Both arms used the same 60-departure fixture, five-second viewer workload and TCP-relay definitions. The direct control is the previously measured main commit `2dde1a52`. The dedicated writer binding was enabled for the measured pilot.

| Measured locally | Canonical direct | Coordinated pilot | Change |
| --- | ---: | ---: | ---: |
| Application → PostgreSQL | 255.03 MiB | 157.90 MiB | -38.1% |
| PostgreSQL → application | 404.58 MiB | 143.88 MiB | -64.4% |
| HTTP responses | 135.45 MiB | 81.12 MiB | -40.1% |
| HTTP requests, including signed scope | 12.72 MiB | 13.89 MiB | 9.2% |
| Client SQL statements | 145,502 | 106,450 | -26.8% |
| SQL referencing operational tables | 47,721 | 6,478 | -86.4% |
| Connection checkouts | 12,301 | 12,301 | 0.0% |
| Application CPU | 118.66 s | 82.38 s | -30.6% |
| Peak service memory | 261.91 MiB | 277.27 MiB | 5.9% |
| HTTP p95 | 1,481 ms | 573 ms | -61.3% |

Combined database traffic fell 54.2%. All 51 affected viewers observed the final flight-number change. The last observation arrived 5.11 seconds after the fixture edit, compared with 3.21 seconds on the control. This includes the viewer's next configured interval and response handling. Both original worker processes switched all four screens to direct reads without redeploying. The stronger freshness and scope checks used more resources than the preceding draft. The table measures application CPU and client-issued SQL. Database engine CPU, production transfer and billed dollars remain unmeasured.

An earlier rehearsal lost the fixture writer’s authenticated cookie. Its results were discarded. The benchmark now retains the writer session and surfaces a failed write during the workload. [Exact counters and control evidence](neoermac-readiness-87-results.json)

## Historical baseline before the owner decision

The unchanged release gate was run on `8e2b6180` and again after the changes. A raw transaction set the four required R-LCs. PostgreSQL updated the publication revision, but the idle worker had no deadline. The first viewer started grace 15 simulated minutes later. A participating writer that died immediately after commit had a durable deadline but left no timer on its survivor. A separate raw transaction shortened the Sort to 00:18. The previously armed callback made one checkout at 00:31 before discovering the new close. It left the generation intact.

| Release gate | Existing unrestricted writer | Disposable coordinated contract |
| --- | --- | --- |
| Start grace when the source change commits | Fails for independent SQL | Direct critical SQL denied. The accepted writer commits R-LC, grace and audit together. |
| Finalize with zero viewers after writer death | Surviving worker missed the due generation | Two workers accepted a bounded timer before commit. Exactly one final capsule. Same-host replacement rearmed the journal. |
| Prevent stale checkouts after changing physical hours | One late checkout | Two competing callbacks, zero checkouts after confirmed shortening. A lost commit outcome also produced zero checkouts, at the cost of a missed unattended finalization when the transaction actually rolled back. |

Consider a worker with the same local clock, timer and files in two executions. In one execution an off-host client commits a shorter schedule; in the other it rolls back. Until information crosses from the database to the worker, the worker makes the same decision in both. Checking PostgreSQL first already incurs the forbidden checkout in the shortened execution. Sleeping indefinitely can miss a due finalization in the open execution. An epoch, durable outbox, lock, or trigger visible only inside PostgreSQL cannot resolve this before checkout. The existing archive safety check can run later than a five-minute grace. Its cadence is unchanged.

## Writer inventory

The inventory follows the predicate and clock inputs back to their canonical mutation services. It covers the checked-in application, workers, bootstrap and database-side entry paths. A repository cannot identify every outside SQL client or establish its live grants. Production enforcement must cover database capabilities, including grants inherited from other roles, rather than rely on a list of callers.

| Critical input | Paths that can change it | Required treatment in a coordinated deployment |
| --- | --- | --- |
| Departure membership, linked master and operation, gateway, type, cancellation boundary, R-LC, retirement | MotherBrain mission add/edit/cancel/restore/remove, ALP apply/add and unmatched review in `neomotherbrain/routes.py`; `flight_api.accept_review_item`; `parking_plan.ensure_hot_departure_mission`; NeoRain manual mission forms reuse MotherBrain's mutation function. MotherBrain's Google import creates/reconciles missions in `google_motherbrain_live_missions`. | Coordinate insert, delete, rekey and changes to the qualifying values in the same business transaction. Use both old and new scopes. Preserve canonical mission IDs and source precedence. |
| R-LC entry, correction and cancellation/restoration through other status paths | `neonodes/neorain/services.mutate_neorain_departure_milestone`, NeoRain overrides and linked reset paths in `neorain_overrides` / `neorain_google_overrides`; authority-gated `google_rain_live_milestones`; `departure_progress`, `neoermac_pull_aggregation`, Google and native status setters share the departure-status column. | Gate crossing the cancellation boundary in either direction. Preserve ordinary progress, fueling, tail and pull writes that do not change eligibility. Existence of an import function does not establish that its integration is enabled. |
| Applicable master, active weekdays and flight identity used by removal receipts | MotherBrain Master Schedule row/detail/bulk/create/delete handlers, `master_schedule_sync`, `sort_date_operations` generation and resync. Retirement can set a cancellation status, remove a materialized mission or restore it. | Coordinate master scope, direction, identity, origin/destination, active state and weekdays. Match materialized lineup missions first. |
| Effective lineup | Ermac full saves and individual destination saves in `neoermac/routes.py`; `neoermac_building_lineup` creates missing runouts, saves slots and backfills master IDs; `neoermac_building_lineup_schema` and `schema_sync` can invoke that backfill. | Protect runout identity, gateway, all eight slot fields and the flight-assignment map. Protect bulk writes and maintenance. |
| Current operation identity, date/name, removal receipts and lock/archive state | MotherBrain Generate/Manage Sort, `gateway_matrix`, `operation_lifecycle` and `sort_date_operations` materialize operations. `mission_removal.remove_unused_mission` writes a receipt and deletes the mission. `manual_test_sort_archive` archives an operation. The mission identity database trigger also serializes on the parent operation during certain changes. | Protect recreation, reassignment, archive, lock and receipts. A parent-row lock/no-op alone is not an eligibility change. |
| Scheduled weekday, physical start/end, timezone and active gateway | Gateway Matrix saves in `gateway_matrix.save_gateway_matrix`; timeline initialization/saves in `sort_timeline`; gateway bootstrap in `access_control.ensure_default_gateway_and_nodes`. `gateway_timezone` reads deployment configuration. | Gate the matrix row, per-Sort timeline, gateway identity/activation, operation scope and a timezone/configuration rollout. Invalidate old and new scopes before automatic admission. Planning, Ops and provider hours never authorize a checkout. Include parent timeline creation/deletion and FK effects. |
| Grace duration, reopen and immutable generation | Ermac Settings duration/reopen handlers, `node_finalization`, bounded timers, saved-deadline recovery on archive startup and demand reconciliation. | Keep existing Simulator-or-higher, gateway, operation, actor and stale-generation checks. Separate configuration, lifecycle state, append-only audit/capsule and coordinator authority. |
| Non-route writes | ORM flush and bulk methods, textual statements, engine connections, stored routines, FK side effects, COPY, TRUNCATE, schema bootstrap/backfill, restore, external tools and database owners. | Enforce at the database login/privilege boundary. Review executable definer routines, schema/role ownership, replication paths and destructive parent privileges. Maintenance and owner/superuser access require an explicit quiesced handoff. |

Parking assignments, ULD requests, On The Way, door pulls, tail-state and Google link changes still invalidate the applicable display. They do not independently establish R-LC or revoke grace unless the same transaction also changes a predicate or clock input.

## Earlier coordinated-writer trial at d742ac0d

1. **Restrict direct mutation.** In the trial, separate non-owning logins issue ordinary writes, coordinated writes and archive finalization. The ordinary login can change a tail and advance a noncancelled status. PostgreSQL rejects direct R-LC, cancellation, physical-clock, matrix, master, lineup, removal-receipt and protected-ledger writes. A value-aware trigger guards cancellation on the shared status column. Column grants default to denial for new fields. The marker trigger runs in a trusted, fixed schema so the ordinary identity cannot write its own publication epoch. The trial checks destructive privileges on referential parents. The fixture's read grants support evidence collection and are not a proposed production grant list.
2. **Accept a deadline before commit.** Hold the host's gateway lock before taking database locks. Compute eligibility from the writer's transaction. Journal the scope, generation, provisional deadline and close in private storage. A separately running worker acknowledges only after installing its bounded one-shot. A missing acknowledgment aborts the business transaction. After acknowledgment, record the qualified time and full grace or reopened interval in the same PostgreSQL transaction as the change and audit. A provisional callback that discovers a later sealed deadline re-arms once against it. This removes acknowledgment delay from the interval. The recorded time is a transaction event, not a measurement of PostgreSQL WAL flush latency.
3. **Own the one-shot independently.** The transaction writer can be killed at the first post-commit instruction. A peer still owns the timer. The callback validates the committed generation, deadline and scope under the database lock before capture. Two real workers produced one final generation, one capsule and one final audit transition. A rolled-back proposal produced none. Two killed owners were replaced before expiry from their private, process-crash-surviving journal. The test has no viewer request or database discovery tick to drive finalization. The clock is advanced near expiry in the fixture; a real OS timer fires.
4. **Fence physical schedule changes.** In the trial, a PostgreSQL writer without Flask commit hooks takes an exclusive gateway file lock before starting its transaction. It narrows the host permit to the intersection of the old and proposed physical windows before commit. A timer holds the same lock in shared mode from before checkout through completion. Two callbacks raced the change. A committed shortening allowed zero checkouts. A verified rollback restored the original permit and allowed exactly one capture. A missing or unrecognized permit fails closed. Widening must retain the old limit until commit is independently established.

The Linux draft implements the handoff inside the existing archive worker. A local Unix socket accepts a hashed ticket identifier. The two processes verify a different PID and the service UID using kernel credentials. The writer allows two seconds for acknowledgments. A process cannot acknowledge itself. The owner-only directory holds fsynced, atomically replaced tickets, capped at 512. Replacement workers recover them on startup without a database discovery query. Process death releases the gateway lock. No periodic discovery or database listener is involved. PostgreSQL remains authoritative for state, audit and generation content.

The trial uses separate non-owning PostgreSQL identities. A fixture control channel observes readiness, checkout counts and shutdown. The Unix socket carries the deadline handoff. Production command ingress and effective role isolation still require separate commissioning. The approved host-loss behavior is canonical delivery during verified hours with deferred audit of missed deadlines. The draft starts this transport only with explicit disposable-test flags.

The schedule primitive accepts multiple gateway/operation pairs, locks gateways in stable order, verifies all original permits and installs all intersections before yielding to the database writer. A shared Matrix, timezone, gateway change or rekey command must supply **all** affected old and new scopes and revalidate their canonical versions under lock. That production routing has not been commissioned. A fresh or ambiguous permit requires a deliberate, authorized reconstruction. Heavy simultaneous grace/reopen churn at the journal limit is outside the measured viewer workload.

## Historical failure and revised disposition

The test also disconnects a schedule writer before its commit outcome is certified locally. In this run PostgreSQL rolled back. Both workers honored the smaller permit, made zero checkouts and missed an unattended finalization. That outcome now satisfies the approved exceptional-failure policy.

A PostgreSQL outage through the deadline also prevents an on-time durable capture. Process restart on an intact filesystem can replay the ticket inside verified hours. This trial does not establish a deadline guarantee across a database outage or destruction of the host journal.

The preceding candidate rolled back R-LC when no second worker accepted it. The current bound writer commits the operational change and suspends optional finalization for that operation. Separate production authorization would be required to configure the writer boundary.

This draft also corrects a writer-selection defect independent of the proposed contract. A physically open Night operation outside its planning window formerly stayed live after the qualifying write. Candidate dates now come from the gateway's current and previous local day, and the actual Matrix and Sort Timeline decide whether to evaluate. A second correction preserves the previous timer when starting its replacement fails. The original draft cancelled the old timer, retained a dead replacement and skipped the retry.

## Earlier read-path benchmark at d742ac0d

The December 3 follow-up repeated the existing ten-minute, two-worker mixed workload under a 0.5 CPU / 512 MiB Linux service cap. It reused the measured canonical control on main (`2dde1a52`). Both arms served 12,000 authenticated viewer requests for 60 departures, committed 300 changes and ran one archive checkpoint. The pilot returned HTTP 200 for all 12,000. All 51 affected viewers received the final marker. Both running workers switched back to direct reads on all four screens without a deployment.

| Measured locally | Canonical control | Follow-up pilot |
| --- | ---: | ---: |
| Application → PostgreSQL | 255.03 MiB | 152.69 MiB |
| PostgreSQL → application | 404.58 MiB | 126.56 MiB |
| HTTP response headers and bodies | 135.45 MiB | 77.78 MiB |
| Client SQL, including writers and planner | 145,502 | 102,491 |
| Statements referencing measured operational tables | 47,721 | 3,839 |
| Viewer / writer and planner checkouts | 12,000 / 301 | 12,000 / 301 |
| Service CPU | 118.66 s | 76.98 s |
| Peak service memory | 261.91 MiB | 266.53 MiB |
| HTTP p95 | 1,481 ms | 342 ms |

The fixture never completes the entire lineup during the bandwidth run. Its socket handoff and physical-permit failure cases run separately, with independent PostgreSQL connections and OS processes. These figures measure ordinary snapshot delivery, not production billing or peak timer churn. [Exact measurements and control fixture](neoermac-readiness-87-results.json)

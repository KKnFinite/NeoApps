# NeoReptile review and recovery

This is an additive NeoApps feature. The design HTML is an offline fixture. Only the authenticated Flask blueprint is operational. The release has no new service, scheduled job, Google write path or hosting dependency.

## Ownership

Gateway node roles control access. Operator can read the simulator and see their own assignments through the linked Staffing identity. Simulator and above manage assignments and node settings. MotherBrain Sort Timeline view and edit permissions control R-LC lead times under System Settings. Master departure IDs identify report defaults. Travel and duration begin at 5 and 45 minutes. They are advisory.

SortDateMission, existing crew slots and Crew retain the operational records. Staffing supplies eligible people, Rain supplies planner contacts, Block-In and actual Ramp Load Complete, and Ermac supplies door assignments by master identity. Existing door pulls provide the fallback for an unlinked mission. The view reads lineup rows without initializing Ermac. WALK and individual rolling completions stay separate. Flight and Sort changes are rechecked on save. A stale submission receives 409. Review current data before retrying. A timeout does not establish whether an edit committed.

The protected bootstrap creates neoreptile_state and neoreptile_edits using the existing SQLAlchemy metadata path. State is keyed by gateway with separate node, Sort and viewer scopes. Action history includes actor, operation and timestamp. Existing Rain edit history remains authoritative for shared milestones. Reviewed runtime grants cover the new relations, new crew creation and the editable slot columns. No existing table is dropped or rewritten.

## Repeatable checks

Use an isolated checkout with the repository dependencies and Playwright Chromium and WebKit installed. The browser harness serves an in-memory fixture on loopback and writes screenshots to instance/reptile.

```sh
python -m tests.permission_gate.source_contract
python -m unittest tests.test_neoreptile tests.test_gateway_shell
python -m tests.reptile_browser
python -m tests.reptile_gateway
```

For the concurrency run, provision an empty disposable database named neostaffing_test_reptile at 127.0.0.1. Set NEOSTAFFING_TEST_POSTGRES_URL to its local SQLAlchemy URL and REPTILE_BROWSER_50=1, then run the following.

```sh
python -m tests.reptile_benchmark
```

The benchmark creates fixtures and leaves them in that database. Use a fresh database for the next run. It checks 50 distinct linked accounts against 100 missions, changed and unchanged reads, browser freeze and resume, a simulated physical close, duplicate concurrent writes, revoked permissions and two sessions. The operation resolver and physical clock are controlled. SQL totals exclude production operation discovery. Statement text size is separate from wire traffic. A 304 saves HTTP body transfer but still validates current authorities and operational data. The browser test simulates lifecycle events, not a physical iPhone lock.

## Local validation on December 16, 2026

The desktop run used synthetic RFD data on Windows, Python 3.11 and disposable PostgreSQL 18.6. Chromium and WebKit each exercised Unload, Load, My Assignments, Crew Builder and Settings at 320, 375, 390, 430, 768, 1024, 1366, 1440 and 1920 CSS pixels. The board tests also checked a collapsed sidebar, Board View, pinned headers, search by assigned supervisor, a temporary crew, priority changes, completion, time entry, belly volume release and conflict recovery. In both engines a competing save produced a 409. The proposed value remained visible through review and required a fresh edit to save.

The request replay used 50 linked Operator accounts and 100 missions. Each account owned one departure. Totals below cover a burst of 50 concurrent My Assignments requests. The baseline is the original PR head `0d934a0f`.

| Scenario | SQL statements before / after | SQL text bytes before / after | Response body bytes before / after | p95 ms before / after |
| --- | ---: | ---: | ---: | ---: |
| Initial | 800 / 550 | 1,280,750 / 777,050 | 45,756 / 46,456 | 1,414 / 981 |
| Unchanged | 800 / 550 | 1,280,750 / 777,050 | 0 / 0 | 1,382 / 931 |
| Window changed | 800 / 550 | 1,280,750 / 777,050 | 45,789 / 46,489 | 1,233 / 778 |

The extra 14 response bytes per departure in this fixture convey which completions the viewer may undo. The unchanged read still checks current access and operational facts. A real Sort with more assigned sections, planners and linked schedules can require additional work. Timings are single local samples. SQL statement bytes exclude result rows and protocol overhead. HTTP body sizes exclude headers and transport encoding.

All 50 Chromium tabs displayed the new window within 1,289 ms of simulated resume, up from a frozen state with zero HTTP requests and zero SQL statements. Each tab made exactly one resume request. After physical close the harness observed zero requests, zero SQL statements and zero JavaScript errors. Duplicate simultaneous submissions returned one success and one stale rejection. The run verified personal landing, read-only board access, management denial, ownership checks, access revocation on two sessions and rejection of an automatic request after close.

All 25 focused unit tests passed across Reptile, Gateway shell and request policy. The permission source contract passed. In broader regression tests the navigation suite reported 21 assertion failures and two errors, all reproduced on the main baseline `8c79a85f`. That baseline also had two older launcher failures. The Sort, authorization, shell and Rain group passed 76 of 77 tests. The remaining heartbeat text assertion also failed on the baseline. These shared test discrepancies remain open. Recheck the protected workflow on the latest commit before release. No production or hosted data was used.

## Integrated review of the simulator branch

This follow-up started from draft 4796dca7. It retains the existing shared shell, authority services, exact mission and Sort checks and the visibility-managed 30-second refresh. The crew picker searches locally on touch and keyboard and disambiguates duplicate initials. Settings skips the mission projection and mission locks. My Assignments omits peers' report times. An arrival's ETA slipping past its departure no longer blanks the scheduled destination. Repeating the same assignment preserves its timestamp and manual position. Carry-forward read the three-departure fixture with two crew queries, including the previous Sort.

The 50-account run below includes a loopback TCP counter in the **test harness only**. It counts protocol bytes in each direction without retaining packets. The replay uses one departure per supervisor, 100 total missions and the same controlled operation and physical clock as the prior run. HTTP bytes cover response bodies. Times in ms include the local relay, with other tests running on the machine. Use these measurements for workload sizing. They do not establish deployment latency or a before/after speed change.

| 50 simultaneous reads | SQL | PG sent B | PG received B | HTTP body B | Median ms | p95 ms | Max ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Initial | 550 | 763634 | 539304 | 45806 | 960 | 1255 | 1309 |
| Unchanged | 550 | 763430 | 537756 | 0 | 822 | 1377 | 1421 |
| Window changed | 550 | 763430 | 537956 | 45839 | 1127 | 1362 | 1365 |

All 50 linked Chromium tabs reflected the changed window within 1935 ms of simultaneous resume, with 50 requests and 550 statements. The hidden interval and post-close interval each recorded zero HTTP and SQL. No JavaScript errors occurred. The duplicate write race returned 200 and 409. Revocation applied to both sessions. The 304 response still costs 11 statements per viewer in this fixture. At 50 constantly visible devices and two checks per minute, the measured unchanged payload extrapolates to about 156 MB of combined PostgreSQL TCP traffic per hour. This estimate excludes operational discovery, real-world assignment density, TLS differences and user actions. Verify resource headroom before authorizing production.

The 29 focused tests and permission source contract passed. Authenticated Playwright checks exercised five screens across nine widths in Chromium and WebKit, checked for horizontal overflow, and verified desktop and mobile priority moves, completion, reset on resume, duplicate initials and temporary crews. The simulator's ordered rows stayed in place. The stale-save test deliberately caused a 409, reviewed the latest state, and submitted a fresh edit. WebKit exposed a resize observer feedback loop during development. Both engines passed after layout writes moved outside observer delivery. Rerun the commands above to generate local screenshots including Picker320, Priority, PersonalOrder and PersonalNext.

## Protected rollout

1. Check the exact PR head and all protected checks. Review release receipts and grants. Preserve one worker, suspended SPEAR and FROST, and the paused Ermac pilot.
2. Use the existing quiet-window release process. Record the deployed SHA and matching database receipt. Check health, logs and existing nodes before enabling operational use.
3. With authorized test access verify the launcher, read-only Operator controls, linked personal assignments, both directions and Crew Builder. Verify no idle or hidden traffic and no unexpected writes. Keep synthetic edits in disposable infrastructure.
4. For an urgent containment, revoke the affected Reptile grants through existing access administration. For a code rollback revert the feature merge through protected CI. Keep both additive tables and their audit records for recovery. This preserves shared Rain milestones and existing assignment history. A rollback does not erase operational edits. Restore the prior writer configuration through the existing reviewed provisioning process if applicable. Validate the previous app and database receipt before reopening access.

## Deferred

Google assignment publication, Belly Pickup, phone notifications, printing and the Scorpion redesign remain separate. No production performance or billing result is implied by the replay.

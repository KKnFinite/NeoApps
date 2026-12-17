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
```

For the concurrency run, provision an empty disposable database named neostaffing_test_reptile at 127.0.0.1. Set NEOSTAFFING_TEST_POSTGRES_URL to its local SQLAlchemy URL and REPTILE_BROWSER_50=1, then run the following.

```sh
python -m tests.reptile_benchmark
```

The benchmark creates fixtures and leaves them in that database. Use a fresh database for the next run. It checks 50 distinct linked accounts against 100 missions, changed and unchanged reads, browser freeze and resume, a simulated physical close, duplicate concurrent writes, revoked permissions and two sessions. The operation resolver and physical clock are controlled. SQL totals exclude production operation discovery. Statement text size is separate from wire traffic. A 304 saves HTTP body transfer but still validates current authorities and operational data. The browser test simulates lifecycle events, not a physical iPhone lock.

## Protected rollout

1. Check the exact PR head and all protected checks. Review release receipts and grants. Preserve one worker, suspended SPEAR and FROST, and the paused Ermac pilot.
2. Use the existing quiet-window release process. Record the deployed SHA and matching database receipt. Check health, logs and existing nodes before enabling operational use.
3. With authorized test access verify the launcher, read-only Operator controls, linked personal assignments, both directions and Crew Builder. Verify no idle or hidden traffic and no unexpected writes. Keep synthetic edits in disposable infrastructure.
4. For an urgent containment, revoke the affected Reptile grants through existing access administration. For a code rollback revert the feature merge through protected CI. Keep both additive tables and their audit records for recovery. This preserves shared Rain milestones and existing assignment history. A rollback does not erase operational edits. Restore the prior writer configuration through the existing reviewed provisioning process if applicable. Validate the previous app and database receipt before reopening access.

## Deferred

Google assignment publication, Belly Pickup, phone notifications, printing and the Scorpion redesign remain separate. No production performance or billing result is implied by the replay.

# Database release reliability · Phase 4A

Scope is [#270](https://github.com/KKnFinite/NeoApps/issues/270), starting at
`2b158103792fb5dbc55e011d5609ba99fe60ff5f`. The PR records measurements for the
replay below. No schema version table, extra service, recurring monitor, pilot,
worker setting, Sort window or provider change is required.

## Incident and mechanism

The retained Phase 3 evidence associates seven timeouts with six protected
migration windows. In the last [main run](https://github.com/KKnFinite/NeoApps/actions/runs/49501043753)
the command ran 08:49:55.679–08:51:30.047 UTC on December 15. Two old workers
timed out at 08:50:39 and 08:51:15, before the new build. A Door response took
10.61 seconds near the end. The 82.49-second gap between recorded successes
includes client cadence. Two 502 and twelve 499 responses in later provider
buckets lack request correlation. No production PID, blocker graph or matching
traceback exists in the evidence. Neither a continuous outage nor OOM is
established. A 429 is not evidence of a lock wait.

The old digest included almost all Python. Even a request-only board calculation
triggered the same path as a new column. In Phase 3, 639 bootstrap statements
preceded role work and the receipt. On the full local commissioned path, a worker
waiting on the mission relation exceeded the unchanged 30-second timeout under
injected delay. A replacement worker can queue on the very same transaction.
This proves a causal path on the fixture only.

## Release contract

1. The base policy chooses protected coverage. The rehearsal and four permission
   shards gate the commissioned main push. Coverage reuse never substitutes for
   a new release receipt. The PR cannot enter the production migration job.
2. The main job uses the pinned installer, full history, clean exact SHA,
   protected migrator environment and verified connection target. The CLI
   creates an app with startup bootstrap disabled and a nonpooled connection.
3. One outer transaction sets the existing 5 s lock and 45 s statement limits,
   checks identity and ledger permissions, serializes on the release advisory
   lock, and checks ancestry against the latest committed receipt. The same
   SHA requires the same digest. A stale or divergent SHA fails.
4. The versioned digest hashes Git entries including mode, object ID and path.
   Regular tests, docs, HTML templates, CSS, JS and the CSS asset manifest are
   outside schema inputs. Other data, executable inputs, dependencies, grant
   manifests and workflow controls are included. A changed digest requires
   full bootstrap unless the *previous* digest can be reconstructed and the
   entire diff is limited to reviewed runtime function edits and presentation
   files. The shared AST check rejects new imports in changed bodies, new call
   targets, changed signatures, decorators and module-level code. Unrecognized
   code takes the full path. Failure to read or parse evidence blocks release.
   Keep the allowlist limited to functions never used by bootstrap. Review it
   if a request helper becomes a seed dependency. Shared access or matrix
   helpers such as those in #288 and #287 deliberately take the full path.
5. A full release verifies the existing gateway and active administrator
   using retained fields. [The #299 follow-up](release-writer-safety.md)
   moves row locking to the final validation just before the receipt.
   `migrate_existing` binds both ORM and
   explicit schema operations to the same SQLAlchemy connection and forbids
   ending the outer transaction early. Internal session commits do not commit
   the release. Table creation, compatibility sync, evidence guards, contract
   verification, seeds, retained-data repairs and identity reconciliation run
   before grants. Fresh installation remains the explicit bootstrap and
   separate one-time commissioning workflow.
6. On changed inputs, an existing commissioned binding must match. Full sync
   groups grants only for identical approved table privileges and explicit
   sequence lists. Exact per-column rights, functions, memberships, ownership,
   forbidden and delegable privileges and both effective manifests are still
   verified. Reviewed Python reuse checks the pinned identities and verifies
   commissioned roles without rewriting grants. Drift blocks that fast path.
   Baseline asset-only reuse retains the existing identity and ledger checks.
7. The receipt and any changes commit together. Render's restricted read-only
   pre-deploy command must see its exact SHA as the newest receipt. AutoDeploy
   and all five protected checks remain unchanged.

## Restrictive statements on an already-current installation

The table covers the replayed bootstrap. Each named trigger previously ran
`DROP TRIGGER IF EXISTS` followed by `CREATE [CONSTRAINT] TRIGGER`. Drops
took AccessExclusive and creates took ShareRowExclusive. Locks accumulated
until outer commit, including the later seed and grant phase. PostgreSQL can
also acquire locks on dependent indexes and internal catalogs. The replay
reports ordinary relations, with durations from first to last sample.

| Table | Baseline lock source |
|---|---|
| staffing_people | Explicit ShareRowExclusive during employee ID audit and index upgrade, then staffing_people_validate |
| sort_date_operations | Two CREATE INDEX IF NOT EXISTS statements for ix_subzero_archive_gateway_cursor and ix_subzero_archive_legacy_cursor took Share |
| sort_date_missions | neo_mission_identity, DROP NOT NULL for both planned datetimes, DROP and ADD CHECK for mission_source, arrival_status and departure_status |
| sort_date_tail_states | DROP and ADD CHECK for operational_status |
| neoscorpion_fuel_work_states | SET NOT NULL on visit_number and neoscorpion_work_visit_guard |
| neoscorpion_fuel_tank_states | neoscorpion_tank_visit_guard |
| neoscorpion_fueling_events | neoscorpion_event_visit_seal and neoscorpion_event_visit_guard |
| neoscorpion_fueling_event_tank_snapshots | neoscorpion_event_tanks_guard |
| neoermac_uld_requests | Three DROP CONSTRAINT IF EXISTS statements for gateway_door, gateway_door_setup and gateway_operation_door_setup uniqueness. The scoped requester key is added only if missing |
| staffing_work_assignments | DROP CONSTRAINT IF EXISTS for person uniqueness, staffing_work_assignments_validate and staffing_flow_home_sync |
| staffing_shift_flow_plans | DROP NOT NULL on final_door_work_area_id and staffing_flow_home_validate |
| staffing_units | staffing_topology_lock and staffing_topology_validate |
| neosubzero_spray_records | CREATE UNIQUE INDEX IF NOT EXISTS for pretreat pass position took Share |
| neosubzero_audit_entries | neosubzero_audit_immutable |
| frost_document_audits | frost_audit_immutable |
| frost_model_artifacts and frost_model_releases | frost_model_immutable on each |
| frost_history_tasks | frost_research_receipt_immutable |

The candidate checks live catalog state first. Complete trigger definitions
and enabled state matter, including deferred constraint timing, transition
tables, predicates and target functions. Function bodies still synchronize.
Status checks require exact validated expressions. Different server deparsing
can cause conservative reapplication. Unexpected ULD uniqueness fails closed.
The existing employee ID function and index validation and data audit remain.
An initial index installation still excludes competing writers through commit.
Already-current permission tuples are compared in one read. Custom, legacy and
missing tuples follow their existing handling.

Ordinary SELECT FOR UPDATE row locks, advisory locks, writes on changed rows,
function DDL, grants and ledger work remain. A real old schema can still
require ADD COLUMN, index builds, constraint replacement, trigger repair or
an exclusive Scorpion legacy visit conversion. Statement timeouts do not cap
total transaction duration. Do not assume a mixed-version change is safe for
an active Sort just because the current-schema replay is clean.

## Reproduction

Use Linux, Git, the repository Python dependencies and a **new, disposable,
loopback-only** PostgreSQL cluster. Create a disposable database named
`neoermac_test_phase4a` and use its local test administrator. No production
environment, secret, dump, external provider or worker scheduler is needed.
Run from the candidate root. Use a separate scratch directory outside the repo.

```bash
export NEOERMAC_TEST_POSTGRES_URL='postgresql://postgres@127.0.0.1:56374/neoermac_test_phase4a?sslmode=disable'
python -m unittest tests.test_database_release_postgres tests.test_neoermac_commissioning tests.test_release_ci
python -m tests.permission_gate.source_contract
scratch=$(mktemp -d)
git archive 2b158103792fb5dbc55e011d5609ba99fe60ff5f | tar -x -C "$scratch"
cp tests/release_replay.py "$scratch/tests/"
for delay in 0 58; do
  (cd "$scratch" && python -m tests.release_replay --delay "$delay") > "baseline-$delay.json"
  for change in app seed schema; do
    python -m tests.release_replay --change "$change" --delay "$delay" > "$change-$delay.json"
  done
done
```

Each invocation creates isolated logins and a fresh database, commissions a
fixture, runs an initial receipt and warms the authenticated paths. A 60-mission
Sort has native pulls and ULD data at a fixed in-window local time. The serving
process keeps the pre-change source. A temporary Git repository runs the real
release and read-only verification commands. The app edit reverses the operands
of an equivalent comparison. Seed adds a Sort root. Schema removes the arrival
CHECK on the fixture and requires its restoration. No production data is read.

A local TCP relay counts release PostgreSQL payload bytes including startup and
simple Query messages. The delay is per server read on this connection only,
not an estimate of Neon RTT. Observer, reader, setup and gate traffic are
excluded. Sampling pg_locks and pg_blocking_pids about every 5 ms is bounded
to this disposable experiment. A zero-duration sample can be a single sighting.
A separate protected regression holds RowExclusive on all 18 affected tables
through a full seed release to catch even short conflicting locks.

Ten waves each submit two writer-login SQL reads plus three concurrent HTTP
reads (Dispatch revision, Raiden state, Ermac Door) to a single sync Gunicorn
worker with a 30 s timeout. Launch is aligned after ULD work or at the binding
check on reuse. Later waves include recovery. HTTP statistics include transport
failures and queue time. The blocked list deduplicates observed backend waits
per wave, not people. A queued request need not have its own blocked database
session. One run per cell is a mechanism test, not a production percentile SLA.

## Rollout, failure and rollback

- Require explicit owner approval, a quiet window and the protected checks.
  The first v2 release necessarily runs full synchronization. Confirm old-worker
  compatibility, a current recovery point and a reviewed forward repair before
  any future non-additive change. Apply expand/contract across separate releases.
- If contention, unexpected privileges or migration errors occur, stop. Verify
  the last receipt and pre-existing service, wait for the blocker to clear or
  correct the input in a protected PR. Re-run the authorized main job for the
  exact SHA only if still current. No automatic retry, manual receipt, trigger
  disabling, worker timeout increase or history rewrite.
- A committed receipt with a failed promotion requires another gate check.
  An older SHA cannot supersede it. Roll back through a new protected revert
  commit on main, preserving receipts, grants and business data. The previous
  digest and bootstrap can reacquire the original locks. Use a quiet window.
  This change itself needs no down migration. Verify the resulting new receipt,
  Render commit, health and natural reads before declaring recovery.

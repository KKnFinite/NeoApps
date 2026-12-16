# Protect operational writers during database releases

[Issue #299](https://github.com/KKnFinite/NeoApps/issues/299) follows
[Phase 4A](database-release-reliability.md). See the [paired replay](299-replay.md)
for measurements and commands. The comparison starts at `888e357f`, which includes
the control reorder after #300. No production traffic was generated for the replay.

## Evidence from December 16, 2026

All times below are UTC. The old worker timed out before either new build started.

| Release | Protected migrate command through bootstrap verified | Gap between recorded HTTP completions | Worker timeout / new boot | Render build began | 502 / 499 |
| --- | --- | --- | --- | --- | --- |
| [#298](https://github.com/KKnFinite/NeoApps/actions/runs/49724320774) | 05:12:48.393–05:13:34.796 (46.403 s) | 05:12:52.106–05:13:28.308 (36.202 s) | 05:13:23.385 / 05:13:24.418 | 05:13:43.535 | 1 / 2 in the timeout bucket |
| [#300](https://github.com/KKnFinite/NeoApps/actions/runs/49727983964) | 05:39:00.906–05:39:46.377 (45.471 s) | 05:39:04.603–05:39:40.100 (35.497 s) | 05:39:35.567 / 05:39:36.592 | 05:39:54.252 | 1 / 7 across affected buckets |

The first incident had additional client disconnects during the later transition.
The nearby memory samples were about 275 and 246 MiB on a 512 MiB instance.
The first missing completion in each gap follows migration launch by about 3.7 s.
A gap includes request cadence. Logs and minute buckets do not identify the
waiting query, prove an outage length, or exclude a transient memory spike,
network delay or connection issue. [#301](https://github.com/KKnFinite/NeoApps/actions/runs/49730237313)
recorded schema reuse at 05:55:38.722 and reached LIVE without a worker timeout.
#298 included background deadlines, API and live-poll execution code and a
benchmark script. #300 touched the Sort state model and the routing service.
Neither diff qualified for the reviewed function-only exception. #301 changed
presentation only. Adding blanket path exemptions would hide future schema
and seed changes.

## Why the earlier replay missed it

Phase 4A removed repeated restrictive table DDL on current schemas and allowed
verified request-only edits to reuse the schema. The original load test
exercised reads and counted table locks. Full synchronization still acquired
`FOR UPDATE` on the default Gateway and the bootstrap administrator **before**
table discovery. PostgreSQL kept both locks until the outer receipt commit.
An ordinary MVCC read can succeed while an operator is blocked on that row.
A transaction-ID wait has no relation to join to `pg_class`.

On disposable PostgreSQL the Tunnel Conductor save issued
`SELECT gateways.id FROM gateways WHERE gateways.id = ... FOR UPDATE`.
The worker waited on a transaction ID. `pg_blocking_pids` identified the
release connection doing catalog work. A separate three-second injected pause
blocked the commissioned writer for 4.875 s with the old code. The same writer
acquired the row in under a millisecond after the change. The original code
also fails the new deterministic NOWAIT regression.

A separate Windows PostgreSQL 18.6 check used the commissioned release fixture
without operational load and a 60 ms delay on each server-to-migrator read.
Alternate the two release source files from `888e357f` and the candidate twice
in the disposable checkout. Force full sync with a comment in the Sektor
service for each commit. In a separate test connection sample
`pg_stat_activity` for that database and `application_name = 'release'` every
10 ms. Subtract the server-side `query_start` of the first locking Gateway
SELECT from the idle `state_change` of COMMIT. This upper bound on row lock
duration was **37.739 and 37.533 s** before and **125.6 and 126.5 ms** after.
All four commands and restricted receipt gates passed. Windows reset the
test relay socket on disconnect, so protocol counts come exclusively from
the Linux replay. The timestamps come from PostgreSQL itself.

Other Gateway serializers include ULD requests, Door View, Building Lineup,
Master Schedule, Rainrock and SubZero. Foreign keys can need a key-share lock.
One synchronous worker waiting there queues unrelated requests. Database
round trips extended the time that the release owned the rows. The replay
reproduced a worker timeout even with local worker connections and no hosting
change. This establishes a sufficient cause on the fixture and a strong match
for both incidents. There is no production blocker trace to assign a specific
request or prove that every disconnect had this cause.

## Release protocol

1. Protected checks, repository and SHA checks, verified TLS, distinct logins,
   ledger ownership and grants, ancestry, digest and the advisory transaction
   lock remain in force. The migrator uses one non-pooled connection with a
   5 s connect timeout. Its local 5 s lock and 45 s statement timeouts bound
   individual waits and statements. Neither bounds total transaction time or
   a serving connection waiting on the migrator.
2. A full sync reads both pinned identities from one joined snapshot of retained
   columns. The bootstrap checks the actual Gateway and administrator it loads
   against those identities before using them. It never reapplies a stale
   Gateway name or provisions a missing administrator during a release.
3. On the single PostgreSQL release connection, discover visible tables once.
   When all default tables exist, run SQLAlchemy metadata creation with an
   empty table list so metadata hooks still run. If a table is missing, a
   custom schema or multiple binds exist, or this is normal initialization,
   use the complete dependency-aware creation path. The compatibility,
   constraint, trigger, immutable history, seed, identity and grant checks
   still execute. A custom role, dependency or unfamiliar Python change still
   takes the conservative path. The reviewed runtime allowlist is unchanged.
4. The final joined check uses `FOR SHARE NOWAIT` after role reconciliation.
   It checks stable IDs, configured code, name, active state, login, email
   and active Grandmaster authority. A conflicting writer, changed identity
   or missing row fails the transaction. The shared locks protect the rows
   through just the receipt insert and commit. They allow FK key-share reads
   and can briefly delay a competing update. No separate precommit can
   publish a partially migrated schema. Internal ORM commits stay inside
   the outer transaction.
5. Render uses the existing restricted login to check that the newest receipt
   matches the exact deployment SHA. The existing worker continues serving
   until normal AutoDeploy replacement. There is no new service, runtime
   query, monitor, polling, pilot change or timeout adjustment.

## Release and recovery

* Use a confirmed quiet off-Sort window for this fix, actual table repairs,
  changes requiring backfills or mixed-version uncertainty. Check the configured
  physical windows and existing request logs before merging. Defer if saves
  or operational traffic are active. Keep old and incoming workers compatible
  with the schema. Split incompatible changes across additive and later
  removal releases, each independently checked.
* Real DDL and genuine seed or data repairs can still exclude conflicting
  operations until commit. A queued exclusive DDL request can itself block
  new readers. Never infer peak-Sort safety from quiet production logs.
* A failed migration rolls back the schema, seeds, grants and receipt. Verify
  the last good receipt and service health. Let the competing transaction
  finish, investigate persistent drift and retry through protected CI in
  a quiet window. A lost response after commit is safe to retry for the
  same SHA and digest. Never write a receipt by hand.
* After a successful release, revert the merge on a new branch with
  `git revert -m 1 <merge-sha>`. Run the protected PR, main gate, exact
  receipt verification and AutoDeploy again off-Sort. There is no schema
  downgrade for this fix. A direct redeploy of an older SHA would fail the
  latest-receipt gate. Reverting also restores the long row lock, so keep
  full synchronizations off-Sort until the problem is addressed.

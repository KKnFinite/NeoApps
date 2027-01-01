# NeoApps database recovery

## Established coverage

On 20 December 2026 at 19:36 UTC, Neon confirmed **172,800 seconds (48 hours)**
of rolling history. This is the last recorded setting. The 22 December local
rehearsal made no provider connection. The former six-hour setting was
superseded. History accumulates going forward and cannot recover discarded data.
The December assessment found no listed snapshots or schedule. No independent
full backup has been demonstrated.

For an incident discovered five hours later, a fully accumulated window leaves
roughly 43 hours, less the distance to the last good point. Confirm the actual
earliest recoverable UTC instant immediately. Retention describes how far back
one may look. It does not guarantee a particular recovery point or time to service.

| Incident | Response | Limit |
| --- | --- | --- |
| Uncommitted release failure | Follow [release checks](render.md) and establish whether the transaction committed before retrying | Do not infer success from a deployment |
| Bad release after commit | Protected revert or forward correction | Reverting code cannot undo committed data loss |
| Recently committed data error | Preserve evidence and seek isolated recovery immediately before the first bad commit | Later valid edits require separate reconciliation |
| Discovery beyond available history or provider loss | Locate an independently retained, verified export with its keys and archive objects | Node archives and feeds alone cannot reconstruct every edit or audit entry |

## Local rehearsal • 22 December 2026

PostgreSQL 18.7, source tree `926481d9c24c3e4dd397739c7ea5bfda4bea8cc2`.
Two disposable loopback clusters, synthetic data and keys, no external services.
The earlier 183-table drill omitted ownership and grants. This exercise used
a full custom-format `pg_dump` with ownership and ACLs, a fresh destination,
separately provisioned roles and a single-transaction, exit-on-error `pg_restore`.
The fixture included the current physical visit and matching fueling event and
tank evidence. All safeguards remained enabled.

| Measured stage | Seconds |
| --- | ---: |
| Backup before incident, 1,412,830 bytes | 0.845 |
| Preserve damaged-state fingerprints and check dump digest | 0.196 |
| Initialize empty destination, database, roles and membership | 3.568 |
| Restore dump | 1.661 |
| Verify integrity, grants, history and archive linkage | 0.938 |
| Start in-process application and check protected read-only routes | 0.572 |
| **Detection to verified reads with a pre-existing session** | **6.981** |
| Reconcile valid later changes, including rejection and retry checks | 0.188 |
| Recheck integrity, access and source preservation | 1.644 |
| **Detection through reconciliation and verification** | **8.869** |

Totals use separate wall clocks. The backup preceded the incident. A committed
batch incorrectly marked both attendance rows as no-call. Another connection
confirmed both changes. Detection followed the commit by 0.112 seconds.
Commit to verified read access took 7.093 seconds. This was a local Flask test
client with installed dependencies, no deployment or external traffic.

### What was verified

- All 312 rows across 194 tables matched the recovery point by table count and
  ordered row digest. Compared 2,371 constraints, 93 user triggers, 164 sequence
  positions, object owners, grants, column ACLs and function definitions. Applied
  the prior verifier's equivalent PostgreSQL varchar-array cast normalization.
  Checked 442 foreign keys and 180 CHECK expressions against the rows twice,
  with zero violations.
- Checked 52 missions, flight/tail and parking links, two fueling assignments
  including a zero-transfer Fuel On Board completion, a physical visit with a
  500-gallon transfer, two event tank snapshots and fuel audit linkage. Checked
  three staffing records and attendance links to people, departments and Sort.
  Database guards rejected changes to sealed measurements, deletion of the
  physical event, and edits or deletion of account history.
- Verified the reviewed writer and archive grants, 156 permission rules and a
  synthetic exact-commit receipt. The writer could not create a table or delete
  receipts. The archive role could not edit attendance. A read-only writer
  transaction rejected an attempted update.
- Matched a SubZero delivery reference and both receipt checksums against
  regenerated evidence and a separately held synthetic JSON object. A changed
  payload failed the checksum comparison. Actual remote object retrieval,
  bucket permissions and storage availability remain unverified.
- Using the pre-incident synthetic session, both the Raiden page and state GET
  returned 200 with the expected flights and tails in read-only transactions.
  Anonymous access redirected to login and an unknown gateway was denied.
  No browser, public service or worker was started.
- **Fresh login is a recovery dependency.** In a separate isolated control,
  a strictly read-only login returned HTTP 500. PostgreSQL rejected the
  rate-limit row lock (`SELECT ... FOR UPDATE`, SQLSTATE `25006`). Successful
  login also records last login. The same fixture on writable PostgreSQL
  redirected successfully to the gateway. Do not bypass authentication,
  grant broad write access or rely on restored sessions being safe or valid.
  Fresh authenticated access under recovery restrictions remains unproven.

### Later changes and recovery objectives

One approved change preceded the bad batch after backup. A second employee
checked in afterward. The damaged database alone had lost the first edit.
An independent synthetic record of both changes supplied the before/after
values, row identities and timestamps. Blind replay of the second edit expected
the corrupt predecessor. The guarded batch rejected that mismatch and rolled
back the first edit too. After independently confirming the check-in, the drill
used the verified original predecessor, applied both changes atomically and
rejected a duplicate replay. Only the two intended attendance rows differed
from the recovery point. The damaged source and historical evidence remained
unchanged during recovery.

- **Proposed 15-minute RPO** (maximum committed work lost). The dump started
  0.924 seconds before the bad commit. Both valid edits were recovered with
  independent evidence. This only tests a recent point. It does not establish
  a 15-minute backup cadence, available Neon point, or complete change history.
- **Proposed two-hour RTO** (time to verified read-only service). Local reads
  were inside target for an existing session. Production-scale recovery,
  authorization delays, key retrieval, fresh sign-in, isolation, cutover and
  operator access have no measured end-to-end time. Neither production
  objective is proven.

## Incident controls and dependencies

1. Under incident authority, contain affected writes. Preserve the damaged
   source, first bad UTC commit, last good point, affected IDs and independent
   evidence of later changes. Never overwrite live data during triage.
2. Obtain owner authorization before copying real data. Specify the isolated
   target, authorized DBA and application verifier, cost ceiling, custody,
   retention and disposal. Disable workers, scheduled tasks, notifications,
   webhooks and external writes. Keep the live endpoint unchanged.
3. Stage a compatible PostgreSQL version, matching application build and
   dependencies, release receipt, schema owner, restricted runtime and archive
   identities, and reviewed memberships. A database dump alone does not
   provision cluster logins, passwords or role memberships. Keep privileged
   credentials outside the application. Confirm authentication and revocations
   with the authorized security owner before allowing users back in.
4. Arrange independent custody of the application signing key and necessary
   historical decryption keys. Synthetic tests rejected a wrong key and
   successfully opened both NeoStaffing recovery payloads and staged FROST
   originals with the matching fallback key. No actual key access was tested.
   Separately obtain permission for read-only archive object access, expected
   checksums and any independent export decryption. Keep secrets out of logs.
5. Validate relationships, history, permissions and read access. Reconcile
   later changes by stable IDs and expected versions or prior values. Keep
   ambiguous edits for operational review. Never replay transfers, notifications
   or external actions solely from an estimate. Recheck evidence and totals.
6. Require an approved means of fresh authenticated access that protects
   operational data and enforces current permissions. Obtain separate owner
   authorization for production reconciliation, switching endpoints, resuming
   writes and integrations, or disposing of the isolated copy.

## Cost context from 20 December

These [Neon Launch pricing](https://neon.com/docs/introduction/plans) examples
are from the existing assessment. Retained change volume and billed snapshot
storage were unavailable. Logical database size and the synthetic dump cannot
establish the actual bill.

| Option | Incremental cost example | Recovery implications |
| --- | --- | --- |
| Established 48-hour history | $0.20 per additional GB-month of retained changes. Another 5 GB-months would cost $1. | Covers overnight discovery within available history. Provider recovery and reconciliation still require verification. |
| Daily [scheduled backup](https://neon.com/docs/guides/backup-snapshots) with short retention | $0.09 per GB-month for the first full snapshot and stored deltas. | A daily copy alone can lose almost a day of changes and depends on the provider. |
| Encrypted logical export to existing independent storage | Potentially $0 incremental storage within available capacity. Compute, transfer, key custody and operator time still apply. | Separately recover keys, roles and archive objects. Allow time for loading, index rebuild and verification. |

No additional retention, purchase, production copy, restore or cutover was
authorized by this rehearsal.

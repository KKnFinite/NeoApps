# Database recovery assessment, 19 December 2026

Paper review only. No new resources, restore, retention changes or added spend.
Synthetic PostgreSQL restoration passed previously. Production restoration,
key availability and elapsed recovery time remain unverified.

| Incident | Available response | Limit |
| --- | --- | --- |
| Uncommitted release failure | Rollback and [release checks](render.md) | Determine whether commit occurred before retrying |
| Bad code after commit | Protected revert or forward correction | Cannot reverse data loss |
| Recently committed data error | Identify last good UTC instant immediately and escalate for isolated point-in-time recovery | Provider metadata showed six hours of rolling history and no listed snapshots or snapshot schedule. Confirm actual earliest recoverable time |
| Late discovery or provider loss | Seek independently retained verified export and keys | No independent full backup demonstrated. Node archives and feeds cannot reconstruct every edit or audit entry |

## Tabletop decision

If detected five hours later, an error leaves less than an hour to secure the
previous point. Stop affected writes under incident authority, preserve evidence
and identify valid later changes. The owner must separately authorize any copy,
cost, key handling and disposal. An authorized DBA would isolate workers and
outbound integrations, check relationships, immutable history, archive references,
keys and read-only behavior, then reconcile newer legitimate writes before proposing
a controlled return to service. Do not overwrite the live database during triage.

Recommend owner review of 15 minutes maximum loss of committed work (RPO),
two hours to verified read-only access (RTO) and coverage through at least the
next full operating day. These targets remain untested. Overnight discovery can
exceed the current window. Accept that gap explicitly or separately price longer
history, scheduled snapshots or encrypted independent exports. Cost depends on
retained change volume, storage, transfer and recovery compute. No verified
incremental quote is available. No purchase or restore is authorized here.

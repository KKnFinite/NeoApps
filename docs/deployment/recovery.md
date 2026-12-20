# Database recovery assessment, 19 December 2026

**Owner decision, 20 December 2026.** Neon confirmed 172,800 seconds (48 hours)
of rolling history at 19:36 UTC. The longer window accumulates going forward.
It does not recover discarded history or verify a production restore. The
six-hour figures below describe the earlier assessment. No snapshot purchase
or restore exercise was part of this change.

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
retained change volume, storage, transfer and recovery compute. No purchase or
restore is authorized here.

## Options checked 20 December

The project still has six hours of history, no listed snapshots and an empty
default-branch schedule. [Neon Launch pricing](https://neon.com/docs/introduction/plans)
gives these examples in USD. The project-scoped connection cannot obtain
organization consumption. Logical database size does not measure retained
changes or billable snapshot storage.

| Option | Incremental cost example | Recovery implications |
| --- | --- | --- |
| Keep six hours | $0 change | Lowest cost. A mistake discovered the next day may already be unrecoverable. |
| Extend rolling history to 24–48 hours | $0.20 per additional GB-month of retained changes. Another 5 GB-months would cost $1. Launch supports up to seven days. | Can select a time before the error and then reconcile later writes. Best fit for a fine recovery point if discovered in time. |
| Daily [scheduled backup](https://neon.com/docs/guides/backup-snapshots) with short retention | $0.09 per GB-month for the first full snapshot plus stored deltas at the same rate. One GB-month would cost $0.09. | Candidate for the lowest storage charge over several days. A daily copy alone can lose almost a day of changes and depends on the provider. |
| Encrypted logical export to existing independent storage | Potentially $0 incremental storage within existing capacity. Compute, transfer, secure key custody and operator time still apply. | Independent of the provider only if storage and keys can be recovered separately. Budget time to provision, load, rebuild indexes, restore roles and verify. Include separate archive objects and keys. |

First record the last known good time and escalation contacts at no added cost.
Price the shortest rolling extension covering overnight discovery against a
short daily schedule using actual retained GB-months before selecting either.
The lower unit price cannot establish the lower total bill. Provider recovery
avoids a logical reload but still needs isolation and application checks.
No measured recovery time is available for any production option.

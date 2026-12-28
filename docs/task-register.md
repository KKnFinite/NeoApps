# NeoApps task register

**December 24, 2026** · [Reviewed main](https://github.com/KKnFinite/NeoApps/commit/0b3506cd6a6a2d85660595c465c92668718c9549) · [Current GitHub issues](https://github.com/KKnFinite/NeoApps/issues?q=is%3Aissue+is%3Aopen)

Render reported that revision live at 09:43 UTC on December 24.
The 13 open issues and one draft PR below reflect this review date.
The [December 19 review](audits/2026-12-19-review-notes.md) and later release
records preserve the original findings and their dispositions.

## Current work and decisions

| Scope | Status |
| --- | --- |
| [#386](https://github.com/KKnFinite/NeoApps/issues/386), [#378](https://github.com/KKnFinite/NeoApps/issues/378) | Open NeoSubZero requests for Dynamic and Static Dispatch ordering and DUCC card colors. |
| [#367](https://github.com/KKnFinite/NeoApps/issues/367), [#372](https://github.com/KKnFinite/NeoApps/issues/372), [#373](https://github.com/KKnFinite/NeoApps/issues/373), [#374](https://github.com/KKnFinite/NeoApps/issues/374), [#375](https://github.com/KKnFinite/NeoApps/issues/375) | Aircraft-specific planning backlog for B757, A300, B767ER, B747-400 and B747-8. Each requires its own operational validation. |
| [Draft #353](https://github.com/KKnFinite/NeoApps/pull/353) | Held for fuel precision and uplift review. Keep historical readings intact and resolve distribution constraints before release. |
| [#29](https://github.com/KKnFinite/NeoApps/issues/29), [#270](https://github.com/KKnFinite/NeoApps/issues/270), [#297](https://github.com/KKnFinite/NeoApps/issues/297) | Open assurance, cost and weather reviews. Compare complete Sorts by workload, separate each transfer direction and use invoices for billed savings. Preserve first-view freshness, physical Sort limits and independent deadlines. |
| [#237](https://github.com/KKnFinite/NeoApps/issues/237), [#278](https://github.com/KKnFinite/NeoApps/issues/278), [#87](https://github.com/KKnFinite/NeoApps/issues/87) | ETA investigation awaits recurrence. Ramp Ban remains deferred. Data Delivery is cancelled and retained for reference. |

Physical checks remain outstanding for [DUCC TV](https://github.com/KKnFinite/NeoApps/issues/325)
and [Tunnel Conductor on an installed iPhone](audits/2026-09-07-sektor-tunnel-mobile.md).
Privileged recovery and key custody require separate verification. See the
[recovery assessment](deployment/recovery.md) for the local rehearsal and the
fresh-login limitation. The earlier production restore proposal was declined.
[Owner decision](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7084304783)

## Releases since the weekend review

| PR | Outcome | Verified Render revision |
| --- | --- | --- |
| [#366](https://github.com/KKnFinite/NeoApps/pull/366) | JavaScript syntax checks cover tracked scripts. | `99cce259` |
| [#369](https://github.com/KKnFinite/NeoApps/pull/369), [#381](https://github.com/KKnFinite/NeoApps/pull/381) | Lease recordkeeping closed #368. Follow-up corrected the Lease estimate. | `74e20321`, `8402ce92` |
| [#370](https://github.com/KKnFinite/NeoApps/pull/370), [#371](https://github.com/KKnFinite/NeoApps/pull/371) | Sektor and remaining refresh corrections. Comparable production results are pending under #270. | `12c3c892`, `926481d9` |
| [#379](https://github.com/KKnFinite/NeoApps/pull/379) | Gateway card and deicing time entry closed #376 and #377. | `12917057` |
| [#385](https://github.com/KKnFinite/NeoApps/pull/385) | Stop Sign confirmation and Dispatch search and readability closed #382–384. | `0b3506cd` |

The Portal, branding and login changes shipped in #358–361. #362 updated the
NeoReptile assignment picker. #363 covered simulator truck rates, #364 arrival
evidence and ordering, and #365 Dispatch autosave. The separate #237 hold remains.

## Earlier releases and reconciliations

| Area | Disposition and evidence |
| --- | --- |
| NeoReptile | Reconciled the [#271 checklist](https://github.com/KKnFinite/NeoApps/issues/271#issuecomment-7643673297) for #272–#277. #310, #330 and [#333](https://github.com/KKnFinite/NeoApps/issues/271#issuecomment-7823850998) shipped the simulator, Crew Builder, My Assignments, WALK identity, timing and protected carry-forward. #343 added immediate Belly entry and leadership eligibility. [#347](https://github.com/KKnFinite/NeoApps/pull/347) closed #345 with Ramp → Unload/Load filtering, verified at `89daae97`. |
| Arrival and live boards | [#307](https://github.com/KKnFinite/NeoApps/pull/307) covers overnight dates and ALP authority. [#332](https://github.com/KKnFinite/NeoApps/pull/332) fixed local ordering at `2159362f`, distinct from #237. [#308](https://github.com/KKnFinite/NeoApps/pull/308#issuecomment-7821291977) was incorporated into #330. #329–#331 shipped #318 and #320–#328, including DUCC updates. Hardware checks remain below. |
| Scorpion, Sektor and Staffing | [#255](https://github.com/KKnFinite/NeoApps/pull/255) includes the #253 mobile Fueler action. #339 added the new Sort default. #340–#342 cover the Staffing divider, management seniority, collapse behavior, iPhone header and Reports To labels. [#344](https://github.com/KKnFinite/NeoApps/pull/344) and #348 delivered on-demand Analytics and Simulator. [#346](https://github.com/KKnFinite/NeoApps/pull/346) corrected delayed-arrival visit matching. Fuel precision remains separate. |
| Release and performance | [#248](https://github.com/KKnFinite/NeoApps/issues/248) covers scoped CI. [#290](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7757168025) and [#302](https://github.com/KKnFinite/NeoApps/issues/299#issuecomment-7764025127) address repeat bootstrap and writer contention. [#298](https://github.com/KKnFinite/NeoApps/issues/293#issuecomment-7760141755) and [#338](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7830036075) cover hidden and passive screens. #181, #281–#283, #285, #287–#288 and [#334–#336](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7826770455) shipped read reductions. The [December bandwidth baseline](audits/2026-12-03-night-sort-bandwidth.md) and [Scorpion trials](audits/2026-12-03-scorpion-postgres-traffic.md) document the original measurements. |
| Historical checklists | The [final reconciliation](audits/2026-11-03-final-reconciliation.md) supersedes the R03C–J snapshots and W1–W5 queue with 367/367 original cases passed at that revision. Broader harness and environment limits remain distinct. The [form inventory](contextual-form-feedback.md) supersedes interim #191 comments. #234 sets quiet autosave behavior. See the review notes for specific edge cases. |
| Earlier proposals | [#259](https://github.com/KKnFinite/NeoApps/issues/259) was closed as not planned. Retain [#261](https://github.com/KKnFinite/NeoApps/issues/261) and #262 as the later correction path. Never replay old operational instructions. The [branding audit](branding/brand_rollout_audit.md) predates #83, #105, #269, #312–#317, #319 and #337. Its original rollout order is historical. Legacy asset removal remains unapproved. |

## Intentionally deferred or suspended

| Item | Restart condition or boundary |
| --- | --- |
| [#278](https://github.com/KKnFinite/NeoApps/issues/278) and [#277](https://github.com/KKnFinite/NeoApps/issues/277) | Ramp Ban state and persistent alerts require separate design and approval. Belly Pickup, one-way Google publishing, phone and shared notifications, printing and later duration refinements remain deferred. |
| Fuel Dispatch redesign | Deferred pending a separate release decision. Retain the compact two-line row, three-column details, direct actions and consolidated truck visits as design notes. No activation of SPEAR. |
| NeoApps Portal | The core split shipped in #358. Further redesign remains deferred. |
| SPEAR and FROST | [#244 and #245](https://github.com/KKnFinite/NeoApps/issues/244#issuecomment-7541204689) suspended intelligence processing. Retain evidence, settings, historical research and paused review notes. No catch-up. Operational weather and fueling stay separate. |
| SubZero | [#279](https://github.com/KKnFinite/NeoApps/pull/279) holds archive discovery, export and retries. Preserve pending receipts. Review before any future activation, including the [older operational readiness limits](audits/2026-10-30-neosubzero-readiness.json) on real staffing, fluids and acceptance. |
| Other holds | [#8](https://github.com/KKnFinite/NeoApps/issues/8) legacy-data cleanup stays off the execution list. Keep [#7](https://github.com/KKnFinite/NeoApps/issues/7) uncertified Google writes and [preview Apply](integrations/google_motherbrain_current_sort.md) unscheduled. Retain the eight Staffing screens marked Under Construction and future placeholders without promoting them to approved builds. |

## Cancelled for reference

**Data Delivery is cancelled.** [#87](https://github.com/KKnFinite/NeoApps/issues/87) stays open for notes. The [preflight and cost comparisons](audits/2026-12-07-data-delivery-rollout.md), [rollback](https://github.com/KKnFinite/NeoApps/issues/87#issuecomment-7507774310), [direct-read baseline](https://github.com/KKnFinite/NeoApps/issues/87#issuecomment-7724548266) and [pilot records](neoapps-data-delivery-87.md) are historical. Earlier rollout instructions are superseded. Reconsider only with a new plan and measured net operating savings over optimized direct reads, including Neon compute, Render memory, hosting and any added infrastructure.

## Historical branch inventory

The December 19 inventory covered 206 remote branches including main and
95 local branches, including 12 local-only tips. Of 205 remote non-main tips,
67 were ancestors of main and 132 matched merged PR heads. The remaining six included unmerged work, closed PRs and a test commit. Nine local-only tips were ancestors and three held unmatched work.
The 199 candidates were a review pool. The subsequent cleanup scope covered
163 verified candidates. These counts describe the inventory date. The private
inventory retains the individual refs and worktree associations.

## Weekend remediation

The [review dispositions](audits/2026-12-19-review-notes.md) cover six P1,
nine P2 and four P3 scenarios across #349–352, #354 and #355.

## Phase 3 update · 20 December 2026

[PR #354](https://github.com/KKnFinite/NeoApps/pull/354) merged as `4fae214bb1a864b053ae1ffc14aec523e81204e5`. [Protected checks](https://github.com/KKnFinite/NeoApps/actions/runs/50593926585) and [main release](https://github.com/KKnFinite/NeoApps/actions/runs/50595372845) passed. Render reported that exact revision live at 2026-12-20T07:18:28 UTC. The database receipt matched, health and login returned 200, protected pages redirected and all four changed assets matched.


[Release record](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7882514042) · [Measured traffic](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7882510811) · [Weather decision](https://github.com/KKnFinite/NeoApps/issues/297#issuecomment-7882511443)

## Phase 4 update · 20 December 2026

[PR #355](https://github.com/KKnFinite/NeoApps/pull/355) deployed `1b12c73c0476f83f94199ef75bbc59b2f1ffbb38` on Render, 20 December at 02:12:10 CST, outside every physical Sort. The protected checks, database receipt, pre-deploy verification, health, authentication redirects and three served asset hashes passed. Available application logs and metrics showed no timeout, migration error or 5xx. The request log stream returned no records.

[All 16 findings by package](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7883180031) · [Measured results](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7883171179) · [Weather](https://github.com/KKnFinite/NeoApps/issues/297#issuecomment-7883171651)

### Finding 11 resolved · 20 December 2026

[PR #356](https://github.com/KKnFinite/NeoApps/pull/356) enforced all 50 runtime versions and SHA-256 hashes with CPython 3.14.3. Two clean Linux installs built the source-pinned driver, passed dependency and startup checks, and matched both production inventories. Render used its cached driver wheel. Live `70521f30e9bf2ef25f98f03bb4c833fb3dacb075` at 04:57:59 CST. [Verification and intentional updates](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7885414956).

### Findings 02 and 03 · Owner decisions implemented 20 December 2026

Neon retention was increased from six to 48 hours and verified at 172,800 seconds. The longer window accrues prospectively. The [December 22 synthetic rehearsal](deployment/recovery.md) verified a local restore. Production recovery time and fresh login under recovery restrictions remain unverified. [PR #357](https://github.com/KKnFinite/NeoApps/pull/357) added the 15-minute sensitive-action reauthentication policy without changing ordinary session lifetimes. 18 focused tests and protected checks passed. Live `cfe91eb3f5ef6f4c0e0780224d0d50df3b557d89` at 13:59:17 CST. [Production verification and limitations](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7893538448).

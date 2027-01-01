# Review notes from merged pull requests

[Task register](../task-register.md) · December 19, 2026 · [Reviewed source](https://github.com/KKnFinite/NeoApps/tree/70a8b0ea8a61f2eedbe953b0905619af7f0196a5)

GitHub listed 35 unresolved review threads on merged changes. These are their dispositions against the recorded release. Each link opens the original discussion and diff. The working list groups related findings instead of reopening completed feature requests.

The original scenarios below describe the December 19 review. The release outcomes at the end supersede the original action list. Physical device checks remain separate.

## P1 · Operational records and continuity

| Review | Area | Disposition |
| --- | --- | --- |
| [#138](https://github.com/KKnFinite/NeoApps/pull/138#discussion_r4750908829) | Concurrent mission edits | Check an overlapping Google import and manual departure edit. `lock_removals()` takes the Sort first, while `edit_mission()` locks the mission before `reject_duplicate_flight()` takes the Sort. Require safe completion or a recoverable conflict. |
| [#159](https://github.com/KKnFinite/NeoApps/pull/159#discussion_r4765601853) | Scorpion queued trucks | Check zero-transfer replacement with a waiting continuation or increase. Reassignment creates a new visit while activation reads the old parent. Require a valid new parent or explicit resolution before the handoff, with no orphaned plan. |
| [#159](https://github.com/KKnFinite/NeoApps/pull/159#discussion_r4765601861) | Scorpion released truck | Check reassignment after ON and before OFF, then a start on another ramp. `_fuel_start_records()` skips finalized visits. Verify location and travel constraints without fabricating OFF, fuel or inventory events. |
| [#247](https://github.com/KKnFinite/NeoApps/pull/247#discussion_r4852175266) | Pretreat presence | Check a cancelled timetable row with actual Block-Out followed by another departure of the same tail. The exit filter skips cancelled departures. Preserve physical exit evidence until a genuine return. |
| [#265](https://github.com/KKnFinite/NeoApps/pull/265#discussion_r4883545657) | Flight API batch | Check an aircraft-family change with protected crew sections. `sync_crew_sections_for_aircraft()` raises on conflict and the import path lacks per-mission handling there. Preserve the conflicting evidence and allow unrelated updates to complete. |
| [#265](https://github.com/KKnFinite/NeoApps/pull/265#discussion_r4883545666) | Tail-less planned flights | Compare generation using the Master aircraft type with an ordinary edit using `_sync_tail_state_and_crew_slots()` when no tail is assigned. Preserve planned sections, crew evidence and unrelated edits in both MotherBrain and Rain. |

## P2 · Workflow correctness

| Review | Area | Disposition |
| --- | --- | --- |
| [#70](https://github.com/KKnFinite/NeoApps/pull/70#discussion_r4677201809) | Scorpion participation | Check a Dispatcher-confirmed ON for another Fueler. The actor is recorded separately but `cycles()` still compares actor and physical Fueler. Verify operational PROF attribution without restarting learning. |
| [#135](https://github.com/KKnFinite/NeoApps/pull/135#discussion_r4750504746) | Rain staffing totals | Reconcile one HERE employee moving between Shift and Load/Unload. Current roster counts and the missing-department fallback in `neorain_staffing.py` can use different placements. Count the worker once while retaining finalized history. |
| [#138](https://github.com/KKnFinite/NeoApps/pull/138#discussion_r4750908818) | ALP row removal | Check removal of an unused ALP arrival. The accepted planning marker uses `ALP`, while `mission_removal.py` allows only blank or scheduled reviews. Preserve actual flight evidence and import suppression. |
| [#157](https://github.com/KKnFinite/NeoApps/pull/157#discussion_r4765189019) | SubZero mobile Pretreat | Check a live refresh with PLANNED focused. `placePlanned()` moves the form while `reconcileInline()` searches the incoming inline container. Require one current toggle, with the draft intact. |
| [#163](https://github.com/KKnFinite/NeoApps/pull/163#discussion_r4767195294) | Staffing identity after restore | Check an eligible pre-link deletion followed by restore. Recovery inserts with Core SQL. Verify the identity is reconciled before the next unrelated edit, without matching ambiguous or restricted accounts. Coordinate with #29. |
| [#215](https://github.com/KKnFinite/NeoApps/pull/215#discussion_r4805650420) | Scorpion driver disconnect | After an invalid reading, verify DISCONNECT reaches My Truck. `vendor_truck.html` omits the disconnect action and can submit back to the reading URL. Preserve the rejected draft and show the actual result. |
| [#219](https://github.com/KKnFinite/NeoApps/pull/219#discussion_r4806256862) | Sektor Ballmat | Check invalid typed input followed by + or − and a refresh. The step handler enqueues a count without clearing the retained draft. The visible value must agree with the accepted count. |
| [#243](https://github.com/KKnFinite/NeoApps/pull/243#discussion_r4851244550) | Master renumber | Check a retained, worked Google mission whose number is canonically equivalent to the new number but spelled differently. `_check_value()` still compares literals on the linked replacement path. Preserve IDs, overrides and history. |
| [#330](https://github.com/KKnFinite/NeoApps/pull/330#discussion_r4968483088) | Reptile last edit | Verify the boundary in #318 for a focused number or pasted HH:MM. `stage(false)` keeps it out of the 5/30-second queue until blur. Confirm protection on navigation and distinguish a complete value from an unfinished draft. |

## P3 · Feedback and presentation

| Review | Area | Disposition |
| --- | --- | --- |
| [#206](https://github.com/KKnFinite/NeoApps/pull/206#discussion_r4804492696) | Archive feedback | Check submission after a manual Sort locks or archives. `operation_detail.html` renders errors inside the now-ineligible form. Keep a visible rejection when the form disappears. |
| [#214](https://github.com/KKnFinite/NeoApps/pull/214#discussion_r4805348284) | Parking feedback | Check a rejected status change after the tail leaves the refreshed set. Both status messages in `_parking_plan_macros.html` require a matching row. Show a fallback if no card remains. |
| [#217](https://github.com/KKnFinite/NeoApps/pull/217#discussion_r4806032941) | Callout feedback | Check Add and Remove when eligibility changes. The person-specific receipt in `_deicer_management_panel.html` is gated on an available form. Preserve the outcome if the candidate or form disappears. |
| [#337](https://github.com/KKnFinite/NeoApps/pull/337#discussion_r4972262694) | Portal button contrast | Check desktop CryoCheck with the preference on. The link is a sibling of the controls defining the color variables in `shared_navigation.css`. Verify contrast, border and background independently of the Portal concept. |

## Conditional checks

| Review | Area | Disposition |
| --- | --- | --- |
| [#113](https://github.com/KKnFinite/NeoApps/pull/113#discussion_r4704849308) | First Watcher reconciliation | `reconcile_watcher_nodes()` returns the prior receipt when present. On a first run only, check whether a count or clock change between the two `board_sources()` reads can create a false mismatch. Route through #29. |
| [#298](https://github.com/KKnFinite/NeoApps/pull/298#discussion_r4941078736) | Quick Fuel visibility | The [documented policy](../visibility-server.md) requires an active window to resume. Retain manual calculation outside Sort hours. If a result appears stale, check its pending state and explicit retry without adding automatic off-hours work. |

## Addressed on main

| Review | Area | Disposition |
| --- | --- | --- |
| [#120](https://github.com/KKnFinite/NeoApps/pull/120#discussion_r4705321371) | DUCC freshness | `_weather_revision()` includes `metar_deadlines` when an observation and fetch time are available. This is separate from the broader acquisition study in #297. |
| [#174](https://github.com/KKnFinite/NeoApps/pull/174#discussion_r4780586064) | Rain directional average | The browser assertion now targets `inbound.combined.average` in `test_neorain_flight_board.py`. |
| [#179](https://github.com/KKnFinite/NeoApps/pull/179#discussion_r4781636661) | Planner acknowledgment | `_planner_workspace.html` loads the handler for non-preview views independent of initial acknowledgment permission. |
| [#199](https://github.com/KKnFinite/NeoApps/pull/199#discussion_r4797572286) | Rainrock and override fixtures | Both JS harnesses now supply the shared feedback dependency. The Rainrock harness also supplies form lookup. This closes the specific fixture mismatch only. |
| [#205](https://github.com/KKnFinite/NeoApps/pull/205#discussion_r4798509597) | Dispatch picker feedback | `assignmentFeedbackControl()` maps a rejected field before marking and focusing it in `neoscorpion_fuel_dispatch_live.js`. |
| [#213](https://github.com/KKnFinite/NeoApps/pull/213#discussion_r4805182142) | Planner test fixture | The VM context in `neorain_planner.test.js` now supplies `window.NeoFormFeedback` and supporting form data. |
| [#249](https://github.com/KKnFinite/NeoApps/pull/249#discussion_r4852420569) | Release coverage | [#252](https://github.com/KKnFinite/NeoApps/pull/252) compares unchanged manifest metadata separately from stylesheet identities. [#248](https://github.com/KKnFinite/NeoApps/issues/248) records the exercised path. |
| [#310](https://github.com/KKnFinite/NeoApps/pull/310#discussion_r4957680208) | Reptile explicit ETD | [#333](https://github.com/KKnFinite/NeoApps/pull/333) now takes an explicit estimate before applying the window to the scheduled fallback. [Release verification](https://github.com/KKnFinite/NeoApps/issues/271#issuecomment-7823850998) covers the result. |
| [#319](https://github.com/KKnFinite/NeoApps/pull/319#discussion_r4959301683) | DUCC live fragments | `ucc.html` imports `neo_brand` outside the conditional extending the base template. [#331](https://github.com/KKnFinite/NeoApps/pull/331) covers fragment updates. |

## Superseded requirements or expired transitions

| Review | Area | Disposition |
| --- | --- | --- |
| [#78](https://github.com/KKnFinite/NeoApps/pull/78#discussion_r4689972292) | Raiden departure times | The later #85 and #101 layouts use separate ETD and Block columns on desktop and replace ETD with Block on mobile. `_mission.html` implements that distinction. Do not restore the earlier universal ACT label. |
| [#141](https://github.com/KKnFinite/NeoApps/pull/141#discussion_r4751473865) | Legacy P23 attempts | The concern was the single cutover from quarter-hour reads to the three-slot cap. The [#137 receipt](https://github.com/KKnFinite/NeoApps/issues/137) records the old Sort’s final read before rollout. Do not replay or rewrite its counters. |
| [#163](https://github.com/KKnFinite/NeoApps/pull/163#discussion_r4767195283) | Linked employee removal | The [owner retained refusal](https://github.com/KKnFinite/NeoApps/issues/87#issuecomment-7435635150). `PROTECTED_REFERENCES` now covers the account identity. [#171 verification](https://github.com/KKnFinite/NeoApps/issues/87#issuecomment-7436072792) covers refusal and the unlinked path. |

## Suspended work

| Review | Area | Disposition |
| --- | --- | --- |
| [#254](https://github.com/KKnFinite/NeoApps/pull/254#discussion_r4853010242) | SPEAR commitments | Retain the assigned DEICE Fueler scheduling case for any separately authorized future SPEAR review. No evaluation or activation now. |
| [#280](https://github.com/KKnFinite/NeoApps/pull/280#discussion_r4921971397) | SPEAR expiry | Retain the repeated fall-back hour discovery case with the suspended service. No scheduler change or catch-up. |

## Phase 1 disposition · 19 December 2026

[#349](https://github.com/KKnFinite/NeoApps/pull/349) repaired the draft fixtures and updated release and recovery guidance.
[#350](https://github.com/KKnFinite/NeoApps/pull/350) aligned Sort and mission lock ordering, isolated expected Flight API conflicts and retained planned aircraft classification without a tail.
[#351](https://github.com/KKnFinite/NeoApps/pull/351) preserved compatible queued work and released-truck travel evidence.
[#352](https://github.com/KKnFinite/NeoApps/pull/352) retained physical departure evidence for Pretreat after cancellation or retirement. These releases cover the six P1 scenarios above.

## Phase 3 disposition · 20 December 2026

[PR #354](https://github.com/KKnFinite/NeoApps/pull/354) released at `4fae214bb1a864b053ae1ffc14aec523e81204e5` on Render.

| Review | Verified outcome |
| --- | --- |
| #135 | One HERE after moving, explicit zero for the old department, historical placement preserved |
| #138 | Only unused accepted ALP arrival plans can pass the new exception. Runway and work guards remain |
| #157 | One focused PLANNED toggle after mobile reconciliation, note draft retained |
| #163 | Restore reconciles an eligible account in the transaction using existing identity rules |
| #219 | Explicit count step supersedes the invalid Ballmat draft |
| #243 | Equivalent target flight spelling retains the worked mission and history |
| #330 | Last complete numeric or pasted time edit saves on the existing quiet timer |
| #206, #214, #217 | Archive, parking and callout feedback survives disappearing forms |
| #337 | Desktop external control inherits the shared colors and keeps NeoFontPlain |
| #70, #215 | Excluded by scope. No investigation or changes in Phase 3 |

Focused checks passed on disposable data. 79 distinct Python cases including 17 explicit PostgreSQL cases, 16 Ballmat JavaScript tests, and focused browser workflows in Chromium and WebKit. Tested restored staffing identity, historical counts, incoming schedule and crew conflicts, protection of manual updates, stale requests, access revocation, logout, CSRF and dependency floors. The Portal and Pretreat checks used desktop Chromium and mobile WebKit. No production test writes. A focused Chromium check confirmed the desktop link changed from a transparent background to #121923 with #e4e9f0 text. Render request logs returned no rows in the deployment interval. Direct checks and application logs supplied verification. See [#270](https://github.com/KKnFinite/NeoApps/issues/270#issuecomment-7882510811) for the bounded measurement.

## Phase 4 disposition · 20 December 2026

[PR #355](https://github.com/KKnFinite/NeoApps/pull/355) completes the two remaining P2 review cases. #70 now distinguishes an explicitly recorded Dispatcher actor from the participating Fueler without guessing legacy attribution. #215 returns disconnect to My Truck after a rejected reading. The 6 P1, 9 P2 and 4 P3 workflow and presentation cases now have dispositions across #350–352, #354 and #355.

Conditional #113 uses one sample for the first Watcher comparison. #298 retains the documented visible-window policy. Physical iPhone and TV verification still require the actual devices. Phase 4 passed 82 focused Python and 62 JavaScript checks. [Release evidence](https://github.com/KKnFinite/NeoApps/issues/29#issuecomment-7883180031). #353, fueling calculations and suspended work were untouched.

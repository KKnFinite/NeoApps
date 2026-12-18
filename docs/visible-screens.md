# Visible-screen standard · owner decision 83

Apply this rule to every new operational screen, including future NeoReptile work.
Static screens remain static. An operator can use manual controls outside a Sort.
An automatic operational read requires a displayed view, a visible and connected
document, configured physical hours, the applicable operation and permission
checks, and any narrower screen or provider rules. Every server request must
independently recheck authority. Visibility never grants access.

## Using the controller

Use the existing shell metadata for the gateway and load the shared controller
before a live client. An independent template must provide physical-sort-windows
in epoch milliseconds or offset-qualified ISO pairs. Unknown hours fail closed.
Pass a durable root that contains the current presentation. Hide a switched
panel with hidden or data-live-inactive="true". When a single controller changes
its data source within one visible container, use restart() to invalidate its
pending read. Keep the operational revision and draft guards in the application.

```javascript
const controller = window.NeoLiveUpdates.create({
    root,
    intervalMs: refresh.live_screen_refresh_interval_ms,
    poll: async cycle => {
        const response = await window.NeoLiveRevision.fetch(url, {
            cache: "no-store", signal: cycle.signal,
        });
        if (!response.ok || response.redirected) throw new Error("Unable to refresh.");
        const payload = await response.json();
        if (!cycle.current()) return;
        controller.setServerStatus(payload.refresh);
        if (cycle.current() && payload.changed) reconcileWithoutReplacingEdits(payload);
    },
});
controller.setServerStatus(refresh);
```

* Check cycle.current() after asynchronous boundaries and before applying a
  revision, patch, navigation or secondary read. Pass the signal to each read.
  A revision and its changed-content fetch form one refresh. A hidden screen
  never replays the missed intervals. Honor Retry-After and server pacing.
* Use NeoLiveUpdates.watch(root, changed) for a separate clock or an existing
  provider schedule. Clear the timer and abort unneeded reads on false. Use
  the returned unsubscribe function when retiring the view. Use local and
  physical:false only for presentation or intentional user actions. Never
  discover the next Sort via a request. The schedule horizon is finite.
* Use NeoPageActions.later and cancel for delayed operator actions. A submitted
  write and its necessary receipt retain their own identity and timeout. Never
  use the polling signal on an operational write. Keep typed values and focus
  through hide, expiry and conflicts. Never retry an ambiguous POST.
* Do not add a focus requirement. A visible unfocused display continues to
  operate. pagehide, freeze, visibility, restored pages, network and TV-host
  events are consolidated. Repeated wake events cannot replace the same timer
  with another overlapping request. The browser controls actual OS lifecycle
  event delivery. Already-open pre-release clients need one reload.
* No new background sync, service-worker precache, presence heartbeat or
  presence writes. The worker caches requested static assets on demand.
  Browser-managed resource loading and already-dispatched requests can finish.

## Verification matrix

| Surface | Implementation | Evidence |
|---|---|---|
| Shared shell, Gateway and RFD | Portal, Gateway and static landings have no Google driver. Eligible operational views stop the shared driver when hidden. A submitted import may finish. Ordinary jitter resumes without a catch-up import. Session renewal, navigation preference and installation honor visibility. | Real PostgreSQL heartbeat counts, live template harness, CSRF, shell metadata and legacy 410 tests |
| MotherBrain | Flight checks intersect provider and physical deadlines. Planning and Parking Plan apply only current reads. Manual saves and verification remain independent. | Flight driver, authorization, physical cutoff, deadline and lifecycle tests |
| NeoRain | Arrival, Departure, Planner and shared Rainrock/Daily Briefing report state honor visibility and Sort deadlines. The reports share one state response. | Overnight browser boundaries, report draft, conflict and zero-value tests |
| NeoRaiden | Normal and TV presentation share the server's slots and clock. The superseded TV host stays paused. | PostgreSQL with Chromium and WebKit, changed weather and two resume cycles per mode |
| NeoScorpion | Dispatch, Fueler, Board, Hanzo, vendor and support clients use active views, cancellation and draft protection. Existing scoped revision transport remains shared. | Dispatch browser cycles, vendor supervisor boundaries, Fueler conflict and client tests |
| NeoErmac | Door, Building Lineup, Outbound and Upcoming Pulls keep canonical reads and existing revision checks. | 50 Outbound contexts, independent Door draft and mixed-device sessions, four client suites |
| NeoSektor | Counts, Ballmat, Discharge, Tunnel and Driver Routing use one state wake. Routing hints wait for their regular cadence and stop on lost access. | Off-day browsers, driver pacing, mutation and live-state tests |
| NeoSubZero | DUCC Working/TV, operations, Pretreat, Deicer Management and departure displays stop stale reads and clocks. Shared projection handles display:contents. | Chromium and WebKit Working / TV / Working, weather, off-Sort, responsive and draft cases |
| NeoStaffing | Delayed filters and drafts pause, obsolete searches and drag animation stop. Submitted transactions keep their own outcomes. | Attendance, filter, search, drag/drop and off-day browser coverage |
| NeoAccounts, Portal and remaining static screens | No new live controllers or polling. Shared form and navigation safeguards apply. View As follows the authorized target workspace. | Static code inventory, shell checks and restricted View As browser test |
| NeoReptile | Simulator, My Assignments and Crew Builder use visible, physical-Sort state reads. Settings use version-checked manual writes and no automatic reads. | Settings and conflict tests, controlled Chromium clock |

These checks exercise representative surfaces and real browser engines. Phone lock,
background tabs and cache restoration are controlled lifecycle events. The evidence
does not certify every physical OS, installed app or hardware display.

## Reproduction and cost

See [benchmark and reproduction](visibility-benchmark.md) and
[server jobs and exceptions](visibility-server.md). Additional checks include
`node --test tests/js/visibility_lifecycle.test.js tests/js/live_updates_inactivity.test.js`
and `python -m unittest tests.test_screen_scheduling tests.browser.test_visible_screen tests.browser.test_physical_poll_windows`.
Use disposable data only. The read-only follow-up for demand-aware weather and
shared safety scans is [#297](https://github.com/KKnFinite/NeoApps/issues/297).

The existing Render application access logs for Dec 10 Night (Dec 11 03:00–11:00 UTC)
contained 4,444 successful Google heartbeat POSTs. Those logs contain no browser
visibility signal. The actual hidden fraction and monthly invoice change are
unknown. No new instrumentation or production load test was used.

Using the prior Phase 3 planning assumptions of 20–22 similar Sorts and
$0.15 per billable outbound GB, a sensitivity range of 10–25% hidden attempts
would avoid 8,888–24,442 HTTP requests per month. At the local occupied-lease rate
that would be about 80,000–220,000 SQL statements and 164–450 MB of bidirectional
PostgreSQL traffic. Count only 10,103 app-to-database bytes and 51 HTTP body bytes
per avoided attempt for the outbound estimate. The resulting conditional savings
are $0.014–$0.037 per month or $0.16–$0.45 per year if all such traffic were billed.
Allowance headroom can make the bill impact zero. These old hourly volumes,
local protocol bytes and hypothetical fractions are not measured billing savings.
No Neon CU-hour saving is claimed while active Sort traffic keeps compute awake.

## Release and rollback

Ship the versioned scripts, templates and server protocol checks together through
protected CI and AutoDeploy. A cached client of the prior driver protocol receives
HTTP 410 and needs a reload. Revert the single merge commit against its first
parent through the same protected pipeline to roll back. Reload open tabs after
either transition. No reverse migration, data deletion, service activation or
hosting changes are needed.

# Contextual form feedback for issue #191

Use the shared `_form_feedback.html` macros for server-rendered feedback and `NeoFormFeedback` for forms updated in place. A completed POST can redirect to a named receipt inside the originating workspace. Put a validation message directly after its control and associate it with `aria-describedby` and `aria-invalid`. Focus the first invalid control and open its containing disclosure when necessary. Keep a general error next to submission controls when the server cannot identify one field. Render success only after a confirmed save. An ambiguous result must tell the user to check saved values before retrying.

Keep rejected values and the original concurrency evidence. In workflows with a separate conflict screen, review the stale-token behavior before relocating the message. Passwords and recovery secrets must continue to follow their existing handling rules.

## Inventory

| Workspace | Covered forms | Forms still to verify or convert |
| --- | --- | --- |
| NeoStaffing | People Union and Management creation, bulk creation, shared editor, attendance edits shared with Sektor and Ermac | People management-area assignment and other roster actions, Org Chart, Staffing Board workflows outside the shared editor, Shift Flow settings, timecards, leave and vacation editors, recovery, accountability and configuration |
| NeoMotherBrain | Gateway Matrix, Sort Timeline, Master Schedule, mission creation, editing and removal, Node Refresh Timings, Planning actions and Tail Swap, Planning Spares, desktop and mobile Parking, Parking Optimizer and Rules, ALP preview and apply, Manage API and Unmatched Queue, Integration settings, Generate Operation, Create Tonight, Google Current Sort preview, Sort windows, and manual test Sort archive | **Complete.** Desktop Chromium and phone/tablet WebKit verified the remaining Parking, removal, review, and operation-management feedback. |
| NeoScorpion | Settings, assignment planning, APU, Truck Manager, Fueler readings and completion, Dispatch assignments, follow-up fueling, corrections and lifecycle actions, Tail Notes, SPEAR settings and calibration actions, Nightly Assets, Fuel Truck Driver, vendor requests and manager overrides, Quick Fuel, PROF and Truck Rolldown copy. Hanzo and the Fuel Report have no write form. | **Complete.** Chromium and WebKit verified Scorpion feedback, retained drafts, read-only views, manager override validation and confirmed saves. PostgreSQL tests covered the conflicting operational writes. SPEAR Vault was tested with a local double. |
| NeoRain | Settings, shared Rainrock and Daily Briefing inputs, Inbound and Outbound clocks and overrides, one-off missions, Delay Info and historical notes, Outbound Meal/Jump/JS In, Include/Exclude, No Return, Crew Administration, HOT and Spare actions, Load Planner lineup and contacts, and Fuel ACK | **Complete.** Desktop Chromium and phone WebKit verified the remaining board forms, including the native submissions for Crew Administration, Tail Tools, Delay Info and Fuel ACK. |
| NeoErmac | Building Lineup slot autosave and employee attendance | Building Lineup explicit bulk save, Door View, Upcoming Pulls, Outbound edits and settings |
| NeoSektor | Employee attendance edits | Tunnel Conductor, Driver Routing, Ballmat, Live Counts, Discharge and operational settings edits |
| NeoSubZero | Shared status styling for Deice Dispatch aircraft actions and bulk planning receipts | Field-specific placement for deicing forms, standalone Deicer and DUCC forms, truck and fluid settings, callouts and FROST research controls |
| NeoGateway and Accounts & Access | Preferences success receipt, password change and password reset validation, reset receipt at sign-in, account-type and identity conversion feedback | Remaining account and app access administration, access requests, scoped permissions, sign-in errors, other recovery and authentication forms |
| NeoRaiden | Read-only operational boards, with navigation and display controls | No operational write form found on the boards |
| NeoReptile | Placeholder route | No write form found |

The inventory distinguishes the covered form paths from other forms that still require individual validation. A shared CSS rule alone does not establish correct placement, retained inputs or confirmed success on those other forms.

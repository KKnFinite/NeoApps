# Contextual form feedback for issue #191

Use the shared `_form_feedback.html` macros for server-rendered feedback and `NeoFormFeedback` for forms updated in place. A completed POST can redirect to a named receipt inside the originating workspace. Put a validation message directly after its control and associate it with `aria-describedby` and `aria-invalid`. Focus the first invalid control and open its containing disclosure when necessary. Keep a general error next to submission controls when the server cannot identify one field. Render success only after a confirmed save. An ambiguous result must tell the user to check saved values before retrying.

Keep rejected values and the original concurrency evidence. In workflows with a separate conflict screen, review the stale-token behavior before relocating the message. Passwords and recovery secrets must continue to follow their existing handling rules.

## Inventory

| Workspace | Covered forms | Forms still to verify or convert |
| --- | --- | --- |
| NeoStaffing | People Union and Management creation, bulk creation, shared editor, attendance edits shared with Sektor and Ermac | People management-area assignment and other roster actions, Org Chart, Staffing Board workflows outside the shared editor, Shift Flow settings, timecards, leave and vacation editors, recovery, accountability and configuration |
| NeoMotherBrain | Gateway Matrix, Sort Timeline’s interactive editor, Master Schedule board and standalone create/edit/bulk forms, standalone mission creation and editing, Node Refresh Timings, Planning live-action feedback and Tail Swap validation, Planning Spares create/remove and Mark/Clear receipts, typed and mobile Parking assignment, Parking Optimizer preview and apply, desktop ALP paste and preview controls, Parking Rules save receipts, Integration settings, Generate Operation, Sort-window edits and manual test Sort archive | Mission removal, browser verification of Mark/Clear on arrivals, remaining Parking board controls, import and review actions outside Planning, and remaining operation management actions |
| NeoScorpion | Main Settings field validation, Settings and SPEAR receipts, Truck Manager, rejected admin drafts, Fuel Dispatch assignment and inline fuel-save feedback, Fuel Truck Driver selection and local manager-form feedback | Remaining Dispatch actions, Fueler, full browser verification of manager overrides, vendor actions, Quick Fuel, Hanzo, fuel reports and full server-side field mapping for planning, APU, SPEAR and truck settings |
| NeoRain | Planned FPH and ground-time threshold settings, shared Rainrock and Daily Briefing report inputs, Inbound and Outbound clock editors, override receipts, one-off mission creation and editing, Delay Info including historical notes, Outbound Meal/Jump/JS In, Load Planner lineup assignments and contacts, Inbound and Outbound Include/Exclude, Outbound No Return, Crew Administration, and Flight/Tail Tools feedback including Spare create and clear | Verify HOT and Mark Spare on existing aircraft, and non-JavaScript board-action submissions |
| NeoErmac | Building Lineup slot autosave and employee attendance | Building Lineup explicit bulk save, Door View, Upcoming Pulls, Outbound edits and settings |
| NeoSektor | Employee attendance edits | Tunnel Conductor, Driver Routing, Ballmat, Live Counts, Discharge and operational settings edits |
| NeoSubZero | Shared status styling for Deice Dispatch aircraft actions and bulk planning receipts | Field-specific placement for deicing forms, standalone Deicer and DUCC forms, truck and fluid settings, callouts and FROST research controls |
| NeoGateway and Accounts & Access | Preferences success receipt, password change and password reset validation, reset receipt at sign-in | Account and app access administration, access requests, scoped permissions, sign-in errors, other recovery and authentication forms |
| NeoRaiden | Read-only operational boards, with navigation and display controls | No operational write form found on the boards |
| NeoReptile | Placeholder route | No write form found |

The inventory distinguishes the covered form paths from other forms that still require individual validation. A shared CSS rule alone does not establish correct placement, retained inputs or confirmed success on those other forms.

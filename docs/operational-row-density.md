# Operational row density

Use `operational-row` for a single line of data and add `operational-row--two-lines` when a subline or stacked control is needed. The defaults are 36px and 56px. Use the provided block padding and center content vertically. Let errors, receipts, long values, and text enlargement increase the height. Keep mobile control hit areas usable and allow long values to wrap.

| Workspace | Ordinary rows | Adoption |
| --- | --- | --- |
| NeoRain Load Planner Lineup | Night Master, current-Sort-only missions, and contact rows | This release |
| NeoRain Flight Boards | Editable mission rows and compact read-only mission and summary data | Adopted |
| NeoRain Rainrock | Read-only matrix and flight rows, including PNG | Adopted |
| NeoRaiden | Compact read-only reference | Existing presentation |
| NeoErmac and NeoSektor | Lineup, pull, dock, and operational table rows | Review separately |
| NeoStaffing | Attendance and employee roster rows | Review separately |
| NeoSubZero | Dispatch lines and treatment cards | Review separately |
| NeoScorpion | Dispatch, visit, and history rows | Dispatch owns its existing 75–150% setting |

Read-only tables can opt in to `operational-data-row` for compact padding without an editable height minimum. Expanded details, nested forms, Daily Briefing, and TV layouts use their own presentation rules.

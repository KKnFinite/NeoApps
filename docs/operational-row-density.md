# Operational row density

Opt an operational workspace in with `operational-density`. Use `operational-row` for editable rows and `operational-data-row` for read-only data. Add `operational-row--two-lines` or `operational-row--three-lines` only for genuine stacked content. Heights are minima. Let long text, errors and larger text settings expand the row, keep controls usable and center ordinary cells vertically.

| View | Editable minimum, 1 / 2 / 3 lines | Editable text | Read-only minimum, 1 / 2 / 3 lines | Read-only text |
| --- | --- | --- | --- | --- |
| Desktop Standard | 36 / 56 / 76 px | 12 px | 17 / 30 / 43 px | 12 px |
| Desktop Board View | 40 / 60 / 80 px | 14 px | 22 / 36 / 50 px | 13 px |
| General mobile | 36 / 56 / 76 px | Workspace typography | Existing compact layout | Workspace typography |

Editable rows use 3 px block padding and compact data rows use 1 px. Board sizing follows the existing Board View class (including its startup state). Width selects the existing desktop layout, and Board View chooses its density inside that layout.

- NeoRain applies both desktop modes to the Arrival and Departure Flight Boards, their summary tables, and Load Planner Lineup. Rainrock retains its existing report and PNG rules.
- NeoScorpion Fuel Dispatch uses the three-line desktop minimum and its existing gateway scale. Its fonts, numeric rails and contents still use Dispatch styling. RFD's original 75% remains in the legacy field for older releases and already-open tabs. The authorized Settings save to 100% stores the new preference separately, then applies 76 / 80 px desktop and a nominal 54.75 px mobile baseline. Other gateways retain their percentages and 73 px mobile baseline. Settings uses the signed current-value check before changing either preference.
- Raiden remains the compact read-only reference. Daily Briefing, TV and report exports, expanded details, specialized personal mobile screens (including Fueler and Truck Driver) and their View As presentations keep their own presentation rules.

For a rollback to a release before #258, leave the additive nullable column in place. The old application and cached Dispatch assets continue reading 75% for RFD with the old 98 px desktop and 73 px mobile baselines. If the old application changes the legacy preference, the restored shared presentation honors that change.

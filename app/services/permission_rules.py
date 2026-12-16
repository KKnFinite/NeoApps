from functools import wraps

from flask import flash, redirect, url_for
from flask_login import current_user

from app.extensions import db
from app.models import PermissionRule
from app.models.user import ROLE_LEVELS
from app.services.access_control import get_current_gateway, get_user_app_role, get_user_node_role, is_restricted_driver
from app.services.request_cache import (
    MISSING,
    get_request_cached,
    request_cached,
    set_request_cached,
)


DEFAULT_PERMISSION_RULES = (
    (
        "neoapps.portal.view",
        "watcher",
        "View the NeoApps Portal launch page.",
    ),
    (
        "neoapps.portal.request_access.edit",
        "watcher",
        "Request access to NeoApps systems from the Portal.",
    ),
    (
        "neoapps.portal_management.view",
        "grandmaster",
        "View NeoApps Portal Management screens.",
    ),
    (
        "neoapps.portal_management.edit",
        "grandmaster",
        "Approve or update Portal app access from Portal Management.",
    ),
    (
        "neoapps.user_management.view",
        "grandmaster",
        "View NeoApps user management screens.",
    ),
    (
        "neoapps.user_management.edit",
        "grandmaster",
        "Create users, update gateway access, set node roles, and reset emergency credentials.",
    ),
    (
        "neoapps.email_verification.resend",
        "grandmaster",
        "Resend an email verification link for an unverified NeoApps user.",
    ),
    (
        "neoapps.access_requests.view",
        "grandmaster",
        "View pending NeoGateway access requests.",
    ),
    (
        "neoapps.access_requests.edit",
        "grandmaster",
        "Approve or deny pending NeoGateway access requests.",
    ),
    (
        "neomotherbrain.permission_rules.view",
        "grandmaster",
        "View NeoApps Permission Rules.",
    ),
    (
        "neomotherbrain.permission_rules.edit",
        "grandmaster",
        "Save minimum-role dropdown settings for NeoApps Permission Rules.",
    ),
    (
        "neomotherbrain.system_settings.view",
        "operator",
        "View the NeoMotherBrain System Settings dashboard and status pages.",
    ),
    (
        "neomotherbrain.integrations.edit",
        "grandmaster",
        "Change NeoNode integration, migration, and compatibility-write settings.",
    ),
    (
        "neomotherbrain.node_refresh_timings.edit",
        "grandmaster",
        "Save gateway-scoped live-screen refresh timings.",
    ),
    (
        "neogateway.landing.view",
        "watcher",
        "View the NeoGateway RFD landing page.",
    ),
    (
        "neobid.placeholder.view",
        "watcher",
        "View the NeoBid placeholder page.",
    ),
    (
        "neomotherbrain.dashboard.view",
        "operator",
        "View NeoMotherBrain dashboard screens.",
    ),
    (
        "neomotherbrain.manage_sort.view",
        "operator",
        "View NeoMotherBrain Manage Sort screens.",
    ),
    (
        "neomotherbrain.manage_sort.edit",
        "simulator",
        "Save sort operation windows, mission rows, and generated sort data updates.",
    ),
    (
        "neomotherbrain.google_live_polling.edit",
        "grandmaster",
        "Enable or disable Google MotherBrain live polling in System Settings.",
    ),
    (
        "neomotherbrain.arrival_planning.view",
        "operator",
        "View NeoMotherBrain Arrival Planning screens.",
    ),
    (
        "neomotherbrain.arrival_planning.edit",
        "master",
        "Save Arrival Planning mission row time, tail, route, status, and parking updates.",
    ),
    (
        "neomotherbrain.arrival_planning.run",
        "master",
        "Import, process, add, hot, or ignore Arrival Planning review rows.",
    ),
    (
        "neomotherbrain.departure_planning.view",
        "operator",
        "View NeoMotherBrain Departure Planning screens.",
    ),
    (
        "neomotherbrain.departure_planning.edit",
        "master",
        "Save Departure Planning mission row time, tail, route, status, and tail-swap updates.",
    ),
    (
        "neomotherbrain.departure_planning.run",
        "master",
        "Import, process, add, hot, or ignore Departure Planning review rows.",
    ),
    (
        "neomotherbrain.master_schedule.view",
        "operator",
        "View NeoMotherBrain Master Schedule screens.",
    ),
    (
        "neomotherbrain.master_schedule.edit",
        "simulator",
        "Create, update, deactivate, and delete NeoMotherBrain Master Schedule rows.",
    ),
    (
        "neomotherbrain.gateway_matrix.view",
        "operator",
        "View NeoMotherBrain Gateway Matrix screens.",
    ),
    (
        "neomotherbrain.gateway_matrix.edit",
        "simulator",
        "Save Gateway Matrix active sort day and sort window settings.",
    ),
    (
        "neomotherbrain.sort_timeline.view",
        "grandmaster",
        "View NeoMotherBrain Sort Timeline API planning settings.",
    ),
    (
        "neomotherbrain.sort_timeline.edit",
        "grandmaster",
        "Save Sort Timeline API planning windows and monthly usage settings.",
    ),
    (
        "neomotherbrain.manage_api.view",
        "grandmaster",
        "View NeoMotherBrain Manage API diagnostics and manual polling tools.",
    ),
    (
        "neomotherbrain.manage_api.run",
        "grandmaster",
        "Run manual Flight API poll and replay actions.",
    ),
    (
        "neomotherbrain.flight_api_review.view",
        "simulator",
        "View unmatched UPS Flight API review queue.",
    ),
    (
        "neomotherbrain.flight_api_review.edit",
        "simulator",
        "Add or ignore unmatched UPS Flight API review items.",
    ),
    (
        "neomotherbrain.flight_api_auto_poll.trigger",
        "simulator",
        "Trigger one passive Flight API auto-poll eligibility check.",
    ),
    (
        "motherbrain.parking_rules.view",
        "simulator",
        "View NeoMotherBrain Parking Rules settings.",
    ),
    (
        "motherbrain.parking_rules.edit",
        "simulator",
        "Save Parking Rules rows, blocked positions, aircraft rules, and optimizer settings.",
    ),
    (
        "motherbrain.parking_plan.view",
        "operator",
        "View NeoMotherBrain Parking Plan screens.",
    ),
    (
        "motherbrain.parking_plan.edit",
        "simulator",
        "Assign, clear, swap, annotate, and update tail-state controls on Parking Plan.",
    ),
    (
        "motherbrain.parking_optimizer.run",
        "master",
        "Run future NeoMotherBrain Parking Plan optimizer previews.",
    ),
    (
        "motherbrain.parking_optimizer.apply",
        "master",
        "Apply future NeoMotherBrain Parking Plan optimizer results.",
    ),
    (
        "motherbrain.parking_conflicts.view",
        "operator",
        "View NeoMotherBrain Parking Plan conflict alerts.",
    ),
    (
        "neoermac.dashboard.view",
        "watcher",
        "View the NeoErmac dashboard.",
    ),
    (
        "neoermac.upcoming_pulls.view",
        "watcher",
        "View NeoErmac Upcoming Pulls.",
    ),
    (
        "neoermac.building_lineup.view",
        "operator",
        "View NeoErmac Building Lineup screens.",
    ),
    (
        "neoermac.building_lineup.edit",
        "simulator",
        "Assign destinations and save NeoErmac Building Lineup pull-time entries.",
    ),
    (
        "neoermac.door_view.view",
        "operator",
        "View NeoErmac Door View screens.",
    ),
    (
        "neoermac.door_view.edit",
        "operator",
        "Edit NeoErmac Door View pulls and ULD requests.",
    ),
    (
        "neoermac.view_outbound.view",
        "watcher",
        "View NeoErmac outbound destination summary screens.",
    ),
    (
        "neoermac.tug_assignments.view",
        "watcher",
        "View NeoErmac Tug Assignments placeholder.",
    ),
    (
        "neoermac.tug_assignments.edit",
        "master",
        "Save future NeoErmac Tug Assignments updates when the screen is activated.",
    ),
    (
        "neoermac.settings.view",
        "simulator",
        "View NeoErmac live refresh settings.",
    ),
    (
        "neoermac.refresh_settings.edit",
        "grandmaster",
        "Edit NeoErmac shared live-screen refresh interval.",
    ),
    (
        "neosektor.dashboard.view",
        "watcher",
        "View the NeoSektor dashboard.",
    ),
    (
        "neosektor.settings.view",
        "master",
        "View NeoSektor Google Sheets compatibility settings.",
    ),
    (
        "neosektor.settings.edit",
        "master",
        "Enable or disable NeoSektor Google Sheets compatibility synchronization.",
    ),
    (
        "neosektor.live_counts.view",
        "watcher",
        "View NeoSektor Live Counts screens.",
    ),
    (
        "neosektor.ebm.view",
        "operator",
        "View NeoSektor EBM Ballmat Operations screens.",
    ),
    (
        "neosektor.ebm.edit",
        "operator",
        "Edit NeoSektor EBM Ballmat Operations counts and bay status.",
    ),
    (
        "neosektor.wbm.view",
        "operator",
        "View NeoSektor WBM Ballmat Operations screens.",
    ),
    (
        "neosektor.wbm.edit",
        "operator",
        "Edit NeoSektor WBM Ballmat Operations counts and bay status.",
    ),
    (
        "neosektor.conductor.view",
        "simulator",
        "View NeoSektor Tunnel Conductor screens.",
    ),
    (
        "neosektor.tunnel_conductor.edit",
        "simulator",
        "Save NeoSektor Tunnel Conductor unload settings and routing updates.",
    ),
    (
        "neosektor.discharge.view",
        "operator",
        "View NeoSektor Discharge screens.",
    ),
    (
        "neosektor.discharge.edit",
        "operator",
        "Save NeoSektor Discharge counts, unload progress, and bay status updates.",
    ),
    (
        "neosektor.driver_routing.view",
        "watcher",
        "View NeoSektor Driver Routing screens.",
    ),
    (
        "neoscorpion.dashboard.view",
        "watcher",
        "View the NeoScorpion dashboard.",
    ),
    (
        "neoscorpion.fuel_dispatch.view",
        "operator",
        "View NeoScorpion Fuel Dispatch screens.",
    ),
    (
        "neoscorpion.fueling_board.view",
        "watcher",
        "View the read-only current-sort NeoScorpion Fueling Board.",
    ),
    ("neoscorpion.truck_driver.view", "watcher", "View current-sort truck missions and tank readings."),
    ("neoscorpion.truck_driver.edit", "operator", "Select your own current-sort truck; no fueling edits."),
    (
        "neoscorpion.fuel_dispatch.edit",
        "simulator",
        "Edit NeoScorpion dispatcher fuel assignments and mission fuel requirements.",
    ),
    (
        "neoscorpion.hanzo.view",
        "operator",
        "View the NeoScorpion Hanzo shadow-validation workspace.",
    ),
    (
        "neoscorpion.fuel_assignments.view",
        "operator",
        "Be selected for NeoScorpion fuel assignments.",
    ),
    (
        "neoscorpion.fueler.view",
        "watcher",
        "View assigned NeoScorpion fueler work.",
    ),
    (
        "neoscorpion.fueler.edit",
        "operator",
        "Enter NeoScorpion fueler FOB, APU, transfer, and actual fuel data.",
    ),
    (
        "neoscorpion.truck_manager.view",
        "operator",
        "View NeoScorpion fuel truck state.",
    ),
    (
        "neoscorpion.truck_manager.edit",
        "simulator",
        "Edit NeoScorpion fuel trucks and vendor driver assignments.",
    ),
    (
        "neoscorpion.settings.view",
        "simulator",
        "View NeoScorpion fuel settings.",
    ),
    (
        "neoscorpion.settings.edit",
        "master",
        "Save NeoScorpion fuel density and fuel threshold settings.",
    ),
    (
        "neoscorpion.apu_rates.edit",
        "simulator",
        "Edit NeoScorpion aircraft APU allowance rates.",
    ),
    (
        "neoscorpion.refresh_settings.edit",
        "grandmaster",
        "Edit NeoScorpion live-screen refresh intervals.",
    ),
    (
        "neoscorpion.history.view",
        "operator",
        "View NeoScorpion completed fuel history.",
    ),
    (
        "neorain.inbound.view",
        "watcher",
        "View NeoRain Inbound workspace.",
    ),
    (
        "neorain.inbound.edit",
        "simulator",
        "Edit NeoRain Inbound workspace.",
    ),
    ("neorain.load_planner.view", "watcher", "View personally assigned NeoRain departures."),
    ("neorain.load_planner.acknowledge", "simulator", "Acknowledge fuel on personally assigned departures."),
    (
        "neorain.outbound.view",
        "watcher",
        "View NeoRain Outbound workspace.",
    ),
    (
        "neorain.outbound.edit",
        "simulator",
        "Edit NeoRain Outbound workspace.",
    ),
    (
        "neorain.load_planner_lineup.view",
        "watcher",
        "View NeoRain Load Planner Lineup workspace.",
    ),
    (
        "neorain.rainrock.view",
        "watcher",
        "View NeoRain nightly Rainrock recap.",
    ),
    ('neorain.inbound.sta.edit', 'operator', 'Edit current-sort arrival STA overrides.'),
    ('neorain.inbound.block_in.edit', 'operator', 'Correct current-sort actual Block-In.'),
    ('neorain.outbound.etd.edit', 'operator', 'Edit current-sort estimated departure without changing STD.'),
    ('neorain.outbound.milestones.edit', 'operator', 'Edit current-sort outbound operational overrides.'),
    (
        "neorain.rainrock.edit",
        "operator",
        "Edit NeoRain sort-scoped recap inputs.",
    ),
    (
        "neorain.daily_briefing.view",
        "watcher",
        "View and copy the NeoRain Daily Briefing.",
    ),
    (
        "neorain.load_planner_lineup.edit",
        "operator",
        "Edit NeoRain Load Planner Lineup workspace.",
    ),
    (
        "neorain.settings.view",
        "watcher",
        "View NeoRain Settings workspace.",
    ),
    (
        "neorain.settings.edit",
        "simulator",
        "Edit NeoRain Settings workspace.",
    ),
    (
        "neorain.refresh_settings.edit",
        "grandmaster",
        "Edit NeoRain live-screen refresh intervals.",
    ),
    (
        "neorain.crew_admin.edit",
        "operator",
        "Edit NeoRain Crew Admin assignments.",
    ),
    (
        "neorain.outbound.service_fields.edit",
        "operator",
        "Edit NeoRain Outbound Meal, Jump, and JS In independently of milestones.",
    ),
    (
        "neosubzero.pretreat.view",
        "watcher",
        "View NeoSub-Zero Pretreat workspace.",
    ),
    (
        "neosubzero.pretreat.edit",
        "simulator",
        "Edit NeoSub-Zero Pretreat operations.",
    ),
    (
        "neosubzero.outbound.view",
        "watcher",
        "View NeoSub-Zero Outbound operations.",
    ),
    (
        "neosubzero.outbound.edit",
        "simulator",
        "Edit NeoSub-Zero departure-deice operations.",
    ),
    (
        "neosubzero.coordinator.view",
        "simulator",
        "View the NeoSub-Zero Coordinator workspace.",
    ),
    (
        "neosubzero.coordinator.edit",
        "simulator",
        "Coordinate NeoSub-Zero departure-deice operations.",
    ),
    (
        "neosubzero.ucc.view",
        "watcher",
        "View the NeoSub-Zero UCC workspace.",
    ),
    (
        "neosubzero.ucc.edit",
        "simulator",
        "Edit NeoSub-Zero UCC Driver and Flyer staffing.",
    ),
    (
        "neosubzero.deicer_mobile.view",
        "operator",
        "Use the assigned NeoSub-Zero Deicer Mobile workspace.",
    ),
    (
        "neosubzero.deicer_mobile.edit",
        "operator",
        "Save the assigned Deicer Mobile position's truck and spray gallons.",
    ),
    (
        "neosubzero.deice_log.view",
        "watcher",
        "View the NeoSub-Zero Cryotech-oriented Deice Log.",
    ),
    (
        "neosubzero.callouts.view",
        "watcher",
        "View NeoSub-Zero current-sort Deice staffing and callouts.",
    ),
    (
        "neosubzero.callouts.edit",
        "simulator",
        "Manage NeoSub-Zero current-sort Deice callouts.",
    ),
    (
        "neosubzero.qualifications.view",
        "watcher",
        "View employee Deice qualification status.",
    ),
    (
        "neosubzero.qualifications.edit",
        "simulator",
        "Grant or remove shared employee Deice qualifications.",
    ),
    (
        "neosubzero.truck_management.view",
        "watcher",
        "View the NeoSub-Zero deice truck registry.",
    ),
    (
        "neosubzero.truck_management.edit",
        "simulator",
        "Register, edit, change service status, and archive NeoSub-Zero deice trucks.",
    ),
    (
        "neosubzero.settings.view",
        "watcher",
        "View NeoSub-Zero Settings.",
    ),
    (
        "neosubzero.settings.edit",
        "master",
        "Edit NeoSub-Zero settings and refresh intervals.",
    ),
    (
        "neostaffing.board.view",
        "watcher",
        "View the NeoStaffing Board dashboard.",
    ),
    (
        "neostaffing.seniority.view",
        "watcher",
        "View NeoStaffing Seniority screens.",
    ),
    (
        "neostaffing.people.view",
        "watcher",
        "View NeoStaffing People screens.",
    ),
    (
        "neostaffing.people.edit",
        "simulator",
        "Create, update, deactivate, delete, assign, move, or clear NeoStaffing people records.",
    ),
    (
        "neostaffing.people.bulk_actions",
        "simulator",
        "Bulk assign, move, or clear NeoStaffing People work-area assignments.",
    ),
    (
        "neostaffing.bulk_change.use",
        "operator",
        "Stage and apply or submit coordinated NeoStaffing changes.",
    ),
    (
        "neostaffing.attendance.take",
        "operator",
        "Record or update NeoStaffing daily attendance.",
    ),
    (
        "neostaffing.staffing_groups.view",
        "operator",
        "View NeoStaffing Staffing Groups and current Daily Staffing totals.",
    ),
    (
        "neostaffing.staffing_groups.edit",
        "master",
        "Create, rename, activate, deactivate, and change NeoStaffing Staffing Groups.",
    ),
    (
        "neostaffing.change_requests.view",
        "watcher",
        "View NeoStaffing employee change requests and history.",
    ),
    (
        "neostaffing.change_requests.submit",
        "operator",
        "Submit or withdraw PT Supervisor employee change requests.",
    ),
    (
        "neostaffing.change_requests.approve",
        "operator",
        "Approve, deny, or reverse NeoStaffing employee change requests when management classification permits.",
    ),
    (
        "neostaffing.org_chart.view",
        "watcher",
        "View the NeoStaffing Org Chart.",
    ),
    (
        "neostaffing.org_chart.edit_structure",
        "master",
        "Create, update, move, deactivate, or remove NeoStaffing org units.",
    ),
    (
        "neostaffing.reports.view",
        "operator",
        "View NeoStaffing Reports.",
    ),
    (
        "neostaffing.vacation_selection.view",
        "watcher",
        "View the NeoStaffing Vacation Selection placeholder.",
    ),
    (
        "neostaffing.vacation_selection.edit",
        "watcher",
        "Submit permitted vacation selections and management calendar actions.",
    ),
    (
        "neostaffing.settings.edit",
        "master",
        "Save NeoStaffing operational settings such as qualifying holidays.",
    ),
    (
        "neostaffing.permissions.view",
        "master",
        "View NeoStaffing permission settings.",
    ),
    (
        "neostaffing.permissions.edit",
        "grandmaster",
        "Save NeoStaffing minimum-role permission settings.",
    ),
    (
        "neostaffing.management.assign",
        "simulator",
        "Assign or remove NeoStaffing management leadership scopes.",
    ),
    (
        "neostaffing.app_management.view",
        "master",
        "View NeoStaffing App Management.",
    ),
    (
        "neostaffing.hierarchy.view",
        "master",
        "View NeoStaffing hierarchy management.",
    ),
    (
        "neostaffing.hierarchy.edit",
        "master",
        "Create, update, deactivate, or remove NeoStaffing hierarchy units.",
    ),
    (
        "neostaffing.planned_staffing.view",
        "master",
        "View NeoStaffing planned staffing management.",
    ),
    (
        "neostaffing.planned_staffing.edit",
        "master",
        "Save NeoStaffing planned staffing requirement rows.",
    ),
    (
        "neostaffing.people_management.view",
        "master",
        "View NeoStaffing People Management.",
    ),
    (
        "neostaffing.people_management.edit",
        "simulator",
        "Create, update, deactivate, or delete NeoStaffing people.",
    ),
    (
        "neostaffing.work_assignments.view",
        "master",
        "View NeoStaffing Work Assignments.",
    ),
    (
        "neostaffing.work_assignments.edit",
        "simulator",
        "Assign or clear NeoStaffing work areas.",
    ),
    (
        "neostaffing.management_assignments.view",
        "master",
        "View NeoStaffing Management Assignments.",
    ),
    (
        "neostaffing.management_assignments.edit",
        "simulator",
        "Create or remove NeoStaffing management assignments.",
    ),
)

LEGACY_PERMISSION_MINIMUM_ROLES = {
    "neostaffing.reports.view": {"watcher"},
    "neostaffing.people_management.edit": {"master"},
    "neostaffing.work_assignments.edit": {"master"},
    "neostaffing.management_assignments.edit": {"master"},
}

LEGACY_PERMISSION_DESCRIPTIONS = {
    "neoapps.user_management.edit": {
        "Edit NeoApps users, gateway access, node roles, and emergency resets.",
    },
    "neomotherbrain.permission_rules.edit": {
        "Edit NeoApps Permission Rules.",
    },
    "neomotherbrain.manage_sort.edit": {
        "Edit NeoMotherBrain sort operation windows, missions, and generated sort data.",
    },
    "neomotherbrain.arrival_planning.edit": {
        "Edit NeoMotherBrain Arrival Planning mission rows.",
    },
    "neomotherbrain.departure_planning.edit": {
        "Edit NeoMotherBrain Departure Planning mission rows.",
    },
    "neomotherbrain.master_schedule.edit": {
        "Edit NeoMotherBrain Master Schedule rows and active status.",
    },
    "neomotherbrain.gateway_matrix.edit": {
        "Edit NeoMotherBrain Gateway Matrix active sort days.",
    },
    "neomotherbrain.sort_timeline.edit": {
        "Edit NeoMotherBrain Sort Timeline API planning settings.",
    },
    "motherbrain.parking_rules.edit": {
        "Edit NeoMotherBrain Parking Rules settings.",
    },
    "motherbrain.parking_plan.edit": {
        "Edit NeoMotherBrain Parking Plan assignments and tail state controls.",
    },
    "neoermac.building_lineup.edit": {
        "Edit NeoErmac Building Lineup screens.",
    },
    "neoermac.tug_assignments.edit": {
        "Edit NeoErmac Tug Assignments.",
    },
    "neosektor.tunnel_conductor.edit": {
        "Edit NeoSektor Tunnel Conductor screens.",
    },
    "neosektor.discharge.edit": {
        "Edit NeoSektor Discharge screens.",
    },
    "neoscorpion.settings.edit": {
        "Edit NeoScorpion fuel settings.",
    },
    "neoscorpion.apu_rates.edit": {
        "Edit NeoScorpion aircraft APU allowance rates.",
    },
    "neoscorpion.refresh_settings.edit": {
        "Edit NeoScorpion live-screen refresh intervals.",
    },
    "neorain.refresh_settings.edit": {
        "Edit NeoRain live-screen refresh intervals.",
    },
    "neostaffing.hierarchy.edit": {
        "Edit NeoStaffing hierarchy units.",
    },
    "neostaffing.planned_staffing.edit": {
        "Edit NeoStaffing planned staffing requirements.",
    },
}

PERMISSION_RULE_GROUPS = (
    ("system", "NeoGateway / System", ("neogateway.", "neoapps.", "system.")),
    ("motherbrain", "NeoMotherBrain", ("neomotherbrain.", "motherbrain.")),
    ("sektor", "NeoSektor", ("neosektor.", "sektor.")),
    ("ermac", "NeoErmac", ("neoermac.", "ermac.")),
    ("scorpion", "NeoScorpion", ("neoscorpion.", "scorpion.")),
    ("staffing", "NeoStaffing", ("neostaffing.", "staffing.")),
    ("bid", "NeoBid", ("neobid.", "bid.")),
    ("reptile", "NeoReptile", ("neoreptile.", "reptile.")),
    ("subzero", "NeoSub-Zero", ("neosubzero.", "subzero.", "neosub-zero.", "sub-zero.")),
    ("rain", "NeoRain", ("neorain.", "rain.")),
)

PERMISSION_ACTION_LABELS = {
    "view": "View",
    "edit": "Edit",
    "trigger": "Trigger / Run",
}

# Retained in the seed set so existing databases stay compatible, but these
# capabilities no longer govern a route. Node Permissions is now the sole
# permission administration surface.
RETIRED_PERMISSION_KEYS = {
    "neostaffing.permissions.view",
    "neostaffing.permissions.edit",
}

PERMISSION_ACTION_ORDER = ("view", "edit", "trigger")

# Keep this registry aligned with routed NeoApps pages. New page/view permissions
# should default to View=Watcher and Edit=Operator unless an existing surface is
# intentionally stricter.
PERMISSION_RULE_ITEMS = (
    (
        "system",
        "neoapps.portal",
        "NeoApps Portal",
        "NeoApps app launch and access request landing page.",
        {
            "view": "neoapps.portal.view",
            "edit": "neoapps.portal.request_access.edit",
        },
    ),
    (
        "system",
        "neogateway.landing",
        "NeoGateway Landing",
        "RFD NeoGateway landing, active sort selector, and NeoNode launch links.",
        {
            "view": "neogateway.landing.view",
        },
    ),
    (
        "system",
        "neoapps.portal_management",
        "Portal Management",
        "NeoApps Portal Management app access controls.",
        {
            "view": "neoapps.portal_management.view",
            "edit": "neoapps.portal_management.edit",
        },
    ),
    (
        "system",
        "neoapps.user_management",
        "User Management",
        "NeoApps user accounts, gateway access, node roles, and emergency resets.",
        {
            "view": "neoapps.user_management.view",
            "edit": "neoapps.user_management.edit",
        },
    ),
    (
        "system",
        "neoapps.email_verification",
        "Resend Verification Email",
        "Issue a replacement verification link for an unverified NeoApps user.",
        {
            "trigger": "neoapps.email_verification.resend",
        },
    ),
    (
        "system",
        "neoapps.access_requests",
        "Access Requests",
        "Pending NeoGateway access approval queue.",
        {
            "view": "neoapps.access_requests.view",
            "edit": "neoapps.access_requests.edit",
        },
    ),
    (
        "bid",
        "neobid.placeholder",
        "NeoBid Placeholder",
        "NeoBid Coming Soon placeholder page.",
        {
            "view": "neobid.placeholder.view",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.dashboard",
        "Dashboard",
        "NeoMotherBrain dashboard tile landing page.",
        {
            "view": "neomotherbrain.dashboard.view",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.permission_rules",
        "Node Permissions",
        "Central NeoApps node, page, and action role thresholds.",
        {
            "view": "neomotherbrain.permission_rules.view",
            "edit": "neomotherbrain.permission_rules.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.system_settings",
        "System Settings",
        "NeoMotherBrain system administration dashboard and status pages.",
        {
            "view": "neomotherbrain.system_settings.view",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.integrations",
        "Integrations & Migration",
        "NeoNode integration modes, migration controls, and compatibility writes.",
        {
            "edit": "neomotherbrain.integrations.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.node_refresh_timings",
        "Node Refresh Timings",
        "Gateway-scoped live-screen refresh cadence administration.",
        {
            "edit": "neomotherbrain.node_refresh_timings.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.manage_sort",
        "Manage Sort",
        "Sort summary, selected sort windows, and mission maintenance.",
        {
            "view": "neomotherbrain.manage_sort.view",
            "edit": "neomotherbrain.manage_sort.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.google_live_polling",
        "Google Live Polling",
        "System Settings control for Google MotherBrain live polling.",
        {
            "edit": "neomotherbrain.google_live_polling.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.arrival_planning",
        "Arrival Planning",
        "Arrival ALP/API planning rows and current arrival mission list.",
        {
            "view": "neomotherbrain.arrival_planning.view",
            "edit": "neomotherbrain.arrival_planning.edit",
            "trigger": "neomotherbrain.arrival_planning.run",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.departure_planning",
        "Departure Planning",
        "Departure ALP/API planning rows, tail swaps, and current departure mission list.",
        {
            "view": "neomotherbrain.departure_planning.view",
            "edit": "neomotherbrain.departure_planning.edit",
            "trigger": "neomotherbrain.departure_planning.run",
        },
    ),
    (
        "motherbrain",
        "motherbrain.parking_plan",
        "Parking Plan",
        "Parking Plan board, manual assignment controls, and tail state updates.",
        {
            "view": "motherbrain.parking_plan.view",
            "edit": "motherbrain.parking_plan.edit",
        },
    ),
    (
        "motherbrain",
        "motherbrain.parking_rules",
        "Parking Rules",
        "Parking Plan rules and optimizer settings.",
        {
            "view": "motherbrain.parking_rules.view",
            "edit": "motherbrain.parking_rules.edit",
        },
    ),
    (
        "motherbrain",
        "motherbrain.parking_optimizer",
        "Parking Optimizer",
        "Suggest Parking Plan optimizer preview.",
        {
            "trigger": "motherbrain.parking_optimizer.run",
        },
    ),
    (
        "motherbrain",
        "motherbrain.parking_optimizer_apply",
        "Parking Optimizer Apply",
        "Apply generated Parking Plan optimizer recommendations.",
        {
            "trigger": "motherbrain.parking_optimizer.apply",
        },
    ),
    (
        "motherbrain",
        "motherbrain.parking_conflicts",
        "Parking Conflict Alerts",
        "Parking Plan validation and conflict alert visibility.",
        {
            "view": "motherbrain.parking_conflicts.view",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.gateway_matrix",
        "Gateway Matrix",
        "Gateway Matrix sort day configuration.",
        {
            "view": "neomotherbrain.gateway_matrix.view",
            "edit": "neomotherbrain.gateway_matrix.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.master_schedule",
        "Master Schedule",
        "Master Arrival/Departure Plan schedule rows.",
        {
            "view": "neomotherbrain.master_schedule.view",
            "edit": "neomotherbrain.master_schedule.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.sort_timeline",
        "Sort Timeline",
        "API planning settings, polling windows, and monthly usage planning.",
        {
            "view": "neomotherbrain.sort_timeline.view",
            "edit": "neomotherbrain.sort_timeline.edit",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.manage_api",
        "Manage API",
        "Flight API diagnostics, manual poll, and replay tools.",
        {
            "view": "neomotherbrain.manage_api.view",
            "trigger": "neomotherbrain.manage_api.run",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.flight_api_auto_poll",
        "Flight API Auto Poll",
        "Passive auto-poll eligibility checks and provider polling trigger.",
        {
            "trigger": "neomotherbrain.flight_api_auto_poll.trigger",
        },
    ),
    (
        "motherbrain",
        "neomotherbrain.flight_api_review",
        "Unmatched Queue",
        "UPS Flight API review queue and accepted/ignored review items.",
        {
            "view": "neomotherbrain.flight_api_review.view",
            "edit": "neomotherbrain.flight_api_review.edit",
        },
    ),
    (
        "sektor",
        "neosektor.dashboard",
        "Dashboard",
        "NeoSektor dashboard and operation tile launch page.",
        {
            "view": "neosektor.dashboard.view",
        },
    ),
    (
        "sektor",
        "neosektor.live_counts",
        "Live Counts",
        "NeoSektor Live Counts screen.",
        {
            "view": "neosektor.live_counts.view",
        },
    ),
    (
        "sektor",
        "neosektor.settings",
        "Settings",
        "NeoSektor Google Sheets compatibility control.",
        {
            "view": "neosektor.settings.view",
            "edit": "neosektor.settings.edit",
        },
    ),
    (
        "sektor",
        "neosektor.ebm",
        "East Ballmat",
        "NeoSektor East Ballmat Operations screen.",
        {
            "view": "neosektor.ebm.view",
            "edit": "neosektor.ebm.edit",
        },
    ),
    (
        "sektor",
        "neosektor.wbm",
        "West Ballmat",
        "NeoSektor West Ballmat Operations screen.",
        {
            "view": "neosektor.wbm.view",
            "edit": "neosektor.wbm.edit",
        },
    ),
    (
        "sektor",
        "neosektor.tunnel_conductor",
        "Tunnel Conductor",
        "NeoSektor Tunnel Conductor screen.",
        {
            "view": "neosektor.conductor.view",
            "edit": "neosektor.tunnel_conductor.edit",
        },
    ),
    (
        "sektor",
        "neosektor.discharge",
        "Discharge",
        "NeoSektor Discharge screen.",
        {
            "view": "neosektor.discharge.view",
            "edit": "neosektor.discharge.edit",
        },
    ),
    (
        "sektor",
        "neosektor.driver_routing",
        "Driver Routing",
        "NeoSektor Driver Routing screen.",
        {
            "view": "neosektor.driver_routing.view",
        },
    ),
    (
        "ermac",
        "neoermac.dashboard",
        "Dashboard",
        "NeoErmac dashboard and operation tile launch page.",
        {
            "view": "neoermac.dashboard.view",
        },
    ),
    (
        "ermac",
        "neoermac.upcoming_pulls",
        "Upcoming Pulls",
        "NeoErmac Upcoming Pulls screen.",
        {
            "view": "neoermac.upcoming_pulls.view",
        },
    ),
    (
        "ermac",
        "neoermac.building_lineup",
        "Building Lineup",
        "NeoErmac Building Lineup screen.",
        {
            "view": "neoermac.building_lineup.view",
            "edit": "neoermac.building_lineup.edit",
        },
    ),
    (
        "ermac",
        "neoermac.door_view",
        "Door View",
        "NeoErmac Door View screen.",
        {
            "view": "neoermac.door_view.view",
            "edit": "neoermac.door_view.edit",
        },
    ),
    (
        "ermac",
        "neoermac.view_outbound",
        "View Outbound",
        "NeoErmac outbound destination summary screen.",
        {
            "view": "neoermac.view_outbound.view",
        },
    ),
    (
        "ermac",
        "neoermac.tug_assignments",
        "Tug Assignments",
        "NeoErmac Tug Assignments placeholder and future tug update controls.",
        {
            "view": "neoermac.tug_assignments.view",
            "edit": "neoermac.tug_assignments.edit",
        },
    ),
    (
        "ermac",
        "neoermac.settings",
        "Settings",
        "NeoErmac shared live refresh setting.",
        {
            "view": "neoermac.settings.view",
            "edit": "neoermac.refresh_settings.edit",
        },
    ),
    (
        "scorpion",
        "neoscorpion.dashboard",
        "Dashboard",
        "NeoScorpion dashboard and fuel operation launch page.",
        {
            "view": "neoscorpion.dashboard.view",
        },
    ),
    (
        "scorpion",
        "neoscorpion.fuel_dispatch",
        "Fuel Dispatch",
        "NeoScorpion Fuel Dispatch screen.",
        {
            "view": "neoscorpion.fuel_dispatch.view",
            "edit": "neoscorpion.fuel_dispatch.edit",
        },
    ),
    (
        "scorpion",
        "neoscorpion.fueling_board",
        "Fueling Board",
        "Read-only current-sort fuel assignment board.",
        {
            "view": "neoscorpion.fueling_board.view",
        },
    ),
    ("scorpion", "neoscorpion.truck_driver", "Fuel Truck Driver", "Current-sort fuel truck driver selection and read-only work.",
     {"view": "neoscorpion.truck_driver.view", "edit": "neoscorpion.truck_driver.edit"}),
    (
        "scorpion",
        "neoscorpion.fueler",
        "Fueler",
        "NeoScorpion Fueler screen.",
        {
            "view": "neoscorpion.fueler.view",
            "edit": "neoscorpion.fueler.edit",
        },
    ),
    (
        "scorpion",
        "neoscorpion.hanzo",
        "Hanzo",
        "NeoScorpion read-only Hanzo shadow-validation workspace.",
        {
            "view": "neoscorpion.hanzo.view",
        },
    ),
    (
        "scorpion",
        "neoscorpion.fuel_assignments",
        "Fuel Assignments",
        "Eligibility for selection as a NeoScorpion fueler.",
        {
            "view": "neoscorpion.fuel_assignments.view",
        },
    ),
    (
        "scorpion",
        "neoscorpion.truck_manager",
        "Truck Manager",
        "NeoScorpion Truck Manager screen.",
        {
            "view": "neoscorpion.truck_manager.view",
            "edit": "neoscorpion.truck_manager.edit",
        },
    ),
    (
        "scorpion",
        "neoscorpion.settings",
        "Settings",
        "NeoScorpion fuel settings.",
        {
            "view": "neoscorpion.settings.view",
            "edit": "neoscorpion.settings.edit",
        },
    ),
    (
        "scorpion",
        "neoscorpion.history",
        "Fuel History",
        "NeoScorpion completed fuel history.",
        {
            "view": "neoscorpion.history.view",
        },
    ),
    (
        "rain",
        "neorain.inbound",
        "Inbound",
        "NeoRain Inbound workspace.",
        {
            "view": "neorain.inbound.view",
            "edit": "neorain.inbound.edit",
        },
    ),
    (
        "rain",
        "neorain.outbound",
        "Outbound",
        "NeoRain Outbound workspace.",
        {
            "view": "neorain.outbound.view",
            "edit": "neorain.outbound.edit",
        },
    ),
    ("rain", "neorain.load_planner", "Load Planner", "Personally assigned current-Sort departures.",
        {"view": "neorain.load_planner.view", "edit": "neorain.load_planner.acknowledge"}),
    (
        "rain",
        "neorain.load_planner_lineup",
        "Load Planner Lineup",
        "NeoRain Load Planner Lineup workspace.",
        {
            "view": "neorain.load_planner_lineup.view",
            "edit": "neorain.load_planner_lineup.edit",
        },
    ),
    (
        "rain",
        "neorain.rainrock",
        "Rainrock",
        "NeoRain nightly recap and operator inputs.",
        {"view": "neorain.rainrock.view", "edit": "neorain.rainrock.edit"},
    ),
    (
        "rain",
        "neorain.daily_briefing",
        "Daily Briefing",
        "NeoRain copy-ready nightly briefing.",
        {"view": "neorain.daily_briefing.view"},
    ),
    (
        "rain",
        "neorain.settings",
        "Settings",
        "NeoRain Settings workspace.",
        {
            "view": "neorain.settings.view",
            "edit": "neorain.settings.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.pretreat",
        "Pretreat",
        "NeoSub-Zero Pretreat planning and treatment operations.",
        {
            "view": "neosubzero.pretreat.view",
            "edit": "neosubzero.pretreat.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.outbound",
        "Outbound",
        "NeoSub-Zero departure-deice operations.",
        {
            "view": "neosubzero.outbound.view",
            "edit": "neosubzero.outbound.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.coordinator",
        "Coordinator Controls",
        "Coordinator access and actions in Deice Dispatch Outbound.",
        {
            "view": "neosubzero.coordinator.view",
            "edit": "neosubzero.coordinator.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.ucc",
        "UCC",
        "NeoSub-Zero UCC ramp and staffing operations.",
        {
            "view": "neosubzero.ucc.view",
            "edit": "neosubzero.ucc.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.deicer_mobile",
        "Deicer Mobile",
        "Assigned Deicer Mobile truck and gallon entry.",
        {
            "view": "neosubzero.deicer_mobile.view",
            "edit": "neosubzero.deicer_mobile.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.deice_log",
        "Deice Log",
        "Read-only Cryotech-oriented Deice Log.",
        {
            "view": "neosubzero.deice_log.view",
        },
    ),
    (
        "subzero",
        "neosubzero.callouts",
        "Callout Management",
        "Current-sort Deice callout pool.",
        {
            "view": "neosubzero.callouts.view",
            "edit": "neosubzero.callouts.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.qualifications",
        "Qualifications",
        "Shared employee Deice qualification management.",
        {
            "view": "neosubzero.qualifications.view",
            "edit": "neosubzero.qualifications.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.truck_management",
        "Truck Management",
        "Deice truck registry and service status.",
        {
            "view": "neosubzero.truck_management.view",
            "edit": "neosubzero.truck_management.edit",
        },
    ),
    (
        "subzero",
        "neosubzero.settings",
        "Settings",
        "NeoSub-Zero operational settings.",
        {
            "view": "neosubzero.settings.view",
            "edit": "neosubzero.settings.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.board",
        "Board",
        "NeoStaffing Board dashboard.",
        {
            "view": "neostaffing.board.view",
        },
    ),
    (
        "staffing",
        "neostaffing.seniority",
        "Seniority",
        "NeoStaffing Seniority list.",
        {
            "view": "neostaffing.seniority.view",
        },
    ),
    (
        "staffing",
        "neostaffing.people",
        "People",
        "NeoStaffing People directory, records, and work-area assignment controls.",
        {
            "view": "neostaffing.people.view",
            "edit": "neostaffing.people.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.people_bulk_actions",
        "People Bulk Actions",
        "NeoStaffing People bulk work-area assignment controls.",
        {
            "edit": "neostaffing.people.bulk_actions",
        },
    ),
    (
        "staffing",
        "neostaffing.people_attendance",
        "People Attendance",
        "NeoStaffing daily attendance entry.",
        {
            "view": "neostaffing.people.view",
            "edit": "neostaffing.attendance.take",
        },
    ),
    (
        "staffing",
        "neostaffing.staffing_groups",
        "Staffing Groups",
        "Reusable Department and Operation combinations for Daily Staffing totals.",
        {
            "view": "neostaffing.staffing_groups.view",
            "edit": "neostaffing.staffing_groups.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.bulk_change",
        "Bulk Change",
        "Stage coordinated employee, management, reporting, and structural changes before one final action.",
        {
            "edit": "neostaffing.bulk_change.use",
        },
    ),
    (
        "staffing",
        "neostaffing.change_requests",
        "Change Requests",
        "NeoStaffing PT Supervisor employee change requests and approval queue.",
        {
            "view": "neostaffing.change_requests.view",
            "edit": "neostaffing.change_requests.approve",
            "trigger": "neostaffing.change_requests.submit",
        },
    ),
    (
        "staffing",
        "neostaffing.org_chart",
        "Org Chart",
        "NeoStaffing hierarchy explorer and management.",
        {
            "view": "neostaffing.org_chart.view",
            "edit": "neostaffing.org_chart.edit_structure",
        },
    ),
    (
        "staffing",
        "neostaffing.reports",
        "Reports",
        "NeoStaffing staffing, seniority, and attendance reports.",
        {
            "view": "neostaffing.reports.view",
        },
    ),
    (
        "staffing",
        "neostaffing.vacation_selection",
        "Vacation Selection",
        "NeoStaffing management vacation selection and seniority-based scheduling placeholder.",
        {
            "view": "neostaffing.vacation_selection.view",
            "edit": "neostaffing.vacation_selection.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.settings",
        "Settings",
        "NeoStaffing operational configuration.",
        {
            "edit": "neostaffing.settings.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.permissions",
        "Permissions",
        "NeoStaffing capability minimum-role settings.",
        {
            "view": "neostaffing.permissions.view",
            "edit": "neostaffing.permissions.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.app_management",
        "App Management",
        "NeoStaffing App Management summary.",
        {
            "view": "neostaffing.app_management.view",
        },
    ),
    (
        "staffing",
        "neostaffing.hierarchy",
        "Hierarchy",
        "NeoStaffing hierarchy units.",
        {
            "view": "neostaffing.hierarchy.view",
            "edit": "neostaffing.hierarchy.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.planned_staffing",
        "Planned Staffing",
        "NeoStaffing planned staffing requirements.",
        {
            "view": "neostaffing.planned_staffing.view",
            "edit": "neostaffing.planned_staffing.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.people_management",
        "People Management",
        "NeoStaffing People Management.",
        {
            "view": "neostaffing.people_management.view",
            "edit": "neostaffing.people_management.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.work_assignments",
        "Work Assignments",
        "NeoStaffing Work Assignments.",
        {
            "view": "neostaffing.work_assignments.view",
            "edit": "neostaffing.work_assignments.edit",
        },
    ),
    (
        "staffing",
        "neostaffing.management_assignments",
        "Management Assignments",
        "NeoStaffing Management Assignments.",
        {
            "view": "neostaffing.management_assignments.view",
            "edit": "neostaffing.management.assign",
        },
    ),
)


def ensure_default_permission_rules(*, bootstrap=False):
    # During upgrades, avoid a round trip per already-current seed while DDL
    # locks are held. Re-read missing, customized and legacy rules normally.
    current = set()
    if bootstrap:
        keys = [key for key, _, _ in DEFAULT_PERMISSION_RULES]
        current = set(db.session.query(
            PermissionRule.permission_key, PermissionRule.minimum_role, PermissionRule.description
        ).filter(PermissionRule.permission_key.in_(keys)).all())
    for permission_key, minimum_role, description in DEFAULT_PERMISSION_RULES:
        if (permission_key, minimum_role, description) in current:
            continue
        rule = get_permission_rule(permission_key)
        if not rule:
            db.session.add(
                PermissionRule(
                    permission_key=permission_key,
                    minimum_role=minimum_role,
                    description=description,
                )
            )
            continue

        if not rule.minimum_role:
            rule.minimum_role = minimum_role
        elif rule.minimum_role in LEGACY_PERMISSION_MINIMUM_ROLES.get(permission_key, set()):
            rule.minimum_role = minimum_role
        # Seeded rows have nearly identical creation/update timestamps. Keep
        # administrator-edited rules, even if they use the old default role.
        elif (permission_key in {"neosubzero.qualifications.edit", "neosubzero.callouts.edit"}
              and rule.minimum_role == "master"
              and rule.description == description and rule.created_at and rule.updated_at
              and 0 <= (rule.updated_at - rule.created_at).total_seconds() < 1):
            rule.minimum_role = minimum_role
        legacy_descriptions = LEGACY_PERMISSION_DESCRIPTIONS.get(permission_key, set())
        if not rule.description or rule.description in legacy_descriptions:
            rule.description = description

    db.session.flush()


def neosubzero_management_minimums():
    keys = (
        "neosubzero.callouts.edit", "neosubzero.qualifications.edit",
        "neosubzero.truck_management.view", "neosubzero.truck_management.edit",
        "neosubzero.ucc.edit", "neosubzero.settings.edit",
    )
    rows = PermissionRule.query.filter(PermissionRule.permission_key.in_(keys)).all()
    return {rule.permission_key: rule.minimum_role for rule in rows}


def get_permission_rule(permission_key):
    normalized_key = normalize_permission_key(permission_key)
    if not normalized_key:
        return None

    return request_cached(
        "permission.rule",
        normalized_key,
        lambda: PermissionRule.query.filter_by(permission_key=normalized_key).first(),
    )


def preload_permission_rules(permission_keys):
    """Seed fixed permission-menu keys into the existing request cache."""
    normalized_keys = tuple(
        dict.fromkeys(
            normalized
            for permission_key in permission_keys
            if (normalized := normalize_permission_key(permission_key))
        )
    )
    missing_keys = tuple(
        permission_key
        for permission_key in normalized_keys
        if get_request_cached("permission.rule", permission_key) is MISSING
    )
    if missing_keys:
        rules_by_key = {
            normalize_permission_key(rule.permission_key): rule
            for rule in PermissionRule.query.filter(
                PermissionRule.permission_key.in_(missing_keys)
            ).all()
        }
        for permission_key in missing_keys:
            set_request_cached(
                "permission.rule",
                permission_key,
                rules_by_key.get(permission_key),
            )
    return {
        permission_key: get_request_cached("permission.rule", permission_key)
        for permission_key in normalized_keys
    }


def default_minimum_role(permission_key):
    normalized_key = normalize_permission_key(permission_key)
    for default_key, minimum_role, _description in DEFAULT_PERMISSION_RULES:
        if normalize_permission_key(default_key) == normalized_key:
            return minimum_role
    return None


def grouped_permission_rules(rules):
    grouped = {
        group_key: {"key": group_key, "label": label, "rules": [], "items": []}
        for group_key, label, _prefixes in PERMISSION_RULE_GROUPS
    }
    fallback_key = "system"
    rule_by_key = {normalize_permission_key(rule.permission_key): rule for rule in rules}
    assigned_rule_ids = set()

    for group_key, item_key, label, description, action_keys in PERMISSION_RULE_ITEMS:
        actions = []
        for action_type in PERMISSION_ACTION_ORDER:
            permission_key = action_keys.get(action_type)
            if not permission_is_configurable(permission_key):
                continue
            rule = rule_by_key.get(normalize_permission_key(permission_key))
            if not rule:
                continue
            assigned_rule_ids.add(rule.id)
            actions.append(_permission_rule_action(action_type, rule))
        if actions:
            grouped.get(group_key, grouped[fallback_key])["items"].append(
                {
                    "key": item_key,
                    "label": label,
                    "description": description,
                    "actions": actions,
                }
            )

    for rule in rules:
        if not permission_is_configurable(rule.permission_key):
            continue
        group_key = _permission_rule_group_key(rule.permission_key)
        grouped.get(group_key, grouped[fallback_key])["rules"].append(rule)
        if rule.id in assigned_rule_ids:
            continue
        fallback_item = _fallback_permission_rule_item(rule)
        grouped.get(group_key, grouped[fallback_key])["items"].append(fallback_item)

    return [grouped[group_key] for group_key, _label, _prefixes in PERMISSION_RULE_GROUPS]


def user_can(permission_key, user=None):
    user = user or current_user
    if not _is_authenticated_user(user) or not user.is_active or is_restricted_driver(user):
        return False

    normalized_key = normalize_permission_key(permission_key)
    cache_key = (user.id, normalized_key)

    def resolve():
        from app.services.account_security import platform_security_permission, platform_grandmaster
        # Database policy cannot delegate platform security to a lower role,
        # even if a legacy or forged policy row has a permissive threshold.
        if platform_security_permission(normalized_key) and not platform_grandmaster(user):
            return False
        from app.services.account_scope_runtime import scoped_active, GATEWAY_PROTECTED, authority
        if scoped_active() and normalized_key in GATEWAY_PROTECTED:
            from app.services.account_authority import Scope
            if get_permission_rule(normalized_key) is None:
                return False
            gateway=get_current_gateway()
            evidence=authority(user)
            return bool(gateway.id in evidence.gateways and 'neogateway' in evidence.applications
                        and evidence.can_administer(Scope('gateway','neogateway',gateway.id)))
        role = _role_for_permission_key(normalized_key, user)
        if role is None:
            return False

        if _is_node_read_only_permission(normalized_key):
            return True

        rule = get_permission_rule(normalized_key)
        minimum_role = rule.minimum_role if rule else None
        if rule and scoped_active():
            from app.services.account_scope_runtime import owner_scope,scoped_minimum
            scope=owner_scope(normalized_key)
            if scope:minimum_role=scoped_minimum(scope,normalized_key,minimum_role)
        if minimum_role not in ROLE_LEVELS:
            return False

        # Platform oversight preserves the two mapped administrators' former
        # node-GM capabilities only where an explicit node Master grant exists.
        # It never manufactures access to another node or bypasses domain guards.
        if scoped_active() and role=='master' and platform_grandmaster(user) and _node_code_from_permission_key(normalized_key) in {'motherbrain','sektor','scorpion','reptile','ermac','subzero','rain'}:
            return True

        if role == "grandmaster":
            return True

        return ROLE_LEVELS.get(role, 0) >= ROLE_LEVELS.get(minimum_role, 0)

    return request_cached("permission.user_can", cache_key, resolve)


def permission_access(view_permission_key, edit_permission_key=None, user=None):
    can_edit = bool(edit_permission_key and user_can(edit_permission_key, user))
    can_view = can_edit or user_can(view_permission_key, user)

    return {
        "can_view": can_view,
        "can_edit": can_edit,
    }


def require_permission(permission_key):
    def decorator(view_func):
        @wraps(view_func)
        def wrapped_view(*args, **kwargs):
            if user_can(permission_key):
                return view_func(*args, **kwargs)

            flash("Access denied.", "error")
            return redirect(url_for("neomotherbrain.rfd_hub"))

        return wrapped_view

    return decorator


def normalize_permission_key(permission_key):
    return str(permission_key or "").strip().lower()


def permission_rule_action_type(permission_key):
    suffix = normalize_permission_key(permission_key).split(".")[-1]
    if suffix == "view":
        return "view"
    if suffix == "edit":
        return "edit"
    if suffix in {"apply", "run", "trigger"}:
        return "trigger"
    return "edit"


def permission_is_configurable(permission_key):
    """Only MotherBrain/admin views and explicit actions have role thresholds."""
    normalized_key = normalize_permission_key(permission_key)
    if not normalized_key:
        return False
    if normalized_key in RETIRED_PERMISSION_KEYS:
        return False
    if not normalized_key.endswith(".view"):
        return True
    return _permission_key_prefix(normalized_key) in {
        "neoapps",
        "system",
        "neomotherbrain",
        "motherbrain",
    }


def _is_node_read_only_permission(permission_key):
    return (
        normalize_permission_key(permission_key).endswith(".view")
        and not permission_is_configurable(permission_key)
    )


def _permission_rule_action(action_type, rule):
    return {
        "type": action_type,
        "label": PERMISSION_ACTION_LABELS[action_type],
        "rule": rule,
    }


def _fallback_permission_rule_item(rule):
    action_type = permission_rule_action_type(rule.permission_key)
    item_key = _fallback_permission_item_key(rule.permission_key)
    return {
        "key": item_key,
        "label": _permission_item_label(item_key),
        "description": rule.description or rule.permission_key,
        "actions": [_permission_rule_action(action_type, rule)],
    }


def _fallback_permission_item_key(permission_key):
    parts = normalize_permission_key(permission_key).split(".")
    if len(parts) > 1 and parts[-1] in {"view", "edit", "apply", "run", "trigger"}:
        return ".".join(parts[:-1])
    return normalize_permission_key(permission_key)


def _permission_item_label(item_key):
    parts = normalize_permission_key(item_key).split(".")
    raw_label = parts[-1] if parts else item_key
    return raw_label.replace("_", " ").replace("-", " ").title()


def _permission_rule_group_key(permission_key):
    normalized_key = normalize_permission_key(permission_key)
    for group_key, _label, prefixes in PERMISSION_RULE_GROUPS:
        if normalized_key.startswith(prefixes):
            return group_key
    return "system"


def _node_code_from_permission_key(permission_key):
    normalized_key = normalize_permission_key(permission_key)
    parts = normalized_key.split(".")
    if len(parts) < 3 or not all(parts):
        return None

    node_code = parts[0]
    if node_code.startswith("neo") and len(node_code) > 3:
        node_code = node_code[3:]
    return node_code


def _role_for_permission_key(permission_key, user):
    prefix = _permission_key_prefix(permission_key)
    if not prefix:
        return None

    if prefix in {"neoapps", "system"}:
        return getattr(user, "role", None)

    if prefix in {"neogateway", "neostaffing", "neobid"}:
        return get_user_app_role(user, prefix)

    node_code = _node_code_from_permission_key(permission_key)
    if not node_code:
        return None

    gateway = get_current_gateway()
    return get_user_node_role(user, gateway.code, node_code)


def _permission_key_prefix(permission_key):
    parts = normalize_permission_key(permission_key).split(".")
    if len(parts) < 3 or not all(parts):
        return None
    return parts[0]


def _is_authenticated_user(user):
    return bool(user and getattr(user, "is_authenticated", False) and getattr(user, "id", None))

from dataclasses import dataclass
from datetime import date
from math import isfinite

from flask import abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user
from sqlalchemy.exc import IntegrityError

from app.auth.decorators import gateway_node_required
from app.neonodes.landing import node_landing
from app.extensions import db
from app.services.form_feedback import flash_form_feedback
from app.services.operator_errors import safe_mutation_error
from app.models import SortDateOperation
from app.services.neostaffing_attendance_authority import inbound_attendance_areas
from app.neonodes.neosektor import bp
from app.services.access_control import (
    access_initialization_changed_this_request,
    get_current_gateway,
)
from app.services.neosektor_live_counts import (
    NeoSektorOperationalStateBundle,
    TUNNEL_CONDUCTOR_EDIT_PERMISSION,
    TUNNEL_CONDUCTOR_VIEW_PERMISSION,
    adjust_tunnel_wave_arrivals,
    ballmat_operations_context,
    ballmat_operator_state_payload,
    BallmatModeConflict,
    BallmatModeConfirmationRequired,
    update_ballmat_mode,
    validate_ballmat_mode,
    tunnel_conductor_state_payload,
    driver_routing_context,
    driver_routing_refresh_status,
    driver_routing_state_payload,
    live_counts_context,
    NEOSEKTOR_DISCHARGE_REFRESH_KEY,
    NEOSEKTOR_DRIVER_ROUTING_REFRESH_KEY,
    NEOSEKTOR_EBM_REFRESH_KEY,
    NEOSEKTOR_LIVE_COUNTS_REFRESH_KEY,
    NEOSEKTOR_TUNNEL_CONDUCTOR_REFRESH_KEY,
    NEOSEKTOR_WBM_REFRESH_KEY,
    neosektor_refresh_status,
    normalize_ballmat_side,
    tunnel_conductor_context,
    update_neosektor_operational_settings,
    update_tunnel_driver_offset,
    update_ballmat_side,
)
from app.services.neosektor_live_refresh import (
    ROUTING_STATE_SCOPE,
    neosektor_discharge_revision,
    neosektor_state_revision,
)
from app.services.neosektor_routing_signal import (
    advance_routing_signal, read_routing_signal, routing_signal_for_bundle, routing_signal_scope,
    driver_routing_watch_state_payload,
)
from app.services.neosektor_sheets_compat import (
    NEO_PRIMARY_GOOGLE_MIRROR,
    NeoSektorGoogleError,
    mirror_neosektor_operational_values,
    neosektor_integration_status,
)
from app.services.permission_rules import preload_permission_rules, user_can
from app.services.memory_diagnostics import memory_diagnostics
from app.services import neostaffing as staffing_service
from app.services.uld_requests import (
    discharge_context,
    discharge_state_payload,
    send_uld_totals_on_the_way,
    send_uld_on_the_way,
)


EBM_VIEW_PERMISSION = "neosektor.ebm.view"
EBM_EDIT_PERMISSION = "neosektor.ebm.edit"
WBM_VIEW_PERMISSION = "neosektor.wbm.view"
WBM_EDIT_PERMISSION = "neosektor.wbm.edit"
LIVE_COUNTS_VIEW_PERMISSION = "neosektor.live_counts.view"
NEOSEKTOR_DASHBOARD_VIEW_PERMISSION = "neosektor.dashboard.view"
NEOSEKTOR_SETTINGS_VIEW_PERMISSION = "neosektor.settings.view"
NEOSEKTOR_SETTINGS_EDIT_PERMISSION = "neosektor.settings.edit"


@bp.before_request
def validate_json_command_shape():
    """Reject malformed API containers before acquiring operational locks."""
    if request.method != "POST" or not request.is_json:
        return None
    payload = request.get_json(silent=True)
    valid = isinstance(payload, dict)
    if valid:
        valid = all(payload.get(key) is None or isinstance(payload[key], dict)
                    for key in ("waves", "bay_statuses", "spotter", "mode_guard", "bay_priority_enabled"))
    if valid and payload.get("waves"):
        valid = all(value is None or isinstance(value, dict) for value in payload["waves"].values())
    # Flask's JSON parser accepts NaN/Infinity, but count conversion and SQL
    # integer columns cannot. Reject them without touching operational state.
    pending = [payload] if valid else []
    while valid and pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, float):
            valid = isfinite(value)
    if not valid:
        return jsonify({"ok": False, "error": "Invalid JSON command."}), 400


@dataclass(frozen=True)
class _NeoSektorPage:
    label: str
    endpoint: str
    view_permission: str | None
    edit_permission: str | None
    dashboard_key: str
    dashboard_description: str
    menu_order: int
    # None excludes Live Counts from the historical titled-page lookup.
    page_description: str | None = None
    menu_label: str | None = None


# Canonical dashboard order; titled pages keep this order minus Live Counts.
# Internal navigation deliberately has its own order and Ballmat labels.
NEOSEKTOR_PAGE_DEFINITIONS = (
    _NeoSektorPage(
        label="Employees", endpoint="neosektor.manage_employees",
        view_permission=None, edit_permission=None,
        dashboard_key="employees", dashboard_description="",
        menu_order=8,
    ),
    _NeoSektorPage(
        label="Stats", endpoint="neosektor.staffing_stats",
        view_permission=NEOSEKTOR_DASHBOARD_VIEW_PERMISSION, edit_permission=None,
        dashboard_key="stats", dashboard_description="Shift staffing totals.",
        menu_order=7,
    ),
    _NeoSektorPage(
        label="Live Counts", endpoint="neosektor.live_counts",
        view_permission=LIVE_COUNTS_VIEW_PERMISSION, edit_permission=None,
        dashboard_key="live-counts", dashboard_description="Live flow and bay status.",
        menu_order=0,
    ),
    _NeoSektorPage(
        label="Tunnel Conductor", endpoint="neosektor.tunnel_conductor",
        view_permission=TUNNEL_CONDUCTOR_VIEW_PERMISSION,
        edit_permission=TUNNEL_CONDUCTOR_EDIT_PERMISSION,
        dashboard_key="tunnel", dashboard_description="Tunnel counts and down timer.",
        menu_order=2, page_description="Tunnel Conductor live count controls.",
    ),
    _NeoSektorPage(
        label="Settings", endpoint="neosektor.settings",
        view_permission=NEOSEKTOR_SETTINGS_VIEW_PERMISSION,
        edit_permission=NEOSEKTOR_SETTINGS_EDIT_PERMISSION,
        dashboard_key="settings", dashboard_description="NeoSektor application settings.",
        menu_order=1, page_description="NeoSektor application settings.",
    ),
    _NeoSektorPage(
        label="EBM", endpoint="neosektor.ebm",
        view_permission=EBM_VIEW_PERMISSION, edit_permission=EBM_EDIT_PERMISSION,
        dashboard_key="ebm", dashboard_description="East ballmat count entry.",
        menu_order=3, page_description="East Ballmat Operations count entry.",
        menu_label="East Ballmat",
    ),
    _NeoSektorPage(
        label="WBM", endpoint="neosektor.wbm",
        view_permission=WBM_VIEW_PERMISSION, edit_permission=WBM_EDIT_PERMISSION,
        dashboard_key="wbm", dashboard_description="West ballmat count entry.",
        menu_order=4, page_description="West Ballmat Operations count entry.",
        menu_label="West Ballmat",
    ),
    _NeoSektorPage(
        label="Discharge", endpoint="neosektor.discharge",
        view_permission="neosektor.discharge.view", edit_permission="neosektor.discharge.edit",
        dashboard_key="discharge", dashboard_description="ULD request queue.",
        menu_order=6, page_description="NeoSektor ULD request discharge queue.",
    ),
    _NeoSektorPage(
        label="Driver Routing", endpoint="neosektor.driver_routing",
        view_permission="neosektor.driver_routing.view", edit_permission=None,
        dashboard_key="driver-routing", dashboard_description="Driver need and route board.",
        menu_order=5, page_description="Driver routing foundation.",
    ),
)

# Retain the existing presentation contracts and permission-preload consumers.
NEOSEKTOR_PAGES = tuple(
    (page.label.upper(), page.endpoint, page.view_permission, page.edit_permission, page.page_description)
    for page in NEOSEKTOR_PAGE_DEFINITIONS
    if page.page_description is not None
)
NEOSEKTOR_INTERNAL_MENU = tuple(
    (page.menu_label or page.label, page.endpoint, page.view_permission)
    for page in sorted(NEOSEKTOR_PAGE_DEFINITIONS, key=lambda page: page.menu_order)
)
NEOSEKTOR_MOBILE_DASHBOARD = tuple(
    (page.label, page.endpoint, page.view_permission, page.dashboard_key, page.dashboard_description)
    for page in NEOSEKTOR_PAGE_DEFINITIONS
)


@bp.context_processor
def inject_neosektor_navigation():
    return {
        "neosektor_internal_menu_items": _visible_neosektor_menu_items,
    }


@bp.route("")
@gateway_node_required("sektor")
def index():
    # A provider error on Tunnel Conductor returns here to display its message.
    desktop = ("neosektor.tunnel_conductor" if not request.args.get("dashboard")
               and user_can(TUNNEL_CONDUCTOR_VIEW_PERMISSION) else None)
    if not user_can(NEOSEKTOR_DASHBOARD_VIEW_PERMISSION):
        if not desktop:
            flash("Access denied.", "error")
        return node_landing(desktop, mobile_url=url_for("neomotherbrain.rfd_hub"))

    gateway = get_current_gateway()
    return node_landing(
        desktop, splash="neonodes/neosektor/index.html",
        gateway=gateway,
        can_view=True,
        mobile_dashboard_items=_visible_neosektor_mobile_dashboard_items(),
    )


@bp.route("/")
@gateway_node_required("sektor")
def index_slash():
    return redirect(url_for("neosektor.index", operation_id=request.args.get("operation_id", type=int)))


@bp.route("/stats")
@gateway_node_required("sektor")
def staffing_stats():
    if not user_can(NEOSEKTOR_DASHBOARD_VIEW_PERMISSION):
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.index"))
    stats = staffing_service.shift_staffing_stats_context(
        request.args.get("operation_id")
    )
    return render_template(
        "neostaffing/node_shift_stats.html",
        workspace="sektor",
        stats=stats,
        back_url=url_for("neosektor.index"),
    )


@bp.route("/tunnel-conductor")
@gateway_node_required("sektor")
def tunnel_conductor():
    access = _neosektor_access(
        TUNNEL_CONDUCTOR_VIEW_PERMISSION,
        TUNNEL_CONDUCTOR_EDIT_PERMISSION,
    )
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.index"))

    gateway = get_current_gateway()
    try:
        refresh_status = neosektor_refresh_status(
            gateway,
            screen_key=NEOSEKTOR_TUNNEL_CONDUCTOR_REFRESH_KEY,
        )
        bundle = NeoSektorOperationalStateBundle.load(
            gateway,
            include_routing=True,
            initialize=False,
            refresh_status=refresh_status,
        )
        context = tunnel_conductor_context(gateway, bundle=bundle)
    except NeoSektorGoogleError as exc:
        flash(str(exc), "error")
        return redirect(url_for("neosektor.index", dashboard=1))
    context["live_revision"] = neosektor_state_revision(
        gateway,
        ROUTING_STATE_SCOPE,
        sort_date=bundle.sort_date,
        sort_name=bundle.sort_name,
    )
    return render_template(
        "neonodes/neosektor/tunnel_conductor.html",
        gateway=gateway,
        can_view=access["can_view"],
        can_edit=access["can_edit"],
        can_manage_employees=_can_manage_employees("dis"),
        **context,
    )


@bp.route("/tunnel-conductor/state")
@gateway_node_required("sektor")
def tunnel_conductor_state():
    access = _neosektor_access(
        TUNNEL_CONDUCTOR_VIEW_PERMISSION,
    )
    if not access["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403

    gateway = get_current_gateway()
    try:
        return _neosektor_live_state_response(
            gateway,
            ROUTING_STATE_SCOPE,
            tunnel_conductor_state_payload,
            screen_key=NEOSEKTOR_TUNNEL_CONDUCTOR_REFRESH_KEY,
        )
    except NeoSektorGoogleError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503


@bp.route("/tunnel-conductor/wave", methods=["POST"])
@gateway_node_required("sektor")
def tunnel_conductor_wave():
    access = _neosektor_access(
        TUNNEL_CONDUCTOR_VIEW_PERMISSION,
        TUNNEL_CONDUCTOR_EDIT_PERMISSION,
    )
    if not access["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403

    payload = request.get_json(silent=True) or request.form
    try:
        gateway = get_current_gateway()
        bundle, before_values, warning_pending = _neosektor_write_bundle(
            gateway,
            include_routing=True,
        )
        state = adjust_tunnel_wave_arrivals(
            gateway,
            payload.get("wave"),
            payload.get("delta"),
            value=payload.get("value") if "value" in payload else None,
            bundle=bundle,
        )
    except NeoSektorGoogleError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 502
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    _commit_neosektor_update_and_mirror(
        bundle,
        before_values,
        warning_pending,
    )
    return jsonify({"ok": True, "state": state})


@bp.route("/tunnel-conductor/offset", methods=["POST"])
@gateway_node_required("sektor")
def tunnel_conductor_offset():
    access = _neosektor_access(
        TUNNEL_CONDUCTOR_VIEW_PERMISSION,
        TUNNEL_CONDUCTOR_EDIT_PERMISSION,
    )
    if not access["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403

    payload = request.get_json(silent=True) or request.form
    gateway = get_current_gateway()
    bundle, before_values, warning_pending = _neosektor_write_bundle(
        gateway,
        include_routing=True,
    )
    state = update_tunnel_driver_offset(gateway, payload, bundle=bundle)
    _commit_neosektor_update_and_mirror(
        bundle,
        before_values,
        warning_pending,
    )
    return jsonify({"ok": True, "state": state})


@bp.route("/tunnel-conductor/settings", methods=["POST"])
@gateway_node_required("sektor")
def tunnel_conductor_settings():
    access = _neosektor_access(
        TUNNEL_CONDUCTOR_VIEW_PERMISSION,
        TUNNEL_CONDUCTOR_EDIT_PERMISSION,
    )
    if not access["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403

    payload = request.get_json(silent=True) or request.form
    gateway = get_current_gateway()
    bundle, before_values, warning_pending = _neosektor_write_bundle(
        gateway,
        include_routing=True,
    )
    state = update_neosektor_operational_settings(
        gateway,
        payload,
        bundle=bundle,
    )
    _commit_neosektor_update_and_mirror(
        bundle,
        before_values,
        warning_pending,
    )
    return jsonify({"ok": True, "state": state})


@bp.route("/tunnel-conductor/ballmat", methods=["POST"])
@gateway_node_required("sektor")
def tunnel_conductor_ballmat():
    access = _neosektor_access(
        TUNNEL_CONDUCTOR_VIEW_PERMISSION,
        TUNNEL_CONDUCTOR_EDIT_PERMISSION,
    )
    if not access["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403

    payload = request.get_json(silent=True) or request.form
    side = normalize_ballmat_side((payload or {}).get("side"))
    if not side:
        return jsonify({"ok": False, "error": "Invalid side."}), 400

    try:
        gateway = get_current_gateway()
        bundle, before_values, warning_pending = _neosektor_write_bundle(
            gateway,
            include_routing=True,
        )
        state = update_ballmat_side(
            gateway,
            side,
            payload,
            bundle=bundle,
            include_routing_state=True,
        )
    except NeoSektorGoogleError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 502
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400

    _commit_neosektor_update_and_mirror(
        bundle,
        before_values,
        warning_pending,
    )
    return jsonify({"ok": True, "state": state})


@bp.route("/tunnel-conductor/discharge-controls", methods=["POST"])
@gateway_node_required("sektor")
def tunnel_conductor_discharge_controls():
    from app.services.neosektor_live_counts import update_discharge_controls
    access = _neosektor_access(TUNNEL_CONDUCTOR_VIEW_PERMISSION, TUNNEL_CONDUCTOR_EDIT_PERMISSION)
    if not access["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403
    gateway = get_current_gateway()
    try:
        bundle, before, warning = _neosektor_write_bundle(gateway, include_routing=True)
        state = update_discharge_controls(bundle, request.get_json(silent=True) or {})
    except BallmatModeConflict as exc:
        state = _ballmat_conflict_state(bundle, lambda **kwargs: tunnel_conductor_state_payload(gateway, **kwargs))
        return jsonify({"ok": False, "error": str(exc), "state": state}), 409
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400
    except NeoSektorGoogleError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 502
    _commit_neosektor_update_and_mirror(bundle, before, warning)
    return jsonify({"ok": True, "state": state})


@bp.route("/ebm")
@gateway_node_required("sektor")
def ebm():
    return _render_ballmat_operations("east")


@bp.route("/wbm")
@gateway_node_required("sektor")
def wbm():
    return _render_ballmat_operations("west")


@bp.route("/ballmat")
@gateway_node_required("sektor")
def ballmat_operations():
    selected_side = _selected_ballmat_side()
    return redirect(_ballmat_route_for_side(selected_side))


def _render_ballmat_operations(selected_side):
    access = _ballmat_access(selected_side)
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.index"))

    session["neosektor_ballmat_side"] = selected_side
    gateway = get_current_gateway()
    try:
        screen_key = (
            NEOSEKTOR_WBM_REFRESH_KEY
            if selected_side == "west"
            else NEOSEKTOR_EBM_REFRESH_KEY
        )
        bundle = NeoSektorOperationalStateBundle.load(
            gateway,
            initialize=False,
            include_routing=True,
            refresh_status=neosektor_refresh_status(gateway, screen_key=screen_key),
        )
        context = ballmat_operations_context(
            gateway,
            selected_side,
            bundle=bundle,
        )
    except NeoSektorGoogleError as exc:
        flash(str(exc), "error")
        return redirect(url_for("neosektor.index"))
    context["live_revision"] = neosektor_state_revision(
        gateway,
        ROUTING_STATE_SCOPE,
        sort_date=bundle.sort_date,
        sort_name=bundle.sort_name,
    )
    return render_template(
        "neonodes/neosektor/ballmat.html",
        gateway=gateway,
        can_view=access["can_view"],
        can_edit=access["can_edit"],
        **context,
    )


@bp.route("/ballmat/state")
@gateway_node_required("sektor")
def ballmat_state():
    selected_side = _selected_ballmat_side()
    view_permission, _edit_permission = _ballmat_permission_keys(selected_side)
    if not _neosektor_access(view_permission)["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403

    gateway = get_current_gateway()
    try:
        return _neosektor_live_state_response(
            gateway,
            ROUTING_STATE_SCOPE,
            lambda gateway, **kwargs: ballmat_operator_state_payload(
                gateway, selected_side=selected_side, **kwargs),
            screen_key=(
                NEOSEKTOR_WBM_REFRESH_KEY
                if _selected_ballmat_side() == "west"
                else NEOSEKTOR_EBM_REFRESH_KEY
            ),
        )
    except NeoSektorGoogleError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503


@bp.route("/ballmat/update", methods=["POST"])
@gateway_node_required("sektor")
def ballmat_update():
    selected_side = _selected_ballmat_side()
    access = _ballmat_access(selected_side)
    if not access["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403

    payload = request.get_json(silent=True) or request.form.to_dict(flat=False)
    try:
        gateway = get_current_gateway()
        bundle, before_values, warning_pending = _neosektor_write_bundle(gateway)
        # Snapshot only after locking, before count/rollup changes. Other write
        # paths retain their existing explicit fast-signal advancement.
        previous_signal_timestamp = bundle.sort_state.updated_at if "spotter" in payload else None
        if "mode_guard" in payload or (request.args.get("operator") == "1" and "spotter" not in payload
                                        and ("waves" in payload or "open_bays" in payload)):
            validate_ballmat_mode(bundle, selected_side, payload.get("mode_guard"))
        state = update_ballmat_side(
            gateway,
            selected_side,
            payload,
            bundle=bundle,
        )
        if "spotter" in payload or request.args.get("operator") == "1":
            state = ballmat_operator_state_payload(gateway, selected_side=selected_side, bundle=bundle)
    except BallmatModeConflict as exc:
        state = _ballmat_conflict_state(bundle, lambda **kwargs: ballmat_operator_state_payload(
            gateway, selected_side=selected_side, **kwargs))
        return jsonify({"ok": False, "error": str(exc), "state": state}), 409
    except NeoSektorGoogleError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 502
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 403

    session["neosektor_ballmat_side"] = selected_side
    _commit_neosektor_update_and_mirror(
        bundle,
        before_values,
        warning_pending,
        previous_signal_timestamp=previous_signal_timestamp,
    )
    return jsonify({"ok": True, "state": state})


@bp.route("/ballmat/mode-request", methods=["POST"])
@gateway_node_required("sektor")
def ballmat_mode_request():
    side = _selected_ballmat_side()
    if not _ballmat_access(side)["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403
    return _ballmat_mode_response(side, conductor=False)


@bp.route("/tunnel-conductor/spotter-mode", methods=["POST"])
@gateway_node_required("sektor")
def tunnel_conductor_spotter_mode():
    if not _neosektor_access(TUNNEL_CONDUCTOR_VIEW_PERMISSION, TUNNEL_CONDUCTOR_EDIT_PERMISSION)["can_edit"]:
        return jsonify({"ok": False, "error": "Edit access denied."}), 403
    payload = request.get_json(silent=True)
    side = normalize_ballmat_side(payload.get("side")) if isinstance(payload, dict) else None
    if not side:
        return jsonify({"ok": False, "error": "Invalid side."}), 400
    return _ballmat_mode_response(side, conductor=True)


def _ballmat_mode_response(side, *, conductor):
    gateway = get_current_gateway()
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict) or normalize_ballmat_side(payload.get("side")) != side:
        return jsonify({"ok": False, "error": "Selected side does not match update side."}), 400
    def state_for(**kwargs):
        if conductor:
            return tunnel_conductor_state_payload(gateway, **kwargs)
        return ballmat_operator_state_payload(gateway, selected_side=side, **kwargs)
    try:
        bundle, before_values, warning_pending = _neosektor_write_bundle(gateway, include_routing=True)
        update_ballmat_mode(bundle, side, payload, conductor=conductor)
        state = state_for(bundle=bundle)
        _commit_neosektor_update_and_mirror(bundle, before_values, warning_pending)
        return jsonify({"ok": True, "state": state})
    except BallmatModeConflict as exc:
        state = _ballmat_conflict_state(bundle, state_for)
        return jsonify({"ok": False, "error": str(exc), "state": state,
                        "confirmation_required": isinstance(exc, BallmatModeConfirmationRequired)}), 409
    except (ValueError, NeoSektorGoogleError) as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 400


def _ballmat_conflict_state(bundle, state_for):
    # All BallmatModeConflict checks precede command assignments. Render copies:
    # canonical rollups/timers/routes must never dirty or flush the locked ORM
    # rows while composing a rejection. Always release the lock, even on error.
    try:
        with db.session.no_autoflush:
            snapshot = bundle.conflict_read_only_snapshot()
            if snapshot is not None:
                return state_for(bundle=snapshot)
    finally:
        db.session.rollback()
    return state_for(initialize=False)


@bp.route("/discharge")
@gateway_node_required("sektor")
def discharge():
    page = _page_by_title("DISCHARGE")
    access = _neosektor_access(page["view_permission"], page["edit_permission"])
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.index"))

    return _render_discharge(get_current_gateway(), access, request.args.get("request_id", type=int))


def _render_discharge(gateway, access, selected_request_id, **feedback):
    context = discharge_context(gateway)
    context["refresh_status"] = neosektor_refresh_status(
        gateway,
        screen_key=NEOSEKTOR_DISCHARGE_REFRESH_KEY,
    )
    context["live_revision"] = neosektor_discharge_revision(
        gateway,
        operation_id=(context["operation"].id if context["operation"] else None),
    )
    selected_request = next(
        (
            request_row
            for request_row in context["requests"]
            if request_row.get("id") == selected_request_id
        ),
        None,
    )
    if access_initialization_changed_this_request():
        db.session.commit()
    return render_template(
        "neonodes/neosektor/discharge.html",
        gateway=gateway,
        can_view=access["can_view"],
        can_edit=access["can_edit"],
        selected_request=selected_request,
        **feedback,
        **context,
    )


@bp.route("/discharge/state")
@gateway_node_required("sektor")
def discharge_state():
    page = _page_by_title("DISCHARGE")
    access = _neosektor_access(page["view_permission"])
    if not access["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403

    return _neosektor_discharge_state_response(get_current_gateway())


@bp.route("/discharge/send", methods=["POST"])
@gateway_node_required("sektor")
def discharge_send():
    page = _page_by_title("DISCHARGE")
    access = _neosektor_access(page["view_permission"], page["edit_permission"])
    if not access["can_edit"]:
        if request.is_json:
            return jsonify({"ok": False, "error": "Edit access denied."}), 403
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.discharge"))

    payload = request.get_json(silent=True) if request.is_json else request.form
    try:
        if _has_multi_uld_send_payload(payload):
            events = send_uld_totals_on_the_way(
                get_current_gateway(),
                payload.get("door"),
                {
                    "A2": payload.get("send_a2_count"),
                    "A1": payload.get("send_a1_count"),
                    "AMP": payload.get("send_amp_count"),
                },
                request_id=payload.get("request_id"),
            )
            event = events[0]
        else:
            event = send_uld_on_the_way(
                get_current_gateway(),
                payload.get("door"),
                payload.get("uld_type"),
                payload.get("quantity"),
                request_id=payload.get("request_id"),
            )
        db.session.commit()
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        message = safe_mutation_error(exc, "send ULDs")
        field = getattr(exc, "field", None)
        if field and field.startswith("uld_"):
            field = field.replace("uld_", "send_", 1)
        if request.is_json:
            return jsonify({"ok": False, "error": message, "field": field}), 400
        return _render_discharge(
            get_current_gateway(), access, request.form.get("request_id", type=int),
            send_draft=request.form, send_error=message, send_field=field,
        ), 400

    if request.is_json:
        gateway = get_current_gateway()
        state = discharge_state_payload(gateway)
        state["refresh"] = neosektor_refresh_status(
            gateway,
            screen_key=NEOSEKTOR_DISCHARGE_REFRESH_KEY,
        )
        return jsonify(
            {
                "ok": True,
                "event": {
                    "door": event.door,
                    "uld_type": event.uld_type,
                    "quantity": event.quantity,
                },
                "state": state,
            }
        )

    flash_form_feedback("sektor-discharge", f"ULDs for {event.door} marked on the way.")
    return redirect(url_for("neosektor.discharge"))


@bp.route("/live-counts")
@gateway_node_required("sektor")
def live_counts():
    if not user_can(LIVE_COUNTS_VIEW_PERMISSION):
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.index"))

    gateway = get_current_gateway()
    try:
        bundle = NeoSektorOperationalStateBundle.load(
            gateway,
            include_routing=True,
            initialize=False,
            refresh_status=neosektor_refresh_status(
                gateway,
                screen_key=NEOSEKTOR_LIVE_COUNTS_REFRESH_KEY,
            ),
        )
        context = live_counts_context(gateway, bundle=bundle)
    except NeoSektorGoogleError as exc:
        flash(str(exc), "error")
        return redirect(url_for("neosektor.index"))
    context["live_revision"] = neosektor_state_revision(
        gateway,
        ROUTING_STATE_SCOPE,
        sort_date=bundle.sort_date,
        sort_name=bundle.sort_name,
    )
    context["can_manage_employees"] = _can_manage_employees()
    context["manage_employees_default_area"] = (
        next((key for key, ids in _employee_attendance_scope()[1].items() if ids), None)
        if context["can_manage_employees"] else None
    )
    # Read-only routing updates detached display values, not persistent state.
    # Retain only the existing access-bootstrap transaction contract.
    if access_initialization_changed_this_request():
        db.session.commit()
    return render_template(
        "neonodes/neosektor/live_counts.html",
        gateway=gateway,
        can_view=True,
        **context,
    )


def _has_multi_uld_send_payload(payload):
    return any(
        key in payload
        for key in ("send_a2_count", "send_a1_count", "send_amp_count")
    )


@bp.route("/live-counts/state")
@gateway_node_required("sektor")
def live_counts_state():
    if not user_can(LIVE_COUNTS_VIEW_PERMISSION):
        return jsonify({"ok": False, "error": "Access denied."}), 403

    gateway = get_current_gateway()
    try:
        return _neosektor_live_state_response(
            gateway,
            ROUTING_STATE_SCOPE,
            driver_routing_state_payload,
            screen_key=NEOSEKTOR_LIVE_COUNTS_REFRESH_KEY,
        )
    except NeoSektorGoogleError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503


@bp.route("/settings")
@gateway_node_required("sektor")
def settings():
    gateway = get_current_gateway()
    access = _neosektor_access(
        NEOSEKTOR_SETTINGS_VIEW_PERMISSION,
        NEOSEKTOR_SETTINGS_EDIT_PERMISSION,
    )
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.index"))

    return _settings_response(gateway, access)


@bp.route("/driver-routing")
@gateway_node_required("sektor")
def driver_routing():
    page = _page_by_title("DRIVER ROUTING")
    access = _neosektor_access(page["view_permission"], page["edit_permission"])
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosektor.index"))

    gateway = get_current_gateway()
    try:
        refresh_status = driver_routing_refresh_status(gateway)
        bundle = NeoSektorOperationalStateBundle.load(
            gateway,
            include_routing=True,
            initialize=False,
            refresh_status=refresh_status,
        )
        context = driver_routing_context(gateway, bundle=bundle)
        context["state"]["routing_watch"] = routing_signal_for_bundle(bundle)
    except NeoSektorGoogleError as exc:
        flash(str(exc), "error")
        return redirect(url_for("neosektor.index"))
    context["live_revision"] = neosektor_state_revision(
        gateway,
        ROUTING_STATE_SCOPE,
        sort_date=bundle.sort_date,
        sort_name=bundle.sort_name,
    )
    return render_template(
        "neonodes/neosektor/driver_routing.html",
        gateway=gateway,
        can_view=access["can_view"],
        can_edit=access["can_edit"],
        **context,
    )


@bp.route("/manage-employees", methods=["GET", "POST"])
@gateway_node_required("sektor")
def manage_employees():
    if not _can_manage_employees():
        abort(403)
    authority, areas = _employee_attendance_scope()
    names = {"ebm": "EAST BALLMAT", "wbm": "WEST BALLMAT", "dis": "DISCHARGE"}
    requested = request.values.get("area", "").casefold()
    if not requested:
        if request.method == "POST":
            abort(400)
        return render_template(
            "neonodes/neosektor/employees.html", title="EMPLOYEES",
            areas=[{"key": key, "label": label} for key, label in names.items() if areas[key]],
        )
    if requested not in areas or not areas[requested]:
        abort(403)
    area = requested
    area_ids = areas[area]
    from app.services.neostaffing_attendance_authority import node_attendance_authority
    can_edit = bool(node_attendance_authority(current_user, "sektor", area).work_area_ids)
    if request.method == "GET" and request.args.get("mode") in {"times", "reports"}:
        if not can_edit:
            abort(403)
        from app.services.neostaffing_timecard_ui import node_workspace
        context = staffing_service.operational_manage_employees_context(
            area_ids, home_only=True, allow_roster_without_operation=True,
            allow_completed=True, selected_operation_id=request.args.get("operation_id"))
        return node_workspace(current_user, context, workspace="sektor",
            scope_label=names[area], back_url=url_for("neosektor.manage_employees"), node_area=area, work_area_ids=area_ids)
    if request.method == "POST":
        if not can_edit:
            abort(403)
        try:
            saved = staffing_service.save_operational_manage_attendance(
                request.form, current_user, area_ids, form_submission=True, home_only=True,
                node_workspace="sektor", node_area=area,
            )
            db.session.commit()
            if request.accept_mimetypes.best == "application/json":
                return jsonify(ok=True, rows=staffing_service.operational_attendance_saved_rows(request.form),
                    counts=staffing_service.operational_manage_employees_context(area_ids, home_only=True,
                        allow_completed=True, selected_operation_id=request.form.get("sort_date_operation_id"))['counts'])
            flash(f"Attendance saved for {saved} people.", "success")
        except (ValueError, IntegrityError) as exc:
            db.session.rollback()
            if request.accept_mimetypes.best == "application/json":
                return jsonify(ok=False, error=safe_mutation_error(exc, "save attendance")), 409
            flash(safe_mutation_error(exc, "save attendance"), "error")
        return redirect(url_for("neosektor.manage_employees", area=area))
    context = staffing_service.operational_manage_employees_context(
        area_ids, home_only=True, allow_roster_without_operation=True,
        allow_completed=True, selected_operation_id=request.args.get("operation_id"),
    )
    tabs = tuple(
        {"key": key, "label": names[key], "selected": key == area}
        for key in names if areas[key]
    )
    return render_template(
        "neostaffing/operational_manage_employees.html",
        title="EMPLOYEES",
        attendance=context,
        can_edit_attendance=can_edit,
        show_coming=False,
        area_tabs=tabs,
        attendance_scope_label=names[area].upper(),
        attendance_workspace="sektor",
        back_url=url_for("neosektor.manage_employees"),
    )


def _can_manage_employees(area=None):
    if current_user.role == "grandmaster":
        return True
    areas = _employee_attendance_scope()[1]
    return bool(areas.get(area)) if area else any(areas.values())


def _employee_attendance_scope():
    # Request-local presentation reuse only. The shared writer reauthorizes.
    if "sektor_attendance_scope" not in request.environ:
        authority, areas = inbound_attendance_areas(current_user, include_unscoped=True)
        permissions = {"ebm": EBM_VIEW_PERMISSION, "wbm": WBM_VIEW_PERMISSION,
                       "dis": "neosektor.discharge.view"}
        request.environ["sektor_attendance_scope"] = (authority, {
            key: ids if (authority.person_id or current_user.role == "grandmaster")
            and user_can(permissions[key]) else [] for key, ids in areas.items()})
    return request.environ["sektor_attendance_scope"]


@bp.route("/driver-routing/state")
@gateway_node_required("sektor")
def driver_routing_state():
    page = _page_by_title("DRIVER ROUTING")
    access = _neosektor_access(page["view_permission"], page["edit_permission"])
    if not access["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403

    gateway = get_current_gateway()
    try:
        return _neosektor_live_state_response(
            gateway,
            ROUTING_STATE_SCOPE,
            driver_routing_watch_state_payload,
            screen_key=NEOSEKTOR_DRIVER_ROUTING_REFRESH_KEY,
            refresh_status_resolver=driver_routing_refresh_status,
        )
    except NeoSektorGoogleError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503


@bp.route("/driver-routing/version")
@gateway_node_required("sektor")
def driver_routing_version():
    page = _page_by_title("DRIVER ROUTING")
    if not user_can(page["view_permission"]):
        return _live_state_json({"ok": False, "error": "Access denied."}), 403
    try:
        sort_date, sort_name = routing_signal_scope(request.args)
    except ValueError:
        return _live_state_json({"ok": False, "error": "Invalid routing scope."}), 400
    gateway = get_current_gateway()
    response = _live_state_json({"ok": True, **read_routing_signal(gateway, sort_date, sort_name)})
    # Bind successful hints to the same authenticated page/session partition.
    # Errors never advertise a reusable hint; this grants no write authority.
    from app.services.live_screen_refresh import live_poll_scope
    response.headers['X-Neo-Live-Scope'] = live_poll_scope(gateway)
    return response


@memory_diagnostics("neosektor_live_state_response")
def _neosektor_live_state_response(
    gateway,
    revision_scope,
    state_builder,
    *,
    screen_key=NEOSEKTOR_LIVE_COUNTS_REFRESH_KEY,
    refresh_status_resolver=neosektor_refresh_status,
):
    client_revision = str(request.args.get("revision") or "").strip()
    refresh = refresh_status_resolver(gateway, screen_key=screen_key)
    if client_revision and not refresh.get("auto_refresh_enabled"):
        return _live_state_json(
            {
                "ok": True,
                "changed": False,
                "revision": client_revision,
                "refresh": refresh,
            }
        )

    revision = neosektor_state_revision(gateway, revision_scope)
    if client_revision and client_revision == revision:
        return _live_state_json(
            {
                "ok": True,
                "changed": False,
                "revision": revision,
                "refresh": refresh,
            }
        )

    state = state_builder(
        gateway,
        initialize=False,
        refresh_status=refresh,
    )
    return _live_state_json(
        {
            "ok": True,
            "changed": True,
            "revision": revision,
            "refresh": refresh,
            "state": state,
        }
    )


def _neosektor_discharge_state_response(gateway):
    client_revision = str(request.args.get("revision") or "").strip()
    refresh = neosektor_refresh_status(
        gateway,
        screen_key=NEOSEKTOR_DISCHARGE_REFRESH_KEY,
    )
    if client_revision and not refresh.get("auto_refresh_enabled"):
        return _live_state_json(
            {
                "ok": True,
                "changed": False,
                "revision": client_revision,
                "refresh": refresh,
            }
        )

    operation_id = refresh.get("operation_id")
    revision = neosektor_discharge_revision(
        gateway,
        operation_id=operation_id,
    )
    if client_revision and client_revision == revision:
        return _live_state_json(
            {
                "ok": True,
                "changed": False,
                "revision": revision,
                "refresh": refresh,
            }
        )

    operation = (
        db.session.get(SortDateOperation, operation_id) if operation_id else None
    )
    state = discharge_state_payload(gateway, operation=operation)
    state["refresh"] = refresh
    return _live_state_json(
        {
            "ok": True,
            "changed": True,
            "revision": revision,
            "refresh": refresh,
            "state": state,
        }
    )


def _live_state_json(payload):
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


def _page_by_title(title):
    for label, endpoint, view_permission, edit_permission, description in NEOSEKTOR_PAGES:
        if label == title:
            return {
                "label": label,
                "endpoint": endpoint,
                "view_permission": view_permission,
                "edit_permission": edit_permission,
                "description": description,
            }
    raise ValueError(f"Unknown NeoSektor page: {title}")


def _visible_neosektor_menu_items():
    _preload_neosektor_menu_permissions()
    items = []
    for label, endpoint, view_permission in NEOSEKTOR_INTERNAL_MENU:
        if endpoint == "neosektor.manage_employees" and not _can_manage_employees():
            continue
        if view_permission and not user_can(view_permission):
            continue
        items.append(
            {
                "label": label,
                "endpoint": endpoint,
                "active": request.endpoint == endpoint,
            }
        )
    return items


def _visible_neosektor_mobile_dashboard_items():
    _preload_neosektor_menu_permissions()
    items = []
    for label, endpoint, view_permission, key, description in NEOSEKTOR_MOBILE_DASHBOARD:
        if endpoint == "neosektor.manage_employees" and not _can_manage_employees():
            continue
        if view_permission and not user_can(view_permission):
            continue
        items.append(
            {
                "label": label,
                "endpoint": endpoint,
                "key": key,
                "description": description,
                "active": request.endpoint == endpoint,
            }
        )
    return items


def _visible_neosektor_page_items():
    _preload_neosektor_menu_permissions()
    items = []
    for label, endpoint, view_permission, edit_permission, description in NEOSEKTOR_PAGES:
        if view_permission and not user_can(view_permission):
            continue
        items.append((label, endpoint, view_permission, edit_permission, description))
    return items


def _preload_neosektor_menu_permissions():
    preload_permission_rules(
        item[2]
        for menu in (
            NEOSEKTOR_INTERNAL_MENU,
            NEOSEKTOR_MOBILE_DASHBOARD,
            NEOSEKTOR_PAGES,
        )
        for item in menu
        if item[2]
    )


def _selected_ballmat_side():
    requested_side = normalize_ballmat_side(request.args.get("side"))
    session_side = normalize_ballmat_side(session.get("neosektor_ballmat_side"))
    return requested_side or session_side or "east"


def _ballmat_access(side):
    view_permission, edit_permission = _ballmat_permission_keys(side)
    return _neosektor_access(view_permission, edit_permission)


def _neosektor_access(view_permission, edit_permission=None):
    can_view = True if not view_permission else user_can(view_permission)
    can_edit = bool(edit_permission and can_view and user_can(edit_permission))

    return {
        "can_view": can_view,
        "can_edit": can_edit,
    }


def _can_view_any_ballmat():
    for side in ("east", "west"):
        if _ballmat_access(side)["can_view"]:
            return True
    return False


def _ballmat_permission_keys(side):
    selected_side = normalize_ballmat_side(side)
    if selected_side == "west":
        return WBM_VIEW_PERMISSION, WBM_EDIT_PERMISSION
    return EBM_VIEW_PERMISSION, EBM_EDIT_PERMISSION


def _ballmat_route_for_side(side):
    selected_side = normalize_ballmat_side(side)
    endpoint = "neosektor.wbm" if selected_side == "west" else "neosektor.ebm"
    return url_for(endpoint)


def _settings_response(gateway, access, status_code=200):
    response = render_template(
        "neonodes/neosektor/settings.html",
        gateway=gateway,
        can_view=access["can_view"],
        can_edit=access["can_edit"],
        integration_status=neosektor_integration_status(gateway),
    )
    return response, status_code


def _neosektor_write_bundle(gateway, *, include_routing=False):
    bundle = NeoSektorOperationalStateBundle.load(
        gateway,
        include_routing=include_routing,
        for_update=True,
    )
    bundle.capture_discharge_transition()
    if bundle.integration_mode != NEO_PRIMARY_GOOGLE_MIRROR:
        return bundle, None, False

    settings = bundle.operational_settings
    warning_pending = bool(
        settings.google_mirror_sync_needed
        or settings.google_mirror_last_error
    )
    return bundle, bundle.mirror_operational_cell_values(), warning_pending


def _commit_neosektor_update_and_mirror(
    bundle,
    before_values,
    warning_pending,
    *,
    previous_signal_timestamp=None,
):
    """Commit Neo first, then mirror only Mode 2's changed cell values."""
    after_values = (
        bundle.mirror_operational_cell_values()
        if before_values is not None
        else None
    )
    # Under the same Gateway lock and transaction as all operational mutations.
    # This also covers child-only changes (bays, overrides, offset and modes).
    advance_routing_signal(bundle, previous_updated_at=previous_signal_timestamp)
    db.session.commit()
    if before_values is not None:
        mirror_neosektor_operational_values(
            before_values,
            after_values,
            gateway=bundle.gateway,
            integration_mode=bundle.integration_mode,
            settings=bundle.operational_settings,
            warning_pending=warning_pending,
        )

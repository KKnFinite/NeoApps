from datetime import datetime

from flask import (
    current_app,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app.services.form_feedback import FormFieldError, flash_form_feedback
from app.services.operator_errors import safe_mutation_error
from flask_login import current_user

from app.auth.decorators import gateway_node_required
from app.neonodes.landing import node_landing
from app.extensions import db
from app.models import MasterFlightSchedule, NeoRainCrewAdminAssignment, NeoRainLoadPlannerContact, NeoRainOutboundServiceState, SortDateMission, SortDateOperation, StaffingPerson
from app.neonodes.neorain import bp
from app.services.access_control import get_current_gateway
from app.neonodes.neorain.services import (
    NEORAIN_OUTBOUND_REFRESH_KEY,
    NEORAIN_INBOUND_REFRESH_KEY,
    NEORAIN_MUTABLE_MILESTONE_FIELDS,
    LoadPlannerAssignmentError,
    NeoRainMilestoneError,
    assign_current_sort_only_departure_load_planner,
    assign_master_departure_load_planner,
    current_neorain_outbound_operation,
    eligible_neorain_load_planners,
    linked_load_planner, planner_rows, planner_revision,
    mutate_neorain_departure_milestone,
    mutate_neorain_arrival_block_in,
    neorain_departure_milestone_value,
    neorain_outbound_context,
    neorain_inbound_context,
    neorain_inbound_revision,
    neorain_inbound_refresh_status,
    neorain_inbound_row,
    neorain_inbound_flight_statistics,
    neorain_outbound_late_summary,
    neorain_outbound_row,
    neorain_outbound_refresh_status,
    neorain_outbound_revision,
    neorain_load_planner_lineup,
    neorain_refresh_status,
    set_neorain_late_metrics_included,
)
from app.services.google_rain_integration_mode import (
    NEO_ONLY,
    NEO_PRIMARY_GOOGLE_MIRROR,
    rain_integration_mode,
)
from app.services.neorain_outbound_service_fields import (
    NeoRainOutboundServiceFieldError,
    apply_outbound_service_value,
    current_outbound_service_value,
    parse_outbound_service_field,
    serialize_outbound_service_state,
)
from app.services.arrival_variance import arrival_sort_window
from app.services.live_collaboration import entity_version, version_conflict
from app.services.operation_lifecycle import current_existing_operational_sort_operations
from app.services.neoscorpion_assets import (
    lock_nightly_asset_scope_for_mutation,
    record_nightly_operational_change,
)
from app.services.neorain_load_planner_contacts import (
    neorain_load_planner_contact_values,
    neorain_load_planner_contacts,
    set_neorain_load_planner_contact,
)
from app.services.neorain_ground_time_settings import (
    neorain_ground_time_threshold_minutes,
    set_neorain_ground_time_threshold_minutes,
)
from app.services.permission_rules import permission_access, preload_permission_rules, user_can
from app.services.neorain_crew_admin import (
    NeoRainCrewAdminError, add_neorain_crew_admin_assignment,
    eligible_neorain_crew_admins, neorain_crew_admin_assignments,
    remove_neorain_crew_admin_assignment, update_neorain_crew_admin_assignment,
)
from app.services.neorain_delay_info import (
    NeoRainDelayInfoError, add_neorain_delay_info, update_neorain_delay_info,
    delay_entry_payload, delete_neorain_delay_info, find_delay_entry_for_update, mission_delay_entry_count,
)
from app.services.neorain_fuel_authority import (
    acknowledge_fuel_review, planner_ack_token,
)
from app.services.neorain_reports import (
    save_report_entry,
)


NEORAIN_LAST_PAGE_SESSION_KEY = "neorain.last_page"
FLIGHT_DIRECTIONS = ("neorain.inbound", "neorain.outbound")


class _LoadPlannerStaleError(ValueError):
    """Keep form stale-edit failures distinct without exposing row internals."""

NEORAIN_PAGES = (
    ("Inbound", "neorain.inbound", "neorain.inbound.view", "neorain.inbound.edit"),
    ("Outbound", "neorain.outbound", "neorain.outbound.view", "neorain.outbound.edit"),
    ("Load Planner", "neorain.load_planner", "neorain.load_planner.view", "neorain.load_planner.acknowledge"),
    ("Reports", "neorain.reports", None, None),
    (
        "Load Planner Lineup",
        "neorain.load_planner_lineup",
        "neorain.load_planner_lineup.view",
        "neorain.load_planner_lineup.edit",
    ),
    ("Settings", "neorain.settings", "neorain.settings.view", "neorain.settings.edit"),
)


@bp.context_processor
def inject_neorain_navigation():
    from app.neonodes.neorain.mission_routes import tail_tools_context
    from app.neonodes.neorain.override_routes import can_edit_field
    from app.models import NeoRainMissionOverride
    from app.services.neorain_overrides import override_is_cleared
    cache = {}
    def state(mission_id, field):
        if 'rows' not in cache:
            operation = current_neorain_outbound_operation(get_current_gateway())
            cache['rows'] = {(row.sort_date_mission_id,row.field):row for row in
                NeoRainMissionOverride.query.filter_by(sort_date_operation_id=operation.id).all()} if operation else {}
        row = cache['rows'].get((mission_id,field))
        return {'label': 'NEO · '+row.sync_status if row and row.active else 'UPSTREAM',
                'detail':row.sync_detail or '' if row else '', 'cleared':override_is_cleared(row)}
    return {"neorain_menu_items": _visible_neorain_menu_items, "rain_tail_tools": tail_tools_context,
            "rain_flight_directions": _flight_directions,
            'can_edit_override_field':can_edit_field, 'rain_override_state':state}


@bp.route("")
@gateway_node_required("rain")
def index():
    menu = _visible_neorain_menu_items()
    if not menu:
        flash("Access denied.", "error")
        return redirect(url_for("neomotherbrain.rfd_hub"))
    endpoints = {item["endpoint"] for item in menu}
    remembered = session.get(NEORAIN_LAST_PAGE_SESSION_KEY)
    default = next((item["endpoint"] for item in menu if item["endpoint"] != "neorain.load_planner"),
                   menu[0]["endpoint"])
    fallback = remembered if remembered in endpoints else default
    if "neorain.load_planner" in endpoints and (
        remembered == "neorain.load_planner"
        or (remembered is None and linked_load_planner(current_user) is not None)
    ):
        return redirect(url_for("neorain.load_planner"))
    desktop = _preferred_flight_direction() or fallback
    return node_landing(
        desktop, splash="neonodes/mobile_splash.html",
        splash_items=[(item["label"], item["endpoint"], None) for item in menu],
    )


@bp.route("/")
@gateway_node_required("rain")
def index_slash():
    return index()


@bp.get("/flights")
@gateway_node_required("rain")
def flight_board():
    direction = _preferred_flight_direction()
    if direction:
        return redirect(url_for(direction))
    flash("Access denied.", "error")
    return redirect(url_for("neorain.index"))


def _flight_directions():
    return tuple(endpoint for endpoint in FLIGHT_DIRECTIONS if _flight_access(endpoint)["can_view"])


def _flight_access(endpoint):
    _, _, view, edit = _neorain_page(endpoint)
    return permission_access(view, edit)


def _preferred_flight_direction():
    directions = _flight_directions()
    remembered = session.get(NEORAIN_LAST_PAGE_SESSION_KEY)
    return remembered if remembered in directions else next(iter(directions), None)


def _selected_report_operation(gateway):
    current = current_neorain_outbound_operation(gateway)
    selected_id = request.values.get("operation_id", type=int)
    if selected_id is None:
        return current, current
    operation = SortDateOperation.query.filter_by(id=selected_id).first()
    if operation is None or operation.gateway_code != gateway.code or (
        operation.gateway_id is not None and operation.gateway_id != gateway.id
    ):
        abort(404)
    return operation, current


def _report_refresh_status(gateway, operation, current):
    return neorain_refresh_status(
        gateway, operation, is_current=bool(current and operation and current.id == operation.id),
    )


def _automatic_refresh_denied(status, operation):
    return request.args.get("automatic") == "1" and (
        not status["auto_refresh_enabled"]
        or operation.id != request.args.get("operation_id", type=int)
    )


def _refresh_stopped(status):
    response = jsonify(ok=True, changed=False, refresh={
        **status, "auto_refresh_enabled": False, "sort_end_ms": None,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


def _report_choices(gateway):
    return (SortDateOperation.query.filter_by(gateway_code=gateway.code)
            .order_by(SortDateOperation.sort_date.desc(), SortDateOperation.id.desc())
            .limit(60).all())


REPORT_VIEWS = {
    "rainrock": ("Rainrock", "neorain.rainrock.view"),
    "daily-briefing": ("Daily Briefing", "neorain.daily_briefing.view"),
}


def report_tabs(user=None):
    return {tab: label for tab, (label, permission) in REPORT_VIEWS.items()
            if user_can(permission, user=user)}


def _workspace_report_specs(tabs):
    from app.services.neorain_daily_briefing import INPUTS as briefing_inputs
    from app.services.neorain_rainrock import INPUTS as rainrock_inputs

    specs = {}
    if "daily-briefing" in tabs:
        specs.update(briefing_inputs)
    if "rainrock" in tabs:
        specs.update(rainrock_inputs)
        specs["note_1"] = ("Rainrock Additional Notes", "note")
    return specs


def _workspace_report_content(operation, current, tabs):
    from app.services.neorain_daily_briefing import briefing_context, briefing_payload
    from app.services.neorain_rainrock import report_projections

    is_current = current is not None and current.id == operation.id
    rainrock_report = None
    if "rainrock" in tabs:
        rainrock_report, briefing = report_projections(operation, current=is_current)
    else:
        briefing = briefing_context(operation, current=is_current)

    fields = {}
    if "rainrock" in tabs:
        fields.update(rainrock_report["inputs"])
    if "daily-briefing" in tabs:
        fields.update({
            key: {**field, "input_value": field["manual_value"] if field["editable"] else field["value"]}
            for key, field in briefing["fields"].items()
        })
    return rainrock_report, briefing_payload(briefing) if "daily-briefing" in tabs else None, fields


def _render_reports(legacy_tab=None):
    from app.services.neorain_daily_briefing import VOLUME_INPUTS, STAFFING_GROUPS
    from app.services.neorain_staffing import AREAS

    tabs = report_tabs()
    if not tabs or (legacy_tab and legacy_tab not in tabs):
        abort(403)
    explicit_tab = legacy_tab or request.args.get("tab")
    gateway = get_current_gateway()
    operation, current = _selected_report_operation(gateway)
    session[NEORAIN_LAST_PAGE_SESSION_KEY] = "neorain.reports"
    rainrock_report, briefing, fields = (
        _workspace_report_content(operation, current, tabs) if operation else (None, None, {})
    )
    groups = (
        ("Volume", tuple(key for key, *_ in VOLUME_INPUTS)),
        *((label, tuple(key for key, *_ in group)) for label, group in STAFFING_GROUPS),
        ("Operations", ("briefing_safety", "briefing_incident", "briefing_inbound_missorts", "briefing_libs")),
        ("Notes", ("briefing_service", "briefing_operational_notes", "note_1")),
    )
    refresh_intervals = [current_app.config.get(setting, 60000) for tab, setting in (
        ("rainrock", "RAINROCK_REFRESH_INTERVAL_MS"), ("daily-briefing", "NEORAIN_BRIEFING_REFRESH_MS"),
    ) if tab in tabs]
    return render_template(
        "neonodes/neorain/reports.html", gateway=gateway, operation=operation,
        operations=_report_choices(gateway), tabs=tabs,
        selected_tab=explicit_tab if explicit_tab in tabs else next(iter(tabs)),
        explicit_tab=explicit_tab in tabs, rainrock_report=rainrock_report, briefing=briefing, fields=fields,
        input_specs=_workspace_report_specs(tabs), groups=groups, staffing_areas=AREAS, can_edit=user_can("neorain.rainrock.edit"),
        is_current=bool(operation and current and current.id == operation.id),
        refresh_status=_report_refresh_status(gateway, operation, current),
        refresh_interval_ms=min((interval for interval in refresh_intervals if interval > 0), default=0),
    )


@bp.route("/reports")
@gateway_node_required("rain")
def reports():
    return _render_reports()


@bp.route("/rainrock")
@gateway_node_required("rain")
def rainrock():
    return _render_reports("rainrock")


def _reports_payload(operation, current, tabs):
    report, briefing, fields = _workspace_report_content(operation, current, tabs)
    return dict(operation_id=operation.id, can_edit=user_can("neorain.rainrock.edit"), fields=fields,
                rainrock_html=render_template("neonodes/neorain/_rainrock_report.html",
                                              report=report, operation=operation) if report else None,
                briefing=briefing["briefing"] if briefing else None,
                briefing_detailed=briefing["briefing_detailed"] if briefing else None,
                briefing_active=briefing.get("briefing_active") if briefing else None,
                briefing_active_detailed=briefing.get("briefing_active_detailed") if briefing else None)


@bp.route("/reports/state")
@gateway_node_required("rain")
def reports_state():
    tabs = report_tabs()
    if not tabs:
        abort(403)
    gateway = get_current_gateway()
    operation, current = _selected_report_operation(gateway)
    if not operation:
        abort(404)
    refresh = _report_refresh_status(gateway, operation, current)
    if _automatic_refresh_denied(refresh, operation):
        return _refresh_stopped(refresh)
    response = jsonify(ok=True, refresh=refresh, **_reports_payload(operation, current, tabs))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/reports/inputs", methods=["POST"])
@gateway_node_required("rain")
def reports_inputs():
    from app.services.neorain_daily_briefing import BriefingConflict, save_inputs

    tabs = report_tabs()
    if not tabs or not user_can("neorain.rainrock.edit"):
        abort(403)
    operation, current = _selected_report_operation(get_current_gateway())
    if not operation:
        abort(404)
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != {"values", "versions"}:
            raise ValueError("Provide report inputs and their saved versions.")
        specs = _workspace_report_specs(tabs)
        save_inputs(operation, payload["values"], payload["versions"], current_user.id, specs=specs,
                    current=bool(current and current.id == operation.id))
        db.session.commit()
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        conflict = isinstance(exc, (BriefingConflict, IntegrityError))
        message = str(exc) if isinstance(exc, ValueError) else "Inputs changed. Review the saved values before retrying."
        if isinstance(exc, (FormFieldError, BriefingConflict)) and exc.field:
            return jsonify(ok=False, error=message, field_errors={exc.field: message}), 409 if conflict else 400
        return jsonify(ok=False, error=message), 409 if conflict else 400
    response = jsonify(ok=True, **_reports_payload(operation, current, tabs))
    response.headers["Cache-Control"] = "no-store"
    return response


def _rainrock_payload(operation, current):
    from app.services.neorain_rainrock import dashboard_context
    report = dashboard_context(operation, current=bool(current and current.id == operation.id))
    return dict(operation_id=operation.id, fields=report['inputs'], html=render_template(
        'neonodes/neorain/_rainrock_report.html', report=report, operation=operation))


@bp.route('/rainrock/state')
@gateway_node_required('rain')
def rainrock_state():
    if not user_can('neorain.rainrock.view'):
        abort(403)
    gateway = get_current_gateway()
    operation, current = _selected_report_operation(gateway)
    if operation is None:
        abort(404)
    refresh = _report_refresh_status(gateway, operation, current)
    if _automatic_refresh_denied(refresh, operation):
        return _refresh_stopped(refresh)
    response = jsonify(ok=True, refresh=refresh, **_rainrock_payload(operation, current))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/rainrock/inputs', methods=['POST'])
@gateway_node_required('rain')
def rainrock_inputs():
    from app.services.neorain_rainrock import save_dashboard_inputs
    from app.services.neorain_daily_briefing import BriefingConflict
    if not user_can('neorain.rainrock.view') or not user_can('neorain.rainrock.edit'):
        abort(403)
    operation, current = _selected_report_operation(get_current_gateway())
    if operation is None:
        abort(404)
    try:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or set(payload) != {'values', 'versions'}:
            raise ValueError('Provide report inputs and their saved versions.')
        save_dashboard_inputs(operation, payload['values'], payload['versions'], current_user.id,
                              current=bool(current and current.id == operation.id))
        db.session.commit()
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        return jsonify(ok=False, error=str(exc) if isinstance(exc, ValueError) else 'Inputs changed; reload before retrying.'), 409 if isinstance(exc, (BriefingConflict, IntegrityError)) else 400
    response = jsonify(ok=True, **_rainrock_payload(operation, current))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route("/rainrock/entry", methods=["POST"])
@gateway_node_required("rain")
def rainrock_entry():
    if not user_can("neorain.rainrock.edit"):
        abort(403)
    gateway = get_current_gateway()
    operation, current = _selected_report_operation(gateway)
    if operation is None:
        abort(404)
    try:
        expected_version = int(request.form.get("expected_version", ""))
        save_report_entry(operation, request.form.get("field", ""),
                          request.form.get("value", ""), expected_version, current_user.id,
                          current=bool(current and operation.id == current.id))
        flash("Recap input saved.", "success")
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "This recap input changed. Reload and try again.", "error")
    return redirect(url_for("neorain.rainrock", operation_id=operation.id))


@bp.route("/daily-briefing")
@gateway_node_required("rain")
def daily_briefing():
    return _render_reports("daily-briefing")


@bp.route('/daily-briefing/state')
@gateway_node_required('rain')
def daily_briefing_state():
    from app.services.neorain_daily_briefing import briefing_context, briefing_payload
    if not user_can('neorain.daily_briefing.view'):
        abort(403)
    gateway = get_current_gateway()
    operation, current = _selected_report_operation(gateway)
    if operation is None:
        abort(404)
    refresh = _report_refresh_status(gateway, operation, current)
    if _automatic_refresh_denied(refresh, operation):
        return _refresh_stopped(refresh)
    response = jsonify(ok=True, refresh=refresh, **briefing_payload(briefing_context(operation,
        current=bool(current and current.id == operation.id))))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/daily-briefing/inputs', methods=['POST'])
@gateway_node_required('rain')
def daily_briefing_inputs():
    import json
    from app.services.neorain_daily_briefing import (
        INPUTS, BriefingConflict, briefing_context, briefing_payload, save_inputs,
    )
    if not user_can('neorain.daily_briefing.view') or not user_can('neorain.rainrock.edit'):
        abort(403)
    operation, current = _selected_report_operation(get_current_gateway())
    if operation is None:
        abort(404)
    is_current = bool(current and current.id == operation.id)
    try:
        if request.is_json:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict) or set(payload) != {'values', 'versions'}:
                raise ValueError('Provide briefing values and their saved versions.')
            values, versions = payload['values'], payload['versions']
        else:
            values = {key: request.form[key] for key in INPUTS if key in request.form}
            all_versions = json.loads(request.form.get('expected_versions', '{}'))
            versions = {key: all_versions[key] for key in values}
        save_inputs(operation, values, versions, current_user.id, current=is_current)
        db.session.commit()
    except (ValueError, KeyError, TypeError, IntegrityError) as exc:
        db.session.rollback()
        conflict = isinstance(exc, (BriefingConflict, IntegrityError))
        message = str(exc) if isinstance(exc, ValueError) else 'Briefing inputs changed or were invalid. Reload before retrying.'
        if request.is_json:
            return jsonify(ok=False, error=message), 409 if conflict else 400
        flash(message, 'error')
    else:
        if request.is_json:
            return jsonify(ok=True, **briefing_payload(briefing_context(operation, current=is_current)))
        flash('Briefing inputs saved.', 'success')
    return redirect(url_for('neorain.daily_briefing', operation_id=operation.id))


@bp.route("/inbound")
@gateway_node_required("rain")
def inbound():
    page = _neorain_page("neorain.inbound")
    access = _flight_access(page[1])
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neorain.index"))
    session[NEORAIN_LAST_PAGE_SESSION_KEY] = page[1]
    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    return _render_flight_board("inbound", gateway, operation, access)


def _render_flight_board(board, gateway, operation, access, *, feedback=None, status=200):
    if board == "inbound":
        revision = neorain_inbound_revision(gateway, operation=operation)
        context = _inbound_board_context(gateway, operation, access)
        context["inbound_revision"] = revision
        context["refresh_status"] = neorain_inbound_refresh_status(gateway, operation=operation)
    else:
        revision = neorain_outbound_revision(gateway, operation=operation)
        context = _outbound_board_context(gateway, operation, access)
        context["outbound_revision"] = revision
    open_delay_id = feedback["id"] if feedback and feedback["kind"] == "delay" else request.args.get("delay", type=int)
    return render_template(f"neonodes/neorain/{board}.html", native_feedback=feedback or {},
                           open_delay_id=open_delay_id, **context), status


def _inbound_board_context(gateway, operation, access):
    context = neorain_inbound_context(gateway, operation=operation)
    return dict(
        board="inbound",
        gateway=gateway,
        can_view=access["can_view"],
        can_edit=access["can_edit"],
        can_edit_crew_admin=user_can("neorain.crew_admin.edit"),
        crew_admin_assignments=neorain_crew_admin_assignments(operation),
        eligible_crew_admins=eligible_neorain_crew_admins(),
        rain_integration_mode=rain_integration_mode(gateway, getattr(operation, "sort_name", None)),
        **context,
    )


@bp.route("/inbound/crew-admin", methods=["POST"])
@gateway_node_required("rain")
def inbound_crew_admin():
    if not user_can("neorain.crew_admin.edit"):
        return "Access denied.", 403
    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    action = request.form.get("action")
    assignment_id = request.form.get("assignment_id", type=int)
    accepts_feedback = request.accept_mimetypes.best == "application/json"
    try:
        if operation is None:
            raise NeoRainCrewAdminError("There is no current Sort.")
        if action == "add":
            person = db.session.get(StaffingPerson, request.form.get("person_id", type=int))
            row = add_neorain_crew_admin_assignment(operation, person, request.form.getlist("ramps"), request.form.get("printer_number"), request.form.get("van_number"))
        else:
            row = db.session.execute(db.select(NeoRainCrewAdminAssignment).where(NeoRainCrewAdminAssignment.id == assignment_id, NeoRainCrewAdminAssignment.sort_date_operation_id == operation.id).with_for_update()).scalar_one_or_none()
            if row is None:
                raise NeoRainCrewAdminError("Crew Admin assignment was not found.")
            if request.form.get("expected_version") != entity_version(row):
                raise NeoRainCrewAdminError("Crew Admin assignment changed while you were editing.")
            if action == "remove":
                remove_neorain_crew_admin_assignment(row)
            elif action == "update":
                person = db.session.get(StaffingPerson, request.form.get("person_id", type=int))
                update_neorain_crew_admin_assignment(row, person, request.form.getlist("ramps"), request.form.get("printer_number"), request.form.get("van_number"))
            else:
                raise NeoRainCrewAdminError("Choose a valid Crew Admin action.")
        if action != "remove":
            db.session.flush()
            assignment_id = row.id
        db.session.commit()
    except (NeoRainCrewAdminError, FormFieldError, IntegrityError) as exc:
        db.session.rollback()
        message = "Unable to save Crew Admin." if isinstance(exc, IntegrityError) else str(exc)
        if accepts_feedback:
            return jsonify(ok=False, error=message, field=getattr(exc, "field", None)), 400
        access = _flight_access("neorain.inbound")
        if not access["can_view"]:
            return "Access denied.", 403
        return _render_flight_board("inbound", gateway, operation, access, status=400, feedback={
            "kind": "crew", "action": action, "id": assignment_id, "error": message,
            "field": getattr(exc, "field", None), "draft": request.form,
        })
    else:
        key = "crew-admin" if action == "remove" else f"crew-admin:{assignment_id}"
        flash_form_feedback(key, "Crew Admin removed." if action == "remove" else "Crew Admin saved.")
    target = url_for("neorain.inbound", crew_admin=1, _anchor="crew-admin-title")
    return jsonify(ok=True, location=target) if accepts_feedback else redirect(target)


@bp.route("/delay-info", methods=["POST"])
@gateway_node_required("rain")
def delay_info():
    """One bounded form mutation shared by the two current-sort Rain boards."""
    wants_json = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def failure(message, status=400, *, field=None, missing=False):
        if wants_json:
            payload = {"ok": False, "error": message}
            if field is not None:
                payload["field"] = field
            return jsonify(payload), status
        return _render_flight_board(board, gateway, operation, _flight_access(endpoint), status=status, feedback={
            "kind": "delay", "id": mission_id, "mobile": mobile,
            "action": request.form.get("action"), "entry": request.form.get("delay_id"),
            "error": message, "field": field, "draft": request.form, "missing": missing,
        })

    board = str(request.form.get("board") or "").strip().lower()
    mission_type, endpoint, permission = {
        "inbound": ("arrival", "neorain.inbound", "neorain.inbound.edit"),
        "outbound": ("departure", "neorain.outbound", "neorain.outbound.edit"),
    }.get(board, (None, None, None))
    if permission is None or not user_can(permission) or not user_can(f"neorain.{board}.view"):
        return jsonify(ok=False, error="Your current gateway role does not permit editing this board."), 403
    gateway = get_current_gateway(); operation = current_neorain_outbound_operation(gateway)
    mission_id = request.form.get("mission_id", type=int)
    mobile = request.form.get("return_view") == "mobile"
    if operation is None:
        return failure("No current sort. Open the current board before saving.", 409, missing=True)
    mission = db.session.execute(db.select(SortDateMission).select_from(SortDateOperation)
        .join(SortDateMission, SortDateMission.sort_date_operation_id == SortDateOperation.id).where(
        SortDateMission.id == mission_id,
        SortDateOperation.id == operation.id,
        SortDateOperation.locked_at_utc.is_(None),
        SortDateOperation.archived_at_utc.is_(None),
        SortDateMission.gateway_code == gateway.code,
        SortDateMission.mission_type == mission_type,
    ).with_for_update()).scalar_one_or_none()
    if mission is None:
        db.session.rollback()
        return failure("Mission is not in the current sort. Your entry has not been saved.", 409, missing=True)
    action = request.form.get("action")
    try:
        if action == "add":
            row = add_neorain_delay_info(mission, request.form.get("minutes"), request.form.get("code"), request.form.get("notes"))
        else:
            row = find_delay_entry_for_update(mission, request.form.get("delay_id", ""))
            if row is None:
                db.session.rollback()
                return failure("This entry is no longer available on this mission. Reload before retrying.", 409)
            if not request.form.get("expected_version"):
                raise NeoRainDelayInfoError("Reload the current delay before editing or deleting it.")
            conflict = version_conflict(row, request.form.get("expected_version"))
            if conflict:
                db.session.rollback()
                return failure(conflict["message"], 409)
            if action == "update": update_neorain_delay_info(mission, row, request.form.get("minutes"), request.form.get("code"), request.form.get("notes"), actor_id=current_user.id)
            elif action == "delete": delete_neorain_delay_info(mission, row)
            else: raise NeoRainDelayInfoError("Choose a valid Delay Info action.")
        db.session.flush()
        payload = delay_entry_payload(row)
        count = mission_delay_entry_count(mission_id) if wants_json else None
        db.session.commit()
        if wants_json:
            entry = None if action == "delete" else payload
            return jsonify(ok=True, action=action, delay_id=payload["id"], count=count,
                saved_text_html=render_template("neonodes/neorain/_saved_delay_text.html", delay=entry) if entry else "",
                html=render_template("neonodes/neorain/_delay_entry.html", delay=entry,
                    mission_id=mission_id, board=board, mobile=False) if entry else "",
                mobile_html=render_template("neonodes/neorain/_delay_entry.html", delay=entry,
                    mission_id=mission_id, board=board, mobile=True) if entry else "")
        flash_form_feedback(f"rain-delay:{mission_id}", "Delay Info deleted." if action == "delete" else "Delay Info saved.")
    except (NeoRainDelayInfoError, IntegrityError) as exc:
        db.session.rollback()
        if isinstance(exc, NeoRainDelayInfoError):
            return failure(str(exc), field=exc.field)
        return failure("Unable to save Delay Info. Check the current records before retrying.")
    anchor = f"mobile-flight-{mission_id}" if mobile else f"delay-info-{mission_id}"
    return redirect(url_for(endpoint, delay=mission_id, _anchor=anchor))


@bp.route("/inbound/revision")
@gateway_node_required("rain")
def inbound_revision():
    page = _neorain_page("neorain.inbound")
    access = permission_access(page[2], page[3])
    if not access["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403
    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    refresh = neorain_inbound_refresh_status(gateway, operation=operation)
    if _automatic_refresh_denied(refresh, operation):
        return _refresh_stopped(refresh)
    revision = neorain_inbound_revision(gateway, operation=operation)
    changed = request.args.get("revision", "") != revision
    payload = dict(ok=True, changed=changed, revision=revision, refresh=refresh)
    if changed and request.args.get("content") == "1":
        payload["html"] = render_template("neonodes/neorain/_inbound_live.html",
                                          **_inbound_board_context(gateway, operation, access))
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/inbound/late-inclusion", methods=["POST"])
@gateway_node_required("rain")
def inbound_late_inclusion():
    page = _neorain_page("neorain.inbound")
    access = permission_access(page[2], page[3])
    if not access["can_edit"]:
        return _json_error("access_denied", "Edit access denied.", 403)
    payload = request.get_json(silent=True)
    expected_keys = {"mission_id", "included", "expected_version"}
    if not isinstance(payload, dict) or set(payload) != expected_keys or type(payload.get("included")) is not bool:
        return _json_error("invalid_request", "Provide only mission_id, included, and expected_version.", 400)
    expected_version = str(payload["expected_version"] or "").strip()
    mission_id = _positive_integer(payload["mission_id"])
    if not expected_version or mission_id is None:
        return _json_error("invalid_request", "Provide a valid current arrival mission version.", 400)
    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    if operation is None or operation.gateway_id != gateway.id:
        return _json_error("no_current_sort", "No current sort.", 409)
    mission = SortDateMission.query.filter_by(
        id=mission_id,
        sort_date_operation_id=operation.id,
        gateway_code=gateway.code,
        mission_type="arrival",
    ).populate_existing().with_for_update().one_or_none()
    if mission is None:
        return _json_error("mission_not_found", "Arrival mission is not in the current sort.", 404)
    window = arrival_sort_window(gateway, operation)
    conflict = version_conflict(mission, expected_version)
    if conflict:
        row = neorain_inbound_row(mission, operation, arrival_window=window)
        db.session.rollback()
        return jsonify({"ok": False, "code": "stale_version", "error": conflict["message"], "row": row}), 409
    result = set_neorain_late_metrics_included(mission, payload["included"])
    if result["changed"]:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception("NeoRain inbound late-inclusion save failed: mission_id=%s", mission_id)
            return _json_error("save_failed", "NeoRain could not save late-metrics inclusion.", 500)
    row = neorain_inbound_row(mission, operation, arrival_window=window)
    if not result["changed"]:
        db.session.rollback()
    late_summary, flight_data = neorain_inbound_flight_statistics(operation)
    return jsonify({
        "ok": True,
        "changed": result["changed"],
        "late_metrics_included": result["included"],
        "late_metrics_inclusion_source": result["source"],
        "version": entity_version(mission),
        "row": row,
        "late_summary": late_summary,
        "flight_data": flight_data,
        "revision": neorain_inbound_revision(gateway, operation=operation, arrival_window=window),
    })


@bp.route("/inbound/block-in", methods=["POST"])
@gateway_node_required("rain")
def inbound_block_in():
    from app.neonodes.neorain.override_routes import handle_override
    return handle_override(default_field='block_in')


@bp.route("/outbound")
@gateway_node_required("rain")
def outbound():
    page = _neorain_page("neorain.outbound")
    access = _flight_access(page[1])
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neorain.index"))

    session[NEORAIN_LAST_PAGE_SESSION_KEY] = page[1]
    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    return _render_flight_board("outbound", gateway, operation, access)


def _outbound_board_context(gateway, operation, access):
    context = neorain_outbound_context(gateway, operation=operation)
    integration_mode = rain_integration_mode(gateway, getattr(operation, "sort_name", None))
    return dict(
        board="outbound",
        can_edit=access["can_edit"],
        can_view=access["can_view"],
        can_edit_service_fields=(
            access["can_view"]
            and user_can("neorain.outbound.service_fields.edit")
        ),
        can_edit_timestamp_milestones=(
            access["can_edit"]
            and integration_mode in {NEO_PRIMARY_GOOGLE_MIRROR, NEO_ONLY}
        ),
        gateway=gateway,
        rain_integration_mode=integration_mode,
        **context,
    )


@bp.route("/outbound/revision")
@gateway_node_required("rain")
def outbound_revision():
    page = _neorain_page("neorain.outbound")
    access = permission_access(page[2], page[3])
    if not access["can_view"]:
        response = jsonify({"ok": False, "error": "Access denied."})
        response.status_code = 403
        response.headers["Cache-Control"] = "no-store"
        return response

    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    refresh = neorain_outbound_refresh_status(gateway, operation=operation)
    if _automatic_refresh_denied(refresh, operation):
        return _refresh_stopped(refresh)
    revision = neorain_outbound_revision(gateway, operation=operation)
    changed = request.args.get("revision", "") != revision
    payload = dict(ok=True, changed=changed, revision=revision, refresh=refresh)
    if changed and request.args.get("content") == "1":
        payload["html"] = render_template("neonodes/neorain/_outbound_live.html",
                                          **_outbound_board_context(gateway, operation, access))
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/outbound/service-field", methods=["POST"])
@gateway_node_required("rain")
def outbound_service_field():
    """Save operator-owned Outbound values in every Rain milestone authority mode."""
    if not (
        user_can("neorain.outbound.view")
        and user_can("neorain.outbound.service_fields.edit")
    ):
        return _json_error("access_denied", "Operator edit access required.", 403)

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {
        "mission_id", "field", "value", "expected_version",
    }:
        return _json_error("invalid_request", "Invalid Outbound service field request.", 400)
    mission_id = _positive_integer(payload["mission_id"])
    expected_version = payload["expected_version"]
    if (
        mission_id is None
        or type(expected_version) is not int
        or expected_version < 0
        or not isinstance(payload["field"], str)
    ):
        return _json_error("invalid_request", "Provide a valid mission, field and version.", 400)
    field = payload["field"]
    try:
        normalized = parse_outbound_service_field(field, payload["value"])
    except NeoRainOutboundServiceFieldError as exc:
        return _json_error("invalid_service_field", str(exc), 400)

    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    if operation is None or operation.gateway_id != gateway.id:
        return _json_error("no_current_sort", "No current sort.", 409)

    mission = SortDateMission.query.filter_by(
        id=mission_id,
        sort_date_operation_id=operation.id,
        gateway_code=gateway.code,
        mission_type="departure",
    ).one_or_none()
    if mission is None:
        return _json_error("mission_not_found", "Departure mission is not in the current sort.", 404)

    state = (
        NeoRainOutboundServiceState.query.filter_by(
            sort_date_operation_id=operation.id,
            sort_date_mission_id=mission_id,
        )
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    actual_version = int(state.revision or 1) if state is not None else 0
    if expected_version != actual_version:
        latest = serialize_outbound_service_state(state)
        db.session.rollback()
        return jsonify({
            "ok": False,
            "code": "stale_version",
            "error": "These Outbound details changed. Review the latest values.",
            "service": latest,
        }), 409

    changed = current_outbound_service_value(state, field) != normalized
    if changed:
        if state is None:
            state = NeoRainOutboundServiceState(
                sort_date_operation_id=operation.id,
                sort_date_mission_id=mission.id,
                revision=1,
            )
            db.session.add(state)
        else:
            state.revision = actual_version + 1
        apply_outbound_service_value(state, field, normalized)
        state.updated_by_user_id = current_user.id
        state.updated_at = datetime.utcnow()
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            latest = NeoRainOutboundServiceState.query.filter_by(
                sort_date_operation_id=operation.id,
                sort_date_mission_id=mission_id,
            ).one_or_none()
            return jsonify({
                "ok": False,
                "code": "stale_version",
                "error": "These Outbound details changed. Review the latest values.",
                "service": serialize_outbound_service_state(latest),
            }), 409
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "NeoRain Outbound service field save failed: mission_id=%s", mission_id
            )
            return _json_error("save_failed", "Unable to save Outbound details.", 500)

    values = serialize_outbound_service_state(state)
    if not changed:
        db.session.rollback()
    response = jsonify({
        "ok": True,
        "changed": changed,
        "service": values,
        "revision": neorain_outbound_revision(gateway, operation=operation),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/outbound/milestone", methods=["POST"])
@gateway_node_required("rain")
def outbound_milestone():
    from app.neonodes.neorain.override_routes import handle_override
    return handle_override()


@bp.get("/load-planner")
@bp.get("/load-planner/revision", endpoint="load_planner_revision")
@gateway_node_required("rain")
def load_planner():
    if not user_can("neorain.load_planner.view"):
        abort(403)
    person = linked_load_planner(current_user)
    gateway = get_current_gateway()
    if request.endpoint == "neorain.load_planner_revision":
        return load_planner_workspace(gateway, person, partial=True)
    session[NEORAIN_LAST_PAGE_SESSION_KEY] = "neorain.load_planner"
    return _render_personal_planner(gateway, person)


def _render_personal_planner(gateway, person, *, feedback=None, status=200):
    context = load_planner_workspace(gateway, person)
    operation = context["operation"]
    response = current_app.make_response((render_template("neonodes/neorain/load_planner.html",
        **context, ack_feedback=feedback or {},
        planner_revision_url=url_for("neorain.load_planner_revision", automatic=1,
                                    operation_id=operation.id if operation else None)), status))
    response.headers["Cache-Control"] = "private, no-store"
    return response


def load_planner_workspace(gateway, person, *, partial=False, read_only=False):
    """Share Sort scope, revision and assigned rows between personal and preview screens."""
    operation = current_neorain_outbound_operation(gateway)
    refresh = neorain_outbound_refresh_status(gateway, operation=operation)
    if partial and request.args.get("operation_id", type=int) != getattr(operation, "id", None):
        return jsonify(error="The current Sort changed."), 409
    if partial and not refresh["auto_refresh_enabled"]:
        return _refresh_stopped(refresh)
    can_ack = person is not None and not read_only and user_can("neorain.load_planner.acknowledge")
    revision = planner_revision(gateway, operation, person, can_ack)
    context = dict(operation=operation, can_ack=can_ack)
    if not partial:
        return dict(context, rows=planner_rows(operation, person), revision=revision, refresh_status=refresh)
    changed = request.args.get("revision") != revision
    payload = dict(ok=True, changed=changed, revision=revision, refresh=refresh)
    if changed:
        payload["html"] = render_template("neonodes/neorain/_planner_rows.html",
            **context, rows=planner_rows(operation, person))
    response = jsonify(payload)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.route("/outbound/fuel-reviewed", methods=["POST"])
@gateway_node_required("rain")
def outbound_fuel_reviewed():
    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    mission_id = _positive_integer(request.form.get("mission_id"))
    wants_json = request.form.get("return_view") != "planner" or request.accept_mimetypes.best == "application/json"

    def rejected(message, status):
        if wants_json:
            return jsonify(error=message), status
        if not user_can("neorain.load_planner.view"):
            abort(403)
        return _render_personal_planner(gateway, linked_load_planner(current_user), status=status, feedback={
            "id": mission_id, "error": message, "draft": request.form,
        })

    if not operation or operation.id != _positive_integer(request.form.get("operation_id")):
        return rejected("The current Sort changed.", 409)
    action = request.form.get("acknowledged")
    if action not in {"true", "false"}:
        return rejected("A current acknowledgment choice is required.", 400)
    try:
        receipt = acknowledge_fuel_review(operation, mission_id,
            request.form.get("fuel_revision"), current_user, acknowledged=action == "true")
        next_revision = planner_ack_token(receipt.evidence["fuel"], receipt.id)
        db.session.commit()
    except PermissionError:
        db.session.rollback()
        abort(403)
    except (IntegrityError, ValueError):
        db.session.rollback()
        return rejected("Fuel, assignment or acknowledgment changed. Check the current values.", 409)
    if not wants_json:
        flash_form_feedback(f"rain-planner-ack:{mission_id}",
                            "Fuel review acknowledged." if action == "true" else "Fuel acknowledgment cleared.")
        return redirect(url_for("neorain.load_planner", _anchor=f"planner-flight-{mission_id}"))
    return jsonify(ok=True, fuel_revision=next_revision, acknowledged=action == "true")


@bp.route("/outbound/late-inclusion", methods=["POST"])
@gateway_node_required("rain")
def outbound_late_inclusion():
    from app.neonodes.neorain.override_routes import handle_override
    return handle_override(default_field='included')


@bp.route("/load-planner-lineup", methods=["GET", "POST"])
@gateway_node_required("rain")
def load_planner_lineup():
    page = _neorain_page("neorain.load_planner_lineup")
    access = permission_access(page[2], page[3])
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neorain.index"))

    gateway = get_current_gateway()
    operation = current_neorain_outbound_operation(gateway)
    if request.method == "POST":
        if not access["can_edit"]:
            db.session.rollback()
            return _render_load_planner_lineup(
                gateway,
                operation,
                access,
                status_code=403,
                message="Edit access denied.",
            )
        is_planner_contact = request.form.get("action") == "save_planner_contact"
        try:
            if is_planner_contact:
                saved = _save_neorain_load_planner_contact(gateway)
            else:
                saved = _save_load_planner_assignment(gateway, operation)
            db.session.commit()
        except _LoadPlannerStaleError as exc:
            db.session.rollback()
            return _render_load_planner_lineup(
                gateway,
                operation,
                access,
                status_code=409,
                message=str(exc),
            )
        except (LoadPlannerAssignmentError, ValueError) as exc:
            db.session.rollback()
            return _render_load_planner_lineup(
                gateway,
                operation,
                access,
                status_code=400,
                message=exc,
            )
        except IntegrityError:
            db.session.rollback()
            return _render_load_planner_lineup(
                gateway,
                operation,
                access,
                status_code=409,
                message="The Load Planner assignment or contact changed. Refresh and try again.",
            )
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception(
                "NeoRain Load Planner save failed safely: error=%s",
                type(exc).__name__,
            )
            return _render_load_planner_lineup(
                gateway,
                operation,
                access,
                status_code=500,
                message="The save could not be confirmed. Check the current assignment or contact before retrying.",
            )
        scope, record_id = _load_planner_feedback_target()
        message = ("LOAD PLANNER CONTACT SAVED." if is_planner_contact else
                   f"LOAD PLANNER ASSIGNMENT SAVED FOR {saved.flight_number}.")
        flash_form_feedback(f"load-planner:{scope}:{record_id}", message)
        view = "mobile" if request.form.get("return_view") == "mobile" else "desktop"
        return redirect(url_for("neorain.load_planner_lineup",
            open_contacts=1 if is_planner_contact and view == "mobile" else None,
            _anchor=f"planner-{view}-{scope}-{record_id}"))

    return _render_load_planner_lineup(gateway, operation, access)


def _save_load_planner_assignment(gateway, operation):
    scope = str(request.form.get("assignment_scope") or "").strip()
    departure_id = _positive_integer(request.form.get("departure_id"))
    expected_version = str(request.form.get("expected_version") or "").strip()
    planner_value = str(request.form.get("planner_person_id") or "").strip()
    if scope not in {"master", "current_sort"}:
        raise ValueError("Choose a valid Load Planner assignment scope.")
    if departure_id is None or not expected_version:
        raise ValueError("Choose a valid current departure assignment.")
    planner_id = None
    if planner_value:
        planner_id = _positive_integer(planner_value)
        if planner_id is None:
            raise FormFieldError("planner_person_id", "Choose a valid Load Planner.")
    planner = db.session.get(StaffingPerson, planner_id) if planner_id else None
    if planner_id and planner is None:
        raise FormFieldError("planner_person_id", "Choose an eligible Load Planner.")

    if scope == "master":
        # Lock affected live operations before the departure, matching Dispatch's
        # operation -> child order. Historical sorts do not need a live refresh.
        dispatch_scopes = _master_load_planner_dispatch_scopes(gateway, departure_id)
        departure = (
            MasterFlightSchedule.query.filter_by(
                id=departure_id,
                gateway_code=gateway.code,
                sort_name="night",
                mission_type="departure",
                active=True,
            )
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
        if departure is None:
            raise ValueError("Master departure is not available for this gateway.")
        conflict = version_conflict(departure, expected_version)
        if conflict:
            raise _LoadPlannerStaleError(conflict["message"])
        previous_planner_id = departure.load_planner_person_id
        assign_master_departure_load_planner(departure, planner)
        if departure.load_planner_person_id != previous_planner_id:
            for dispatch_operation, state in dispatch_scopes:
                record_nightly_operational_change(state, dispatch_operation.id)
        return departure

    if operation is None or operation.gateway_id != gateway.id:
        raise ValueError("No current sort.")
    dispatch_operation, state = lock_nightly_asset_scope_for_mutation(operation)
    departure = (
        SortDateMission.query.filter_by(
            id=departure_id,
            sort_date_operation_id=operation.id,
            gateway_code=gateway.code,
            mission_type="departure",
            master_flight_schedule_id=None,
        )
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if departure is None:
        raise ValueError("Current-sort-only departure is not available.")
    conflict = version_conflict(departure, expected_version)
    if conflict:
        raise _LoadPlannerStaleError(conflict["message"])
    previous_planner_id = departure.load_planner_person_id
    assign_current_sort_only_departure_load_planner(departure, planner)
    if departure.load_planner_person_id != previous_planner_id:
        record_nightly_operational_change(state, dispatch_operation.id)
    return departure


def _master_load_planner_dispatch_scopes(gateway, master_departure_id):
    """Publish only to live operations linked by canonical Master Schedule ID."""
    operations = current_existing_operational_sort_operations(gateway)
    if not operations:
        return []
    linked_operation_ids = {
        operation_id for (operation_id,) in db.session.query(
            SortDateMission.sort_date_operation_id
        ).filter(
            SortDateMission.sort_date_operation_id.in_(op.id for op in operations),
            SortDateMission.master_flight_schedule_id == master_departure_id,
            SortDateMission.mission_type == "departure",
        ).distinct().all()
    }
    return [
        lock_nightly_asset_scope_for_mutation(operation)
        for operation in sorted(operations, key=lambda op: op.id)
        if operation.id in linked_operation_ids
    ]


def _save_neorain_load_planner_contact(gateway):
    """Lock and stage one gateway-scoped eligible planner contact."""
    planner_id = _positive_integer(request.form.get("planner_person_id"))
    expected_version = str(request.form.get("expected_version") or "").strip()
    if planner_id is None:
        raise ValueError("Choose a valid Load Planner.")
    if "extension" not in request.form or "radio_channel" not in request.form:
        raise ValueError("Provide both Extension and Radio Channel.")
    planner = db.session.get(StaffingPerson, planner_id)
    if planner is None or planner.id not in {
        person.id for person in eligible_neorain_load_planners()
    }:
        raise ValueError("Choose an active eligible Load Planner.")
    locked = (
        NeoRainLoadPlannerContact.query.filter_by(
            gateway_id=gateway.id,
            staffing_person_id=planner.id,
        )
        .populate_existing()
        .with_for_update()
        .one_or_none()
    )
    if locked is None and expected_version:
        raise _LoadPlannerStaleError("The Load Planner contact changed. Refresh and try again.")
    if locked is not None and not expected_version:
        if "expected_version" in request.form:
            raise _LoadPlannerStaleError("The Load Planner contact changed. Refresh and try again.")
        raise ValueError("Contact version is required.")
    conflict = version_conflict(locked, expected_version) if locked else None
    if conflict is not None:
        raise _LoadPlannerStaleError(conflict["message"])
    return set_neorain_load_planner_contact(
        gateway,
        planner,
        extension=request.form.get("extension"),
        radio_channel=request.form.get("radio_channel"),
        contact=locked,
    )


def _render_load_planner_lineup(
    gateway,
    operation,
    access,
    *,
    status_code=200,
    message=None,
):
    session[NEORAIN_LAST_PAGE_SESSION_KEY] = "neorain.load_planner_lineup"
    eligible_load_planners = eligible_neorain_load_planners()
    contact_by_planner_id = neorain_load_planner_contacts(
        gateway,
        eligible_load_planners,
    )
    planner_contacts = tuple(
        {
            "planner": planner,
            "contact": contact_by_planner_id.get(planner.id),
            "contact_values": neorain_load_planner_contact_values(
                contact_by_planner_id.get(planner.id)
            ),
            "version": (
                entity_version(contact_by_planner_id[planner.id])
                if planner.id in contact_by_planner_id
                else ""
            ),
        }
        for planner in eligible_load_planners
    )
    lineup = neorain_load_planner_lineup(
        gateway, operation, eligible_planners=eligible_load_planners,
        planner_contacts=contact_by_planner_id,
    )
    scope, record_id = _load_planner_feedback_target()
    matched = False
    if message and access["can_edit"]:
        if scope == "contact":
            matched = any(person.id == record_id for person in eligible_load_planners)
        else:
            collection = {"master": "master_departures", "current_sort": "current_sort_only_departures"}.get(scope)
            matched = any(row["departure"].id == record_id for row in lineup.get(collection, ()))
    return render_template(
        "neonodes/neorain/load_planner_lineup.html",
        can_edit=access["can_edit"],
        can_view=access["can_view"],
        gateway=gateway,
        operation=operation,
        eligible_load_planners=eligible_load_planners,
        planner_contacts=planner_contacts,
        lineup=lineup,
        feedback_scope=scope if matched else None,
        feedback_id=record_id if matched else None,
        feedback_error=str(message) if matched else "",
        feedback_field=getattr(message, "field", None),
        general_error=str(message) if message and not matched else "",
        draft=request.form,
    ), status_code


def _load_planner_feedback_target():
    if request.form.get("action") == "save_planner_contact":
        return "contact", _positive_integer(request.form.get("planner_person_id"))
    return request.form.get("assignment_scope"), _positive_integer(request.form.get("departure_id"))


@bp.route("/settings", methods=["GET", "POST"])
@gateway_node_required("rain")
def settings():
    page = _neorain_page("neorain.settings")
    access = permission_access(page[2], page[3])
    gateway = get_current_gateway()

    if request.method == "POST":
        action = request.form.get("action")
        fields = {"save_ground_time_threshold": "ground_time_threshold_minutes",
                  "save_planned_fph": "default_planned_fph"}
        if not access["can_view"] or not access["can_edit"]:
            db.session.rollback()
            response = _render_neorain_settings(
                gateway,
                access,
                status_code=403,
                message=("Access denied.", "error"),
            )
            return response
        if action not in fields:
            return _render_neorain_settings(
                gateway,
                access,
                status_code=400,
                message=("Choose a valid NeoRain settings action.", "error"),
            )
        field = fields[action]
        value = request.form.get(field, "")
        try:
            if action == 'save_planned_fph':
                from app.services.neorain_rainrock import set_default_planned_fph
                set_default_planned_fph(gateway, value)
            else:
                set_neorain_ground_time_threshold_minutes(gateway, value)
            db.session.commit()
        except (ValueError, SQLAlchemyError) as exc:
            db.session.rollback()
            message = safe_mutation_error(exc, "save NeoRain settings")
            field_error = isinstance(exc, ValueError)
            return _render_neorain_settings(
                gateway,
                access,
                status_code=400 if field_error else 503,
                settings_feedback=dict(
                    field=field, value=value, field_error=field_error,
                    error=message if field_error else "The save could not be confirmed. Check current settings before retrying.",
                ),
            )
        flash_form_feedback("rain-" + field,
            "DEFAULT PLANNED FPH SAVED." if action == 'save_planned_fph' else "GROUND TIME THRESHOLD SAVED.")
        return redirect(url_for("neorain.settings"))

    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neorain.index"))
    return _render_neorain_settings(
        gateway,
        access,
    )


def _render_neorain_settings(
    gateway,
    access,
    *,
    status_code=200,
    message=None,
    settings_feedback=None,
):
    from app.services.neorain_rainrock import default_planned_fph
    session[NEORAIN_LAST_PAGE_SESSION_KEY] = "neorain.settings"
    if message:
        flash(*message)
    response = render_template(
        "neonodes/neorain/settings.html",
        can_edit=access["can_edit"],
        can_view=access["can_view"],
        page_label="Settings",
        can_edit_ground_time=access["can_edit"],
        ground_time_threshold_minutes=neorain_ground_time_threshold_minutes(gateway),
        default_planned_fph=default_planned_fph(gateway),
        settings_feedback=settings_feedback or {},
    )
    return response, status_code


def _render_neorain_page(endpoint):
    page = _neorain_page(endpoint)
    access = permission_access(page[2], page[3])
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neorain.index"))

    session[NEORAIN_LAST_PAGE_SESSION_KEY] = endpoint
    return render_template(
        "neonodes/neorain/workspace.html",
        can_edit=access["can_edit"],
        can_view=access["can_view"],
        page_label=page[0],
    )


def _positive_integer(value):
    if isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _json_error(code, message, status_code):
    return jsonify({"ok": False, "code": code, "error": message}), status_code


def _visible_neorain_menu_items():
    _preload_neorain_permissions()
    items = [
        {
            "label": label,
            "endpoint": endpoint,
            "active": endpoint == _request_endpoint() or (endpoint == "neorain.reports"
                and _request_endpoint() in {"neorain.rainrock", "neorain.daily_briefing"}),
        }
        for label, endpoint, view_permission, _edit_permission in NEORAIN_PAGES
        if endpoint not in FLIGHT_DIRECTIONS
        if (report_tabs() if endpoint == "neorain.reports" else user_can(view_permission))
    ]
    if _flight_directions():
        items.insert(0, {"label": "Flight Board", "endpoint": "neorain.flight_board",
                         "active": _request_endpoint() in FLIGHT_DIRECTIONS})
    return items


def _preload_neorain_permissions():
    preload_permission_rules([page[2] for page in NEORAIN_PAGES if page[2]] +
                             [page[3] for page in NEORAIN_PAGES if page[1] in FLIGHT_DIRECTIONS] +
                             [permission for _, permission in REPORT_VIEWS.values()])


def _neorain_page(endpoint):
    for page in NEORAIN_PAGES:
        if page[1] == endpoint:
            return page
    raise ValueError(f"Unknown NeoRain page: {endpoint}")


def _request_endpoint():
    return request.endpoint

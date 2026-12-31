import hashlib

from flask import current_app, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user
from app.services.form_feedback import flash_form_feedback
from markupsafe import Markup
from sqlalchemy.exc import IntegrityError

from app.auth.decorators import gateway_node_required
from app.neonodes.landing import node_landing
from app.extensions import db
from app.models import (
    NeoSubZeroDepartureDeiceEvent,
    NeoSubZeroCalloutAssignment,
    NeoSubZeroPretreatState,
    NeoSubZeroUccAssignment,
    NeoSubZeroUccTruckAssignment,
    NeoSubZeroSprayRecord,
    SortDateMission,
    SortDateOperation,
    StaffingPerson,
)
from app.neonodes.neosubzero import bp
from app.neonodes.neosubzero.services import (
    PRETREAT_REFRESH_KEY, SURFACE_LABELS, NeoSubZeroPretreatError,
    current_neosubzero_operation, has_departed_pretreat, mutate_pretreat,
    pretreat_refresh_status, pretreat_revision, subzero_refresh_status,
)
from app.services.live_screen_refresh import live_poll_scope, live_screen_refresh_status, live_screen_refresh_values
from app.services.live_screen_registry import UCC_TV_REFRESH_KEY
from app.services.neosubzero_departure_deice import (
    OUTBOUND_REFRESH_KEY,
    PLAN_LABELS,
    NeoSubZeroDepartureDeiceError,
    departure_deice_context,
    departure_deice_revision,
    mutate_departure_deice,
    neosubzero_fluid_settings,
    set_neosubzero_fluid_settings,
)
from app.services.neosubzero_staffing import (
    current_subzero_staffing_pool,
    NeoSubZeroStaffingError,
    neosubzero_callout_context,
    qualification_page,
    set_neosubzero_callout_membership,
)
from app.services.neosubzero_ucc import (
    UCC_REFRESH_KEY, UCC_STAFFING_SECTIONS, ucc_person_scope, EARLY_OUT,
    NeoSubZeroUccError,
    move_neosubzero_ucc_assignment,
    neosubzero_ucc_context,
    neosubzero_ucc_revision,
    move_ucc_unit, staffing_undo, undo_staffing,
    reorder_ucc_queue,
    validate_ucc_truck_unique,
)
from app.services.neosubzero_weather import (
    neosubzero_weather_context,
    neosubzero_weather_revision,
)
from app.services.neosubzero_preferences import (
    neosubzero_frost_risk_explanations_enabled,
    neosubzero_weather_animations_enabled,
    set_neosubzero_frost_risk_explanations_enabled,
    set_neosubzero_weather_animations_enabled,
)
from app.services.neosubzero_spray import (
    DEICER_REFRESH_KEY,
    NeoSubZeroSprayError,
    current_user_ucc_assignment,
    neosubzero_deice_log,
    set_departure_deice_reason,
    set_neosubzero_spray_gallons,
    set_neosubzero_ucc_truck,
)
from app.services.access_control import get_current_gateway
from app.services.live_collaboration import entity_version, version_conflict
from app.services.gateway_matrix import gateway_timezone
from app.services.permission_rules import permission_access, user_can
from app.services.operation_lifecycle import night_staffing_operation

LAST_PAGE_KEY = "neosubzero.last_page"
CRYOCHECK_MENU_ITEM = ("CryoCheck", None, "https://cryocheck.onrender.com")
NEOSUBZERO_PAGES = (
    ('Deice Dispatch', 'neosubzero.operations', 'neosubzero.outbound.view', 'neosubzero.outbound.edit'),
    (
        "Pretreat",
        "neosubzero.pretreat",
        "neosubzero.pretreat.view",
        "neosubzero.pretreat.edit",
    ),
    (
        "Outbound",
        "neosubzero.outbound",
        "neosubzero.outbound.view",
        "neosubzero.outbound.edit",
    ),
    (
        "DUCC",
        "neosubzero.ucc",
        "neosubzero.ucc.view",
        "neosubzero.ucc.edit",
    ),
    (
        "Deicer",
        "neosubzero.deicer_mobile",
        "neosubzero.deicer_mobile.view",
        "neosubzero.deicer_mobile.view",
    ),
    (
        "Deice Log",
        "neosubzero.deice_log",
        "neosubzero.deice_log.view",
        "neosubzero.deice_log.view",
    ),
    (
        "Deicer Management",
        "neosubzero.callouts",
        "neosubzero.callouts.view",
        "neosubzero.callouts.edit",
    ),
    (
        "Qualifications",
        "neosubzero.qualifications",
        "neosubzero.qualifications.view",
        "neosubzero.qualifications.edit",
    ),
    (
        "Truck Management",
        "neosubzero.truck_management",
        "neosubzero.truck_management.view",
        "neosubzero.truck_management.edit",
    ),
    (
        "Settings",
        "neosubzero.settings",
        "neosubzero.settings.view",
        "neosubzero.settings.edit",
    ),
)
NEOSUBZERO_NAV_SECTIONS = (
    (None, ("neosubzero.ucc", "neosubzero.operations",
            "neosubzero.deicer_mobile", "neosubzero.deice_log", "neosubzero.callouts",
            "neosubzero.truck_management", "neosubzero.settings")),
)


def neosubzero_navigation_sections():
    # Navigation visibility is separate from direct-route authorization.
    pages = {page[1]: page for page in NEOSUBZERO_PAGES}
    sections = []
    for heading, endpoints in NEOSUBZERO_NAV_SECTIONS:
        items = [(pages[endpoint][0], endpoint, None) for endpoint in endpoints
                 if _navigation_page_allowed(endpoint, pages[endpoint][2])]
        if items:
            if items[-1][1] == "neosubzero.settings":
                items.insert(-1, CRYOCHECK_MENU_ITEM)
            else:
                items.append(CRYOCHECK_MENU_ITEM)
            sections.append((heading, items))
    return sections


def _navigation_page_allowed(endpoint, permission):
    if endpoint == "neosubzero.operations":
        return user_can("neosubzero.pretreat.view") or can_view_outbound()
    return user_can(permission)


def can_view_outbound():
    return any(user_can(permission) for permission in (
        "neosubzero.outbound.view", "neosubzero.coordinator.view", "neosubzero.coordinator.edit",
    ))


@bp.context_processor
def navigation():
    return {
        "neosubzero_menu_sections": neosubzero_navigation_sections,
        "neosubzero_menu_items": lambda: [
            item
            for _heading, items in neosubzero_navigation_sections()
            for item in items
        ]
    }


@bp.route("")
@bp.route("/")
@gateway_node_required("subzero")
def index():
    items = [item for _heading, links in neosubzero_navigation_sections() for item in links]
    desktop = "neosubzero.operations" if any(item[1] == "neosubzero.operations" for item in items) else None
    if desktop is None:
        # Preserve the established desktop fallback when Deice Dispatch is unavailable.
        permitted = [page[1] for page in NEOSUBZERO_PAGES if _navigation_page_allowed(page[1], page[2])]
        if not permitted:
            flash("Access denied.", "error")
            return redirect(url_for("neomotherbrain.rfd_hub"))
        remembered = session.get(LAST_PAGE_KEY)
        desktop = remembered if remembered in permitted else permitted[0]
    return node_landing(desktop, splash="neonodes/mobile_splash.html", splash_items=items)


@bp.route("/pretreat")
@gateway_node_required("subzero")
def pretreat():
    access = permission_access("neosubzero.pretreat.view", "neosubzero.pretreat.edit")
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosubzero.index"))
    from app.neonodes.neosubzero.operations_routes import render_operations
    return render_operations("pretreat")


@bp.route("/pretreat/revision")
@gateway_node_required("subzero")
def pretreat_revision_endpoint():
    if not user_can("neosubzero.pretreat.view"):
        return jsonify({"ok": False, "error": "Access denied."}), 403
    gateway = get_current_gateway()
    operation = current_neosubzero_operation(gateway)
    revision = pretreat_revision(gateway, operation)
    return jsonify(
        {
            "ok": True,
            "revision": revision,
            "changed": revision != str(request.args.get("revision") or ""),
            "refresh": pretreat_refresh_status(gateway, operation),
        }
    )


@bp.route("/outbound")
@gateway_node_required("subzero")
def outbound():
    access = permission_access("neosubzero.outbound.view", "neosubzero.outbound.edit")
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosubzero.index"))
    from app.neonodes.neosubzero.operations_routes import render_operations
    return render_operations("outbound")


@bp.route("/outbound/revision")
@gateway_node_required("subzero")
def outbound_revision_endpoint():
    return _departure_revision_response(
        "neosubzero.outbound.view", OUTBOUND_REFRESH_KEY
    )


@bp.route("/coordinator")
@gateway_node_required("subzero")
def legacy_coordinator_redirect():
    from app.services.neosubzero_preferences import OPERATIONS_RAMPS

    ramp = request.args.get("ramp", "").strip().title()
    mission_id = request.args.get("mission", type=int)
    return redirect(url_for("neosubzero.operations", mode="outbound",
                            ramp=ramp if ramp in OPERATIONS_RAMPS else None,
                            mission=mission_id if mission_id and mission_id > 0 else None))


@bp.route("/coordinator/revision")
@gateway_node_required("subzero")
def coordinator_revision_endpoint():
    if not user_can("neosubzero.coordinator.view"):
        return jsonify(ok=False, error="Access denied."), 403
    # Old tabs reload when their drafts are safe. The bookmark then redirects.
    response = jsonify(ok=False, changed=True, revision="deice-dispatch", retired=True)
    response.headers["Cache-Control"] = "no-store"
    return response, 410


@bp.route("/ucc", methods=["GET", "POST"])
@gateway_node_required("subzero")
def ucc():
    access = permission_access("neosubzero.ucc.view", "neosubzero.ucc.edit")
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosubzero.index"))
    session[LAST_PAGE_KEY] = "neosubzero.ucc"
    gateway = get_current_gateway()
    operation = _ucc_staffing_operation(
        gateway, initialize=(access["can_edit"] and request.method == "GET"
                             and request.args.get("fragment") != "1" and request.args.get("tv") != "1"),
    )
    if request.method == "POST":
        if not access["can_edit"]:
            return "Access denied.", 403
        try:
            if operation is None:
                raise NeoSubZeroUccError("No current sort is available.")
            locked_operation = SortDateOperation.query.filter_by(
                id=operation.id,
                gateway_code=gateway.code,
            ).populate_existing().with_for_update().one_or_none()
            if locked_operation is None:
                raise NeoSubZeroUccError("The current sort changed. Reload UCC.")
            _validate_ucc_sort(locked_operation)
            ramp = str(request.form.get("ramp") or "").strip().title()
            if ramp not in UCC_STAFFING_SECTIONS:
                raise NeoSubZeroUccError("Choose a current UCC staffing section.")
            position = request.form.get("position_number", type=int)
            role = str(request.form.get("team_role") or "").strip().casefold()
            assignment = NeoSubZeroUccAssignment.query.filter_by(
                sort_date_operation_id=locked_operation.id,
                ramp=ramp,
                position_number=position,
                team_role=role,
            ).with_for_update().one_or_none()
            expected_version = str(
                request.form.get("expected_version") or ""
            ).strip()
            if (assignment and (not expected_version or version_conflict(assignment, expected_version))) or (assignment is None and expected_version):
                raise NeoSubZeroUccError(
                    "UCC staffing changed while you were editing. Review current values."
                )
            person_id = request.form.get("person_id", type=int)
            person = (
                StaffingPerson.query.filter_by(id=person_id, active=True).one_or_none()
                if person_id
                else None
            )
            if person_id and person is None:
                raise NeoSubZeroUccError("Choose an active employee.")
            source_assignment = (
                NeoSubZeroUccAssignment.query.filter(
                    NeoSubZeroUccAssignment.sort_date_operation_id
                    == locked_operation.id,
                    NeoSubZeroUccAssignment.person_id == person.id,
                    ucc_person_scope(ramp),
                    NeoSubZeroUccAssignment.id
                    != (getattr(assignment, "id", None) or -1),
                )
                .with_for_update()
                .one_or_none()
                if person is not None
                else None
            )
            submitted_source_id = request.form.get(
                "source_assignment_id", type=int
            )
            source_expected_version = str(
                request.form.get("source_expected_version") or ""
            ).strip()
            if source_assignment is not None and (
                submitted_source_id != source_assignment.id
                or not source_expected_version
                or version_conflict(source_assignment, source_expected_version)
            ):
                raise NeoSubZeroUccError(
                    "The employee's UCC assignment changed while you were moving them. "
                    "Review current values."
                )
            if source_assignment is None and submitted_source_id is not None:
                raise NeoSubZeroUccError(
                    "The employee's UCC assignment changed while you were moving them. "
                    "Review current values."
                )
            displaced = assignment.person_id if assignment else None
            result = move_neosubzero_ucc_assignment(
                locked_operation,
                ramp,
                position,
                role,
                person,
                resolution=request.form.get("move_resolution"),
                user_id=current_user.id,
                destination_assignment=assignment,
                source_assignment=source_assignment,
            )
            undo = None
            if result["changed"] and request.form.get("crew_planning") == "1":
                undo = staffing_undo(locked_operation, current_user.id, "person", [
                    (result["destination"], displaced), (result["source"], person_id),
                ])
            db.session.commit()
            if _ucc_json_request():
                return jsonify(ok=True, undo=undo, message="UCC staffing saved." if result["changed"] else "UCC staffing unchanged.")
            flash(
                "UCC STAFFING SAVED." if result["changed"] else "UCC STAFFING UNCHANGED.",
                "success" if result["changed"] else "info",
            )
        except (NeoSubZeroUccError, IntegrityError) as exc:
            db.session.rollback()
            if _ucc_json_request():
                return jsonify(ok=False, error=str(exc) if isinstance(exc, NeoSubZeroUccError) else "Unable to save UCC staffing. Review current values before retrying."), 409
            flash(
                str(exc)
                if isinstance(exc, NeoSubZeroUccError)
                else "Unable to save UCC staffing.",
                "error",
            )
        return redirect(url_for("neosubzero.ucc"))
    weather = neosubzero_weather_context(gateway, operation)
    live_fragment = request.args.get("fragment") == "1"
    grid_fragment = None
    if (live_fragment and operation and access["can_edit"]
            and request.args.get("crew_options") == "shared" and request.args.get("staffing_grids") == "1"):
        grid_fragment = _staffing_grid_renderer(gateway, operation)
    refresh_values = live_screen_refresh_values(gateway, (UCC_REFRESH_KEY, UCC_TV_REFRESH_KEY))
    html = render_template(
        "neonodes/neosubzero/ucc.html",
        gateway=gateway,
        can_edit=access["can_edit"],
        live_fragment=live_fragment,
        grid_fragment=grid_fragment,
        revision=neosubzero_ucc_revision(
            gateway,
            operation,
            weather_revision=weather["revision"],
        ),
        refresh_status=refresh_values[UCC_REFRESH_KEY].status(),
        tv_default_interval_ms=refresh_values[UCC_TV_REFRESH_KEY].effective_interval_ms,
        weather=weather,
        weather_animations_enabled=neosubzero_weather_animations_enabled(
            current_user
        ),
        frost_risk_explanations_enabled=(
            neosubzero_frost_risk_explanations_enabled(current_user)
        ),
        application_context=_application_context(operation),
        **neosubzero_ucc_context(gateway, operation),
    )
    from app.services.krfd_observations import note_subzero_render
    note_subzero_render(weather)
    return (html, {"Cache-Control": "no-store"}) if live_fragment else html


def _staffing_grid_renderer(gateway, operation):
    # Each match is against the freshly authorized, rendered grid in this response.
    # The page keeps its own pristine copies. The server stores no operational HTML.
    scope = f"{live_poll_scope(gateway)}:{operation.id}:".encode()
    supplied = request.headers.get("X-DUCC-Staffing-Grids", "")
    known = set(supplied.split(",")) if len(supplied) <= 512 else set()

    def render(grid):
        digest = hashlib.sha256(scope + grid.encode()).hexdigest()
        marker = Markup('<template data-ucc-grid="{}"></template>').format(digest)
        return marker if digest in known else marker + grid

    return render


def _ucc_json_request():
    return request.headers.get("X-UCC-Request") == "1"


def _validate_ucc_sort(operation):
    submitted = request.form.get("operation_id")
    if operation.archived_at_utc or (submitted is not None and str(operation.id) != submitted):
        raise NeoSubZeroUccError("The current sort changed. Your draft was not applied; reload current UCC.")


@bp.route("/ucc/<any(unit,queue,undo):planning_action>", methods=["POST"])
@gateway_node_required("subzero")
def ucc_planning_mutate(planning_action):
    if not user_can("neosubzero.ucc.edit"):
        return jsonify(ok=False, error="Access denied."), 403
    gateway = get_current_gateway()
    operation = _ucc_staffing_operation(gateway) if planning_action != "queue" else current_neosubzero_operation(gateway)
    try:
        if operation is None:
            raise NeoSubZeroUccError("No current sort is available.")
        operation = SortDateOperation.query.filter_by(id=operation.id, gateway_code=gateway.code).populate_existing().with_for_update().one()
        _validate_ucc_sort(operation)
        if not request.form.get("operation_id"):
            raise NeoSubZeroUccError("Reload current UCC before making this change.")
        inverse_version = None
        if planning_action == "undo":
            undo_staffing(operation, current_user.id, request.form.get("undo", ""))
            message = "Assignment restored."
        elif planning_action == "unit":
            if request.form.get("resolution") not in {"move", "swap"}:
                raise NeoSubZeroUccError("Choose MOVE TO EMPTY or SWAP UNITS.")
            source_ramp, source_position = request.form.get("ramp"), request.form.get("position_number")
            if request.form.get("source_slot"):
                source_ramp, separator, source_position = request.form["source_slot"].partition("|")
                if not separator:
                    raise NeoSubZeroUccError("Choose a valid source unit.")
            inverse_version = move_ucc_unit(
                operation, source_ramp, source_position,
                request.form.get("destination_ramp"), request.form.get("destination_position"),
                expected_version=request.form.get("expected_version"),
                swap=request.form.get("resolution") == "swap", user_id=current_user.id,
            )
            message = "UCC unit moved. Existing spray records are unchanged."
        else:
            reorder_ucc_queue(
                gateway, operation, request.form.get("ramp"),
                request.form.get("mission_id", type=int), request.form.get("direction"),
                expected_version=request.form.get("expected_version"), user_id=current_user.id,
            )
            message = "Departure queue corrected."
        db.session.commit()
        if _ucc_json_request():
            return jsonify(ok=True, message=message, inverse_version=inverse_version)
        flash(message, "success")
    except (NeoSubZeroUccError, NeoSubZeroSprayError, IntegrityError) as exc:
        db.session.rollback()
        message = str(exc) if isinstance(exc, (NeoSubZeroUccError, NeoSubZeroSprayError)) else "UCC changed concurrently. Review current values before retrying."
        if _ucc_json_request():
            return jsonify(ok=False, error=message), 409
        flash(message, "error")
    return redirect(url_for("neosubzero.ucc"))


@bp.route("/ucc/revision")
@gateway_node_required("subzero")
def ucc_revision_endpoint():
    if not permission_access("neosubzero.ucc.view", "neosubzero.ucc.edit")["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403
    gateway = get_current_gateway()
    operation = _ucc_staffing_operation(gateway)
    revision = neosubzero_ucc_revision(
        gateway,
        operation,
        weather_revision=neosubzero_weather_revision(gateway=gateway),
    )
    response = jsonify(
        {
            "ok": True,
            "revision": revision,
            "changed": revision != str(request.args.get("revision") or ""),
            "refresh": (
                live_screen_refresh_status(gateway, UCC_TV_REFRESH_KEY)
                if request.args.get("view") == "tv"
                else _deice_staffing_refresh(gateway, operation, weather_only=True)
            ),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/ucc/weather-preference", methods=["POST"])
@gateway_node_required("subzero")
def ucc_weather_preference():
    if not user_can("neosubzero.ucc.view"):
        return jsonify({"ok": False, "error": "Access denied."}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"enabled"}:
        return jsonify({"ok": False, "error": "Invalid weather preference."}), 400
    try:
        preference = set_neosubzero_weather_animations_enabled(
            current_user,
            payload.get("enabled"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        error = (
            str(exc)
            if isinstance(exc, ValueError)
            else "Unable to save weather preference."
        )
        return jsonify({"ok": False, "error": error}), 400
    return jsonify(
        {
            "ok": True,
            "enabled": bool(preference.weather_animations_enabled),
        }
    )


@bp.route("/ucc/frost-explanation-preference", methods=["POST"])
@gateway_node_required("subzero")
def ucc_frost_explanation_preference():
    if not user_can("neosubzero.ucc.view"):
        return jsonify({"ok": False, "error": "Access denied."}), 403
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {"enabled"}:
        return jsonify({"ok": False, "error": "Invalid frost explanation preference."}), 400
    try:
        preference = set_neosubzero_frost_risk_explanations_enabled(
            current_user,
            payload.get("enabled"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        error = (
            str(exc)
            if isinstance(exc, ValueError)
            else "Unable to save frost explanation preference."
        )
        return jsonify({"ok": False, "error": error}), 400
    return jsonify(
        {
            "ok": True,
            "enabled": bool(preference.frost_risk_explanations_enabled),
        }
    )


@bp.route("/truck", methods=["POST"])
@gateway_node_required("subzero")
def truck_mutate():
    gateway = get_current_gateway()
    board = str(request.form.get("board") or "").strip().casefold()
    operation = _ucc_staffing_operation(gateway) if board == "ucc" else current_neosubzero_operation(gateway)
    if board == 'deicer':
        return 'Drivers may enter only their documented pass gallons.', 403
    ramp = str(request.form.get("ramp") or "").strip().title()
    if ramp == EARLY_OUT and board != "ucc":
        return "Early Out is managed in DUCC.", 403
    position = request.form.get("position_number", type=int)
    try:
        if operation is None:
            raise NeoSubZeroSprayError("No current sort is available.")
        locked_operation = SortDateOperation.query.filter_by(
            id=operation.id,
            gateway_code=gateway.code,
        ).populate_existing().with_for_update().one_or_none()
        if locked_operation is None:
            raise NeoSubZeroSprayError("The current sort changed. Reload NeoSub-Zero.")
        if request.form.get('operation_id',type=int)!=locked_operation.id:
            raise NeoSubZeroSprayError('The current sort changed. Reload current truck assignments.')
        if board == "ucc":
            try:
                _validate_ucc_sort(locked_operation)
            except NeoSubZeroUccError as exc:
                raise NeoSubZeroSprayError(str(exc)) from exc
        if not _can_edit_position(
            board, locked_operation, ramp, position, allow_ucc=True
        ):
            return "Access denied.", 403
        truck = NeoSubZeroUccTruckAssignment.query.filter_by(
            sort_date_operation_id=locked_operation.id,
            ramp=ramp,
            position_number=position,
        ).populate_existing().with_for_update().one_or_none()
        expected_version = str(request.form.get("expected_version") or "").strip()
        if (truck and (not expected_version or version_conflict(truck, expected_version))) or (truck is None and expected_version):
            raise NeoSubZeroSprayError(
                "Truck assignment changed while you were editing. Review current values."
            )
        if board == "ucc":
            try:
                validate_ucc_truck_unique(locked_operation, request.form.get("truck_number"), truck)
            except NeoSubZeroUccError as exc:
                raise NeoSubZeroSprayError(str(exc)) from exc
        from app.services.neosubzero_evidence import evidence_values, audit_change
        previous_number = truck.truck_number if truck else None
        before_truck = evidence_values(truck)
        truck = set_neosubzero_ucc_truck(
            locked_operation,
            ramp,
            position,
            request.form.get("truck_number"),
            user_id=current_user.id,
            assignment=truck,
        )
        db.session.flush()
        after_truck = evidence_values(truck)
        if before_truck != after_truck:
            audit_change(locked_operation, 'ucc_truck', actor_id=current_user.id, before=before_truck, after=after_truck)
        undo = None
        if board == "ucc" and before_truck != after_truck and request.form.get("crew_planning") == "1":
            undo = staffing_undo(locked_operation, current_user.id, "truck", [(truck, previous_number)])
        db.session.commit()
        if board == "ucc" and _ucc_json_request():
            return jsonify(ok=True, undo=undo, message="UCC truck saved.")
        flash("UCC TRUCK SAVED.", "success")
    except (NeoSubZeroSprayError, IntegrityError) as exc:
        db.session.rollback()
        if board == "ucc" and _ucc_json_request():
            return jsonify(ok=False, error=str(exc) if isinstance(exc, NeoSubZeroSprayError) else "Unable to save truck. Review current values."), 409
        flash(
            str(exc) if isinstance(exc, NeoSubZeroSprayError) else "Unable to save truck.",
            "error",
        )
    return redirect(_subzero_return_url(board, request.form))


@bp.route("/spray-gallons", methods=["POST"])
@gateway_node_required("subzero")
def spray_gallons_mutate():
    from app.neonodes.neosubzero.release2_routes import locked_operation
    from app.services.neosubzero_evidence import normalized_tail,NeoSubZeroEvidenceError,departure_event_for_tail
    from app.services.neosubzero_spray import driver_owns_participation
    board=str(request.form.get('board') or '').strip().casefold()
    try:
        gateway=get_current_gateway();operation=locked_operation(gateway)
        record_id=request.form.get('record_id',type=int)
        record=NeoSubZeroSprayRecord.query.filter_by(id=record_id,sort_date_operation_id=operation.id).with_for_update().one_or_none() if record_id else None
        if record is None:
            from app.neonodes.neosubzero.release2_routes import locked_mission
            mission=locked_mission(operation);parent=departure_event_for_tail(operation,mission,lock=True)
            record=NeoSubZeroSprayRecord.query.filter_by(departure_deice_event_id=getattr(parent,'id',None),
                pass_number=request.form.get('pass_number',type=int),position_number=request.form.get('position_number',type=int)).with_for_update().one_or_none() if parent else None
        if record is None: raise NeoSubZeroEvidenceError('Select an official recorded pass participant before entering gallons.')
        parent=record.pretreat_state or record.departure_deice_event
        mission=db.session.get(SortDateMission,record.sort_date_mission_id)
        physical_tail=normalized_tail(record.tail_number_snapshot or getattr(parent,'tail_number',None))
        if not physical_tail or normalized_tail(request.form.get('physical_tail'))!=physical_tail:
            raise NeoSubZeroEvidenceError('Physical-tail identity changed. Reload this participation record.')
        if board=='deicer':
            if not user_can('neosubzero.deicer_mobile.edit') or not driver_owns_participation(current_user,record): return 'Access denied.',403
        elif board not in {'outbound','coordinator','pretreat'} or not user_can('neosubzero.'+board+'.edit') or (board=='pretreat' and not record.pretreat_state_id): return 'Access denied.',403
        if not request.form.get('expected_version') or version_conflict(record,request.form.get('expected_version')):
            raise NeoSubZeroEvidenceError('Gallons or participation changed. Your draft is kept; reload current values.')
        set_neosubzero_spray_gallons(operation,mission,parent,record.pass_number,record.position_number,request.form.get('gallons'),
            record=record,user_id=current_user.id,correction_reason=request.form.get('correction_reason'))
        db.session.commit()
        if request.headers.get('X-Requested-With')=='XMLHttpRequest':
            return jsonify(ok=True,message='SPRAY GALLONS SAVED.')
        flash('SPRAY GALLONS SAVED.','success')
    except (ValueError,IntegrityError) as exc:
        db.session.rollback()
        message=str(exc) if isinstance(exc,ValueError) else 'Gallons conflicted. Reload current values.'
        if request.endpoint == 'neosubzero.operations_mutate' or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify(ok=False, error=message, field=getattr(exc, "field", None)), 409
        flash(message,'error')
    if request.form.get('return_to')=='log': return redirect(url_for('neosubzero.deice_log'))
    return redirect(_subzero_return_url(board,request.form))


@bp.route("/application-context", methods=["POST"])
@gateway_node_required("subzero")
def application_context_mutate():
    from app.neonodes.neosubzero.release2_routes import locked_operation
    from app.services.neosubzero_evidence import save_application_context
    board=str(request.form.get('board') or '').strip().casefold()
    if board not in {'outbound','coordinator'} or not user_can('neosubzero.'+board+'.edit'): return 'Access denied.',403
    try:
        operation=locked_operation(get_current_gateway())
        save_application_context(operation,request.form,actor_id=current_user.id)
        db.session.commit();flash('APPLICATION CONTEXT SAVED.','success')
    except (ValueError,IntegrityError) as exc:
        db.session.rollback();flash(str(exc) if isinstance(exc,ValueError) else 'Application Context conflicted. Your draft is kept.','error')
    return redirect(_subzero_return_url(board,request.form))


@bp.route("/spray-reason", methods=["POST"])
@gateway_node_required("subzero")
def spray_reason_mutate():
    board = str(request.form.get("board") or "").strip().casefold()
    permission = {
        "outbound": "neosubzero.outbound.edit",
        "coordinator": "neosubzero.coordinator.edit",
    }.get(board)
    if permission is None or not user_can(permission):
        return "Access denied.", 403
    gateway = get_current_gateway()
    operation = current_neosubzero_operation(gateway)
    mission_id = request.form.get("mission_id", type=int)
    try:
        if operation is None:
            raise NeoSubZeroSprayError("No current sort is available.")
        from app.neonodes.neosubzero.release2_routes import locked_operation, locked_mission
        from app.services.neosubzero_evidence import departure_event_for_tail, audit_change, evidence_values
        operation = locked_operation(gateway)
        mission = locked_mission(operation)
        event = departure_event_for_tail(operation, mission, lock=True)
        if mission is None or event is None:
            raise NeoSubZeroSprayError("Choose a current departure-deice event.")
        expected_version = str(request.form.get("expected_version") or "").strip()
        if not expected_version or version_conflict(event, expected_version):
            raise NeoSubZeroSprayError(
                "Departure deice changed while you were editing. Review current values."
            )
        before = evidence_values(event)
        reason = request.form.get('correction_reason')
        set_departure_deice_reason(event, request.form.get("reason_for_application"), correction_reason=reason)
        after = evidence_values(event)
        if before != after:
            audit_change(operation, 'application_reason', actor_id=current_user.id, mission=mission,
                         event=event, reason=reason, before=before, after=after)
        db.session.commit()
        flash("REASON FOR APPLICATION SAVED.", "success")
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else 'Application reason conflicted. Reload current values.', "error")
    return redirect(_subzero_return_url(board, request.form))


@bp.route("/deicer-mobile")
@gateway_node_required("subzero")
def deicer_mobile():
    if not user_can("neosubzero.deicer_mobile.view"):
        return "Access denied.", 403
    session[LAST_PAGE_KEY] = "neosubzero.deicer_mobile"
    gateway = get_current_gateway()
    operation = current_neosubzero_operation(gateway)
    assignment = current_user_ucc_assignment(operation, current_user)
    from app.services.neosubzero_spray import driver_owns_participation, user_staffing_person
    person=user_staffing_person(current_user)
    own_records=[record for record in NeoSubZeroSprayRecord.query.filter_by(sort_date_operation_id=operation.id,
                 driver_person_id=person.id).order_by(NeoSubZeroSprayRecord.ended_at_utc.desc(),NeoSubZeroSprayRecord.id.desc()).all()
                 if driver_owns_participation(current_user,record)] if operation and person else []
    if operation is not None and assignment is None and not own_records:
        return "A current UCC assignment or documented Driver participation is required.", 403
    from app.services.neosubzero_operations import operations_context
    context = operations_context(gateway, operation, 'outbound')
    rows = [
        row for row in context["rows"]
        if assignment is not None and row.get("ramp") == assignment.ramp
    ]
    selected_id = request.args.get("mission", type=int)
    if selected_id not in {row["mission_id"] for row in rows}:
        selected_id = rows[0]["mission_id"] if rows else None
    return render_template(
        "neonodes/neosubzero/deicer_mobile.html",
        gateway=gateway,
        operation=operation,
        assignment=assignment,
        assigned_truck=NeoSubZeroUccTruckAssignment.query.filter_by(sort_date_operation_id=operation.id,
            ramp=assignment.ramp,position_number=assignment.position_number).one_or_none() if operation and assignment else None,
        can_edit=user_can("neosubzero.deicer_mobile.edit"),
        own_records=own_records,
        entity_version=entity_version,
        rows=rows,
        selected_mission_id=selected_id,
        revision=departure_deice_revision(gateway, operation),
        refresh_status=subzero_refresh_status(gateway, operation, DEICER_REFRESH_KEY),
    )


@bp.route("/deicer-mobile/revision")
@gateway_node_required("subzero")
def deicer_mobile_revision_endpoint():
    operation = current_neosubzero_operation(get_current_gateway())
    from app.services.neosubzero_spray import driver_owns_participation
    own=operation and any(driver_owns_participation(current_user,r) for r in NeoSubZeroSprayRecord.query.filter_by(sort_date_operation_id=operation.id).all())
    if operation is not None and current_user_ucc_assignment(operation, current_user) is None and not own:
        return jsonify({"ok": False, "error": "A current UCC assignment is required."}), 403
    return _departure_revision_response(
        "neosubzero.deicer_mobile.view", DEICER_REFRESH_KEY
    )


@bp.route("/deice-log")
@gateway_node_required("subzero")
def deice_log():
    if not user_can("neosubzero.deice_log.view"):
        return "Access denied.", 403
    session[LAST_PAGE_KEY] = "neosubzero.deice_log"
    gateway = get_current_gateway()
    current_operation = current_neosubzero_operation(gateway)
    from app.models import SortDateOperation
    from app.services.neosubzero_reporting import actual_passes, report_text,gateway_operations,report_version
    operations=gateway_operations(gateway).order_by(SortDateOperation.sort_date.desc(),SortDateOperation.id.desc()).all()
    selected=request.args.get('operation_id',type=int)
    operation=next((op for op in operations if op.id==selected),None) if selected else current_operation
    if selected and operation is None: return 'Sort not found for this gateway.',404
    activity=request.args.get('activity','all').lower()
    if activity not in ('all','pretreat','departure'): return 'Invalid activity filter.',400
    tail=request.args.get('tail','').strip()[:32]
    passes=actual_passes(operation,activity=activity,tail=tail)
    can_correct=bool(operation and current_operation and operation.id==current_operation.id and
        (user_can('neosubzero.coordinator.edit') or user_can('neosubzero.outbound.edit')))
    can_correct_pretreat = bool(operation and current_operation and operation.id == current_operation.id and
                               (can_correct or user_can('neosubzero.pretreat.edit')))
    from app.services.neosubzero_staffing import pretreat_crew_choices
    from app.services.neosubzero_trucks import registered_trucks
    from app.services.neosubzero_evidence import evidence_values
    from app.models import NeoSubZeroAuditEntry
    return render_template(
        "neonodes/neosubzero/deice_log.html",
        gateway=gateway,
        operation=operation,
        operations=operations,activity=activity,tail_filter=tail,passes=passes,report_text=report_text(passes),
        report_revision=report_version(operation,passes),
        refresh_status=subzero_refresh_status(gateway,operation,DEICER_REFRESH_KEY),
        archive_status=_subzero_archive_status(operation) if user_can('neosubzero.settings.edit') else None,
        groups=[group for group in neosubzero_deice_log(operation) if activity in ('all',group['kind']) and (not tail or tail.casefold() in group['tail'].casefold())],
        entity_version=entity_version,
        can_correct=can_correct,
        can_correct_pretreat=can_correct_pretreat,
        pretreat_crew=pretreat_crew_choices(operation) if can_correct_pretreat else (),
        pretreat_trucks=registered_trucks(gateway) if can_correct_pretreat else (),
        staffing_pool=current_subzero_staffing_pool(operation) if operation else (),
        audits=NeoSubZeroAuditEntry.query.filter_by(sort_date_operation_id=operation.id).order_by(NeoSubZeroAuditEntry.recorded_at_utc.desc()).all() if operation else (),
    )


def _subzero_archive_status(operation):
    from app.services.neosubzero_archive import status
    return status(operation)


@bp.route('/deice-log/revision')
@gateway_node_required('subzero')
def deice_log_revision():
    if not user_can('neosubzero.deice_log.view'): return 'Access denied.',403
    from app.services.neosubzero_reporting import actual_passes,gateway_operations,report_version
    gateway=get_current_gateway()
    selected=request.args.get('operation_id',type=int)
    operation=gateway_operations(gateway).filter_by(id=selected).one_or_none() if selected else current_neosubzero_operation(gateway)
    if selected and operation is None: return 'Sort not found.',404
    revision=report_version(operation,actual_passes(operation,activity=request.args.get('activity','all'),tail=request.args.get('tail','')[:32]))
    return jsonify(ok=True,revision=revision,changed=revision!=request.args.get('revision'),
        refresh=subzero_refresh_status(gateway,operation,DEICER_REFRESH_KEY))


@bp.after_request
def schedule_subzero_archive(response):
    from flask import current_app
    if not current_app.config["SUBZERO_ARCHIVE_ENABLED"]:
        return response
    if response.status_code < 400 and current_user.is_authenticated:
        try:
            gateway=get_current_gateway()
            if gateway:
                from app.services.neoscorpion_spear_decisions import schedule_delivery
                schedule_delivery(current_app._get_current_object(),gateway.id)
        except Exception:
            current_app.logger.warning('SubZero archive scheduling deferred; operational response preserved.',exc_info=True)
    return response


def _ucc_staffing_operation(gateway, *, initialize=False):
    current = current_neosubzero_operation(gateway)
    if current and not current.archived_at_utc:
        return current
    return night_staffing_operation(gateway, initialize=initialize)


def _deice_planning_operation(gateway, *, initialize=False):
    from app.models import StaffingAttendanceSummary

    current = current_neosubzero_operation(gateway)
    if current and current.sort_name == "night" and not current.archived_at_utc:
        if not StaffingAttendanceSummary.query.filter_by(sort_date_operation_id=current.id).first():
            return current
        return None
    return night_staffing_operation(gateway, initialize=initialize)


def _deice_staffing_refresh(gateway, operation, *, weather_only=False):
    if weather_only:
        # DUCC weather/research scores refresh independently of flight records.
        # The existing screen-level OFF setting and cadence remain authoritative.
        return live_screen_refresh_status(gateway, UCC_REFRESH_KEY)
    status = subzero_refresh_status(gateway, operation, UCC_REFRESH_KEY)
    if operation and status.get("reason") in {"before_ops_window", "outside_ops_window", "no_current_sort"}:
        status.update(auto_refresh_enabled=True, reason="staffing_planning",
                      message="Live staffing updates on", live_status_label="Live staffing updates on")
    return status


@bp.route("/callouts", methods=["GET", "POST"])
@bp.route("/deicer-management", methods=["GET", "POST"])
@gateway_node_required("subzero")
def callouts():
    from app.services import neostaffing as staffing
    from app.services.neostaffing_attendance_authority import attendance_authority
    from app.services.neosubzero_staffing import permanent_deice_work_area_ids
    from app.services.operator_errors import safe_mutation_error

    tab = request.args.get("tab", "callouts" if request.path.endswith("/callouts") else "permanent")
    if tab not in {"permanent", "callouts", "eligibility"}:
        return "Unknown Deicer Management tab.", 404
    access = permission_access("neosubzero.callouts.view", "neosubzero.callouts.edit")
    eligibility = permission_access("neosubzero.qualifications.view", "neosubzero.qualifications.edit")
    if not (eligibility if tab == "eligibility" else access)["can_view"]:
        return "Access denied.", 403
    if tab == "eligibility" and request.method == "POST":
        return _save_deice_qualification(eligibility)

    gateway = get_current_gateway()
    live = request.args.get("state") == "1"
    operation = None if tab == "eligibility" else _deice_planning_operation(
        gateway, initialize=access["can_edit"] and request.method == "GET" and not live,
    )
    session[LAST_PAGE_KEY] = "neosubzero.callouts"
    attendance_areas = (attendance_authority(current_user).work_area_ids & permanent_deice_work_area_ids()
                        if tab == "permanent" and access["can_edit"] else frozenset())
    if request.method == "POST":
        if not access["can_edit"] or (tab == "permanent" and not attendance_areas):
            return "Access denied.", 403
        person_id = request.form.get("person_id", type=int)
        feedback_key = f"subzero-callout-{person_id}" if person_id else "subzero-callout"
        try:
            if operation is None:
                raise NeoSubZeroStaffingError("No current Night sort is available.")
            if tab == "permanent":
                result = staffing.save_attendance(
                    request.form, current_user, form_submission=True, return_rows=True, deice_operation=operation,
                )
                db.session.commit()
                return jsonify(ok=True, **result)

            if request.form.get("operation_id", type=int) != operation.id:
                raise NeoSubZeroStaffingError("The selected Night Sort changed. Reload Deicer Management.")
            operation = SortDateOperation.query.filter_by(id=operation.id).populate_existing().with_for_update().one()
            _validate_ucc_sort(operation)
            action = request.form.get("action")
            if action not in {"add", "remove"}:
                raise NeoSubZeroStaffingError("Choose a valid callout action.")
            if action == "add":
                # A stale selection may no longer have a row to carry feedback.
                feedback_key = "subzero-callout"
            person = StaffingPerson.query.filter_by(id=person_id).with_for_update().one_or_none()
            assignment = NeoSubZeroCalloutAssignment.query.filter_by(
                sort_date_operation_id=operation.id, person_id=getattr(person, "id", None),
            ).with_for_update().one_or_none()
            expected = request.form.get("expected_version") or ""
            if expected != entity_version(assignment):
                raise NeoSubZeroStaffingError("Callout membership changed. Review current values.")
            set_neosubzero_callout_membership(
                operation, person, action == "add", user_id=current_user.id, assignment=assignment,
            )
            db.session.commit()
            if action == "add":
                flash_form_feedback(f"subzero-callout-{person_id}", "CALLOUT ADDED.")
            else:
                flash_form_feedback("subzero-callout", "CALLOUT REMOVED.")
        except (ValueError, IntegrityError) as exc:
            db.session.rollback()
            error = safe_mutation_error(exc, "save Deice staffing")
            if tab == "permanent":
                return jsonify(ok=False, error=error, row=getattr(exc, "row", None)), 409
            flash_form_feedback(feedback_key, error, "error")
        return redirect(url_for("neosubzero.callouts", tab=tab, search=request.args.get("search") or None))

    search = str(request.args.get("search") or "").strip()
    context = neosubzero_callout_context(operation) if tab != "eligibility" else {"operation": operation}
    originals = staffing.deice_attendance_originals(operation, context.get("permanent", ()))
    refresh = _deice_staffing_refresh(gateway, operation) if tab != "eligibility" else {}
    values = dict(
        gateway=gateway, tab=tab, access=access, eligibility=eligibility, search=search,
        can_edit=(eligibility if tab == "eligibility" else access)["can_edit"],
        **(qualification_page(search, trained=request.args.get("trained"), area=request.args.get("area", type=int),
                              page=request.args.get("page", 1, type=int)) if tab == "eligibility" else {}),
        originals=originals, attendance_areas=attendance_areas,
        status_choices=staffing.attendance_status_choices(), refresh=refresh, **context,
    )
    if live:
        revision = None
        panel = None
        if tab == "callouts":
            from hashlib import sha256
            from json import dumps

            roster = [
                (row["person"].id, row["person"].full_name, row["person"].employee_id,
                 row["attendance_status"], row["attendance_source"], row["work_area_path"], row["qualified"], row["version"])
                for row in (*context["callouts"], *context["candidates"])
            ]
            revision = sha256(dumps([len(context["callouts"]), access["can_edit"], roster]).encode()).hexdigest()
            if revision != request.args.get("revision"):
                panel = render_template("neonodes/neosubzero/_deicer_management_panel.html", **values)
        return jsonify(
            operation_id=operation.id if operation else None, refresh=refresh, revision=revision,
            rows=list(originals.values()), html=panel,
        ), {"Cache-Control": "no-store"}
    return render_template("neonodes/neosubzero/callouts.html", **values)


@bp.route("/qualifications", methods=["GET", "POST"])
@gateway_node_required("subzero")
def qualifications():
    access = permission_access("neosubzero.qualifications.view", "neosubzero.qualifications.edit")
    if not access["can_view"]:
        return "Access denied.", 403
    if request.method == "POST":
        return _save_deice_qualification(access)
    return redirect(url_for("neosubzero.callouts", tab="eligibility", search=request.args.get("search", "")))


def _save_deice_qualification(access):
    from app.services.neosubzero_staffing import save_employee_deice_training
    from app.services.operator_errors import safe_mutation_error

    if not access["can_edit"]:
        return "Access denied.", 403
    search = str(request.form.get("search") or "").strip()
    person_id = request.form.get("person_id", type=int)
    feedback_key = f"subzero-qualification-{person_id}" if person_id else "subzero-qualification"
    try:
        person = db.session.get(StaffingPerson, request.form.get("person_id", type=int)) if request.form.get("person_id", type=int) else None
        action = request.form.get("action")
        if action not in {"qualify", "unqualify"}:
            raise NeoSubZeroStaffingError("Choose a valid qualification action.")
        qualified = action == "qualify"
        save_employee_deice_training(
            person, "yes" if qualified else "no", actor_id=current_user.id,
            expected_version=request.form.get("expected_version") or "",
        )
        db.session.commit()
        flash_form_feedback(feedback_key, "DEICE QUALIFICATION GRANTED." if qualified else "DEICE QUALIFICATION REMOVED.")
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        flash_form_feedback(feedback_key, safe_mutation_error(exc, "save Deice qualification"), "error")
    return redirect(url_for("neosubzero.callouts", tab="eligibility", search=search,
                            area=request.form.get("area", type=int), trained=request.form.get("trained") or None,
                            page=request.form.get("page", type=int)))


@bp.route("/departure-deice/mutate", methods=["POST"])
@gateway_node_required("subzero")
def departure_deice_mutate():
    acknowledged_version = None
    entered_radio_pending = False
    action = str(request.form.get('action') or '').strip().lower()
    if (action in {'reset', 'undo_clear', 'radio_complete', 'add_deice'} or request.form.get('confirm_pad')) and not user_can('neosubzero.coordinator.edit'):
        return 'Access denied.', 403
    board = str(request.form.get("board") or "").strip().lower()
    permission = {
        "outbound": "neosubzero.outbound.edit",
        "coordinator": "neosubzero.coordinator.edit",
    }.get(board)
    if permission is None or not user_can(permission):
        return "Access denied.", 403
    gateway = get_current_gateway()
    operation = current_neosubzero_operation(gateway)
    mission = (
        SortDateMission.query.filter_by(
            id=request.form.get("mission_id", type=int),
            sort_date_operation_id=getattr(operation, "id", None),
            mission_type="departure",
        ).one_or_none()
        if operation
        else None
    )
    try:
        from app.neonodes.neosubzero.release2_routes import locked_operation, locked_mission, require_version
        from app.services.neosubzero_evidence import departure_event_for_tail, NeoSubZeroEvidenceError
        operation = locked_operation(gateway)
        mission = locked_mission(operation)
        event = departure_event_for_tail(operation, mission, lock=True)
        submitted_id = request.form.get('event_id', type=int)
        if (action == 'reset' and submitted_id is None) or submitted_id not in (None, getattr(event, 'id', None)):
            raise NeoSubZeroEvidenceError('The treatment event changed. Reload this physical tail.')
        require_version(event, request.form.get('expected_version'), 'Departure deice')
        from app.services.neosubzero_radio import radio_pending
        was_radio_pending = radio_pending(event)
        changed_event = mutate_departure_deice(
            operation,
            mission,
            request.form.get("action"),
            request.form,
            event=event,
            actor_id=current_user.id,
        )
        db.session.flush()
        from app.services.live_collaboration import entity_version
        acknowledged_version = entity_version(changed_event)
        acknowledged_event_id = changed_event.id
        entered_radio_pending = action == 'clear' and not was_radio_pending and radio_pending(changed_event)
        db.session.commit()
    except (ValueError, IntegrityError) as exc:
        acknowledged_version = None
        db.session.rollback()
        if request.endpoint == "neosubzero.operations_mutate":
            if getattr(exc, 'confirm_pad', None) and user_can('neosubzero.coordinator.edit'):
                return jsonify(ok=False, error=str(exc), confirm_pad=exc.confirm_pad), 409
            return jsonify(ok=False, error=str(exc) if isinstance(exc, ValueError) else "Unable to save departure deice.",
                           field=getattr(exc, "field", None)), 409
        flash(
            str(exc)
            if isinstance(exc, ValueError)
            else "Unable to save departure deice.",
            "error",
        )
    response = redirect(url_for("neosubzero.operations", mode="outbound",
                                mission=mission.id if mission else None,
                                ramp=request.form.get("ramp") or None))
    if acknowledged_version is not None:
        response.headers['X-NeoSubZero-Event-Version'] = acknowledged_version
        response.headers['X-NeoSubZero-Event-ID'] = str(acknowledged_event_id)
        if entered_radio_pending:
            response.headers['X-NeoSubZero-Radio-Pending'] = '1'
    return response


@bp.route("/pretreat/mutate", methods=["POST"])
@gateway_node_required("subzero")
def pretreat_mutate():
    if not user_can("neosubzero.pretreat.edit"):
        return "Access denied.", 403
    gateway = get_current_gateway()
    operation = current_neosubzero_operation(gateway)
    if operation is None:
        flash("No current sort.", "error")
        return redirect(url_for("neosubzero.pretreat"))
    mission = SortDateMission.query.filter_by(
        id=request.form.get("mission_id", type=int),
        sort_date_operation_id=operation.id,
        mission_type="departure",
    ).one_or_none()
    tail = str(getattr(mission, "assigned_tail_number", "") or "").strip().upper()
    from app.services.neosubzero_participation import PretreatCorrectionRequired
    try:
        from app.neonodes.neosubzero.release2_routes import locked_operation, locked_mission, require_version
        operation = locked_operation(gateway)
        mission = locked_mission(operation)
        tail = str(mission.assigned_tail_number or '').strip().upper()
        state = NeoSubZeroPretreatState.query.filter_by(
            sort_date_operation_id=operation.id,
            tail_number=tail,
        ).with_for_update().one_or_none()
        require_version(state, request.form.get('expected_version'), 'Pretreat')
        values = request.form.to_dict()
        action = values.get('action')
        status = str(mission.departure_status or '').strip().lower()
        if status == 'cancelled' or (status == 'departed' and (not has_departed_pretreat(mission, state) or
                                action not in {'save_participant', 'save_notes', 'save_treatment'})):
            raise NeoSubZeroPretreatError('This departure is no longer open for Pretreat.')
        state = mutate_pretreat(
            operation,
            mission,
            action,
            values,
            state=state,
            actor_id=current_user.id,
        )
        participant = None
        if action == 'save_participant':
            state, participant = state
        db.session.flush()
        result = dict(ok=True, message="PRETREAT SAVED.", version=entity_version(state))
        if participant is not None:
            result.update(record_id=participant.id, record_version=entity_version(participant))
        db.session.commit()
        if request.endpoint == "neosubzero.operations_mutate":
            return jsonify(result)
    except PretreatCorrectionRequired as exc:
        db.session.rollback()
        if request.endpoint == 'neosubzero.operations_mutate':
            return jsonify(ok=False, error=str(exc), correction_required=True), 409
        flash(str(exc), 'error')
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        message = (
            str(exc)
            if isinstance(exc, ValueError)
            else "Unable to save Pretreat."
        )
        if request.endpoint == "neosubzero.operations_mutate":
            return jsonify(ok=False, error=message, field=getattr(exc, "field", None)), 409
        flash(message, "error")
    return redirect(
        url_for("neosubzero.pretreat", mission=mission.id if mission else None)
    )


@bp.route("/settings", methods=["GET", "POST"])
@gateway_node_required("subzero")
def settings():
    access = permission_access("neosubzero.settings.view", "neosubzero.settings.edit")
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosubzero.index"))
    gateway = get_current_gateway()
    session[LAST_PAGE_KEY] = "neosubzero.settings"
    if request.method == "POST":
        if not access["can_edit"]:
            return "Access denied.", 403
        try:
            action = request.form.get("action")
            if action == "save_fluids":
                set_neosubzero_fluid_settings(
                    gateway,
                    request.form.get("type_i_fluid_name"),
                    request.form.get("type_i_concentration_percent"),
                    request.form.get("type_iv_fluid_name"),
                )
                changed = True
                message = "DEICE FLUID SETTINGS SAVED."
            else:
                raise ValueError("Choose a valid Settings action.")
            if changed:
                db.session.commit()
            else:
                db.session.rollback()
            flash_form_feedback("subzero-fluids", message)
            return redirect(url_for("neosubzero.settings"))
        except (ValueError, NeoSubZeroDepartureDeiceError, IntegrityError) as exc:
            db.session.rollback()
            error = "Unable to save NeoSub-Zero settings." if isinstance(exc, IntegrityError) else str(exc)
            return settings_response(gateway, access["can_edit"], fluid_draft=request.form,
                                     fluid_error=error, fluid_field=getattr(exc, "field", None)), 400
    return settings_response(gateway, access["can_edit"])


def settings_response(gateway, can_edit, **feedback):
    from app.services import frost_intelligence
    return render_template(
        "neonodes/neosubzero/settings.html",
        can_edit=can_edit,
        fluid_settings=neosubzero_fluid_settings(gateway),
        frost_intelligence=frost_intelligence.read(gateway.id) if current_app.config["FROST_PROCESSING_ENABLED"] else None,
        frost_intelligence_fields=zip(frost_intelligence.KEYS, frost_intelligence.LABELS),
        can_edit_frost_intelligence=frost_intelligence.can_edit(current_user),
        **feedback,
    )


@bp.route("/truck-management", methods=["GET", "POST"])
@gateway_node_required("subzero")
def truck_management():
    from app.services.neosubzero_trucks import manage_truck, registered_trucks

    access = permission_access("neosubzero.truck_management.view", "neosubzero.truck_management.edit")
    if request.method == "POST" and not access["can_edit"]:
        return "Access denied.", 403
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neosubzero.index"))
    gateway = get_current_gateway()
    session[LAST_PAGE_KEY] = "neosubzero.truck_management"
    search = request.args.get("q", "").strip()[:32]
    draft = error = field = None
    if request.method == "POST":
        try:
            action = request.form.get("action")
            truck = manage_truck(gateway, action, request.form, actor_id=current_user.id)
            db.session.commit()
            key = "subzero-truck-add" if action == "add_truck" else "subzero-truck-edit" if action == "edit_truck" else "subzero-truck-state"
            if truck.archived_at_utc or (action != "add_truck" and search.casefold() not in truck.number.casefold()):
                key = "subzero-truck-search"
            elif action != "add_truck":
                key = f"{key}-{truck.id}"
            flash_form_feedback(key, f"TRUCK {truck.number} {'ARCHIVED' if truck.archived_at_utc else 'SAVED'}.")
            return redirect(url_for("neosubzero.truck_management", q=search or None))
        except (ValueError, IntegrityError) as exc:
            db.session.rollback()
            draft = request.form
            error = "Truck registry changed. Reload before retrying." if isinstance(exc, IntegrityError) else str(exc)
            field = getattr(exc, "field", None)
    fleet = registered_trucks(gateway)
    in_service = sum(truck.active for truck in fleet)
    return render_template(
        "neonodes/neosubzero/truck_management.html", can_edit=access["can_edit"],
        trucks=[truck for truck in fleet if search.casefold() in truck.number.casefold()],
        search=search, in_service=in_service, out_of_service=len(fleet) - in_service,
        entity_version=entity_version, truck_draft=draft or {}, truck_error=error, truck_field=field,
    ), 400 if draft is not None else 200


def _can_edit_position(board, operation, ramp, position, *, allow_ucc=False):
    permission = {
        "outbound": "neosubzero.outbound.edit",
        "coordinator": "neosubzero.coordinator.edit",
    }.get(board)
    if board == "ucc" and allow_ucc:
        permission = "neosubzero.ucc.edit"
    if permission is not None:
        return user_can(permission)
    if board != "deicer" or not user_can("neosubzero.deicer_mobile.edit"):
        return False
    assignment = current_user_ucc_assignment(operation, current_user)
    return bool(
        assignment
        and assignment.ramp == str(ramp or "").strip().title()
        and assignment.position_number == position
    )


def _departure_row_for_mission(gateway, operation, mission_id):
    return next(
        (
            row
            for row in departure_deice_context(gateway, operation)["rows"]
            if row["mission_id"] == mission_id
        ),
        None,
    )


def _application_context_key(operation):
    return f"neosubzero.application_context.{operation.id}"


def _application_context(operation):
    from app.services.neosubzero_evidence import application_context
    return application_context(operation)


def _context_text(value, maximum, label):
    normalized = str(value or "").strip()
    if len(normalized) > maximum:
        raise NeoSubZeroSprayError(f"{label} must be {maximum} characters or fewer.")
    return normalized


def _subzero_return_url(board, values):
    mission_id = values.get("mission_id", type=int)
    ramp = str(values.get("ramp") or "").strip().title()
    if board in ("coordinator", "outbound"):
        return url_for("neosubzero.operations", mode="outbound", ramp=ramp or None, mission=mission_id)
    if board == "deicer":
        return url_for("neosubzero.deicer_mobile", mission=mission_id)
    if board == "ucc":
        return url_for("neosubzero.ucc")
    return url_for("neosubzero.outbound")


def _departure_revision_response(permission, screen_key):
    if not user_can(permission):
        return jsonify({"ok": False, "error": "Access denied."}), 403
    gateway = get_current_gateway()
    operation = current_neosubzero_operation(gateway)
    revision = departure_deice_revision(gateway, operation)
    response = jsonify(
        {
            "ok": True,
            "revision": revision,
            "changed": revision != str(request.args.get("revision") or ""),
            "refresh": subzero_refresh_status(gateway, operation, screen_key),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response

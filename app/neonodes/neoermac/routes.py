from flask import (
    abort,
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user
from sqlalchemy.exc import IntegrityError

from app.auth.decorators import gateway_node_required
from app.neonodes.landing import node_landing
from app.extensions import db
from app.services.form_feedback import flash_form_feedback
from app.services.operator_errors import safe_mutation_error
from app.neonodes.neoermac import bp
from app.services.access_control import (
    access_initialization_changed_this_request,
    get_current_gateway,
    user_can_access_node,
)
from app.services.neoermac_building_lineup import (
    LineupConflict,
    lineup_original,
    slot_flight_value,
    building_lineup_state_payload,
    DESTINATION_FIELDS,
    get_building_lineup_rows,
    get_destination_pull_times,
    lineup_flight_options,
    get_outbound_door_options,
    load_building_lineup_rows,
    lineup_field_name,
    save_building_lineup,
    save_building_lineup_destination,
)
from app.services.neoermac_door_view import (
    DoorPullConflict,
    locked_door_pull_operation,
    current_door_view_operation,
    delete_door_uld_request,
    door_tab_pull_alerts,
    door_view_context,
    door_view_operational_state,
    door_view_poll_revision,
    door_view_uld_state,
    door_view_uld_workspace,
    edit_door_uld_request,
    linked_supervised_pull_doors,
    normalize_door,
    save_door_pulls,
    save_single_door_pull,
    save_uld_request,
    neoermac_refresh_status,
)
from app.services.neoermac_door_supervision import (
    door_supervision_for_user,
    save_door_supervision,
    supervised_doors_for_user,
)
from app.services.neoermac_dashboard import (
    current_upcoming_pulls_operation,
    neoermac_dashboard_context,
    upcoming_pulls_refresh_status,
    upcoming_pulls_revision,
)
from app.services.neoermac_view_outbound import (
    current_view_outbound_operation,
    view_outbound_context,
    view_outbound_refresh_status,
    view_outbound_revision,
)
from app.services.permission_rules import permission_access
from app.services.neoermac_transport import (
    door_delivery, lineup_common, outbound_snapshot, outbound_response, prepare_door_delivery,
)
from app.services.neoermac_upcoming_pulls import fill_upcoming_pull
from app.services.permission_rules import user_can
from app.services import neostaffing as staffing_service
from app.services.neoermac_snapshot_pilot import (
    arm_deadline, clock, coordinated, open_physical_window, pilot_page_refresh, pilot_state, pilot_store, reconcile,
)
from app.services import node_finalization
from app.services.neoermac_final_capsule import finalized_receipts, load_screen
from app.services.operational_snapshots import SnapshotUnavailable
from app.services.neoermac_live_refresh import (
    NEOERMAC_BUILDING_LINEUP_REFRESH_KEY,
    neoermac_live_refresh_status,
)


NEOERMAC_DASHBOARD_VIEW_PERMISSION = "neoermac.dashboard.view"
UPCOMING_PULLS_VIEW_PERMISSION = "neoermac.upcoming_pulls.view"
BUILDING_LINEUP_VIEW_PERMISSION = "neoermac.building_lineup.view"
BUILDING_LINEUP_EDIT_PERMISSION = "neoermac.building_lineup.edit"
DOOR_VIEW_VIEW_PERMISSION = "neoermac.door_view.view"
DOOR_VIEW_EDIT_PERMISSION = "neoermac.door_view.edit"
VIEW_OUTBOUND_VIEW_PERMISSION = "neoermac.view_outbound.view"
TUG_ASSIGNMENTS_VIEW_PERMISSION = "neoermac.tug_assignments.view"
SETTINGS_VIEW_PERMISSION = "neoermac.settings.view"


NEOERMAC_PAGES = (
    ("UPCOMING PULLS", "neoermac.upcoming_pulls"),
    ("BUILDING LINEUP", "neoermac.building_lineup"),
    ("VIEW OUTBOUND", "neoermac.view_outbound"),
    ("DOOR VIEW", "neoermac.door_view"),
    ("TUG ASSIGNMENTS", "neoermac.tug_assignments"),
    ("STATS", "neoermac.staffing_stats"),
    ("SETTINGS", "neoermac.settings"),
)


NEOERMAC_NAVIGATION = (
    ("View Outbound", "view_outbound", (VIEW_OUTBOUND_VIEW_PERMISSION,)),
    ("Upcoming Pulls", "upcoming_pulls", (UPCOMING_PULLS_VIEW_PERMISSION,)),
    ("Door View", "door_view", (DOOR_VIEW_VIEW_PERMISSION, DOOR_VIEW_EDIT_PERMISSION)),
    ("Building Lineup", "building_lineup", (BUILDING_LINEUP_VIEW_PERMISSION, BUILDING_LINEUP_EDIT_PERMISSION)),
    ("Tug Assignments", "tug_assignments", (TUG_ASSIGNMENTS_VIEW_PERMISSION,)),
    ("Stats", "staffing_stats", (NEOERMAC_DASHBOARD_VIEW_PERMISSION,)),
    ("Settings", "settings", (SETTINGS_VIEW_PERMISSION,)),
)


@bp.context_processor
def inject_ermac_navigation():
    def menu_items():
        return [(label, f"neoermac.{screen}") for label, screen, keys in NEOERMAC_NAVIGATION
                if any(user_can(permission) for permission in keys)]

    return {"neoermac_menu_items": menu_items}


@bp.route("")
@gateway_node_required("ermac")
def index():
    desktop = "neoermac.view_outbound" if user_can(VIEW_OUTBOUND_VIEW_PERMISSION) else None
    access = permission_access(NEOERMAC_DASHBOARD_VIEW_PERMISSION)
    if not access["can_view"]:
        if not desktop:
            flash("Access denied.", "error")
        return node_landing(desktop, mobile_url=url_for("neomotherbrain.rfd_hub"))

    gateway = get_current_gateway()
    if access_initialization_changed_this_request():
        db.session.commit()
    return node_landing(
        desktop, splash="neonodes/neoermac/index.html",
        gateway=gateway,
        menu_items=NEOERMAC_PAGES,
    )


@bp.route("/")
@gateway_node_required("ermac")
def index_slash():
    return redirect(url_for("neoermac.index", operation_id=request.args.get("operation_id", type=int)))


FINALIZED_SCREEN_PERMISSIONS = {
    "upcoming": UPCOMING_PULLS_VIEW_PERMISSION,
    "lineup": BUILDING_LINEUP_VIEW_PERMISSION,
    "outbound": VIEW_OUTBOUND_VIEW_PERMISSION,
    "door": DOOR_VIEW_VIEW_PERMISSION,
}


@bp.route("/settings", methods=["GET", "POST"])
@gateway_node_required("ermac")
def settings():
    gateway = get_current_gateway()
    if not user_can(SETTINGS_VIEW_PERMISSION):
        if request.method == "POST":
            abort(403)
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))
    store = pilot_store()
    if store is None:
        if request.method == "POST":
            abort(404)
        return render_template("neonodes/neoermac/settings.html", gateway=gateway)

    operation = current_upcoming_pulls_operation(gateway)
    window = open_physical_window(gateway, operation)
    sort_name = operation.sort_name if operation else "night"
    can_manage = user_can_access_node(current_user, gateway.code, "ermac", minimum_role="simulator")
    if request.method == "POST":
        if not can_manage:
            abort(403)
        if request.form.get("sort_name") != sort_name:
            abort(409)
        action = request.form.get("action")
        try:
            if action == "duration":
                node_finalization.change_duration(gateway.id, "ermac", sort_name,
                    request.form.get("minutes", type=int), current_user.id, clock(gateway))
                db.session.commit()
            elif action == "reopen":
                if not window or request.form.get("operation_id", type=int) != operation.id:
                    abort(409)
                result = reconcile(gateway, operation, window, actor=current_user.id,
                                   expected_generation=request.form.get("generation", type=int))
                db.session.commit()
                try:
                    store.invalidate(("ermac", gateway.id), urgent=True)
                except OSError:
                    current_app.logger.warning("Ermac reopen cache invalidation deferred to authorized demand.")
                arm_deadline(gateway.id, operation.id, result)
            else:
                abort(400)
        except (node_finalization.StaleTransition, SnapshotUnavailable) as exc:
            db.session.rollback()
            abort(409, str(exc))
        except ValueError as exc:
            db.session.rollback()
            abort(400, str(exc))
        return redirect(url_for("neoermac.settings"))

    return render_template("neonodes/neoermac/settings.html", gateway=gateway, operation=operation,
        finalization={"can_manage": can_manage, "window": window, "sort_name": sort_name,
            "minutes": node_finalization.configured_duration(gateway.id, "ermac", sort_name),
            "options": node_finalization.DURATIONS,
            "state": node_finalization.current_state(operation.id, "ermac") if operation else None})


@bp.route("/finalized")
@gateway_node_required("ermac")
def finalized_sorts():
    if not coordinated() and pilot_store() is None:
        abort(404)
    screens = [screen for screen, permission in FINALIZED_SCREEN_PERMISSIONS.items() if user_can(permission)]
    if not screens:
        abort(403)
    return render_template("neonodes/neoermac/finalized.html", gateway=get_current_gateway(),
                           receipts=finalized_receipts(get_current_gateway().id), screens=screens)


@bp.route("/finalized/<int:operation_id>/<int:generation>/<screen>")
@gateway_node_required("ermac")
def finalized_snapshot(operation_id, generation, screen):
    if screen not in FINALIZED_SCREEN_PERMISSIONS or (not coordinated() and pilot_store() is None):
        abort(404)
    if not user_can(FINALIZED_SCREEN_PERMISSIONS[screen]):
        abort(403)
    gateway = get_current_gateway()
    cohort = ()
    if screen == "door":
        door = normalize_door(request.args.get("door") or "D1")
        if door not in get_outbound_door_options():
            abort(400)
        supervised = tuple(sorted(_current_user_supervised_doors(gateway)))
        cohort = (door, supervised, False)
    try:
        content = load_screen(gateway.id, operation_id, generation, screen, cohort)
    except SnapshotUnavailable:
        abort(404)
    if screen == "door":
        content = _restrict_door_content(content, _uld_workspace_doors(supervised, door), current_user.id)
    response = jsonify(content)
    response.headers["Cache-Control"] = "private, no-store"
    response.vary.add("Cookie")
    return response


@bp.route("/stats")
@gateway_node_required("ermac")
def staffing_stats():
    access = permission_access(NEOERMAC_DASHBOARD_VIEW_PERMISSION)
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))
    stats = staffing_service.shift_staffing_stats_context(
        request.args.get("operation_id")
    )
    return render_template(
        "neostaffing/node_shift_stats.html",
        workspace="ermac",
        stats=stats,
        back_url=url_for("neoermac.index"),
        menu_items=NEOERMAC_PAGES,
    )


@bp.route("/upcoming-pulls")
@gateway_node_required("ermac")
def upcoming_pulls():
    access = permission_access(UPCOMING_PULLS_VIEW_PERMISSION)
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))

    gateway = get_current_gateway()
    operation = current_upcoming_pulls_operation(gateway)
    refresh_status = upcoming_pulls_refresh_status(gateway, operation=operation)
    refresh_status = pilot_page_refresh(gateway, operation, refresh_status)
    dashboard_context = neoermac_dashboard_context(
        gateway,
        operation=operation,
        refresh_status=refresh_status,
        initialize_lineup=False,
    )
    revision = upcoming_pulls_revision(gateway, operation=operation)
    if (
        dashboard_context.pop("_initialization_changed", False)
        or access_initialization_changed_this_request()
    ):
        db.session.commit()
    return render_template(
        "neonodes/neoermac/upcoming_pulls.html",
        gateway=gateway,
        dashboard_context=dashboard_context,
        upcoming_pulls_revision=revision,
        can_edit_upcoming_pulls=user_can(DOOR_VIEW_EDIT_PERMISSION),
        menu_items=NEOERMAC_PAGES,
    )


@bp.route("/upcoming-pulls/state")
@gateway_node_required("ermac")
def upcoming_pulls_state():
    gateway = get_current_gateway()
    access = permission_access(UPCOMING_PULLS_VIEW_PERMISSION)
    if not access["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403

    operation = current_upcoming_pulls_operation(gateway)
    refresh_status = upcoming_pulls_refresh_status(gateway, operation=operation)
    client_revision = str(request.args.get("revision") or "").strip()
    if not client_revision:
        response = jsonify(
            {
                "ok": False,
                "changed": False,
                "refresh": refresh_status,
                "error": "Upcoming Pulls live state revision is required. Reload the page.",
                "reload_required": True,
            }
        )
        response.status_code = 428
        response.headers["Cache-Control"] = "no-store"
        return response

    if pilot_store() is not None:
        can_edit = user_can(DOOR_VIEW_EDIT_PERMISSION)

        def pull_board(pub_gateway, pub_operation):
            return {"board_html": current_app.jinja_env.get_template("neonodes/neoermac/_upcoming_pulls_board.html").render(
                dashboard_context=neoermac_dashboard_context(pub_gateway, operation=pub_operation,
                    refresh_status=refresh_status, initialize_lineup=False),
                can_edit_upcoming_pulls=can_edit, pilot_shared=True)}

        def bind_csrf(content):
            from app.services.csrf import csrf_field
            return {"board_html": content["board_html"].replace("<!-- neoermac-csrf -->", str(csrf_field()))}

        pilot = pilot_state(gateway, operation, refresh_status, [can_edit], pull_board, bind_csrf)
        if pilot is not None:
            return pilot
    revision = upcoming_pulls_revision(gateway, operation=operation)
    if client_revision == revision:
        response = jsonify(
            {
                "ok": True,
                "changed": False,
                "revision": revision,
                "refresh": refresh_status,
            }
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    dashboard_context = neoermac_dashboard_context(
        gateway,
        operation=operation,
        refresh_status=refresh_status,
        initialize_lineup=False,
    )
    response = jsonify(
        {
            "ok": True,
            "changed": True,
            "revision": revision,
            "refresh": refresh_status,
            "board_html": current_app.jinja_env.get_template(
                "neonodes/neoermac/_upcoming_pulls_board.html"
            ).render(
                dashboard_context=dashboard_context,
                can_edit_upcoming_pulls=user_can(DOOR_VIEW_EDIT_PERMISSION),
            ),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/upcoming-pulls/actual", methods=["POST"])
@gateway_node_required("ermac")
def upcoming_pulls_actual():
    if not (user_can(UPCOMING_PULLS_VIEW_PERMISSION) and user_can(DOOR_VIEW_EDIT_PERMISSION)):
        return jsonify(ok=False, error="Access denied."), 403
    try:
        filled = fill_upcoming_pull(
            get_current_gateway(), operation_id=request.form.get("operation_id"),
            mission_id=request.form.get("mission_id"), destination=request.form.get("destination"),
            pull_key=request.form.get("pull_key"), actual_pull=request.form.get("actual_pull"),
        )
        if filled:
            db.session.commit()
        else:
            db.session.rollback()  # Release the shared lock without a no-op commit.
        return jsonify(ok=True, filled=filled)
    except ValueError as exc:
        db.session.rollback()
        return jsonify(ok=False, error=str(exc), field=getattr(exc, "field", None)), 409 if isinstance(exc, DoorPullConflict) else 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Upcoming Pulls actual save failed")
        return jsonify(ok=False, error="Unable to save. Try again."), 500


@bp.route("/building-lineup", methods=["GET", "POST"])
@gateway_node_required("ermac")
def building_lineup():
    gateway = get_current_gateway()
    access = permission_access(
        BUILDING_LINEUP_VIEW_PERMISSION,
        BUILDING_LINEUP_EDIT_PERMISSION,
    )

    if request.method == "POST":
        if not access["can_edit"]:
            db.session.rollback()
            flash("Access denied.", "error")
            return _building_lineup_response(gateway, access, status_code=403)

        try:
            save_building_lineup(gateway, request.form)
            db.session.commit()
        except (ValueError, IntegrityError) as exc:
            db.session.rollback()
            return _building_lineup_response(
                gateway, access, status_code=409 if isinstance(exc, LineupConflict) else 400,
                lineup_draft=request.form, lineup_error=safe_mutation_error(exc, "save Building Lineup"),
                lineup_error_field=getattr(exc, "field", None),
            )

        flash_form_feedback("ermac-lineup", "BUILDING LINEUP SAVED.")
        return redirect(url_for("neoermac.building_lineup"))

    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))

    lineup_load = load_building_lineup_rows(gateway, initialize=False)
    if (
        lineup_load.persistent_state_changed
        or access_initialization_changed_this_request()
    ):
        db.session.commit()
    return _building_lineup_response(gateway, access, rows=lineup_load.rows)


@bp.route("/building-lineup/destination", methods=["POST"])
@gateway_node_required("ermac")
def building_lineup_destination_autosave():
    gateway = get_current_gateway()
    access = permission_access(
        BUILDING_LINEUP_VIEW_PERMISSION,
        BUILDING_LINEUP_EDIT_PERMISSION,
    )
    if not access["can_edit"]:
        db.session.rollback()
        return jsonify({"ok": False, "error": "Access denied."}), 403

    try:
        result = save_building_lineup_destination(
            gateway,
            request.form.get("field", ""),
            request.form.get("destination", ""),
            expected_original=request.form.get("original"),
        )
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(exc)}), 409 if isinstance(exc, LineupConflict) else 400

    db.session.commit()
    return jsonify({"ok": True, **result})


@bp.route("/building-lineup/state")
@gateway_node_required("ermac")
def building_lineup_state():
    gateway = get_current_gateway()
    access = permission_access(BUILDING_LINEUP_VIEW_PERMISSION)
    if not access["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403
    operation = current_upcoming_pulls_operation(gateway)
    refresh = neoermac_live_refresh_status(gateway, NEOERMAC_BUILDING_LINEUP_REFRESH_KEY)
    if pilot_store() is not None:

        def lineup_delta(content):
            state = dict(content["state"])
            common = lineup_common(state, request.args.get("common"))
            return {"state": state, "common_version": common}

        pilot = pilot_state(gateway, operation, refresh, [],
            lambda g, o: {"state": building_lineup_state_payload(g, operation=o)}, lineup_delta)
        if pilot is not None:
            return pilot
    revision = upcoming_pulls_revision(gateway, operation=operation, include_lineup_choices=True)
    changed = str(request.args.get("revision") or "") != revision
    changed_payload = {}
    if changed:
        state = building_lineup_state_payload(gateway, operation=operation)
        common_version = lineup_common(state, request.args.get("common"))
        changed_payload = {"state": state, "common_version": common_version}
    return jsonify(
        {
            "ok": True,
            "changed": changed,
            **changed_payload,
            "revision": revision,
            "refresh": refresh,
        }
    )


@bp.route("/outbound")
@gateway_node_required("ermac")
def outbound():
    return redirect(url_for("neoermac.view_outbound"))


@bp.route("/view-outbound")
@gateway_node_required("ermac")
def view_outbound():
    gateway = get_current_gateway()
    access = permission_access(VIEW_OUTBOUND_VIEW_PERMISSION)
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))

    operation = current_view_outbound_operation(gateway)
    refresh_status = pilot_page_refresh(gateway, operation, view_outbound_refresh_status(gateway, operation=operation))
    context = view_outbound_context(
        gateway,
        operation=operation,
        refresh_status=refresh_status,
        initialize_lineup=False,
    )
    revision = view_outbound_revision(gateway, operation=operation)
    snapshot = outbound_snapshot(context)
    return render_template(
        "neonodes/neoermac/view_outbound.html",
        gateway=gateway,
        can_view=access["can_view"],
        outbound_revision=revision,
        row_manifest=snapshot["manifest"] if snapshot["safe"] else None,
        **({"row_html": snapshot["rows"]} if snapshot["safe"] else {}),
        **context,
    )


@bp.route("/view-outbound/state")
@gateway_node_required("ermac")
def view_outbound_state():
    gateway = get_current_gateway()
    access = permission_access(VIEW_OUTBOUND_VIEW_PERMISSION)
    if not access["can_view"]:
        response = jsonify({"ok": False, "error": "Access denied."})
        response.status_code = 403
        response.headers["Cache-Control"] = "no-store"
        return response

    operation = current_view_outbound_operation(gateway)
    refresh_status = view_outbound_refresh_status(gateway, operation=operation)
    client_revision = str(request.args.get("revision") or "").strip()
    if not client_revision:
        response = jsonify(
            {
                "ok": False,
                "changed": False,
                "refresh": refresh_status,
                "error": "View Outbound live state revision is required. Reload the page.",
                "reload_required": True,
            }
        )
        response.status_code = 428
        response.headers["Cache-Control"] = "no-store"
        return response

    def outbound_content(pub_gateway, pub_operation):
        context = view_outbound_context(pub_gateway, operation=pub_operation,
            refresh_status=refresh_status, initialize_lineup=False)
        snapshot = outbound_snapshot(context)
        return {"snapshot": snapshot, "full": outbound_response(context, snapshot, None)}

    def outbound_delta(content):
        if request.args.get("rows"):
            return outbound_response(None, content["snapshot"], request.args.get("rows"), fallback=content["full"])
        return content["full"]

    pilot = pilot_state(gateway, operation, refresh_status, [], outbound_content, outbound_delta)
    if pilot is not None:
        return pilot
    revision = view_outbound_revision(gateway, operation=operation)
    if client_revision == revision:
        response = jsonify(
            {
                "ok": True,
                "changed": False,
                "revision": revision,
                "refresh": refresh_status,
            }
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    context = view_outbound_context(
        gateway,
        operation=operation,
        refresh_status=refresh_status,
        initialize_lineup=False,
    )
    snapshot = outbound_snapshot(context)
    response = jsonify(
        {
            "ok": True,
            "changed": True,
            "revision": revision,
            "refresh": refresh_status,
            **outbound_response(context, snapshot, request.args.get("rows")),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/door-view", methods=["GET", "POST"])
@gateway_node_required("ermac")
def door_view():
    gateway = get_current_gateway()
    access = permission_access(DOOR_VIEW_VIEW_PERMISSION, DOOR_VIEW_EDIT_PERMISSION)
    selected_door = (
        request.args.get("door", "")
        or request.form.get("active_door", "")
        or request.form.get("door", "")
    )

    if request.method == "POST":
        if not access["can_edit"]:
            db.session.rollback()
            flash("Access denied.", "error")
            response, _changed = _door_view_response(
                gateway,
                access,
                selected_door,
                status_code=403,
            )
            return response

        action = request.form.get("action")
        request_id = request.form.get("request_id", type=int)
        try:
            if action == "save_pulls":
                save_door_pulls(
                    gateway,
                    selected_door,
                    request.form,
                    supervised_doors=_current_user_supervised_doors(gateway),
                    apply_to_both=_apply_pulls_to_both(request.form.get("apply_to_both")),
                )
                receipt, message = "ermac-door-pulls", "DOOR PULLS SAVED."
            elif action == "save_uld_request":
                request_door = request.form.get("request_door", selected_door)
                save_uld_request(
                    gateway,
                    request_door,
                    request.form,
                    requested_by_user_id=current_user.id,
                )
                receipt, message = "ermac-uld-new", "ULD REQUEST UPDATED."
            elif action == "edit_uld_request":
                request_door = request.form.get("request_door", selected_door)
                edit_door_uld_request(gateway, request_door, request.form)
                receipt, message = "ermac-uld-requests", "ULD REQUEST EDITED."
            elif action == "delete_uld_request":
                request_door = request.form.get("request_door", selected_door)
                delete_door_uld_request(gateway, request_door, request.form)
                receipt, message = "ermac-uld-requests", "ULD REQUEST CANCELLED."
            else:
                raise ValueError("Unknown Door View action.")
            db.session.commit()
        except (ValueError, IntegrityError) as exc:
            db.session.rollback()
            pull_indices = {}
            if action == "save_pulls":
                pull_indices = {request.form.get(name): name.removeprefix("mission_id_")
                                for name in request.form if name.startswith("mission_id_")}
            response, _changed = _door_view_response(
                gateway,
                access,
                selected_door,
                status_code=409 if isinstance(exc, DoorPullConflict) else 400,
                door_draft=request.form, door_error=safe_mutation_error(exc, "save Door View"),
                door_error_field=getattr(exc, "field", None), door_request_id=request_id,
                pull_draft_indices=pull_indices,
            )
            return response

        flash_form_feedback(receipt, message)
        if selected_door:
            return redirect(url_for("neoermac.door_view", door=selected_door))
        return redirect(url_for("neoermac.door_view"))

    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))

    response, persistent_state_changed = _door_view_response(
        gateway,
        access,
        selected_door,
    )
    if (
        persistent_state_changed
        or access_initialization_changed_this_request()
    ):
        db.session.commit()
    return response


@bp.route("/door-view/manage-employees", methods=["GET", "POST"])
@gateway_node_required("ermac")
def manage_employees():
    gateway = get_current_gateway()
    doors = _current_user_supervised_doors(gateway)
    selected_door = request.args.get("door") or None
    if selected_door:
        if selected_door not in doors:
            abort(403)
        doors = [selected_door]
    area_ids = staffing_service.attendance_deep_link_work_area_ids(doors, allow_persistent_roster=True)
    if not area_ids and not doors and request.method == "GET":
        return redirect(url_for("neostaffing.attendance"))
    from app.services.neostaffing_attendance_authority import node_attendance_authority
    authority = node_attendance_authority(current_user, "ermac")
    can_edit = bool(set(area_ids) & authority.work_area_ids)
    if request.method == "GET" and request.args.get("mode") in {"times", "reports"}:
        if not can_edit:
            abort(403)
        from app.services.neostaffing_timecard_ui import node_workspace
        context = staffing_service.operational_manage_employees_context(
            area_ids, home_only=True, allow_roster_without_operation=True,
            allow_completed=True, selected_operation_id=request.args.get("operation_id"))
        return node_workspace(current_user, context, workspace="ermac",
            scope_label=f"Selected Doors: {' · '.join(doors)}", back_url=url_for("neoermac.door_view", door=selected_door),
            node_area=selected_door, work_area_ids=area_ids)
    if request.method == "POST":
        if not can_edit:
            abort(403)
        else:
            try:
                saved = staffing_service.save_operational_manage_attendance(
                    request.form, current_user, area_ids, form_submission=True, home_only=True,
                    node_workspace="ermac",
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
        return redirect(url_for("neoermac.manage_employees", door=selected_door, operation_id=request.form.get("sort_date_operation_id")))
    context = staffing_service.operational_manage_employees_context(
        area_ids, later_final_area_ids=area_ids, scope_candidates=True,
        allow_roster_without_operation=True, home_ownership=True,
        allow_completed=True, selected_operation_id=request.args.get("operation_id"),
    )
    for row in context["here"]:
        row["authorized"] = row["home_work_area_id"] in authority.work_area_ids
    return render_template(
        "neostaffing/operational_manage_employees.html",
        title="EMPLOYEES",
        attendance=context,
        can_edit_attendance=can_edit,
        show_coming=True,
        area_tabs=(),
        attendance_scope_label=f"Selected Doors: {' · '.join(doors)}",
        attendance_workspace="ermac",
        back_url=url_for("neoermac.door_view", door=selected_door),
    )


@bp.route("/door-view/supervision", methods=["POST"])
@gateway_node_required("ermac")
def door_view_supervision():
    gateway = get_current_gateway()
    access = permission_access(DOOR_VIEW_VIEW_PERMISSION)
    if not access["can_view"]:
        db.session.rollback()
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))

    try:
        supervision = save_door_supervision(
            current_user,
            gateway,
            request.form.getlist("doors"),
            get_outbound_door_options(),
            active_door=request.form.get("active_door", ""),
        )
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        response, _ = _door_view_response(
            gateway, access, request.form.get("active_door", ""), status_code=400,
            supervision_draft=request.form.getlist("doors"),
            supervision_error=safe_mutation_error(exc, "save supervised doors"),
        )
        return response

    db.session.commit()
    flash_form_feedback("ermac-door-supervision", "SUPERVISED DOORS SAVED.")
    active_door = supervision["active_door"]
    if active_door:
        return redirect(url_for("neoermac.door_view", door=active_door))
    return redirect(url_for("neoermac.door_view"))


@bp.route("/door-view/state")
@gateway_node_required("ermac")
def door_view_state():
    gateway = get_current_gateway()
    access = permission_access(DOOR_VIEW_VIEW_PERMISSION, DOOR_VIEW_EDIT_PERMISSION)
    if not access["can_view"]:
        return jsonify({"ok": False, "error": "Access denied."}), 403

    try:
        selected_door = request.args.get("door", "")
        operation = current_door_view_operation(gateway)
        refresh_status = neoermac_refresh_status(gateway, operation=operation)
        if pilot_store() is not None:
            normalized = normalize_door(selected_door)
            if normalized not in get_outbound_door_options():
                raise ValueError("Select an available door.")
            viewer_id = current_user.id
            supervised = tuple(sorted(_current_user_supervised_doors(gateway)))
            workspace_doors = _uld_workspace_doors(supervised, normalized)
            can_edit = access["can_edit"]
            refresh = refresh_status

            def door_content(pub_gateway, pub_operation):
                from app.services.uld_requests import uld_workspace_state_payload

                bundle = door_view_operational_state(pub_gateway, operation=pub_operation, initialize_lineup=False)
                state = door_view_uld_state(pub_gateway, normalized, supervised_doors=workspace_doors,
                    operation=pub_operation, refresh_status=refresh, bundle=bundle,
                    initialize_lineup=False, render_pull_content=True, can_edit=can_edit, pilot_shared=True)
                workspace = uld_workspace_state_payload(pub_gateway, (), None, operation=pub_operation,
                    request_records=bundle.uld_requests, event_records=bundle.uld_events, _publisher_partition=True)
                return {"state": state, "workspace": workspace}

            pilot = pilot_state(gateway, operation, refresh, [normalized, list(supervised), can_edit],
                door_content,
                prepare=prepare_door_delivery,
                viewer_delivery=lambda content, scope, status, prior: door_delivery(
                    content, workspace_doors, viewer_id, scope, status, prior))
            if pilot is not None:
                return pilot
        revision = door_view_poll_revision(
            gateway,
            selected_door,
            current_user.id,
            operation=operation,
        )
        client_revision = str(request.args.get("revision") or "").strip()
        if client_revision and client_revision == revision:
            return jsonify(
                {
                    "ok": True,
                    "changed": False,
                    "revision": revision,
                    "refresh": refresh_status,
                }
            )
        supervised_doors = _uld_workspace_doors(
            supervised_doors_for_user(
                current_user,
                gateway,
                get_outbound_door_options(),
            ),
            selected_door,
        )
        bundle = door_view_operational_state(
            gateway,
            operation=operation,
            initialize_lineup=False,
        )
        state = door_view_uld_state(
            gateway,
            selected_door,
            supervised_doors=supervised_doors,
            requested_by_user_id=current_user.id,
            operation=operation,
            refresh_status=refresh_status,
            revision=revision,
            initialize_lineup=False,
            bundle=bundle,
            render_pull_content=True,
            can_edit=access["can_edit"],
        )
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    return jsonify(
        {
            "ok": True,
            "changed": True,
            "revision": revision,
            "state": state,
        }
    )


@bp.route("/door-view/pull-autosave", methods=["POST"])
@gateway_node_required("ermac")
def door_view_pull_autosave():
    gateway = get_current_gateway()
    access = permission_access(DOOR_VIEW_VIEW_PERMISSION, DOOR_VIEW_EDIT_PERMISSION)
    if not access["can_edit"]:
        db.session.rollback()
        return jsonify({"ok": False, "error": "Access denied."}), 403

    selected_door = request.form.get("door", "")
    destination = request.form.get("destination", "")
    pull_key = request.form.get("pull_key", "")
    try:
        operation = locked_door_pull_operation(gateway)
        supervised_doors = _uld_workspace_doors(
            _current_user_supervised_doors(gateway),
            selected_door,
        )
        bundle = door_view_operational_state(
            gateway,
            operation=operation,
            initialize_lineup=True,
            for_update=True,
        )
        card = save_single_door_pull(
            gateway,
            selected_door,
            destination,
            pull_key,
            request.form.get("actual_pull", ""),
            request.form.get("no_pull") == "1",
            supervised_doors=supervised_doors,
            apply_to_both=_apply_pulls_to_both(request.form.get("apply_to_both")),
            operation=operation,
            bundle=bundle,
            expected_operation_id=request.form.get("operation_id"),
            expected_mission_id=request.form.get("mission_id"),
            expected_original=request.form.get("original"),
        )
        state = door_view_uld_state(
            gateway,
            selected_door,
            supervised_doors=supervised_doors,
            requested_by_user_id=current_user.id,
            operation=operation,
            bundle=bundle,
        )
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        error_code, field = _pull_autosave_validation_details(exc)
        return jsonify(
            {
                "ok": False,
                "error": str(exc),
                "error_code": error_code,
                "field": field,
            }
        ), 409 if isinstance(exc, DoorPullConflict) else 400
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            "NeoErmac Door View pull autosave failed "
            "gateway_id=%s door=%s destination=%s pull_key=%s",
            gateway.id,
            str(selected_door or "").strip().upper(),
            str(destination or "").strip().upper(),
            str(pull_key or "").strip().lower(),
        )
        return jsonify(
            {
                "ok": False,
                "error": "Pull could not be saved. Refresh the door and try again.",
                "error_code": "pull_save_failed",
                "field": "",
            }
        ), 500

    return jsonify({"ok": True, "card": card, "state": state})


def _current_user_supervised_doors(gateway):
    return supervised_doors_for_user(
        current_user,
        gateway,
        get_outbound_door_options(),
    )


def _apply_pulls_to_both(value):
    """Only the explicit compact Door View request value enables propagation."""
    return str(value or "").strip() == "1"


def _pull_autosave_validation_details(error):
    message = str(error)
    if "HH:MM" in message:
        return "invalid_pull_time", "actual_pull"
    if "door" in message.lower():
        return "invalid_door", "door"
    if "destination" in message.lower() or "assigned" in message.lower():
        return "invalid_destination", "destination"
    if "pull type" in message.lower():
        return "invalid_pull_type", "pull_key"
    return "invalid_pull_request", ""


@bp.route("/tug-assignments")
@gateway_node_required("ermac")
def tug_assignments():
    access = permission_access(TUG_ASSIGNMENTS_VIEW_PERMISSION)
    if not access["can_view"]:
        flash("Access denied.", "error")
        return redirect(url_for("neoermac.index"))

    return _placeholder_page("TUG ASSIGNMENTS")


def _placeholder_page(title):
    return render_template(
        "neonodes/neoermac/placeholder.html",
        gateway=get_current_gateway(),
        title=title,
    )


def _building_lineup_response(gateway, access, rows=None, status_code=200, **feedback):
    if rows is None:
        rows = get_building_lineup_rows(gateway, initialize=False)
    destination_choices, pull_time_lookup = lineup_flight_options(gateway)
    response = render_template(
        "neonodes/neoermac/building_lineup.html",
        gateway=gateway,
        rows=rows,
        destination_choices=destination_choices,
        pull_time_lookup=pull_time_lookup,
        lineup_common_version=lineup_common({"destination_choices": destination_choices, "pull_times": pull_time_lookup}),
        empty_pull_times=get_destination_pull_times(gateway, ""),
        destination_fields=DESTINATION_FIELDS,
        field_name=lineup_field_name,
        lineup_original=lineup_original,
        slot_flight_value=slot_flight_value,
        can_view=access["can_view"],
        can_edit=access["can_edit"],
        refresh_status=pilot_page_refresh(gateway, current_upcoming_pulls_operation(gateway),
            neoermac_live_refresh_status(gateway, NEOERMAC_BUILDING_LINEUP_REFRESH_KEY)) if request.method == "GET" and (pilot_store() is not None or coordinated())
            else neoermac_live_refresh_status(gateway, NEOERMAC_BUILDING_LINEUP_REFRESH_KEY),
        building_lineup_revision=upcoming_pulls_revision(gateway, include_lineup_choices=True),
        **feedback,
    )
    return response, status_code


def _door_view_response(gateway, access, selected_door, status_code=200, **feedback):
    canonical_door_options = get_outbound_door_options()
    operation = current_door_view_operation(gateway)
    supervision = door_supervision_for_user(
        current_user,
        gateway,
        canonical_door_options,
        requested_door=selected_door,
    )
    active_door = supervision["active_door"]
    bundle = (
        door_view_operational_state(
            gateway,
            operation=operation,
            initialize_lineup=False,
        )
        if active_door
        else None
    )
    persistent_state_changed = supervision["persistent_state_changed"] or bool(
        bundle and bundle.initialization_changed
    )
    context = door_view_context(gateway, active_door, bundle=bundle)
    context["refresh_status"] = pilot_page_refresh(gateway, operation, context["refresh_status"])
    context["linked_supervised_pull_doors"] = tuple(
        door
        for destination in context["destinations"]
        for door in linked_supervised_pull_doors(
            gateway,
            active_door,
            destination["destination"],
            supervision["selected_doors"],
            master_flight_schedule_id=destination["master_flight_schedule_id"],
            bundle=bundle,
        )
    )
    context["linked_supervised_pull_doors"] = tuple(
        dict.fromkeys(context["linked_supervised_pull_doors"])
    )
    context["door_tab_alerts"] = door_tab_pull_alerts(
        gateway,
        active_door,
        supervision["selected_doors"],
        operation=operation,
        bundle=bundle,
    )
    workspace_doors = _uld_workspace_doors(
        supervision["selected_doors"],
        active_door,
    )
    workspace = door_view_uld_workspace(
        gateway,
        workspace_doors,
        current_user.id,
        operation=operation,
        bundle=bundle,
    )
    context["uld_workspace"] = workspace
    context["uld_requests"] = workspace["requests"]
    context["on_the_way_events"] = workspace["on_the_way_events"]
    context["staffing_attendance_work_area_ids"] = (
        staffing_service.attendance_deep_link_work_area_ids(
            supervision["selected_doors"],
            operation,
        )
    )
    context["door_view_revision"] = (
        door_view_poll_revision(
            gateway,
            active_door,
            current_user.id,
            operation=operation,
        )
        if active_door
        else ""
    )
    response = make_response(
        render_template(
            "neonodes/neoermac/door_view.html",
            gateway=gateway,
            can_view=access["can_view"],
            can_edit=access["can_edit"],
            canonical_door_options=canonical_door_options,
            supervised_doors=supervision["selected_doors"],
            **context,
            **feedback,
        ),
        status_code,
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response, persistent_state_changed


def _restrict_door_content(content, workspace_doors, viewer_id):
    # Evaluate fresh supervision or ownership before hashing or delivery.
    workspace = content["workspace"]
    visible = {key: [payload for door, owner, payload in workspace[key]
                     if door in workspace_doors or owner == viewer_id]
               for key in ("requests", "on_the_way_events")}
    state = {**content["state"], **visible,
             "uld_workspace": {"operation_id": workspace["operation_id"], **visible}}
    return {"state": state}


def _uld_workspace_doors(supervised_doors, active_door):
    """Keep a directly opened door relevant even before supervision persists."""
    doors = list(supervised_doors or ())
    normalized_active = normalize_door(active_door)
    if normalized_active and normalized_active not in doors:
        doors.append(normalized_active)
    return doors

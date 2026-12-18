from functools import wraps

from flask import (
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from app.services.form_feedback import (
    contextual_form_error, flash_form_error, flash_form_feedback, register_contextual_posts,
)

from app.extensions import db
from app.services.operator_errors import safe_mutation_error
from app.models import (
    StaffingGroup,
    StaffingLeadershipAssignment,
    StaffingPerson,
    StaffingUnit,
    StaffingWorkAssignment,
    StaffingVacationUnionCalendar,
)
from app.neostaffing import bp
from app.services.access_control import get_user_app_role, user_can_access_app, user_has_app_access
from app.services import neostaffing as staffing_service
from app.services import neostaffing_attendance_history as attendance_history_service
from app.services import neostaffing_change_requests as change_request_service
from app.services import neostaffing_bulk_change as bulk_change_service
from app.services import neostaffing_management_review as management_review_service
from app.services import neostaffing_notifications as notification_service
from app.services import neostaffing_vacation as vacation_service
from app.services import neostaffing_vacation_reports as vacation_report_service
from app.services import neostaffing_workspace as workspace
from app.services.permission_rules import user_can


BOARD_VIEW_PERMISSION = workspace.BOARD_VIEW_PERMISSION
SENIORITY_VIEW_PERMISSION = "neostaffing.seniority.view"
PEOPLE_VIEW_PERMISSION = "neostaffing.people.view"
PEOPLE_EDIT_PERMISSION = "neostaffing.people.edit"
PEOPLE_BULK_ACTIONS_PERMISSION = "neostaffing.people.bulk_actions"
ATTENDANCE_TAKE_PERMISSION = "neostaffing.attendance.take"
STAFFING_GROUPS_VIEW_PERMISSION = "neostaffing.staffing_groups.view"
STAFFING_GROUPS_EDIT_PERMISSION = "neostaffing.staffing_groups.edit"
ORG_CHART_VIEW_PERMISSION = "neostaffing.org_chart.view"
ORG_CHART_EDIT_STRUCTURE_PERMISSION = "neostaffing.org_chart.edit_structure"
REPORTS_VIEW_PERMISSION = "neostaffing.reports.view"
VACATION_SELECTION_VIEW_PERMISSION = "neostaffing.vacation_selection.view"
VACATION_SELECTION_EDIT_PERMISSION = "neostaffing.vacation_selection.edit"
SETTINGS_EDIT_PERMISSION = "neostaffing.settings.edit"
MANAGEMENT_ASSIGN_PERMISSION = "neostaffing.management.assign"
CHANGE_REQUEST_VIEW_PERMISSION = "neostaffing.change_requests.view"
CHANGE_REQUEST_SUBMIT_PERMISSION = "neostaffing.change_requests.submit"
CHANGE_REQUEST_APPROVE_PERMISSION = "neostaffing.change_requests.approve"
BULK_CHANGE_PERMISSION = "neostaffing.bulk_change.use"
HIERARCHY_VIEW_PERMISSION = "neostaffing.hierarchy.view"
PLANNED_STAFFING_EDIT_PERMISSION = "neostaffing.planned_staffing.edit"

# Dashboard and all Staffing menus render this ordered, permission-aware catalog.
STAFFING_SCREEN_ITEMS = (
    ("People", "neostaffing.people", PEOPLE_VIEW_PERMISSION, "Roster and assignments", True, False),
    ("Org Chart", "neostaffing.org_chart", ORG_CHART_VIEW_PERMISSION, "Operational and management", False, False),
    ("Attendance", "neostaffing.attendance", PEOPLE_VIEW_PERMISSION, "Current-sort attendance", True, False),
    ("Reports", "neostaffing.reports", REPORTS_VIEW_PERMISSION, "Staffing and attendance", False, False),
    ("Shift Flow", "neostaffing.shift_flow", PEOPLE_VIEW_PERMISSION, "Flow planning board", True, False),
    ("Settings", "neostaffing.settings", None, "Staffing settings", False, False),
    ("Staffing Groups", "neostaffing.staffing_groups", STAFFING_GROUPS_VIEW_PERMISSION, "Deduplicated reporting scope", False, True),
    ("Requests", "neostaffing.change_requests", CHANGE_REQUEST_VIEW_PERMISSION, "Change queue", False, True),
    ("Notifications", "neostaffing.staffing_notifications", CHANGE_REQUEST_VIEW_PERMISSION, "Operational alerts", False, True),
    ("Bulk Change", "neostaffing.bulk_change", BULK_CHANGE_PERMISSION, "Session change workspace", False, True),
    ("Employee Records", "neostaffing.employee_records", PEOPLE_VIEW_PERMISSION, "Employee documentation", False, True),
    ("Employee Recovery", "neostaffing.employee_recovery", PEOPLE_EDIT_PERMISSION, "Restore deleted employees within 24 hours", False, False),
    ("Timecards", "neostaffing.timecards", PEOPLE_VIEW_PERMISSION, "Employee hours", False, True),
    ("Accountability", "neostaffing.accountability", PEOPLE_VIEW_PERMISSION, "Discipline tracker", False, True),
    ("Vacation Selection", "neostaffing.vacation_selection", VACATION_SELECTION_VIEW_PERMISSION, "Vacation calendars", False, True),
)
STAFFING_UNDER_CONSTRUCTION_ENDPOINTS = frozenset(
    endpoint for _label, endpoint, _permission, _description, _priority, under_construction
    in STAFFING_SCREEN_ITEMS if under_construction
)


def staffing_screen_items():
    if not user_has_app_access(current_user, "neostaffing"):
        return []
    return [
        {
            "label": label,
            "endpoint": endpoint,
            "description": description,
            "priority": priority,
            "under_construction": under_construction,
            "active": request.endpoint == endpoint or (
                endpoint == "neostaffing.org_chart" and request.endpoint == "neostaffing.hierarchy"
            ) or (
                endpoint == "neostaffing.attendance" and request.endpoint == "neostaffing.people_attendance"
            ) or (
                endpoint == "neostaffing.shift_flow" and request.endpoint == "neostaffing.save_shift_flow"
            ) or (
                endpoint == "neostaffing.settings" and request.endpoint in (
                    "neostaffing.save_floating_holiday_setting",
                    "neostaffing.delete_floating_holiday_setting",
                )
            ),
            "badge": (
                "actionable_requests" if endpoint == "neostaffing.change_requests" else
                "unread_notifications" if endpoint == "neostaffing.staffing_notifications" else None
            ),
        }
        for label, endpoint, permission, description, priority, under_construction in STAFFING_SCREEN_ITEMS
        if (permission is None or user_can(permission)) and (
            endpoint != 'neostaffing.employee_recovery' or user_can_access_app(current_user,'neostaffing',minimum_role='master'))
    ]


@bp.context_processor
def inject_neostaffing_navigation():
    items = staffing_screen_items()
    primary, secondary = _workspace_navigation(items)
    return {
        "neostaffing_nav": notification_service.notification_navigation_state(
            current_user
        ),
        "staffing_screen_items": items,
        "optional_seniority": staffing_service.OPTIONAL_SENIORITY,
        "workspace_primary": primary,
        "workspace_secondary": secondary,
    }


WORKSPACES = (
    ("Sort Overview", "neostaffing.index", "⌂", "Home"),
    ("Attendance", "neostaffing.attendance", "✓", "Attendance"),
    ("Staffing Board", "neostaffing.board", "▤", "Board"),
    ("People", "neostaffing.people", "♙", "People"),
    ("Org Chart", "neostaffing.org_chart", "◇", ""),
    ("Reports", "neostaffing.reports", "▥", ""),
)
WORKSPACE_FILTERS = {
    "neostaffing.people": ("search", "classification", "employee_status", "active", "assignment_status", "per_page", "leadership_only"),
    "neostaffing.org_chart": ("view",),
    "neostaffing.reports": ("report_type", "classification", "attendance_date", "from_date", "through_date", "search",
                           "active", "include_management"),
    "neostaffing.shift_flow": ("phase", "side"),
}


def _workspace_navigation(visible_items):
    items = {item["endpoint"]: item for item in visible_items}
    if items and user_can(BOARD_VIEW_PERMISSION):
        items.update({endpoint: {"endpoint": endpoint} for endpoint in ("neostaffing.index", "neostaffing.board")})
    primary = [(label, endpoint, icon, short) for label, endpoint, icon, short in WORKSPACES if endpoint in items]
    secondary = [item for endpoint, item in items.items()
                 if endpoint not in {row[1] for row in WORKSPACES} and endpoint != "neostaffing.shift_flow"]
    return primary, secondary


def _workspace_view(template, **context):
    scope = workspace.workspace_scope(current_user)
    breadcrumb_unit = context.pop("breadcrumb_unit", scope["selected"])
    return render_template(
        template, staffing_v11=True, workspace_scope=scope,
        scope_crumbs=workspace.scope_breadcrumbs(scope, breadcrumb_unit),
        mobile_shift_board=workspace.is_shift_only_selection(scope),
        workspace_titles={endpoint: label for label, endpoint, _, _ in WORKSPACES} | {"neostaffing.shift_flow": "Shift Flow"},
        workspace_filter_keys=WORKSPACE_FILTERS.get(request.endpoint, ()), **context,
    )


def neostaffing_app_required(minimum_role="watcher", permission_key=None):
    def decorator(view_func):
        @wraps(view_func)
        @login_required
        def wrapped_view(*args, **kwargs):
            if permission_key:
                if user_has_app_access(current_user, "neostaffing") and user_can(permission_key):
                    return view_func(*args, **kwargs)

                if user_has_app_access(current_user, "neostaffing"):
                    flash("NeoStaffing permission denied.", "error")
                    if request.endpoint == "neostaffing.index":
                        return redirect(url_for("auth.portal_dashboard"))
                    return redirect(url_for("neostaffing.index"))

                flash("Request NeoStaffing access from the NeoApps Portal.", "error")
                return redirect(url_for("auth.portal_dashboard"))

            if user_can_access_app(current_user, "neostaffing", minimum_role=minimum_role):
                return view_func(*args, **kwargs)

            if user_has_app_access(current_user, "neostaffing"):
                flash("NeoStaffing App Management requires Master access.", "error")
                return redirect(url_for("neostaffing.index"))

            flash("Request NeoStaffing access from the NeoApps Portal.", "error")
            return redirect(url_for("auth.portal_dashboard"))

        return wrapped_view

    return decorator


def _general_staffing_redirect():
    endpoint = "neostaffing.board" if user_can(BOARD_VIEW_PERMISSION) else "neostaffing.people"
    return redirect(url_for(endpoint))


@bp.post("/workspace-scope")
@neostaffing_app_required()
def save_workspace_scope():
    target = request.form.get("endpoint")
    legacy_structure = target == "neostaffing.hierarchy"
    if legacy_structure:
        target = "neostaffing.org_chart"
    if target not in {row[1] for row in WORKSPACES} | {"neostaffing.workspace_menu", "neostaffing.shift_flow"}:
        target = "neostaffing.index"
    raw = request.form.get("unit_id", "").strip()
    try:
        selected_id = int(raw) if raw else None
        workspace.set_workspace_scope(current_user, selected_id, expected_gateway=request.form.get("scope_gateway"))
    except ValueError as error:
        flash(str(error), "error")
    else:
        if target == "neostaffing.shift_flow":
            scope = workspace.workspace_scope(current_user)
            areas = scope["descendants"].get(selected_id, set())
            if not areas or areas != workspace.shift_board_area_ids(scope, areas):
                return _general_staffing_redirect()
    filters = {key: request.form[key][:140] for key in WORKSPACE_FILTERS.get(target, ()) if key in request.form}
    if legacy_structure:
        filters["view"] = "structure"
    return redirect(url_for(target, **filters))


@bp.route("")
@neostaffing_app_required(permission_key=BOARD_VIEW_PERMISSION)
def index():
    scope = workspace.workspace_scope(current_user)
    coverage, summary = workspace.live_staffing(scope)
    return _workspace_view(
        "neostaffing/v11_overview.html", coverage=coverage, summary=summary,
        overview_coverage=workspace.overview_coverage(scope, coverage),
        unassigned_count=len(workspace.needs_assignment(scope)),
    )


@bp.get("/board")
@neostaffing_app_required(permission_key=BOARD_VIEW_PERMISSION)
def board():
    scope = workspace.workspace_scope(current_user)
    if workspace.is_shift_only_selection(scope) and user_can(PEOPLE_VIEW_PERMISSION):
        return redirect(url_for("neostaffing.shift_flow"))
    coverage, _summary = workspace.live_staffing(scope)
    selected_coverage = [area for area in coverage if area["shift"]]
    can_edit_people = user_can(PEOPLE_EDIT_PERMISSION)
    general = [area for area in coverage if not area["shift"]]
    rows = {row["person"].id: row for area in general for row in area["rows"]}
    return _workspace_view(
        "neostaffing/v11_board.html", coverage=general,
        supervisors=workspace.board_supervisors({area["unit"].id for area in general}),
        summary=staffing_service._daily_attendance_summary(rows.values()),
        has_shift=bool(selected_coverage) and user_can(PEOPLE_VIEW_PERMISSION),
        unassigned=workspace.needs_assignment(scope) if user_can(PEOPLE_VIEW_PERMISSION) else [],
        can_edit_people=can_edit_people, scope_stamp=workspace.board_scope_stamp(scope),
        unit_path=staffing_service.unit_path, person_version=staffing_service.entity_version,
        assignment_version=staffing_service.assignment_service.version,
    )


@bp.post("/board/placement/<int:person_id>")
@neostaffing_app_required(permission_key=BOARD_VIEW_PERMISSION)
def save_board_placement(person_id):
    from app.services import neostaffing_transfers as transfers

    try:
        _, changed = transfers.save_board_placement(person_id, current_user, request.form)
        db.session.commit()
    except PermissionError as error:
        db.session.rollback()
        return jsonify(ok=False, error=str(error)), 403
    except (ValueError, SQLAlchemyError) as error:
        db.session.rollback()
        status = 409 if isinstance(error, (transfers.TransferConflict, SQLAlchemyError)) else 400
        return jsonify(ok=False, error=safe_mutation_error(error, "move employee")), status
    flash_form_feedback("staffing-board", "Work Area assignment updated." if changed else "Employee is already in that Work Area.")
    return jsonify(ok=True)


@bp.get("/menu")
@neostaffing_app_required()
def workspace_menu():
    return _workspace_view("neostaffing/v11_menu.html")


@bp.route("/")
@login_required
def index_slash():
    return redirect(url_for("neostaffing.index"))


@bp.route("/accountability")
@login_required
def accountability():
    from app.services import neostaffing_discipline as discipline
    from app.services.gateway_matrix import current_gateway_local_datetime
    try:
        context = discipline.queue_context(current_user, request.args, current_gateway_local_datetime().date())
    except ValueError as error:
        return str(error), 403
    return render_template("neostaffing/accountability.html", **context, filters=request.args,
        actions=discipline.ACTIONS, default_policy=discipline.DEFAULT_POLICY,
        master=user_can_access_app(current_user, "neostaffing", minimum_role="master"))


@bp.route("/timecards")
@login_required
def timecards():
    from app.services import neostaffing_timecards as service
    from app.services.neostaffing_timecard_exports import can_archive
    from app.services.gateway_matrix import current_gateway_local_datetime
    try:
        master = can_archive(current_user)
        context = service.report_context(current_user, request.args,
            as_of=current_gateway_local_datetime().date(), complete=master)
    except ValueError as error:
        return str(error), 403
    return render_template("neostaffing/timecards.html", **context, master=master)


@bp.route("/timecards/save", methods=["POST"])
@login_required
def timecards_save():
    from app.services.neostaffing_timecards import save_segments
    from app.services.gateway_matrix import current_gateway_local_datetime
    try:
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            raise ValueError("Invalid timecard payload.")
        saved_rows = []
        save_segments(current_user, payload.get("commands"), as_of=current_gateway_local_datetime().date(),
                      node_workspace=payload.get("node_workspace"), node_area=payload.get("node_area"), saved_rows=saved_rows)
        db.session.commit()
    except (ValueError, TypeError, KeyError, IntegrityError) as error:
        db.session.rollback()
        return jsonify(error=safe_mutation_error(error, "save times; reload before trying again"),
                       field=getattr(error, "field", None), row_id=getattr(error, "row_id", None),
                       segment=getattr(error, "segment", None)), 409
    if not payload.get("node_workspace"):
        flash_form_feedback("staffing-timecards", "Timecards saved.")
    return jsonify(saved=True, rows=saved_rows)


@bp.route("/timecards/archive", methods=["POST"])
@login_required
def timecards_archive():
    from datetime import date
    from io import BytesIO
    from app.services.neostaffing_timecard_exports import generate
    from app.services.gateway_matrix import current_gateway_local_datetime
    try:
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            raise ValueError("Invalid archive payload.")
        week = date.fromisoformat(payload.get("week", ""))
        package, token = generate(current_user, week, complete=payload.get("complete") is True,
                                  as_of=current_gateway_local_datetime().date())
        db.session.commit()
    except (ValueError, TypeError) as error:
        db.session.rollback()
        return jsonify(error=str(error)), 403
    response = send_file(BytesIO(package), mimetype="application/zip", as_attachment=True,
                         download_name=f"timecards-{week}.zip")
    response.headers["Cache-Control"] = "no-store"
    if token:
        response.headers["X-Timecard-Archive"] = token
    return response


@bp.route("/timecards/archive/acknowledge", methods=["POST"])
@login_required
def timecards_archive_acknowledge():
    from app.services.neostaffing_timecard_exports import acknowledge_download
    try:
        payload = request.get_json(silent=True) or {}
        if not isinstance(payload, dict):
            raise ValueError("Invalid archive acknowledgement.")
        receipt = acknowledge_download(current_user, payload.get("token", ""))
        db.session.commit()
    except (ValueError, TypeError) as error:
        db.session.rollback()
        return jsonify(error=str(error)), 409
    return jsonify(purge_after=receipt.purge_after.isoformat())


@bp.route("/accountability/employee/<int:person_id>", methods=["GET", "POST"])
@login_required
def accountability_employee(person_id):
    import json
    from app.services import neostaffing_discipline as discipline
    from app.services.gateway_matrix import current_gateway_local_datetime
    as_of = current_gateway_local_datetime().date()
    if request.method == "POST":
        try:
            command = request.form.get("command")
            if command == "workday":
                discipline.configure_workday(current_user, person_id, int(request.form["first_sort_id"]),
                    int(request.form["second_sort_id"]), request.form["version"])
            elif command == "reconcile":
                entries = []
                if request.form["decision"] == "history":
                    entries = ([{"date": day, "status": status} for day, status in zip(
                        request.form.getlist("history_date"), request.form.getlist("history_status")) if day]
                        if "history_date" in request.form else json.loads(request.form.get("history") or "[]"))
                discipline.reconcile_history(current_user, person_id, request.form["decision"], entries, as_of)
            elif command == "resolve":
                discipline.resolve_obligation(current_user, person_id, request.form, as_of)
            elif command == "formal_history":
                discipline.reconcile_formal_history(current_user, person_id, request.form["action"],
                    request.form["issued_on"], request.form["note"], as_of)
            else:
                raise ValueError("Unknown accountability command.")
            db.session.commit()
        except (ValueError, KeyError, TypeError, IntegrityError) as error:
            db.session.rollback()
            return contextual_form_error(error, safe_mutation_error(error, "save accountability; reload before trying again"), 409)
        flash("Accountability updated.", "success")
        return redirect(url_for("neostaffing.accountability_employee", person_id=person_id))
    try:
        person, hierarchy, assignments, combo = discipline.lock_authorized_employee(
            current_user, person_id, configure=True, lock=False)
        state = discipline.employee_state(person, hierarchy, assignments, combo, as_of)
    except ValueError as error:
        return str(error), 403
    from app.models.staffing_accountability import StaffingAccountabilityResolution
    history = StaffingAccountabilityResolution.query.filter(
        StaffingAccountabilityResolution.person_id == person_id,
        StaffingAccountabilityResolution.resolved_on >= discipline.occurrence_cutoff(as_of)).order_by(
        StaffingAccountabilityResolution.resolved_on.desc(), StaffingAccountabilityResolution.resolved_at.desc(),
        StaffingAccountabilityResolution.id.desc()).limit(25).all()
    return render_template("neostaffing/accountability_employee.html", state=state, person=person,
        combo=combo, is_combo=person.classification in discipline.FT_COMBO,
        sorts=[unit for unit in hierarchy["units"] if unit.unit_type == "sort"],
        history=history, expected_facts=",".join(str(row["id"]) for row in state["facts"]),
        master=user_can_access_app(current_user, "neostaffing", minimum_role="master"),
        formal_actions=discipline.FORMAL)


@bp.route("/accountability/settings/<int:unit_id>", methods=["POST"])
@login_required
def accountability_setting(unit_id):
    from app.services import neostaffing_discipline as discipline
    try:
        discipline.configure_tracker(current_user, unit_id, request.form.get("enabled") == "on",
            request.form.get("policy"), request.form.get("version", "0"))
        db.session.commit()
    except (ValueError, TypeError, IntegrityError) as error:
        db.session.rollback()
        return contextual_form_error(error, safe_mutation_error(error, "save tracker configuration; reload before trying again"), 409)
    flash("Accountability settings saved.", "success")
    return redirect(url_for("neostaffing.accountability"))


@bp.route("/seniority")
@neostaffing_app_required(permission_key=SENIORITY_VIEW_PERMISSION)
def seniority():
    report_filters = {"report_type": "seniority"}
    for key in (
        "sort_id",
        "operation_id",
        "department_id",
        "work_area_id",
        "search",
        "include_management",
    ):
        value = request.args.get(key, "").strip()
        if value:
            report_filters[key] = value
    classification = request.args.get("classification", "").strip()
    if classification in {choice[0] for choice in staffing_service.classification_choices()}:
        report_filters["classification"] = classification
    active = request.args.get("active", "active").strip() or "active"
    if active in {"inactive", "all"}:
        report_filters["active"] = active
    return redirect(url_for("neostaffing.reports", **report_filters))


@bp.route("/people")
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def people():
    scope = workspace.workspace_scope(current_user)
    filters = {} if any(key in request.args for key in workspace.SCOPE_KEYS) else workspace.organization_filters(scope, default_sort=False)
    can_manage = user_can_access_app(current_user, "neostaffing", minimum_role="master")
    can_edit_people = user_can(PEOPLE_EDIT_PERMISSION)
    can_assign_management = user_can(MANAGEMENT_ASSIGN_PERMISSION)
    can_bulk_people = user_can(PEOPLE_BULK_ACTIONS_PERMISSION)
    classification = request.args.get("classification", "").strip()
    if classification not in {choice[0] for choice in staffing_service.classification_choices()}:
        classification = ""
    active = request.args.get("active", "active").strip() or "active"
    if active not in {"active", "inactive", "all"}:
        active = "active"
    employee_status = request.args.get("employee_status", "").strip()
    if employee_status not in {choice[0] for choice in staffing_service.employee_status_choices()}:
        employee_status = ""
    context = staffing_service.people_context(
        {
            **{key: request.args.get(key, filters.get(key, "")).strip() for key in workspace.SCOPE_KEYS},
            "classification": classification,
            "employee_status": employee_status,
            "active": active,
            "assignment_status": request.args.get("assignment_status", "").strip(),
            "page": request.args.get("page", "").strip(),
            "per_page": request.args.get("per_page", "").strip(),
            "leadership_only": request.args.get("leadership_only", "").strip(),
            "search": request.args.get("search", "").strip(),
            "person_id": request.args.get("person_id", "").strip(),
        },
        current_user if not can_manage else None,
        allowed_unit_ids=_people_scope_ids(scope["authority"], can_manage),
      )
    shift_flow_areas = staffing_service.shift_flow_area_options(context.get("selected_work_area")) if can_edit_people else []
    profile_flow = None
    if can_edit_people and context.get("selected_person"):
        profile_person = context["selected_person"]["person"]
        profile_home = staffing_service.assignment_service.shift_home(profile_person)
        if profile_home:
            profile_flow = {"person": profile_person, "assignment": profile_home,
                            "plan": profile_person.shift_flow_plan,
                            "version": staffing_service.shift_flow_revision(profile_person, profile_person.shift_flow_plan, profile_home)}
    creation_context = staffing_service.people_creation_context(
        context.get("selected_unit")
    ) if (can_edit_people or can_assign_management) else None
    all_classification_choices = staffing_service.classification_choices()
    return _workspace_view(
        "neostaffing/people.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        can_manage_app=can_manage,
        can_edit_people=can_edit_people,
        can_assign_management=can_assign_management,
        can_bulk_people=can_bulk_people,
        shift_flow_areas=shift_flow_areas,
        profile_flow=profile_flow,
        profile_flow_areas=staffing_service.shift_flow_area_options(profile_flow["assignment"].work_area) if profile_flow else [],
        creation_context=creation_context,
        classification_choices=all_classification_choices,
        management_classification_choices=[
            choice
            for choice in all_classification_choices
            if choice[0] in staffing_service.MANAGEMENT_CLASSIFICATIONS
        ],
        employee_classification_choices=[
            choice
            for choice in all_classification_choices
            if choice[0] in staffing_service.WRITABLE_NON_MANAGEMENT_CLASSIFICATIONS
        ],
        classification_labels=staffing_service.CLASSIFICATION_LABELS,
        shift_work_area_type=staffing_service.shift_work_area_type,
        employee_status_choices=staffing_service.employee_status_choices(),
        employee_status_labels=staffing_service.EMPLOYEE_STATUS_LABELS,
        leadership_level_labels=staffing_service.LEADERSHIP_LEVEL_LABELS,
        unit_type_labels=staffing_service.UNIT_TYPE_LABELS,
        work_areas=staffing_service.work_area_units(),
        unit_path=staffing_service.unit_path,
        people=context,
        breadcrumb_unit=context["selected_unit"],
    )


def _people_scope_ids(authority, can_manage):
    return authority.unit_ids if not can_manage and authority.person_id is not None else None


@bp.get("/people/search")
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def people_search():
    from app.services.neostaffing_attendance_authority import attendance_authority

    can_manage = user_can_access_app(current_user, "neostaffing", minimum_role="master")
    filters = {
        key: request.args.get(key, "").strip()
        for key in (
            "sort_id", "operation_id", "department_id", "work_area_id",
            "classification", "employee_status", "assignment_status", "search",
        )
    }
    filters["active"] = request.args.get("active", "active").strip() or "active"
    allowed_unit_ids = None if can_manage else _people_scope_ids(attendance_authority(current_user), False)
    return jsonify(
        results=staffing_service.people_search_suggestions(
            filters,
            current_user if not can_manage else None,
            allowed_unit_ids=allowed_unit_ids,
        )
    )


@bp.route("/attendance", methods=["GET", "POST"])
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def attendance():
    return _handle_attendance()


@bp.post("/attendance/save")
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def attendance_save():
    values = request.form
    if not values.get("bulk_status") and len(staffing_service._submitted_attendance_person_ids(values)) != 1:
        return jsonify(error="Select exactly one employee to save."), 400
    try:
        result = staffing_service.save_attendance(
            values, current_user, form_submission=True, return_rows=True, return_scope_here=True,
        )
        db.session.commit()
    except staffing_service.AttendanceEditConflict as error:
        db.session.rollback()
        return jsonify(error=str(error), row=error.row, scope_here=error.scope_here), 409
    except ValueError as error:
        db.session.rollback()
        return jsonify(error=str(error)), 400
    except SQLAlchemyError as error:
        db.session.rollback()
        return jsonify(error=safe_mutation_error(error, "save attendance")), 503
    return jsonify(result)


@bp.route("/people/attendance", methods=["GET", "POST"])
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def people_attendance():
    if request.method == "GET":
        return redirect(url_for("neostaffing.attendance", **request.args))
    return _handle_attendance()


@bp.route("/staffing-groups", methods=["GET", "POST"])
@neostaffing_app_required(permission_key=STAFFING_GROUPS_VIEW_PERMISSION)
def staffing_groups():
    can_edit = user_can(STAFFING_GROUPS_EDIT_PERMISSION)
    if request.method == "POST":
        if not can_edit:
            flash("You do not currently have Edit Staffing Groups permission.", "error")
            return redirect(url_for("neostaffing.staffing_groups"))
        try:
            action = request.form.get("action", "").strip().lower()
            if action == "create":
                staffing_service.create_staffing_group(request.form)
                success_message = "Staffing Group created."
            elif action == "update":
                group = db.session.get(StaffingGroup, request.form.get("group_id", type=int))
                staffing_service.update_staffing_group(group, request.form)
                success_message = "Staffing Group updated."
            else:
                raise ValueError("Choose a valid Staffing Group action.")
            db.session.commit()
        except (ValueError, IntegrityError) as error:
            db.session.rollback()
            flash_form_error(error, safe_mutation_error(error, "save Staffing groups"))
        else:
            flash(success_message, "success")
        return redirect(url_for("neostaffing.staffing_groups"))

    return render_template(
        "neostaffing/staffing_groups.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        can_manage_app=user_can_access_app(
            current_user,
            "neostaffing",
            minimum_role="master",
        ),
        can_edit_staffing_groups=can_edit,
        staffing_groups=staffing_service.staffing_groups_context(),
    )


@bp.route("/shift-flow")
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def shift_flow():
    scope = workspace.workspace_scope(current_user)
    if request.args.get("from_board") == "1" and not workspace.is_shift_only_selection(scope):
        return redirect(url_for("neostaffing.board"))
    if scope["selected"] and not workspace.shift_board_area_ids(scope, scope["active_areas"]):
        return _general_staffing_redirect()
    from app.services.neostaffing_sheet_sync import status as sheet_sync_status
    context = staffing_service.shift_flow_context(
        request.args.get("phase", "final_door"), request.args.get("side", "east")
    )
    selected_person_id = request.args.get("person_id", type=int)
    selected = next(
        (row for row in context["rows"] if row["person"].id == selected_person_id), None
    )
    selected_area = selected["assignment"].work_area if selected else None
    return _workspace_view(
        "neostaffing/shift_flow.html",
        shift_flow=context,
        sheet_sync=sheet_sync_status(),
        selected=selected,
        shift_flow_areas=staffing_service.shift_flow_area_options(selected_area),
        shift_work_area_type=staffing_service.shift_work_area_type,
        can_edit_shift_flow=user_can(PEOPLE_EDIT_PERMISSION),
    )


@bp.route("/people/employee-editor")
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def employee_editor():
    from app.services.neosubzero_staffing import employee_deice_context
    person_id = request.args.get("person_id", type=int)
    person = _get_person(person_id) if person_id else None
    home = plan = None
    create_in_shift = person is None and request.args.get("origin") == "shift"
    areas = []
    if create_in_shift:
        units = StaffingUnit.query.filter_by(active=True).all()
        by_id = {unit.id: unit for unit in units}
        areas = [unit for unit in units if staffing_service.assignment_service.is_shift(unit, by_id)]
    from app.services import neostaffing_editor_placement as placements, neostaffing_transfers as transfers
    assignment_display = placement_context = None
    transfer_sources = []
    if person:
        row = staffing_service._people_rows([person], None)[0]
        hierarchy = staffing_service._daily_attendance_hierarchy()
        scope = placements.scope_for(current_user, hierarchy)
        try:
            placement_context = placements.editor_context(
                person, row["work_assignments"], row["leadership_assignments"], current_user, hierarchy, scope)
        except PermissionError:
            abort(403)
        transfer_sources = [
            entry for entry in row["work_assignments"] if placements.in_scope(entry.work_area, scope, hierarchy)
        ]
        home = next((entry for entry in transfer_sources if staffing_service.assignment_service.is_shift(
            entry.work_area, hierarchy["by_id"])), None)
        plan = person.shift_flow_plan if home else None
        if scope is not None and plan and any(
            unit and not placements.in_scope(unit, scope, hierarchy)
            for unit in (plan.setup_work_area, plan.final_door_work_area)
        ):
            home = plan = None
        if home:
            areas = [unit for unit in staffing_service.shift_flow_area_options(home.work_area)
                     if placements.in_scope(unit, scope, hierarchy)]
        assignment_display = staffing_service._people_detail_assignment_display(row)
    choices = staffing_service.classification_choices()
    groups = (
        ("Union", staffing_service.UNION_CLASSIFICATIONS),
        ("Other employee classifications", staffing_service.WRITABLE_NON_MANAGEMENT_CLASSIFICATIONS
         - staffing_service.UNION_CLASSIFICATIONS),
        ("Management", staffing_service.MANAGEMENT_CLASSIFICATIONS if person else ()),
    )
    return render_template("neostaffing/_employee_editor.html", person=person,
        home=home, plan=plan,
        deice_training=employee_deice_context(person),
        flow_version=staffing_service.shift_flow_revision(person, person.shift_flow_plan, home) if home else "",
        person_version=staffing_service.entity_version(person) if person else "",
        create_in_shift=create_in_shift, areas=areas, assignment_display=assignment_display,
        placement=placement_context,
        transfer_sources=transfer_sources,
        transfer_destinations=[unit for unit in transfers.destinations(hierarchy["by_id"])
                               if placements.in_scope(unit, scope, hierarchy)] if transfer_sources else [],
        assignment_version=staffing_service.assignment_service.version(person) if person else '',
        unit_path=staffing_service.unit_path,
        is_shift=staffing_service.assignment_service.is_shift,
        work_areas=staffing_service.work_area_units() if not person else [],
        classification_groups=[(label, [choice for choice in choices if choice[0] in members])
                               for label, members in groups if members],
        employee_status_choices=staffing_service.employee_status_choices(),
        shift_work_area_type=staffing_service.shift_work_area_type)


@bp.route('/people/<int:person_id>/transfer', methods=['POST'])
@login_required
def transfer_employee(person_id):
    from app.services import neostaffing_transfers as transfers
    try:
        person, changed = transfers.transfer_employee(person_id, current_user, request.form)
        db.session.commit()
    except PermissionError as error:
        db.session.rollback()
        return jsonify(ok=False,error=str(error)),403
    except (ValueError, SQLAlchemyError) as error:
        db.session.rollback()
        status = 409 if isinstance(error,(transfers.TransferConflict, SQLAlchemyError)) else 400
        return jsonify(ok=False,error=safe_mutation_error(error,'transfer employee')),status
    flash('Employee transferred.' if changed else 'Employee is already in that Work Area.','success')
    return jsonify(ok=True,person_id=person.id,changed=changed)


@bp.route("/shift-flow/<int:person_id>", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def save_shift_flow(person_id):
    phase = request.form.get("phase", "final_door")
    try:
        person = _get_person(person_id)
        assignment = staffing_service.assignment_service.shift_home(person)
        staffing_service.save_shift_flow_plan(person, request.form, assignment.work_area if assignment else None)
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "save shift flow"))
    else:
        flash("Shift Flow plan saved.", "success")
    return redirect(url_for("neostaffing.shift_flow", phase=phase, person_id=person_id))


@bp.route("/shift-flow/<int:person_id>/final-door", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def move_shift_flow_final_door(person_id):
    """Save and reconcile one roster employee without rebuilding the board."""
    payload = request.get_json(silent=True) or request.form
    try:
        person = _get_person(person_id)
        result = staffing_service.move_shift_flow_final_door(
            person,
            payload.get("final_door_work_area_id"),
            None,
            payload.get("expected_version"),
        )
        if result.get("conflict"):
            db.session.rollback()
            return jsonify({"ok": False, "conflict": result["conflict"]}), 409
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        return jsonify({"ok": False, "error": safe_mutation_error(error, "move shift flow final door")}), 400

    return jsonify({"ok": True, "changed": result["changed"], **result["card"]})


@bp.route("/shift-flow/<int:person_id>/lane", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def move_shift_flow_lane(person_id):
    payload = request.get_json(silent=True) or request.form
    try:
        person = _get_person(person_id)
        assignment = staffing_service.assignment_service.shift_home(person)
        result = staffing_service.move_shift_flow_phase_lane(
            person,
            payload.get("phase"),
            payload.get("destination_id"),
            assignment.work_area if assignment else None,
            payload.get("expected_version"),
            payload.get("ballmat_transition"),
        )
        if result.get("conflict"):
            db.session.rollback()
            return jsonify({"ok": False, "conflict": result["conflict"]}), 409
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        return jsonify({"ok": False, "error": safe_mutation_error(error, "move shift flow lane")}), 400

    plan = result["plan"]
    return jsonify(
        {
            "ok": True,
            "changed": result["changed"],
            "person_id": person.id,
            "plan_version": result["version"],
            "shorthand": staffing_service.shift_flow_shorthand(plan),
        }
    )


@bp.route("/shift-flow/<int:person_id>/final-composite", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def move_shift_flow_final_composite(person_id):
    payload = request.get_json(silent=True) or request.form
    try:
        person = _get_person(person_id)
        assignment = staffing_service.assignment_service.shift_home(person)
        result = staffing_service.move_shift_flow_final_composite(
            person,
            payload.get("final_door_id"),
            payload.get("band"),
            assignment.work_area if assignment else None,
            payload.get("expected_version"),
            complete_route=payload.get("complete_route") is True,
            setup_mode=payload.get("setup_mode", "none"),
        )
        if result.get("conflict"):
            db.session.rollback()
            return jsonify({"ok": False, "conflict": result["conflict"]}), 409
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        return jsonify({"ok": False, "error": safe_mutation_error(error, "move shift flow final composite")}), 400
    plan = result["plan"]
    return jsonify({
        "ok": True, "changed": result["changed"], "person_id": person.id,
        "created": result.get("created", False),
        "plan_version": result["version"],
        "final_door_work_area_id": plan.final_door_work_area_id,
        "sort_start_work_area_id": plan.sort_start_work_area_id,
        "ballmat_transition": plan.ballmat_transition,
        "setup_assignment": staffing_service.shift_flow_setup_assignment_label(plan),
        "shorthand": staffing_service.shift_flow_shorthand(plan),
    })


@bp.route("/requests")
@neostaffing_app_required(permission_key=CHANGE_REQUEST_VIEW_PERMISSION)
def change_requests():
    maintenance = _maintain_change_request_activity()
    if maintenance["changed"]:
        db.session.commit()
    context = change_request_service.change_request_context(
        {
            "page": request.args.get("page", "1"),
            "view": request.args.get("view", "").strip(),
            "queue": request.args.get("queue", "").strip(),
            "search": request.args.get("search", "").strip(),
            "person_id": request.args.get("person_id", "").strip(),
        },
        current_user,
    )
    return render_template(
        "neostaffing/change_requests.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        requests_context=context,
    )


@bp.route("/notifications")
@neostaffing_app_required(permission_key=CHANGE_REQUEST_VIEW_PERMISSION)
def staffing_notifications():
    maintenance = _maintain_change_request_activity()
    if maintenance["changed"]:
        db.session.commit()
    return render_template(
        "neostaffing/notifications.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        notifications_context=notification_service.notification_context(
            current_user, page=request.args.get("page", 1)
        ),
    )


@bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_VIEW_PERMISSION)
def read_staffing_notification(notification_id):
    try:
        maintenance = _maintain_change_request_activity()
        _notification, changed = notification_service.mark_notification_read(
            notification_id,
            current_user,
        )
        if maintenance["changed"] or changed:
            db.session.commit()
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "error")
    return redirect(url_for("neostaffing.staffing_notifications"))


@bp.route("/notifications/<int:notification_id>/open", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_VIEW_PERMISSION)
def open_staffing_notification(notification_id):
    try:
        maintenance = _maintain_change_request_activity()
        notification, changed = notification_service.mark_notification_read(
            notification_id,
            current_user,
        )
        if maintenance["changed"] or changed:
            db.session.commit()
    except ValueError as error:
        db.session.rollback()
        flash(str(error), "error")
        return redirect(url_for("neostaffing.staffing_notifications"))
    return redirect(
        url_for(
            "neostaffing.change_requests",
            view="all",
            queue="all",
            search=str(notification.change_request_id),
        )
    )


@bp.route("/bulk-change", methods=["GET", "POST"])
@neostaffing_app_required(permission_key=BULK_CHANGE_PERMISSION)
def bulk_change():
    workspace = bulk_change_service.new_workspace(current_user)
    staging_bundle = None
    token_valid = True
    bulk_error = bulk_message = None
    bulk_field = None
    if request.method == "POST":
        try:
            workspace = bulk_change_service.decode_workspace(
                request.form.get("workspace_token"),
                current_user,
            )
        except ValueError as error:
            bulk_error = str(error)
            workspace = bulk_change_service.new_workspace(current_user)
            token_valid = False

        action = request.form.get("action", "").strip() if token_valid else ""
        if action == "cancel":
            flash_form_feedback("staffing-bulk-change", "Bulk Change workspace discarded.")
            return redirect(url_for("neostaffing.bulk_change"))
        if action == "apply":
            try:
                result = bulk_change_service.apply_workspace(workspace, current_user)
                db.session.commit()
            except (ValueError, IntegrityError) as error:
                db.session.rollback()
                bulk_error = safe_mutation_error(error, "apply Bulk Change")
            else:
                flash_form_feedback(
                    "staffing-bulk-change",
                    "Applied the complete Bulk Change package in one transaction "
                    f"({result['people']} people updated).",
                )
                return redirect(url_for("neostaffing.bulk_change"))
        elif action == "submit":
            try:
                result = bulk_change_service.submit_workspace(workspace, current_user)
                if result["requests"]:
                    db.session.commit()
            except (ValueError, IntegrityError) as error:
                db.session.rollback()
                bulk_error = safe_mutation_error(error, "submit Bulk Change")
            else:
                if result["requests"]:
                    bulk_message = f"Submitted {len(result['requests'])} employee request(s) for approval."
                for blocked in result["blocked"]:
                    flash(blocked["reason"], "warning")
                if result["unsupported"]:
                    flash(
                        "Unsupported management or structural items remain staged and were not applied.",
                        "warning",
                    )
        elif action:
            try:
                staging_bundle = bulk_change_service.BulkChangeDataBundle()
                bulk_change_service.stage_workspace_change(
                    workspace,
                    action,
                    request.form,
                    current_user,
                    bundle=staging_bundle,
                )
            except ValueError as error:
                bulk_error = str(error)
                bulk_field = getattr(error, "field", None)
            else:
                bulk_message = "Bulk Change workspace updated. Nothing is live yet."

    # Staging is read-only: render from the same snapshot, not a second full load.
    context = bulk_change_service.bulk_change_context(workspace, current_user, bundle=staging_bundle)
    return render_template(
        "neostaffing/bulk_change.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        bulk_change=context,
        workspace_token=bulk_change_service.encode_workspace(workspace),
        bulk_error=bulk_error, bulk_message=bulk_message, bulk_field=bulk_field,
    )


@bp.route("/requests/submit", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_SUBMIT_PERMISSION)
def submit_change_request():
    try:
        _maintain_change_request_activity()
        change_request = change_request_service.submit_change_request(
            request.form,
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "submit change request"))
    else:
        if change_request.status == "completed":
            flash("Employee changes applied and recorded.", "success")
        else:
            flash("Employee change request submitted.", "success")
    return redirect(_change_requests_return_url())


@bp.route("/requests/items/<int:item_id>/decision", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_APPROVE_PERMISSION)
def decide_change_request_item(item_id):
    try:
        _maintain_change_request_activity()
        rows = change_request_service.decide_change_request_item(
            item_id,
            request.form.get("action"),
            request.form.get("reason"),
            current_user,
            request.form.get("expected_revision"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "decide change request item"))
    else:
        status = rows[0].status if rows else "updated"
        flash(f"Request field {status}.", "success")
    return redirect(_change_requests_return_url())


@bp.route("/requests/<int:request_id>/decision", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_APPROVE_PERMISSION)
def decide_change_request_remaining(request_id):
    try:
        _maintain_change_request_activity()
        rows = change_request_service.decide_change_request_remaining(
            request_id,
            request.form.get("action"),
            request.form.get("reason"),
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "decide change request remaining"))
    else:
        flash(f"Updated {len(rows)} Pending request fields.", "success")
    return redirect(_change_requests_return_url())


@bp.route("/requests/items/<int:item_id>/withdraw", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_SUBMIT_PERMISSION)
def withdraw_change_request_item(item_id):
    try:
        _maintain_change_request_activity()
        change_request_service.withdraw_change_request_item(
            item_id,
            request.form.get("reason"),
            current_user,
            request.form.get("expected_revision"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "withdraw change request item"))
    else:
        flash("Request field withdrawn.", "success")
    return redirect(_change_requests_return_url())


@bp.route("/requests/<int:request_id>/withdraw", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_SUBMIT_PERMISSION)
def withdraw_change_request_remaining(request_id):
    try:
        _maintain_change_request_activity()
        count = change_request_service.withdraw_change_request_remaining(
            request_id,
            request.form.get("reason"),
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "withdraw change request remaining"))
    else:
        flash(f"Withdrew {count} remaining request fields.", "success")
    return redirect(_change_requests_return_url())


@bp.route("/requests/items/<int:item_id>/reverse", methods=["POST"])
@neostaffing_app_required(permission_key=CHANGE_REQUEST_APPROVE_PERMISSION)
def reverse_change_request_item(item_id):
    try:
        _maintain_change_request_activity()
        change_request_service.reverse_change_request_item(
            item_id,
            request.form.get("reason"),
            current_user,
            request.form.get("expected_revision"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "reverse change request item"))
    else:
        flash("Request decision reversed to Pending.", "success")
    return redirect(_change_requests_return_url())


def _handle_attendance():
    if request.method == "GET":
        try:
            selected_sort = db.session.get(StaffingUnit, request.args.get("sort_id", type=int)) if request.args.get("sort_id", type=int) else workspace.workspace_scope(current_user)["sort"]
            rollover = attendance_history_service.maintain_current_attendance_rollover(
                current_user, sort_name=selected_sort.name if selected_sort and selected_sort.unit_type == "sort" else None)
            if rollover.changed:
                db.session.commit()
        except Exception:
            db.session.rollback()
            current_app.logger.exception(
                "NeoStaffing attendance rollover maintenance failed"
            )
    from app.services.neostaffing_attendance_authority import attendance_authority
    authority = attendance_authority(current_user)
    can_edit = bool(authority.work_area_ids)
    can_view_staffing_groups = user_can(STAFFING_GROUPS_VIEW_PERMISSION)
    if request.method == "POST":
        if not can_edit:
            flash("Active NeoStaffing management attendance authority is required.", "error")
            return redirect(url_for("neostaffing.attendance", **request.args))
        try:
            saved = staffing_service.save_attendance(request.form, current_user, form_submission=True)
            db.session.commit()
        except (ValueError, IntegrityError) as error:
            db.session.rollback()
            flash(safe_mutation_error(error, "save attendance"), "error")
        else:
            flash(f"Attendance saved for {saved} people.", "success")
        return redirect(
            url_for(
                "neostaffing.attendance",
                sort_id=request.form.get("sort_id", ""),
                operation_id=request.form.get("operation_id", ""),
                department_id=request.form.get("department_id", ""),
                work_area_id=request.form.get("work_area_id", ""),
                work_area_ids=request.form.getlist("work_area_ids"),
            )
        )
    scope = workspace.workspace_scope(current_user)
    explicit = any(request.args.get(key) for key in workspace.SCOPE_KEYS) or request.args.getlist("work_area_ids")
    filters = ({key: request.args.get(key, "").strip() for key in workspace.SCOPE_KEYS}
               if explicit else workspace.organization_filters(scope))
    if request.args.getlist("work_area_ids"):
        filters["work_area_ids"] = request.args.getlist("work_area_ids")
    context = staffing_service.attendance_context(
        filters,
        current_user,
        include_staffing_groups=can_view_staffing_groups,
        authority=authority,
        include_notes=False,
        allowed_area_ids=workspace.authorized_areas(scope),
    )
    for row in context["rows"]:
        row["authorized"] = getattr(row["work_area"], "id", None) in authority.work_area_ids
    return _workspace_view(
        "neostaffing/attendance.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        can_manage_app=user_can_access_app(current_user, "neostaffing", minimum_role="master"),
        can_edit_attendance=can_edit,
        attendance=context,
        breadcrumb_unit=context.get("selected_scope") if not request.args.getlist("work_area_ids") else None,
        unit_path=staffing_service.unit_path,
    )


@bp.route("/app-management")
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def app_management():
    return redirect(url_for("neostaffing.people", **request.args))


@bp.route("/org-chart")
@neostaffing_app_required(permission_key=ORG_CHART_VIEW_PERMISSION)
def org_chart():
    return _render_org_chart()


@bp.route("/reports")
@neostaffing_app_required(permission_key=REPORTS_VIEW_PERMISSION)
def reports():
    can_manage = user_can_access_app(current_user, "neostaffing", minimum_role="master")
    report_type = request.args.get("report_type", "").strip()
    if report_type not in {"vacation_calendars", "union_seniority"}:
        scope = workspace.workspace_scope(current_user)
        context = workspace.reports(scope, request.args)
        return _workspace_view("neostaffing/v11_reports.html", reports=context, breadcrumb_unit=context["scope_unit"],
                               classification_choices=staffing_service.classification_choices(),
                               attendance_status_labels=staffing_service.ATTENDANCE_STATUS_LABELS)
    if report_type == "vacation_calendars":
        vacation_year = _vacation_year_arg()
        context = {
            "report_type": report_type,
            "vacation": vacation_report_service.accessible_vacation_calendars(
                vacation_year, current_user
            ),
            "filters": {"report_type": report_type, "vacation_year": vacation_year},
        }
    else:
        context = {
            "report_type": report_type,
            "union_seniority": {
                "scopes": vacation_report_service.union_seniority_scope_options()
            },
            "filters": {
                "report_type": report_type,
                "scope_id": request.args.get("scope_id", "").strip(),
                "union_classification": request.args.get(
                    "union_classification", "both"
                ).strip(),
            },
        }
    return render_template(
        "neostaffing/reports.html",
        report_tab_filters={key: request.args[key] for key in (
            "sort_id", "operation_id", "department_id", "work_area_id", "classification",
            "employee_status", "assignment_status", "active", "attendance_date", "attendance_status",
            "search", "include_management", "year", "scope_id", "union_classification",
        ) if key in request.args},
        app_role=get_user_app_role(current_user, "neostaffing"),
        can_manage_app=can_manage,
        reports=context,
        unit_path=staffing_service.unit_path,
        classification_labels=staffing_service.CLASSIFICATION_LABELS,
        employee_status_labels=staffing_service.EMPLOYEE_STATUS_LABELS,
        attendance_status_labels=staffing_service.ATTENDANCE_STATUS_LABELS,
    )


@bp.get("/reports/vacation-calendar.pdf")
@neostaffing_app_required(permission_key=VACATION_SELECTION_VIEW_PERMISSION)
def vacation_calendar_pdf():
    try:
        report = vacation_report_service.vacation_calendar_report_data(
            request.args.get("kind", ""),
            request.args.get("calendar_id", ""),
            request.args.get("year", ""),
            current_user,
        )
    except ValueError as error:
        flash(str(error), "error")
        return redirect(
            url_for(
                "neostaffing.reports",
                report_type="vacation_calendars",
                year=request.args.get("year", ""),
            )
        )
    return send_file(
        vacation_report_service.build_vacation_calendar_pdf(report),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"vacation-calendar-{report['vacation_year']}.pdf",
    )


@bp.get("/reports/union-seniority.pdf")
@neostaffing_app_required(permission_key=REPORTS_VIEW_PERMISSION)
def vacation_union_seniority_pdf():
    try:
        report = vacation_report_service.union_seniority_report_data(
            request.args.get("scope_id", ""),
            request.args.get("union_classification", "both"),
        )
    except ValueError as error:
        flash(str(error), "error")
        return redirect(
            url_for(
                "neostaffing.reports",
                report_type="union_seniority",
                scope_id=request.args.get("scope_id", ""),
                union_classification=request.args.get(
                    "union_classification", "both"
                ),
            )
        )
    return send_file(
        vacation_report_service.build_union_seniority_pdf(report),
        mimetype="application/pdf",
        as_attachment=True,
        download_name="union-seniority-list.pdf",
    )


@bp.route("/vacation-selection")
@neostaffing_app_required(permission_key=VACATION_SELECTION_VIEW_PERMISSION)
def vacation_selection():
    vacation_year = _vacation_year_arg()
    return render_template(
        "neostaffing/vacation_selection.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        vacation_year=vacation_year,
        vacation_years=_vacation_year_options(vacation_year),
        selection_opens_on=vacation_service.vacation_selection_opens_on(
            vacation_year
        ),
        week_count=len(vacation_service.vacation_year_weeks(vacation_year)),
    )


@bp.route("/vacation-selection/management")
@neostaffing_app_required(permission_key=VACATION_SELECTION_VIEW_PERMISSION)
def vacation_management():
    vacation_year = _vacation_year_arg()
    try:
        vacation = vacation_service.management_vacation_context(
            vacation_year, current_user, scoped=True, selected_area_id=request.args.get("area_id"))
    except ValueError as exc:
        abort(403, str(exc))
    return render_template(
        "neostaffing/vacation_management.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        vacation=vacation,
        vacation_years=_vacation_year_options(vacation_year),
    )


@bp.route("/vacation-selection/management/capacity", methods=["POST"])
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_capacity():
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.save_management_capacity(
            vacation_year,
            request.form.get("area_unit_id"),
            request.form,
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management capacity"))
    else:
        flash("Management vacation capacity updated.", "success")
    return redirect(
        url_for("neostaffing.vacation_management", year=vacation_year)
    )


@bp.route("/vacation-selection/management/initialize", methods=["POST"])
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_initialize():
    vacation_year = request.form.get("vacation_year")
    context = vacation_service.management_vacation_context(
        vacation_year,
        current_user,
    )
    area_ids = [row["area"].id for row in context["areas"] if row["can_edit"]]
    try:
        created = vacation_service.initialize_management_capacity_year(
            vacation_year,
            area_ids,
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management initialize"))
    else:
        flash(
            f"Carried forward {len(created)} Management capacity setting(s).",
            "success",
        )
    return redirect(
        url_for("neostaffing.vacation_management", year=vacation_year)
    )


@bp.route("/vacation-selection/management/reduced-capacity", methods=["POST"])
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_reduced_capacity():
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.set_reduced_capacity_enabled(
            vacation_year,
            request.form.get("area_unit_id"),
            request.form.get("week_ending"),
            request.form.get("enabled"),
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management reduced capacity"))
    else:
        flash("Weekly reduced-capacity setting updated.", "success")
    return redirect(
        url_for("neostaffing.vacation_management", year=vacation_year)
    )


@bp.route("/vacation-selection/management/select", methods=["POST"])
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_select():
    vacation_year = request.form.get("vacation_year")
    try:
        person = db.session.get(
            StaffingPerson,
            int(request.form.get("staffing_person_id") or 0),
        )
        week_endings = request.form.getlist("week_endings") or [
            request.form.get("week_ending")
        ]
        add_weeks = (
            vacation_service.add_division_manager_weeks
            if person and person.classification == "division_manager"
            else vacation_service.add_management_weeks
        )
        saved = add_weeks(person, vacation_year, week_endings, current_user)
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management select"))
    else:
        flash(f"Added {len(saved)} Management vacation week(s).", "success")
    return redirect(
        url_for("neostaffing.vacation_management", year=vacation_year,
                area_id=request.form.get("return_area_id"))
    )


@bp.post("/vacation-selection/management/change-request")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_change_request():
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.request_management_selection_change(
            request.form.get("selection_id"),
            request.form.get("request_type"),
            current_user,
            requested_week_ending=request.form.get("requested_week_ending"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management change request"))
    else:
        flash("Management vacation change request submitted.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year,
                area_id=request.form.get("return_area_id")))


@bp.post("/vacation-selection/management/change-request/<int:request_id>/cancel")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_change_request_cancel(request_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.cancel_management_selection_change_request(
            request_id, current_user
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management change request cancel"))
    else:
        flash("Management vacation change request cancelled.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year,
                area_id=request.form.get("return_area_id")))


@bp.post("/vacation-selection/management/change-request/<int:request_id>/review")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_change_request_review(request_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.review_management_selection_change_request(
            request_id,
            request.form.get("decision"),
            current_user,
            capacity_override=request.form.get("capacity_override"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management change request review"))
    else:
        flash("Management vacation change request resolved.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year,
                area_id=request.form.get("return_area_id")))


@bp.post("/vacation-selection/management/selection/<int:selection_id>/move")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_selection_move(selection_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.move_management_selection(
            selection_id,
            request.form.get("requested_week_ending"),
            current_user,
            capacity_override=request.form.get("capacity_override"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management selection move"))
    else:
        flash("Management vacation week moved.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year,
                area_id=request.form.get("return_area_id")))


@bp.post("/vacation-selection/management/selection/<int:selection_id>/cancel")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_selection_cancel(selection_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.cancel_management_selection(
            selection_id,
            current_user,
            correction=request.form.get("correction"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management selection cancel"))
    else:
        flash("Management vacation week removed and bank restored.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year,
                area_id=request.form.get("return_area_id")))


@bp.post("/vacation-selection/management/split")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_split():
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.split_management_week(
            request.form.get("staffing_person_id"),
            vacation_year,
            current_user,
            selection=request.form.get("selection_id"),
        )
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management split"))
    else:
        flash("Management vacation week split into five days.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year))


@bp.route("/vacation-selection/management/pass", methods=["POST"])
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_pass():
    vacation_year = request.form.get("vacation_year")
    try:
        person = db.session.get(
            StaffingPerson,
            int(request.form.get("staffing_person_id") or 0),
        )
        vacation_service.pass_management_turn(
            vacation_year,
            request.form.get("area_unit_id"),
            person,
            current_user,
            administrative=request.form.get("administrative") == "1",
        )
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management pass"))
    else:
        flash("Management vacation turn advanced.", "success")
    return redirect(
        url_for("neostaffing.vacation_management", year=vacation_year)
    )


@bp.route("/vacation-selection/union")
@neostaffing_app_required(permission_key=VACATION_SELECTION_VIEW_PERMISSION)
def vacation_union_calendars():
    vacation_year = _vacation_year_arg()
    try:
        owner_changes = vacation_service.reconcile_union_calendar_owners(
            vacation_year
        )
        if owner_changes:
            db.session.commit()
    except (ValueError, IntegrityError):
        db.session.rollback()
    return render_template(
        "neostaffing/vacation_union.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        vacation=vacation_service.union_calendars_context(
            vacation_year,
            current_user,
        ),
        vacation_years=_vacation_year_options(vacation_year),
    )


@bp.post("/vacation-selection/union/<int:calendar_id>/carry-forward")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_calendar_carry_forward(calendar_id):
    try:
        created = vacation_service.carry_forward_official_calendar(
            calendar_id, current_user
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union calendar carry forward"))
        return redirect(url_for("neostaffing.vacation_union_calendars"))
    flash(f"Created {created.name} for {created.vacation_year}.", "success")
    return redirect(
        url_for(
            "neostaffing.vacation_union_calendars",
            year=created.vacation_year,
        )
    )


@bp.get("/vacation-selection/union/<int:calendar_id>/view")
@neostaffing_app_required(permission_key=VACATION_SELECTION_VIEW_PERMISSION)
def vacation_union_calendar_view(calendar_id):
    try:
        calendar = vacation_service.view_union_calendar_context(
            calendar_id, current_user
        )
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("neostaffing.vacation_union_calendars"))
    return render_template(
        "neostaffing/vacation_union_view.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        view=calendar,
    )


@bp.post("/vacation-selection/union/<int:calendar_id>/select")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_select(calendar_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.add_union_week(
            calendar_id,
            request.form.get("staffing_person_id"),
            vacation_year,
            request.form.get("week_ending"),
            request.form.get("bank_type"),
            current_user,
            capacity_override=request.form.get("capacity_override"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union select"))
    else:
        flash("Union vacation week reserved.", "success")
    return redirect(url_for("neostaffing.vacation_union_calendars", year=vacation_year))


@bp.post("/vacation-selection/union/<int:calendar_id>/split")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_split(calendar_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.split_union_optional_week(
            calendar_id,
            request.form.get("staffing_person_id"),
            vacation_year,
            current_user,
            selection=request.form.get("selection_id"),
        )
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union split"))
    else:
        flash("Optional Week split into five vacation days.", "success")
    return redirect(url_for("neostaffing.vacation_union_calendars", year=vacation_year))


@bp.post("/vacation-selection/split-day/schedule")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_split_day_schedule():
    vacation_year = request.form.get("vacation_year")
    program = request.form.get("program")
    try:
        vacation_service.schedule_split_vacation_day(
            request.form.get("conversion_id"),
            request.form.get("vacation_date"),
            current_user,
            capacity_override=request.form.get("capacity_override"),
        )
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation split day schedule"))
    else:
        flash("Split vacation day scheduled.", "success")
    return redirect(_vacation_program_url(program, vacation_year))


@bp.post("/vacation-selection/split-day/<int:day_id>/cancel")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_split_day_cancel(day_id):
    vacation_year = request.form.get("vacation_year")
    program = request.form.get("program")
    try:
        vacation_service.cancel_split_vacation_day(day_id, current_user)
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation split day cancel"))
    else:
        flash("Split vacation day removed.", "success")
    return redirect(_vacation_program_url(program, vacation_year))


@bp.post("/vacation-selection/day/schedule")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_day_schedule():
    vacation_year = request.form.get("vacation_year")
    program = request.form.get("program")
    try:
        vacation_service.schedule_vacation_entitlement_day(
            request.form.get("staffing_person_id"),
            request.form.get("vacation_date"),
            request.form.get("item_type"),
            current_user,
            program=program,
            entitlement_id=request.form.get("entitlement_id"),
            capacity_override=request.form.get("capacity_override"),
        )
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation day schedule"))
    else:
        flash("Vacation day scheduled.", "success")
    return redirect(_vacation_program_url(program, vacation_year))


@bp.post("/vacation-selection/day/<int:day_id>/cancel")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_day_cancel(day_id):
    vacation_year = request.form.get("vacation_year")
    program = request.form.get("program")
    try:
        vacation_service.cancel_vacation_entitlement_day(day_id, current_user)
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation day cancel"))
    else:
        flash("Vacation day removed; entitlement restored.", "success")
    return redirect(_vacation_program_url(program, vacation_year))


@bp.post("/vacation-selection/management/availability")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_availability():
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.schedule_management_availability_day(
            request.form.get("staffing_person_id"),
            request.form.get("availability_date"),
            request.form.get("item_type"),
            current_user,
        )
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management availability"))
    else:
        flash("Management availability updated.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year,
                            area_id=request.form.get("return_area_id")))


@bp.post("/vacation-selection/management/availability/<int:day_id>/remove")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_availability_remove(day_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.cancel_management_availability_day(day_id, current_user)
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management availability remove"))
    else:
        flash("Management availability entry removed.", "success")
    return redirect(url_for("neostaffing.vacation_management", year=vacation_year,
                            area_id=request.form.get("return_area_id")))


@bp.post("/vacation-selection/split-week/<int:conversion_id>/recombine")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_split_week_recombine(conversion_id):
    vacation_year = request.form.get("vacation_year")
    program = request.form.get("program")
    try:
        vacation_service.recombine_split_vacation_week(conversion_id, current_user)
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation split week recombine"))
    else:
        flash("Five split days recombined into one unused vacation week.", "success")
    return redirect(_vacation_program_url(program, vacation_year))


@bp.post("/vacation-selection/union/selection/<int:selection_id>/review")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_selection_review(selection_id):
    vacation_year = request.form.get("vacation_year")
    try:
        decision = str(request.form.get("decision") or "").strip().casefold()
        if decision not in {"approve", "deny"}:
            raise ValueError("Choose Approve or Deny.")
        vacation_service.review_union_selection(
            selection_id,
            decision == "approve",
            current_user,
            capacity_override=request.form.get("capacity_override"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union selection review"))
    else:
        flash("Union vacation selection reviewed.", "success")
    return redirect(url_for("neostaffing.vacation_union_calendars", year=vacation_year))


@bp.post("/vacation-selection/union/selection/<int:selection_id>/cancel")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_selection_cancel(selection_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.cancel_union_selection(
            selection_id,
            current_user,
            correction=request.form.get("correction"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union selection cancel"))
    else:
        flash("Union vacation selection cancelled.", "success")
    return redirect(url_for("neostaffing.vacation_union_calendars", year=vacation_year))


@bp.post("/vacation-selection/union/selection/<int:selection_id>/move")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_selection_move(selection_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.move_union_selection(
            selection_id,
            request.form.get("requested_week_ending"),
            current_user,
            capacity_override=request.form.get("capacity_override"),
        )
        db.session.commit()
    except (TypeError, ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union selection move"))
    else:
        flash("Union vacation week moved.", "success")
    return redirect(
        url_for("neostaffing.vacation_union_calendars", year=vacation_year)
    )


@bp.route("/vacation-selection/union/new", methods=["GET", "POST"])
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_calendar_new():
    vacation_year = _vacation_year_arg()
    if request.method == "POST":
        vacation_year = request.form.get("vacation_year")
        try:
            calendar = vacation_service.create_union_calendar(
                request.form,
                current_user,
            )
            db.session.commit()
        except (ValueError, IntegrityError) as error:
            db.session.rollback()
            message = safe_mutation_error(error, "create Union vacation calendar")
            if g.get("contextual_form_key"):
                return contextual_form_error(error, message, 400)
            return _render_vacation_union_editor(None, vacation_year, form_error=message)
        else:
            flash("Union vacation calendar created.", "success")
            return redirect(
                url_for(
                    "neostaffing.vacation_union_calendar_edit",
                    calendar_id=calendar.id,
                )
            )
    return _render_vacation_union_editor(None, vacation_year)


@bp.route(
    "/vacation-selection/union/<int:calendar_id>/edit",
    methods=["GET", "POST"],
)
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_calendar_edit(calendar_id):
    calendar = db.session.get(StaffingVacationUnionCalendar, calendar_id)
    if not calendar:
        flash("The selected Union vacation calendar was not found.", "error")
        return redirect(url_for("neostaffing.vacation_union_calendars"))
    if request.method == "POST":
        try:
            vacation_service.update_union_calendar(
                calendar,
                request.form,
                current_user,
            )
            db.session.commit()
        except (ValueError, IntegrityError) as error:
            db.session.rollback()
            message = safe_mutation_error(error, "edit Union vacation calendar")
            if g.get("contextual_form_key"):
                return contextual_form_error(error, message, 400)
            return _render_vacation_union_editor(calendar, calendar.vacation_year, form_error=message)
        else:
            flash("Union vacation calendar updated.", "success")
            return redirect(
                url_for(
                    "neostaffing.vacation_union_calendar_edit",
                    calendar_id=calendar.id,
                )
            )
    return _render_vacation_union_editor(calendar, calendar.vacation_year)


@bp.post("/vacation-selection/union/<int:calendar_id>/delete")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_calendar_delete(calendar_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.delete_union_calendar(calendar_id, current_user)
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union calendar delete"))
    else:
        flash("Union vacation calendar deleted; employee selections were preserved.", "success")
    return redirect(
        url_for("neostaffing.vacation_union_calendars", year=vacation_year)
    )


@bp.post("/vacation-selection/union/<int:calendar_id>/shares")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_calendar_shares(calendar_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.update_view_calendar_shares(
            calendar_id,
            request.form.getlist("recipient_user_ids"),
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union calendar shares"))
    else:
        flash("View Only calendar sharing updated.", "success")
    return redirect(
        url_for("neostaffing.vacation_union_calendar_edit", calendar_id=calendar_id)
    )


@bp.get("/vacation-selection/union/share-search")
@neostaffing_app_required(permission_key=VACATION_SELECTION_VIEW_PERMISSION)
def vacation_union_share_search():
    rows = vacation_service.search_management_calendar_users(
        request.args.get("q"), exclude_user_id=current_user.id
    )
    return jsonify(
        {
            "results": [
                {
                    "user_id": row["user"].id,
                    "employee_id": getattr(row["person"], "employee_id", None)
                    or row["user"].employee_id
                    or "",
                    "name": getattr(row["person"], "full_name", None)
                    or row["user"].full_name,
                }
                for row in rows
            ]
        }
    )


@bp.post("/vacation-selection/union/<int:calendar_id>/copy")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_calendar_copy(calendar_id):
    vacation_year = request.form.get("vacation_year")
    try:
        copied = vacation_service.copy_shared_view_calendar(
            calendar_id, request.form.get("name"), current_user
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union calendar copy"))
    else:
        flash("Independent View Only calendar created from shared scope.", "success")
        return redirect(
            url_for(
                "neostaffing.vacation_union_calendar_edit", calendar_id=copied.id
            )
        )
    return redirect(
        url_for("neostaffing.vacation_union_calendars", year=vacation_year)
    )


@bp.get("/vacation-selection/union/admin")
@neostaffing_app_required(permission_key=VACATION_SELECTION_VIEW_PERMISSION)
def vacation_union_calendar_admin():
    try:
        admin = vacation_service.union_calendar_admin_context(current_user)
        owner_changes = vacation_service.reconcile_union_calendar_owners()
        if owner_changes:
            db.session.commit()
            admin = vacation_service.union_calendar_admin_context(current_user)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("neostaffing.vacation_union_calendars"))
    return render_template(
        "neostaffing/vacation_union_admin.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        admin=admin,
    )


@bp.post("/vacation-selection/union/<int:calendar_id>/reset")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_union_calendar_reset(calendar_id):
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.reset_union_vacation_calendar(
            calendar_id, vacation_year, current_user
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation union calendar reset"))
    else:
        flash("Official Union calendar reset to its fresh-year state.", "success")
    return redirect(url_for("neostaffing.vacation_union_calendar_admin"))


@bp.post("/vacation-selection/management/reset")
@neostaffing_app_required(permission_key=VACATION_SELECTION_EDIT_PERMISSION)
def vacation_management_reset():
    vacation_year = request.form.get("vacation_year")
    try:
        vacation_service.reset_management_vacation_area(
            request.form.get("area_unit_id"),
            vacation_year,
            current_user,
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update vacation management reset"))
    else:
        flash("Management calendar reset to its fresh-year state.", "success")
    return redirect(
        url_for("neostaffing.vacation_management", year=vacation_year)
    )


@bp.route("/settings")
@neostaffing_app_required()
def settings():
    contract = vacation_service.qualifying_holiday_settings(current_user)
    return render_template(
        "neostaffing/settings.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        holidays=contract["holidays"],
        can_edit_settings=(
            contract["can_edit"] and user_can(SETTINGS_EDIT_PERMISSION)
        ),
        holiday_month_choices=contract["month_choices"],
        holiday_weekday_choices=contract["weekday_choices"],
        holiday_occurrence_choices=contract["occurrence_choices"],
        holiday_rule_label=contract["rule_label"],
    )


@bp.route("/settings/floating-holidays", methods=["POST"])
@neostaffing_app_required(permission_key=SETTINGS_EDIT_PERMISSION)
def save_floating_holiday_setting():
    try:
        vacation_service.save_qualifying_holiday(
            request.form.get("holiday_id"),
            name=request.form.get("name"),
            user=current_user,
            rule_type=request.form.get("rule_type"),
            month=request.form.get("month"),
            day_of_month=request.form.get("day_of_month"),
            weekday=request.form.get("weekday"),
            occurrence=request.form.get("occurrence"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "save floating holiday settings"))
    else:
        flash("Floating Holiday rule saved.", "success")
    return redirect(url_for("neostaffing.settings"))


@bp.route("/settings/floating-holidays/<int:holiday_id>/delete", methods=["POST"])
@neostaffing_app_required(permission_key=SETTINGS_EDIT_PERMISSION)
def delete_floating_holiday_setting(holiday_id):
    try:
        vacation_service.delete_qualifying_holiday(holiday_id, current_user)
        db.session.commit()
    except ValueError as error:
        db.session.rollback()
        flash_form_error(error, str(error))
    else:
        flash("Floating Holiday rule removed; existing earned awards were preserved.", "success")
    return redirect(url_for("neostaffing.settings"))


@bp.route("/permissions", methods=["GET", "POST"])
@login_required
def permissions():
    from app.services.account_scope_runtime import scoped_active
    if scoped_active():
        from app.auth.scoped_access import scoped_permissions
        return scoped_permissions('neostaffing')
    @neostaffing_app_required()
    def legacy_redirect():
        return redirect(url_for("auth.permission_rules"), code=303)
    return legacy_redirect()


@bp.route("/people/<int:person_id>/assign-work-area", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def people_assign_work_area(person_id):
    try:
        staffing_service.assign_work_area(
            _get_person(person_id),
            _get_unit(request.form.get("work_area_unit_id")),
            expected_version=request.form.get("expected_assignment_version"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash(safe_mutation_error(error, "assign a work area"), "error")
    else:
        flash("Work area assignment updated.", "success")
    if request.form.get("return_board") == "1":
        return redirect(url_for("neostaffing.board"))
    return redirect(_people_return_url(person_id))


@bp.route("/people/<int:person_id>/clear-work-area", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def people_clear_work_area(person_id):
    try:
        staffing_service.clear_work_assignment(_get_person(person_id), request.form.get("work_area_unit_id") or request.form.get("work_area_id"),
            expected_version=request.form.get("expected_assignment_version"))
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash(safe_mutation_error(error, "clear a work area"), "error")
    else:
        flash("Work area assignment cleared.", "success")
    return redirect(_people_return_url(person_id))


@bp.route("/people/bulk-work-area", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_BULK_ACTIONS_PERMISSION)
def people_bulk_work_area():
    action = request.form.get("bulk_action", "").strip()
    try:
        work_area = None
        if action in {"assign", "move"}:
            work_area = _get_unit(request.form.get("work_area_unit_id"))
        elif action == "clear" and request.form.get("work_area_id"):
            work_area = _get_unit(request.form.get("work_area_id"))
        result = staffing_service.bulk_update_work_area_assignments(
            request.form.getlist("person_ids"),
            action,
            work_area,
            expected_versions={pid: request.form.get(f"expected_assignment_version_{pid}")
                               for pid in request.form.getlist("person_ids")},
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update work area assignments"))
    else:
        flash(f"Bulk work-area action updated {result['updated']} people.", "success")
        if result["skipped"]:
            flash(
                "Skipped management classifications: " + ", ".join(result["skipped"]),
                "warning",
            )
        if result["missing"]:
            flash("Skipped missing people: " + ", ".join(result["missing"]), "warning")
    return redirect(_people_return_url())


@bp.route("/app-management/hierarchy")
@neostaffing_app_required(permission_key=HIERARCHY_VIEW_PERMISSION)
def hierarchy():
    return _render_org_chart()


def _render_org_chart(*, rejected_unit_id=None, unit_error=None, unit_field=None):
    app_role = get_user_app_role(current_user, "neostaffing")
    selected_unit_id = next((request.args.get(key, "").strip() for key in
        ("unit_id", "work_area_id", "department_id", "operation_id", "sort_id")
        if request.args.get(key, "").strip()), "")
    scope = workspace.workspace_scope(current_user)
    if rejected_unit_id is not None:
        selected_unit_id = str(rejected_unit_id)
    if not selected_unit_id and scope["selected"]:
        selected_unit_id = str(scope["selected"].id)
    management = staffing_service.management_org_chart_context(
        request.args.get("person_id", "").strip(), selected_unit_id)
    units = management["units"]
    units_by_id = {unit.id: unit for unit in units}
    selected = management["selected_unit"]
    structure_view = rejected_unit_id is not None or request.args.get("view") == "structure" or request.endpoint == "neostaffing.hierarchy"
    can_edit_structure = user_can(ORG_CHART_EDIT_STRUCTURE_PERMISSION)
    if structure_view:
        while selected and not (selected.active or can_edit_structure):
            selected = units_by_id.get(selected.parent_id)
        if not selected and selected_unit_id:
            roots = [unit for unit in units if unit.unit_type == "sort" and (unit.active or can_edit_structure)]
            selected = scope["sort"] if scope["sort"] in roots else next(iter(roots), None)
        management["selected_unit"] = selected
    return _workspace_view(
        "neostaffing/org_chart.html",
        app_role=app_role,
        management=management,
        breadcrumb_unit=selected,
        can_direct_edit=bool(user_can(MANAGEMENT_ASSIGN_PERMISSION) and
            staffing_service.can_user_directly_edit_reporting_relationship(current_user, app_role)),
        can_edit_structure=can_edit_structure,
        sorts=[unit for unit in units if unit.unit_type == "sort"],
        operations=[unit for unit in units if unit.unit_type == "operation"],
        work_area_parents=[unit for unit in units if unit.unit_type in {"department", "operation"}],
        unit_type_labels=staffing_service.UNIT_TYPE_LABELS,
        classification_labels=staffing_service.CLASSIFICATION_LABELS,
        employee_status_labels=staffing_service.EMPLOYEE_STATUS_LABELS,
        unit_path=staffing_service.unit_path,
        structure_view=structure_view,
        structure_sort=staffing_service.assignment_service.sort_of(selected, units_by_id) if selected else scope["sort"],
        can_edit_planned_staffing=user_can(PLANNED_STAFFING_EDIT_PERMISSION),
        selected_unit_version=staffing_service.entity_version(selected),
        unit_draft=request.form if unit_error and selected and selected.id == rejected_unit_id else None,
        unit_error=unit_error,
        unit_field=unit_field,
    )


@bp.route(
    "/app-management/reporting/<int:person_id>/update",
    methods=["POST"],
)
@neostaffing_app_required(permission_key=MANAGEMENT_ASSIGN_PERMISSION)
def update_reporting_relationship(person_id):
    app_role = get_user_app_role(current_user, "neostaffing")
    if not staffing_service.can_user_directly_edit_reporting_relationship(
        current_user,
        app_role,
    ):
        flash(
            "Direct Reports To changes require an eligible FT Supervisor, Manager, Division Manager, or Grandmaster.",
            "error",
        )
        return redirect(
            url_for(
                "neostaffing.org_chart",
                view="management",
                person_id=person_id,
                unit_id=request.form.get("return_unit_id", type=int),
            )
        )
    try:
        staffing_service.update_reporting_relationship(
            person_id,
            request.form.get("reports_to_person_id"),
            request.form.get("expected_revision"),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "update reporting relationship"))
    else:
        flash("Reports To updated.", "success")
    return redirect(
        url_for(
            "neostaffing.org_chart",
            view="management",
            person_id=person_id,
            unit_id=request.form.get("return_unit_id", type=int),
        )
    )


@bp.route("/app-management/hierarchy/units", methods=["POST"])
@neostaffing_app_required(permission_key=ORG_CHART_EDIT_STRUCTURE_PERMISSION)
def create_unit():
    return _mutate(
        lambda: staffing_service.create_unit(request.form),
        "Staffing unit added.",
        "neostaffing.org_chart",
        _org_chart_return_values(),
    )


@bp.route("/app-management/hierarchy/units/<int:unit_id>/update", methods=["POST"])
@neostaffing_app_required(permission_key=ORG_CHART_EDIT_STRUCTURE_PERMISSION)
def update_unit(unit_id):
    unit = db.session.get(StaffingUnit, unit_id, populate_existing=True, with_for_update=True)
    try:
        if not unit:
            raise ValueError("Select an existing Staffing unit.")
        expected = request.form.get("expected_version")
        if expected is not None and expected != staffing_service.entity_version(unit):
            raise ValueError("This Staffing unit changed. Review the current values before saving.")
        normalized = staffing_service.validated_unit_update_values(unit, request.form)
        if normalized["parent_id"] != unit.parent_id:
            mutation = management_review_service.unit_update_mutation(unit, normalized)
            review = management_review_service.prepare_management_relationship_review(
                mutation
            )
            if review["required"]:
                if not _can_directly_change_management_relationships():
                    raise ValueError(
                        "Direct management relationship changes require an eligible FT Supervisor, "
                        "Manager, Division Manager, or Grandmaster."
                    )
                return _render_management_relationship_review(
                    review,
                    "neostaffing.org_chart",
                    _org_chart_return_values(unit.id),
                )
        staffing_service.update_unit(unit, request.form)
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        return _render_org_chart(rejected_unit_id=unit_id,
            unit_error=safe_mutation_error(error, "update Staffing unit"),
            unit_field=getattr(error, "field", None)), 409
    else:
        flash_form_feedback("staffing-structure", "Staffing unit updated.")
    return redirect(
        url_for("neostaffing.org_chart", **_org_chart_return_values(unit_id))
    )


@bp.route("/app-management/hierarchy/units/<int:unit_id>/toggle-active", methods=["POST"])
@neostaffing_app_required(permission_key=ORG_CHART_EDIT_STRUCTURE_PERMISSION)
def toggle_unit_active(unit_id):
    unit = _get_unit(unit_id)

    def toggle():
        unit.active = not unit.active

    return _mutate(
        toggle,
        "Staffing unit status updated.",
        "neostaffing.org_chart",
        _org_chart_return_values(unit.id),
    )


@bp.route("/app-management/hierarchy/units/<int:unit_id>/delete", methods=["POST"])
@neostaffing_app_required(permission_key=ORG_CHART_EDIT_STRUCTURE_PERMISSION)
def delete_unit(unit_id):
    unit = _get_unit(unit_id)
    return _mutate(
        lambda: staffing_service.delete_unit(unit),
        "Staffing unit deleted.",
        "neostaffing.org_chart",
        {"view": "structure", "unit_id": unit.parent_id or 0},
        failure_values={"view": "structure", "unit_id": unit.id},
    )


@bp.route("/app-management/required-headcount")
@neostaffing_app_required(permission_key=ORG_CHART_VIEW_PERMISSION)
def required_headcount():
    return _redirect_legacy_scope_to_org_chart()


@bp.route("/app-management/planned-staffing")
@neostaffing_app_required(permission_key=ORG_CHART_VIEW_PERMISSION)
def planned_staffing():
    return _redirect_legacy_scope_to_org_chart()


@bp.route("/app-management/required-headcount/<int:unit_id>/update", methods=["POST"])
@bp.route("/app-management/planned-staffing/<int:unit_id>/update", methods=["POST"])
@neostaffing_app_required(permission_key=PLANNED_STAFFING_EDIT_PERMISSION)
def update_planned_staffing(unit_id):
    unit = db.session.get(StaffingUnit, unit_id, populate_existing=True, with_for_update=True)
    try:
        if not unit:
            raise ValueError("Select an existing Staffing unit.")
        expected = request.form.get("expected_version")
        if expected is not None and expected != staffing_service.entity_version(unit):
            raise ValueError("This Staffing unit changed. Review the current values before saving.")
        staffing_service.update_required_headcount(unit, request.form.get("required_headcount"))
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        message = safe_mutation_error(error, "update planned staffing")
        flash_form_error(error, message)
    else:
        flash("Planned staffing updated.", "success")

    return redirect(url_for("neostaffing.org_chart", **_org_chart_return_values(unit_id)))


@bp.route("/app-management/people")
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def people_management():
    return redirect(url_for("neostaffing.people", **request.args))


@bp.route("/app-management/people", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def create_person():
    creation_flow = request.form.get("creation_flow", "").strip().lower()
    inline = request.form.get("inline_create") == "1"
    shared = request.form.get("shared_editor") == "1"
    try:
        person = staffing_service.create_person(request.form)
        if creation_flow == "management":
            if person.classification not in staffing_service.MANAGEMENT_CLASSIFICATIONS:
                raise staffing_service.PersonFieldError("classification", "Add Management requires a management classification.")
            raw_unit_ids = request.form.getlist("initial_assignment_unit_ids")
            assignment_field = "initial_assignment_unit_ids"
        elif creation_flow == "employee":
            if person.classification not in staffing_service.WRITABLE_NON_MANAGEMENT_CLASSIFICATIONS:
                raise staffing_service.PersonFieldError("classification", "Add Employee requires a writable employee classification.")
            assignment_field = "initial_work_area_unit_id"
            work_area_id = request.form.get("initial_work_area_unit_id", "").strip()
            if not work_area_id:
                raise staffing_service.PersonFieldError(assignment_field, "Add Employee requires a selected Work Area.")
            raw_unit_ids = [work_area_id]
        else:
            raise ValueError("Select a valid People creation workflow.")
        try:
            unit_ids = list(dict.fromkeys(int(value) for value in raw_unit_ids if str(value).strip()))
        except (TypeError, ValueError):
            raise staffing_service.PersonFieldError(assignment_field, "Select valid initial assignment units.")
        units = (
            StaffingUnit.query.filter(
                StaffingUnit.id.in_(unit_ids or {-1}),
                StaffingUnit.active.is_(True),
            )
            .order_by(StaffingUnit.id)
            .all()
        )
        if len(units) != len(unit_ids):
            raise staffing_service.PersonFieldError(assignment_field, "Select active initial assignment units.")
        if creation_flow == "employee" and (
            len(units) != 1 or units[0].unit_type != "work_area"
        ):
            raise staffing_service.PersonFieldError(assignment_field, "Add Employee requires one active Work Area.")
        if units and person.classification not in staffing_service.NON_MANAGEMENT_CLASSIFICATIONS:
            if not user_can(MANAGEMENT_ASSIGN_PERMISSION):
                raise staffing_service.PersonFieldError(assignment_field, "You do not have permission to assign management.")
        staffing_service.person_field(assignment_field, staffing_service.create_initial_person_assignments, person, units)
        if "deice_trained" in request.form:
            raise ValueError("DEICE TRAINED is managed in NeoSubZero Deicer Management.")
        if creation_flow == "management":
            # 20C creates affiliations and formally reports only to Primary. The legacy
            # ft_supervisor_selection field is accepted for already-rendered forms.
            if person.classification == "twenty_c_full_time_supervisor":
                primary_value = (
                    request.form.get("twenty_c_primary", "").strip()
                    or request.form.get("ft_supervisor_selection", "").strip()
                )
                staffing_service.create_initial_twenty_c_affiliations(
                    person, primary_value, request.form.get("twenty_c_secondary", "").strip()
                )
            else:
                reports_to_value = request.form.get(
                    "reports_to_person_id", ""
                ).strip()
                if not reports_to_value and person.classification in {
                    "part_time_supervisor",
                    "full_time_specialist",
                }:
                    legacy_value = (
                        request.form.get("ft_supervisor_selection", "").strip()
                        or request.form.get("twenty_c_primary", "").strip()
                    )
                    if legacy_value:
                        reports_to_value = legacy_value.rsplit(":", 1)[-1]
                if reports_to_value:
                    try:
                        reports_to_person_id = int(reports_to_value)
                    except (TypeError, ValueError):
                        raise staffing_service.PersonFieldError("reports_to_person_id", "Select a valid Reports To person.")
                    reports_to_person = db.session.get(
                        StaffingPerson, reports_to_person_id
                    )
                    staffing_service.person_field("reports_to_person_id", staffing_service.update_reporting_relationship,
                        person.id,
                        getattr(reports_to_person, "id", None),
                        "none",
                    )

        if creation_flow == "employee":
            if request.form.get("require_shift_start") == "1":
                options = staffing_service.shift_flow_area_options(units[0])
                field = "shift_flow_sort_start_work_area_id"
                staffing_service.person_field(field, staffing_service._shift_flow_area,
                    request.form.get(field), {unit.id: unit for unit in options}, "Shift Start Area")
            staffing_service.create_shift_flow_plan(person, request.form, units[0])
        db.session.commit()
    except (ValueError, SQLAlchemyError) as error:
        db.session.rollback()
        message = safe_mutation_error(error, "create person")
        if inline or shared:
            return _person_validation_response(error, message)
        flash(f"Person was not created: {message}", "error")
        return redirect(_people_return_url())
    else:
        if shared:
            flash_form_feedback("staffing-editor", "Person added.")
            return jsonify(ok=True, person_id=person.id)
        flash_form_feedback(f"staffing-create-{creation_flow}", "Person added.")
        url = _people_return_url(creation_flow=creation_flow)
        if inline:
            return jsonify(ok=True, redirect_url=url)
        return redirect(url)


def _person_validation_response(error, message, field=None):
    field = field or getattr(error, "field", None)
    if not field and isinstance(error, IntegrityError) and message == "Employee ID already exists.":
        field = "employee_id"
    status = 400 if isinstance(error, ValueError) else 409 if isinstance(error, IntegrityError) else 503
    if status == 503:
        # Connection failure on commit can leave the result unknown.
        message = "The save could not be confirmed. Check the roster before retrying. Your entries are still here."
    return jsonify(ok=False, error=message, field_errors={field: message} if field else {}), status


@bp.route("/app-management/people/bulk-create", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def create_people_bulk():
    people = []
    try:
        work_area = _get_unit(request.form.get("initial_work_area_unit_id"))
        people = staffing_service.create_people_batch(
            _bulk_employee_rows(request.form.get("employee_rows")),
            work_area,
        )
        db.session.commit()
    except (ValueError, SQLAlchemyError) as error:
        db.session.rollback()
        message = safe_mutation_error(error, "create people bulk")
        if request.form.get("inline_create") == "1":
            field = "employee_rows" if isinstance(error, (ValueError, IntegrityError)) else None
            return _person_validation_response(error, message, field)
        flash(message, "error")
    else:
        flash_form_feedback("staffing-bulk", f"Added {len(people)} employees.")
        if request.form.get("inline_create") == "1":
            return jsonify(ok=True, redirect_url=_people_return_url(creation_flow="bulk"))
    return redirect(_people_return_url(creation_flow="bulk"))


def _bulk_employee_rows(raw_rows):
    columns = (
        "employee_id",
        "first_name",
        "last_name",
        "seniority_date",
        "phone_number",
        "classification",
        "employee_status",
    )
    header = (
        "employee id",
        "first name",
        "last name",
        "seniority date",
        "phone",
        "classification",
        "employee status",
    )
    rows = []
    for line_number, raw_line in enumerate(str(raw_rows or "").splitlines(), start=1):
        if not raw_line.strip():
            continue
        cells = [cell.strip() for cell in raw_line.split("\t")]
        if not rows and tuple(cell.lower() for cell in cells) == header:
            continue
        if len(cells) != len(columns):
            raise ValueError(
                f"Bulk row {line_number} must contain {len(columns)} tab-separated fields."
            )
        row = dict(zip(columns, cells))
        row["active"] = "1"
        rows.append(row)
    return rows


@bp.route("/app-management/people/<int:person_id>/update", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def update_person(person_id):
    person = _get_person(person_id)
    if request.form.get("shared_editor") == "1":
        old_classification = person.classification
        try:
            actor = current_user
            classification = request.form.get("classification")
            work_area = request.form.get("editor_work_area_id")
            if work_area or classification != old_classification:
                from app.services.neostaffing_write_authority import lock_staffing_write_authority

                permissions = [PEOPLE_EDIT_PERMISSION]
                if work_area and staffing_service.is_management_classification(classification):
                    permissions.append(MANAGEMENT_ASSIGN_PERMISSION)
                try:
                    actor = lock_staffing_write_authority(actor, permissions)
                except ValueError:
                    raise PermissionError("Session changed. Sign in again before saving.") from None
                if not user_has_app_access(actor, "neostaffing") or not user_can(PEOPLE_EDIT_PERMISSION, actor):
                    raise PermissionError("You no longer have permission to edit employees.")
            target = staffing_service.save_employee_editor(person, request.form, actor=actor)
            db.session.commit()
        except PermissionError as error:
            db.session.rollback()
            return jsonify(ok=False, error=str(error)), 403
        except (ValueError, SQLAlchemyError) as error:
            db.session.rollback()
            return _person_validation_response(error, safe_mutation_error(error, "save employee"))
        changed_classification = old_classification != person.classification
        flash_form_feedback("staffing-editor", "Classification saved." if changed_classification else "Employee saved.")
        redirect_url = None
        if changed_classification or target is not None:
            scope = {f"{target.unit_type}_id": target.id} if target else {"sort_id": ""}
            redirect_url = url_for("neostaffing.people", person_id=person.id, inspect="1",
                classification=person.classification, **scope)
        return jsonify(ok=True, person_id=person.id, redirect_url=redirect_url)
    return _mutate_to_people(
        lambda: staffing_service.update_person(person, request.form, allow_classification_change=False),
        "Person updated.",
        person_id,
    )


@bp.route("/app-management/people/<int:person_id>/toggle-active", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def toggle_person_active(person_id):
    person = _get_person(person_id)
    return _mutate_to_people(
        lambda: staffing_service.toggle_person_active(person),
        "Person status updated.",
        person_id,
    )


@bp.route("/app-management/people/<int:person_id>/delete", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def delete_person(person_id):
    from app.services import neostaffing_employee_recovery as recovery
    try:
        backup=recovery.delete_employee(current_user,person_id,request.form)
        recovery_id,expires_at=backup.id,backup.expires_at
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        status=409 if isinstance(error,recovery.RecoveryConflict) else 400
        message = safe_mutation_error(error,'delete employee') if isinstance(error,(ValueError,SQLAlchemyError)) else 'Deletion failed. Nothing was deleted; your entries are preserved. Please retry or contact an administrator.'
        if not isinstance(error,(ValueError,SQLAlchemyError)):
            current_app.logger.error('Employee deletion failed: %s',type(error).__name__)
        return jsonify(ok=False,error=message),status
    from app.services.neostaffing_employee_recovery_worker import notify_recovery_worker
    notify_recovery_worker(current_app._get_current_object())
    flash('Employee deleted. Authorized administrators can restore it from Employee Recovery for 24 hours.','success')
    return jsonify(ok=True,recovery_id=recovery_id,expires_at=expires_at.isoformat()+'Z')


@bp.route('/app-management/employee-recovery',methods=['GET'])
@neostaffing_app_required(minimum_role='master')
def employee_recovery():
    from app.services import neostaffing_employee_recovery as recovery
    try:
        rows,page,has_next=recovery.recovery_list(current_user,page=max(1,request.args.get('page',1,type=int)))
    except (ValueError,SQLAlchemyError) as error:
        db.session.rollback()
        return safe_mutation_error(error,'open employee recovery'),403
    response=current_app.make_response(render_template('neostaffing/employee_recovery.html',recoveries=rows,page=page,has_next=has_next))
    response.headers['Cache-Control']='no-store, private'
    return response


@bp.route('/app-management/employee-recovery/<recovery_id>/restore',methods=['POST'])
@neostaffing_app_required(minimum_role='master')
def restore_employee(recovery_id):
    from app.services import neostaffing_employee_recovery as recovery
    try:
        person_id=recovery.restore_employee(current_user,recovery_id)
        db.session.commit()
    except Exception as error:
        db.session.rollback()
        message=safe_mutation_error(error,'restore employee') if isinstance(error,(ValueError,SQLAlchemyError)) else 'Restore failed. No employee records were changed. Please retry or contact an administrator.'
        if not isinstance(error,(ValueError,SQLAlchemyError)):
            current_app.logger.error('Employee restore failed: %s',type(error).__name__)
        return jsonify(ok=False,error=message),409 if isinstance(error,recovery.RecoveryConflict) else 400
    return jsonify(ok=True,person_id=person_id)


@bp.route("/app-management/work-assignments")
@neostaffing_app_required(permission_key=PEOPLE_VIEW_PERMISSION)
def work_assignments():
    return redirect(url_for("neostaffing.people", **request.args))


@bp.route("/app-management/work-assignments/assign", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def assign_work_area():
    return _mutate(
        lambda: staffing_service.assign_work_area(
            _get_person(request.form.get("person_id")),
            _get_unit(request.form.get("work_area_unit_id")),
            request.form.get("effective_date"),
            expected_version=request.form.get("expected_assignment_version"),
        ),
        "Work assignment updated.",
        "neostaffing.work_assignments",
    )


@bp.route("/app-management/work-assignments/<int:person_id>/clear", methods=["POST"])
@neostaffing_app_required(permission_key=PEOPLE_EDIT_PERMISSION)
def clear_work_assignment(person_id):
    person = _get_person(person_id)
    return _mutate(
        lambda: staffing_service.clear_work_assignment(person, request.form.get("work_area_unit_id"),
            expected_version=request.form.get("expected_assignment_version")),
        "Work assignment deactivated.",
        "neostaffing.work_assignments",
    )


@bp.route("/app-management/management-assignments")
@neostaffing_app_required(permission_key=ORG_CHART_VIEW_PERMISSION)
def management_assignments():
    return redirect(url_for("neostaffing.org_chart", **request.args))


@bp.route("/app-management/management-assignments", methods=["POST"])
@neostaffing_app_required(permission_key=MANAGEMENT_ASSIGN_PERMISSION)
def create_management_assignment():
    redirect_endpoint, redirect_values = _management_assignment_return_target()
    try:
        mutation = management_review_service.assignment_add_mutation(
            request.form.get("person_id"),
            request.form.get("unit_id"),
            request.form.get("leadership_level"),
        )
        staffing_service.create_leadership_assignment(
            _get_person(mutation["person_id"]),
            _get_unit(mutation["unit_id"]),
            mutation["leadership_level"],
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "create management assignment"))
    else:
        flash("Management assignment added.", "success")
    return redirect(url_for(redirect_endpoint, **(redirect_values or {})))


@bp.route("/app-management/management-assignments/<int:assignment_id>/delete", methods=["POST"])
@neostaffing_app_required(permission_key=MANAGEMENT_ASSIGN_PERMISSION)
def delete_management_assignment(assignment_id):
    assignment = db.session.get(StaffingLeadershipAssignment, assignment_id)
    if not assignment:
        flash("Management assignment was not found.", "error")
        return redirect(url_for("neostaffing.management_assignments"))
    redirect_endpoint, redirect_values = _management_assignment_return_target()
    try:
        staffing_service.delete_leadership_assignment(assignment)
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "delete management assignment"))
    else:
        flash("Management assignment deactivated.", "success")
    return redirect(url_for(redirect_endpoint, **(redirect_values or {})))


@bp.route("/app-management/management-review/apply", methods=["POST"])
@neostaffing_app_required(permission_key=ORG_CHART_VIEW_PERMISSION)
def apply_management_relationship_review():
    redirect_endpoint, redirect_values = _review_return_target()
    try:
        mutation = _review_mutation_from_form()
        permission_key = (
            ORG_CHART_EDIT_STRUCTURE_PERMISSION
            if mutation["kind"] == "update_unit"
            else MANAGEMENT_ASSIGN_PERMISSION
        )
        if not user_can(permission_key):
            raise ValueError("You do not have permission to apply this operational change.")
        if not _can_directly_change_management_relationships():
            raise ValueError(
                "Direct management relationship changes require an eligible FT Supervisor, "
                "Manager, Division Manager, or Grandmaster."
            )
        management_review_service.apply_management_relationship_review(
            mutation,
            request.form.get("review_revision"),
            _management_review_decisions(),
        )
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        flash_form_error(error, safe_mutation_error(error, "apply management relationship review"))
    else:
        flash("Operational assignment and Reports To review applied.", "success")
    return redirect(url_for(redirect_endpoint, **(redirect_values or {})))


def _can_directly_change_management_relationships():
    return bool(
        staffing_service.can_user_directly_edit_reporting_relationship(
            current_user,
            get_user_app_role(current_user, "neostaffing"),
        )
    )


def _render_management_relationship_review(
    review,
    return_endpoint,
    return_values=None,
):
    return render_template(
        "neostaffing/management_relationship_review.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        review=review,
        return_endpoint=return_endpoint,
        return_values=return_values or {},
        cancel_url=url_for(return_endpoint, **(return_values or {})),
        classification_labels=staffing_service.CLASSIFICATION_LABELS,
        unit_type_labels=staffing_service.UNIT_TYPE_LABELS,
    )


def _management_assignment_return_target():
    return_unit_id = request.form.get("return_unit_id", "").strip()
    if request.form.get("return_people", "").strip():
        return "neostaffing.people", {
            key: request.form.get(key, "").strip()
            for key in (
                "sort_id",
                "operation_id",
                "department_id",
                "work_area_id",
                "classification",
                "employee_status",
                "active",
                "assignment_status",
                "search",
                "page",
                "per_page",
                "leadership_only",
            )
            if request.form.get(key, "").strip()
        }
    if return_unit_id:
        return "neostaffing.org_chart", {"unit_id": return_unit_id}
    return "neostaffing.management_assignments", {}


def _review_return_target():
    endpoint = request.form.get("return_endpoint", "").strip()
    allowed_keys = {
        "neostaffing.people": {
            "sort_id",
            "operation_id",
            "department_id",
            "work_area_id",
            "classification",
            "employee_status",
            "active",
            "assignment_status",
            "search",
            "page",
            "per_page",
            "leadership_only",
        },
        "neostaffing.org_chart": {"unit_id"},
        "neostaffing.management_assignments": set(),
    }
    if endpoint not in allowed_keys:
        endpoint = "neostaffing.org_chart"
    values = {
        key.removeprefix("return_value_"): value.strip()
        for key, value in request.form.items()
        if key.startswith("return_value_")
        and key.removeprefix("return_value_") in allowed_keys[endpoint]
        and value.strip()
    }
    return endpoint, values


def _review_mutation_from_form():
    kind = request.form.get("kind", "").strip()
    if kind == "add_assignment":
        return management_review_service.assignment_add_mutation(
            request.form.get("person_id"),
            request.form.get("unit_id"),
            request.form.get("leadership_level"),
        )
    if kind == "remove_assignment":
        return management_review_service.assignment_remove_mutation(
            request.form.get("assignment_id")
        )
    if kind != "update_unit":
        raise ValueError("Unsupported management relationship review.")
    unit = _get_unit(request.form.get("unit_id"))
    normalized = staffing_service.validated_unit_update_values(unit, request.form)
    return management_review_service.unit_update_mutation(unit, normalized)


def _management_review_decisions():
    decisions = {}
    for raw_person_id in request.form.getlist("affected_person_ids"):
        try:
            person_id = int(raw_person_id)
        except (TypeError, ValueError):
            raise ValueError("Invalid management relationship review person.")
        raw_action = request.form.get(f"relationship_action_{person_id}", "").strip()
        target_id = None
        if raw_action.startswith("target:"):
            action = "change"
            target_id = raw_action.partition(":")[2]
        elif raw_action == "different":
            action = "change"
            target_id = request.form.get(f"different_reports_to_{person_id}")
        elif raw_action == "keep":
            action = "keep"
        else:
            raise ValueError("Choose a Reports To decision for every affected person.")
        decisions[person_id] = {
            "action": action,
            "reports_to_person_id": target_id,
            "expected_revision": request.form.get(
                f"relationship_revision_{person_id}",
                "",
            ).strip(),
        }
    return decisions


def _mutate(callback, success_message, redirect_endpoint, redirect_values=None, *, failure_values=None):
    try:
        callback()
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        message = safe_mutation_error(error, "save Staffing changes")
        flash_form_error(error, message)
        if failure_values is not None:
            redirect_values = failure_values
    else:
        flash(success_message, "success")
    return redirect(url_for(redirect_endpoint, **(redirect_values or {})))


def _org_chart_return_values(default_unit_id=None):
    """Keep the selected tree unit stable after an Org Chart mutation."""
    unit_id = request.form.get("return_unit_id", "").strip() or str(default_unit_id or "")
    values = {"unit_id": unit_id} if unit_id else {}
    if request.endpoint in {
        "neostaffing.create_unit", "neostaffing.update_unit", "neostaffing.toggle_unit_active",
        "neostaffing.delete_unit", "neostaffing.update_planned_staffing",
    } or request.form.get("view") == "structure":
        values["view"] = "structure"
    return values


def _redirect_legacy_scope_to_org_chart():
    query = dict(request.args)
    query["view"] = "structure"
    for key in ("work_area_id", "department_id", "operation_id", "sort_id"):
        unit_id = query.get(key)
        if unit_id:
            query["unit_id"] = unit_id
            break
    for key in ("work_area_id", "department_id", "operation_id", "sort_id"):
        query.pop(key, None)
    return redirect(url_for("neostaffing.org_chart", **query))


def _mutate_to_people(callback, success_message, person_id=None):
    try:
        callback()
        db.session.commit()
    except (ValueError, IntegrityError) as error:
        db.session.rollback()
        message = safe_mutation_error(error, "save people changes")
        flash_form_error(error, message)
    else:
        flash(success_message, "success")
    return redirect(_people_return_url(person_id))


def _get_person(person_id):
    person = db.session.get(StaffingPerson, int(person_id or 0))
    if not person:
        raise ValueError("Person was not found.")
    return person


def _get_unit(unit_id):
    unit = db.session.get(StaffingUnit, int(unit_id or 0))
    if not unit:
        raise ValueError("Staffing unit was not found.")
    return unit


def _filter_people_for_work_assignment_page(people_rows):
    assignment_status = request.args.get("assignment_status", "").strip()
    allowed_work_area_ids = _selected_work_area_filter_ids()
    filtered = []
    for person in people_rows:
        active_assignments = [row for row in person.work_assignments if row.active]
        has_assignment = bool(active_assignments)
        if assignment_status == "assigned" and not has_assignment:
            continue
        if assignment_status == "unassigned" and has_assignment:
            continue
        if allowed_work_area_ids is not None:
            if not any(row.work_area_unit_id in allowed_work_area_ids for row in active_assignments):
                continue
        filtered.append(person)
    return filtered


def _filter_leadership_assignments(assignments):
    leadership_level = request.args.get("leadership_level", "").strip()
    person_id = request.args.get("person_id", "").strip()
    active = request.args.get("active", "").strip()
    allowed_unit_ids = _selected_unit_scope_filter_ids()
    filtered = []
    for assignment in assignments:
        if leadership_level and assignment.leadership_level != leadership_level:
            continue
        if person_id and str(assignment.person_id) != person_id:
            continue
        if active in {"active", "inactive"} and assignment.active != (active == "active"):
            continue
        if allowed_unit_ids is not None and assignment.unit_id not in allowed_unit_ids:
            continue
        filtered.append(assignment)
    return filtered


def _selected_work_area_filter_ids():
    unit = _selected_scope_unit()
    if not unit:
        return None
    return staffing_service.work_area_ids_under(unit)


def _selected_unit_scope_filter_ids():
    unit = _selected_scope_unit()
    if not unit:
        return None
    return staffing_service.unit_ids_under(unit)


def _selected_scope_unit():
    for key in ("work_area_id", "department_id", "operation_id", "sort_id"):
        value = request.args.get(key, "").strip()
        if not value:
            continue
        return db.session.get(StaffingUnit, int(value))
    return None


def _people_return_url(person_id=None, *, creation_flow=None):
    query = {
        key: request.form.get(key, "").strip()
        for key in (
            "sort_id",
            "operation_id",
            "department_id",
            "work_area_id",
            "classification",
            "employee_status",
            "active",
            "assignment_status",
            "search",
            "page",
            "per_page",
        )
        if request.form.get(key, "").strip()
    }
    if creation_flow:
        # Creation fields share names with filters. Read the separately carried
        # filter state, never the newly submitted person's classification/status.
        for key in ("sort_id", "operation_id", "department_id", "work_area_id",
                    "classification", "employee_status", "active", "assignment_status",
                    "search", "page", "per_page", "leadership_only"):
            value = request.form.get(f"people_filter_{key}")
            if value is not None:
                query.pop(key, None)
                if value.strip():
                    query[key] = value.strip()
            elif key in {"classification", "employee_status", "active"}:
                query.pop(key, None)
        if creation_flow != "bulk":
            query["add"] = creation_flow
    if person_id:
        query["person_id"] = person_id
    return url_for("neostaffing.people", **query)


def _maintain_change_request_activity():
    passive = request.method in {"GET", "HEAD"}
    scope = change_request_service.retention_scope_for_page(
        current_user,
        request.args if request.endpoint == "neostaffing.change_requests" else None,
    ) if passive else True
    request_cleanup = change_request_service.cleanup_change_request_retention(scope=scope)
    notification_cleanup = notification_service.maintain_notifications(user=current_user if passive else None)
    return {
        "request_cleanup": request_cleanup,
        "notification_cleanup": notification_cleanup,
        "changed": bool(
            request_cleanup["changed"] or notification_cleanup["changed"]
        ),
    }


def _change_requests_return_url():
    query = {
        key: request.form.get(key, "").strip()
        for key in ("view", "queue", "search", "person_id", "page")
        if request.form.get(key, "").strip()
    }
    return url_for("neostaffing.change_requests", **query)


def _vacation_year_arg():
    raw_year = request.args.get("year", "").strip()
    if not raw_year:
        return vacation_service.default_vacation_year()
    try:
        return vacation_service.normalize_vacation_year(raw_year)
    except ValueError:
        return vacation_service.default_vacation_year()


def _vacation_program_url(program, vacation_year):
    endpoint = (
        "neostaffing.vacation_union_calendars"
        if str(program or "").strip().casefold() == "union"
        else "neostaffing.vacation_management"
    )
    return url_for(endpoint, year=vacation_year)


def _vacation_year_options(selected_year):
    default_year = vacation_service.default_vacation_year()
    return sorted(
        {
            selected_year - 1,
            selected_year,
            selected_year + 1,
            default_year,
            default_year + 1,
        }
    )


def _render_vacation_union_editor(calendar, vacation_year, *, form_error=None):
    try:
        year = vacation_service.normalize_vacation_year(vacation_year)
    except ValueError:
        if not form_error:
            raise
        year = calendar.vacation_year if calendar else vacation_service.default_vacation_year()
    hierarchy = vacation_service.vacation_hierarchy()
    actor = vacation_service.vacation_actor(current_user, hierarchy)
    calendar_type = str(
        (request.form.get("calendar_type") if request.method == "POST" else None)
        or getattr(calendar, "calendar_type", None)
        or request.args.get("type")
        or "official"
    ).casefold()
    operations = [
        unit for unit in hierarchy["units"]
        if unit.unit_type == "operation"
        and vacation_service.operation_has_editable_union_scope(actor, unit.id, hierarchy)
    ]
    submitted_operation_id = request.form.get("operation_unit_id") if request.method == "POST" else None
    try:
        selected_operation_id = int(
            submitted_operation_id
            or (calendar.operation_unit_id if calendar else 0)
            or request.args.get("operation_id", 0)
        )
    except (TypeError, ValueError):
        selected_operation_id = 0
    if selected_operation_id not in {operation.id for operation in operations} and operations:
        selected_operation_id = next(
            (
                operation.id
                for operation in operations
                if (own_tree := vacation_service.union_scope_tree(
                    operation.id, actor.normal_scope_ids, hierarchy
                ))["checked"] or own_tree["indeterminate"]
            ),
            operations[0].id,
        )
    if request.method == "POST":
        selected_scope_ids = {
            int(value)
            for value in request.form.getlist("staffing_unit_ids")
            if str(value).isdigit()
        }
    elif calendar:
        selected_scope_ids = {
            scope.staffing_unit_id for scope in calendar.scopes
        }
    else:
        # Prefer the actor's own leadership scope, not Master sideways authority.
        selected_scope_ids = set(actor.normal_scope_ids)

    if calendar and not vacation_service.can_edit_union_calendar(
        calendar, current_user
    ):
        flash("You do not have authority to edit this Union vacation calendar.", "error")
        return redirect(
            url_for(
                "neostaffing.vacation_union_calendars",
                year=calendar.vacation_year,
            )
        )
    if not calendar and not vacation_service.can_create_union_calendar_type(
        calendar_type, current_user
    ):
        flash("You do not have authority to create a Union vacation calendar.", "error")
        return redirect(
            url_for("neostaffing.vacation_union_calendars", year=year)
        )

    operation_trees = [
        {
            "operation": operation,
            "tree": vacation_service.union_scope_tree(
                operation.id,
                selected_scope_ids if operation.id == selected_operation_id else (),
                hierarchy,
                actor=actor,
            ),
        }
        for operation in operations
    ]
    return render_template(
        "neostaffing/vacation_union_editor.html",
        app_role=get_user_app_role(current_user, "neostaffing"),
        calendar=calendar,
        vacation_year=year,
        vacation_years=_vacation_year_options(year),
        operations=operations,
        operation_trees=operation_trees,
        selected_operation_id=selected_operation_id,
        selected_scope_ids=selected_scope_ids,
        calendar_type=calendar_type,
        form_error=form_error,
        share_recipients=(
            [share.recipient for share in calendar.shares]
            if calendar and calendar_type == "view_only"
            else []
        ),
        full_scope_label=(
            vacation_service.union_calendar_scope_label(calendar, hierarchy)
            if calendar
            else ""
        ),
    )

register_contextual_posts(bp, {
    "permissions",
    "accountability_employee",
    "accountability_setting",
    "apply_management_relationship_review",
    "create_management_assignment",
    "create_unit",
    "decide_change_request_item",
    "decide_change_request_remaining",
    "delete_floating_holiday_setting",
    "delete_management_assignment",
    "delete_unit",
    "employee_record_detail",
    "employee_record_person",
    "employee_records",
    "people_bulk_work_area",
    "reverse_change_request_item",
    "save_floating_holiday_setting",
    "save_shift_flow",
    "staffing_groups",
    "submit_change_request",
    "toggle_unit_active",
    "update_planned_staffing",
    "update_reporting_relationship",
    "vacation_day_cancel",
    "vacation_day_schedule",
    "vacation_management_availability",
    "vacation_management_availability_remove",
    "vacation_management_capacity",
    "vacation_management_change_request",
    "vacation_management_change_request_cancel",
    "vacation_management_change_request_review",
    "vacation_management_initialize",
    "vacation_management_pass",
    "vacation_management_reduced_capacity",
    "vacation_management_reset",
    "vacation_management_select",
    "vacation_management_selection_cancel",
    "vacation_management_selection_move",
    "vacation_management_split",
    "vacation_split_day_cancel",
    "vacation_split_day_schedule",
    "vacation_split_week_recombine",
    "vacation_union_calendar_carry_forward",
    "vacation_union_calendar_copy",
    "vacation_union_calendar_delete",
    "vacation_union_calendar_edit",
    "vacation_union_calendar_new",
    "vacation_union_calendar_reset",
    "vacation_union_calendar_shares",
    "vacation_union_select",
    "vacation_union_selection_cancel",
    "vacation_union_selection_move",
    "vacation_union_selection_review",
    "vacation_union_split",
    "withdraw_change_request_item",
    "withdraw_change_request_remaining",
})

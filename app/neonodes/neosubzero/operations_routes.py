"""Unified presentation, delegating every operational mutation to existing handlers."""
import hashlib
import json
from flask import jsonify, make_response, render_template, request, session, url_for
from flask_login import current_user
from app.auth.decorators import gateway_node_required
from app.extensions import db
from app.models import SortDateMission, SortDateOperation, NeoSubZeroDepartureDeiceEvent, NeoSubZeroPretreatState
from app.neonodes.neosubzero import bp
from app.neonodes.neosubzero import routes as legacy
from app.services.neosubzero_preferences import OPERATIONS_RAMPS, neosubzero_operations_preferences, set_neosubzero_operations_preferences
from app.services.neosubzero_departure_deice import COORDINATOR_REFRESH_KEY
from app.services.permission_rules import user_can
from app.services.live_collaboration import version_conflict


def available_modes():
    modes = []
    if user_can('neosubzero.pretreat.view'):
        modes.append('pretreat')
    if legacy.can_view_outbound():
        modes.append('outbound')
    return modes


def operations_revision(gateway, operation, preferences):
    return hashlib.sha256(json.dumps([
        getattr(operation, 'id', None), preferences,
        legacy.pretreat_revision(gateway, operation),
        legacy.departure_deice_revision(gateway, operation),
    ], sort_keys=True).encode()).hexdigest()


def _refresh_key(mode):
    if mode == 'pretreat':
        return legacy.PRETREAT_REFRESH_KEY
    if request.args.get('presentation') == 'inline' and user_can('neosubzero.coordinator.view'):
        return COORDINATOR_REFRESH_KEY
    return legacy.OUTBOUND_REFRESH_KEY


def render_operations(forced_mode=None):
    from app.services.neosubzero_operations import operations_context
    modes = available_modes()
    if not modes:
        return 'Access denied.', 403
    gateway = legacy.get_current_gateway()
    operation = legacy.current_neosubzero_operation(gateway)
    preferences = neosubzero_operations_preferences(current_user, operation)
    mode = forced_mode or request.args.get('mode') or preferences['mode']
    if mode not in modes:
        if forced_mode or request.args.get('mode'):
            return 'Access denied.', 403
        mode = modes[0]
    board = 'coordinator' if user_can('neosubzero.coordinator.edit') else 'outbound'
    can_edit = user_can('neosubzero.pretreat.edit') if mode == 'pretreat' else user_can('neosubzero.' + board + '.edit')
    context = operations_context(gateway, operation, mode)
    from app.services.neosubzero_ucc import ucc_staffing_version
    from app.services.neosubzero_staffing import current_subzero_staffing_pool, pretreat_crew_choices
    from app.services.neosubzero_trucks import registered_trucks
    selected = next((row for row in context['rows'] if row['mission_id'] == request.args.get('mission', type=int)), None)
    ramp_override = request.args.get('ramp', '').strip().title()
    if ramp_override not in OPERATIONS_RAMPS:
        ramp_override = ''
    mobile_missions = {selected['mission_id']} if selected else set()
    if mode == 'outbound':
        mobile_missions.update(request.args.getlist('draft', type=int)[:20])
    session[legacy.LAST_PAGE_KEY] = 'neosubzero.operations'
    return render_template('neonodes/neosubzero/operations.html', gateway=gateway,
        mode=mode, modes=modes, preferences=preferences, board=board, can_edit=can_edit,
        mobile_missions=mobile_missions, ramp_override=ramp_override,
        inline_presentation=request.args.get('presentation') == 'inline',
        can_manage_staff=user_can('neosubzero.ucc.view'), selected=selected,
        staffing_version=ucc_staffing_version(operation) if operation and mode == 'outbound' else '',
        staffing_pool=current_subzero_staffing_pool(operation) if operation and mode == 'outbound' else (),
        pretreat_crew=pretreat_crew_choices(operation) if operation and mode == 'pretreat' and can_edit else (),
        pretreat_trucks=registered_trucks(gateway) if operation and mode == 'pretreat' and can_edit else (),
        plan_labels=legacy.PLAN_LABELS, surface_labels=legacy.SURFACE_LABELS,
        gateway_timezone=legacy.gateway_timezone(gateway),
        revision=operations_revision(gateway, operation, preferences),
        refresh_status=legacy.subzero_refresh_status(gateway, operation, _refresh_key(mode)),
        **context)


@bp.route('/operations')
@gateway_node_required('subzero')
def operations():
    return render_operations()


@bp.route('/operations/revision')
@gateway_node_required('subzero')
def operations_revision_endpoint():
    if not available_modes():
        return jsonify(ok=False, error='Access denied.'), 403
    gateway = legacy.get_current_gateway()
    operation = legacy.current_neosubzero_operation(gateway)
    preferences = neosubzero_operations_preferences(current_user, operation)
    revision = operations_revision(gateway, operation, preferences)
    mode = request.args.get('mode') or preferences['mode']
    response = jsonify(ok=True, revision=revision, changed=revision != request.args.get('revision'),
        operation_id=getattr(operation, 'id', None), preferences=preferences,
        refresh=legacy.subzero_refresh_status(gateway, operation, _refresh_key(mode)))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/operations/preferences', methods=['POST'])
@gateway_node_required('subzero')
def operations_preferences_mutate():
    modes = available_modes()
    if not modes:
        return jsonify(ok=False, error='Access denied.'), 403
    operation = legacy.current_neosubzero_operation(legacy.get_current_gateway())
    values = request.get_json(silent=True) or {}
    if values.get('operation_id') != getattr(operation, 'id', None):
        return jsonify(ok=False, error='The current sort changed. Reload current operations before changing the ramp.'), 409
    changes = {key: values[key] for key in ('mode', 'layout', 'ramp') if key in values}
    if 'mode' in changes and changes['mode'] not in modes:
        return jsonify(ok=False, error='Access denied.'), 403
    try:
        set_neosubzero_operations_preferences(current_user, operation, changes)
        db.session.commit()
        return jsonify(ok=True, preferences=neosubzero_operations_preferences(current_user, operation))
    except ValueError as exc:
        db.session.rollback()
        return jsonify(ok=False, error=str(exc)), 400


@bp.route('/operations/plan-all', methods=['GET', 'POST'])
@gateway_node_required('subzero')
def operations_plan_all():
    return _operations_bulk_plan(unplan=False)


@bp.route('/operations/unplan-all', methods=['GET', 'POST'])
@gateway_node_required('subzero')
def operations_unplan_all():
    return _operations_bulk_plan(unplan=True)


def _operations_bulk_plan(*, unplan):
    from sqlalchemy.exc import IntegrityError
    from app.neonodes.neosubzero.release2_routes import can_manage_operations
    from app.services.neosubzero_plan_all import persist_plans, persist_unplans, review_plans

    label = 'UNPLAN ALL' if unplan else 'PLAN ALL'

    if not legacy.can_view_outbound() or not can_manage_operations():
        return jsonify(error='Access denied.'), 403
    apply = request.method == 'POST'
    gateway = legacy.get_current_gateway()
    operation = legacy.current_neosubzero_operation(gateway)
    values = request.form if apply else request.args
    if not operation or operation.id != values.get('operation_id', type=int):
        return jsonify(error='The current Sort changed. Reopen Dispatch.'), 409
    if apply:
        operation = SortDateOperation.query.filter_by(id=operation.id, gateway_code=gateway.code
            ).populate_existing().with_for_update().one_or_none()
    if not operation or operation.locked_at_utc or operation.archived_at_utc:
        return jsonify(error='This Sort is locked or archived.'), 409
    try:
        eligible, preview = review_plans(operation, actor_id=current_user.id, lock=apply, unplan=unplan)
        if apply:
            if preview['revision'] != values.get('revision'):
                db.session.rollback()
                return jsonify(error=f'The selection changed. Review {label} again before applying.'), 409
            persist = persist_unplans if unplan else persist_plans
            persist(operation, eligible, current_user.id)
            db.session.commit()
        response = jsonify(preview)
        response.headers['Cache-Control'] = 'no-store'
        return response
    except IntegrityError:
        db.session.rollback()
        return jsonify(error=f'Planning conflicted with another save. Review {label} again.'), 409


@bp.route('/operations/mutate', methods=['POST'])
@gateway_node_required('subzero')
def operations_mutate():
    """Scope/tail guard + JSON transport. Existing services still validate and commit."""
    if not available_modes():
        return jsonify(ok=False, error='Access denied.'), 403
    gateway = legacy.get_current_gateway()
    current = legacy.current_neosubzero_operation(gateway)
    mode = request.form.get('mode')
    target = request.form.get('target')
    if mode not in available_modes() or (target == url_for('neosubzero.pretreat_mutate') and mode != 'pretreat') or (target in (url_for('neosubzero.departure_deice_mutate'),url_for('neosubzero.frost_treatment_observation_mutate')) and mode != 'outbound'):
        return jsonify(ok=False, error='Choose an authorized action for this operational mode.'), 403
    if current is None or request.form.get('operation_id', type=int) != current.id:
        return jsonify(ok=False, error='The current sort changed. Your draft was kept; open current operations.'), 409
    operation = SortDateOperation.query.filter_by(id=current.id, gateway_code=gateway.code).with_for_update().one()
    mission_id = request.form.get('mission_id', type=int)
    if mission_id:
        mission = SortDateMission.query.filter_by(id=mission_id, sort_date_operation_id=operation.id, mission_type='departure').with_for_update().one_or_none()
        expected_tail = str(request.form.get('physical_tail') or '').strip().upper()
        if mission is None or not expected_tail or expected_tail != str(mission.assigned_tail_number or '').strip().upper():
            db.session.rollback()
            return jsonify(ok=False, error='Aircraft identity changed. Your draft is preserved; review the physical tail before continuing.'), 409
        if target == url_for('neosubzero.pretreat_mutate'):
            state = NeoSubZeroPretreatState.query.filter_by(sort_date_operation_id=operation.id,tail_number=expected_tail).with_for_update().one_or_none()
            expected = str(request.form.get('expected_version') or '').strip()
            if (state and (not expected or version_conflict(state,expected))) or (state is None and expected):
                db.session.rollback()
                return jsonify(ok=False,error='Pretreat changed while you were editing. Your draft is kept; use RELOAD CURRENT VALUES to resolve the conflict.'),409
    handlers = {url_for('neosubzero.' + endpoint): getattr(legacy, endpoint) for endpoint in (
        'pretreat_mutate', 'departure_deice_mutate', 'truck_mutate', 'spray_gallons_mutate',
        'spray_reason_mutate', 'application_context_mutate')}
    from app.neonodes.neosubzero.release2_routes import participation_mutate,team_mutate,frost_inspection_mutate,frost_treatment_observation_mutate
    handlers.update({url_for('neosubzero.participation_mutate'):participation_mutate,url_for('neosubzero.team_mutate'):team_mutate})
    handlers[url_for('neosubzero.frost_inspection_mutate')]=frost_inspection_mutate
    handlers[url_for('neosubzero.frost_treatment_observation_mutate')]=frost_treatment_observation_mutate
    handler = handlers.get(request.form.get('target'))
    if handler is None:
        db.session.rollback()
        return jsonify(ok=False, error='Choose an existing operational action.'), 400
    previous_messages = session.pop('_flashes', [])
    try:
        response = make_response(handler())
        messages = session.pop('_flashes', [])
    finally:
        if previous_messages:
            session['_flashes'] = previous_messages
    if target == url_for('neosubzero.pretreat_mutate') and response.is_json:
        return response
    if response.status_code >= 400:
        db.session.rollback()
        return jsonify(ok=False, error=response.get_data(as_text=True)[:300]), response.status_code
    errors = [message for category, message in messages if category == 'error']
    if errors:
        return jsonify(ok=False, error=' '.join(errors)), 409
    receipt = {}
    if response.headers.get('X-NeoSubZero-Event-Version'):
        receipt = dict(version=response.headers['X-NeoSubZero-Event-Version'],
                       event_id=response.headers.get('X-NeoSubZero-Event-ID'))
    if response.headers.get('X-NeoSubZero-Radio-Pending') == '1':
        receipt['radio_pending'] = True
    return jsonify(ok=True, message=' '.join(message for _category, message in messages) or 'Saved.', **receipt)

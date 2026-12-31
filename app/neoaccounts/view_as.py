"""Grandmaster previews use the target's read model and the actor's own session."""
from dataclasses import dataclass
from functools import wraps
from types import SimpleNamespace
from typing import Callable
from urllib.parse import urlsplit

from flask import abort, g, jsonify, make_response, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, text
from sqlalchemy.orm import load_only

from app.auth import bp
from app.neoaccounts.accounts import _tabs
from app.extensions import db
from app.models import FuelDriverIdentity, FuelVendorMembership, NeoScorpionVendorAccount, User
from app.services.access_control import get_current_gateway, get_user_node_role, node_preview_candidates, user_can_access_node
from app.services.request_cache import request_cached
from app.services.account_types import administrator
from app.services.fuel_driver_accounts import identity_verified, require_supervisor, supervisor_gateway_context, supervisor_membership
from app.services.permission_rules import permission_access, user_can


VIEW_AS_PREFIX = '/accounts/view-as'


@bp.before_app_request
def reject_preview_writes():
    if request.method in {'GET', 'HEAD', 'OPTIONS'}:
        return None
    try:
        path = urlsplit(request.referrer or '').path
    except ValueError:
        path = ''
    if any(candidate == VIEW_AS_PREFIX or candidate.startswith(VIEW_AS_PREFIX + '/')
           for candidate in (path, request.path)):
        return jsonify(ok=False, error='PREVIEW MODE is read only.'), 403
    return None


def preview_only(view):
    @wraps(view)
    @login_required
    def authorized(*args, **kwargs):
        if not administrator(current_user):
            abort(403)
        gateway = get_current_gateway()
        if not gateway.is_active:
            abort(404)
        # No provisioning or data repair is allowed in a preview transaction.
        if db.session.get_bind().dialect.name == 'postgresql':
            db.session.execute(text('SET TRANSACTION READ ONLY'))
        try:
            response = make_response(view(gateway, *args, **kwargs))
        except PermissionError as error:
            response = make_response(jsonify(ok=False, error=str(error)), 403)
        response.headers['Cache-Control'] = 'private, no-store'
        return response
    return authorized


def _eligible_vendor(gateway, user, supervisor):
    account = user.scorpion_vendor
    if (not account or account.gateway_id != gateway.id or not account.enabled or
            not user.is_active or not user.email_verified_at or bool(supervisor_membership(account)) != supervisor):
        return False
    return not supervisor or identity_verified(user)


def driver_subjects(gateway):
    return _vendor_subjects(gateway, supervisor=False)


def supervisor_subjects(gateway):
    return _vendor_subjects(gateway, supervisor=True)


def _vendor_subjects(gateway, *, supervisor):
    # The two selectors share one request-local directory. Opening a preview
    # still checks the selected account again through _eligible_vendor.
    def read():
        rows = db.session.query(User, FuelDriverIdentity, FuelVendorMembership.is_supervisor).join(
            NeoScorpionVendorAccount, NeoScorpionVendorAccount.user_id == User.id,
        ).outerjoin(FuelDriverIdentity, FuelDriverIdentity.user_id == User.id).outerjoin(
            FuelVendorMembership, and_(FuelVendorMembership.user_id == User.id,
                                       FuelVendorMembership.ended_at.is_(None)),
        ).filter(
            NeoScorpionVendorAccount.gateway_id == gateway.id, NeoScorpionVendorAccount.enabled.is_(True),
            User.is_active.is_(True), User.email_verified_at.is_not(None),
        ).options(load_only(User.first_name, User.last_name, User.full_name, User.email,
                            User.username, User.employee_id)).order_by(User.last_name, User.first_name, User.id)
        groups = {False: [], True: []}
        for user, identity, legacy in rows:
            kind = identity.account_type if identity else None
            is_supervisor = kind == 'vendor_supervisor' if kind else bool(legacy)
            if not is_supervisor or (identity and identity_verified(user)):
                groups[is_supervisor].append(user)
        return groups

    return request_cached('view_as.vendor_groups', gateway.id, read)[supervisor]


def _fueler_access(gateway, user):
    from app.neonodes.neoscorpion.routes import FUELER_VIEW_PERMISSION, FUELER_EDIT_PERMISSION
    if not user.is_active or not user.email_verified_at or not get_user_node_role(user, gateway.code, 'scorpion'):
        raise PermissionError('The selected account cannot open Fueler at this gateway.')
    access = permission_access(FUELER_VIEW_PERMISSION, FUELER_EDIT_PERMISSION, user=user)
    if not access['can_view']:
        raise PermissionError('The selected account cannot open Fueler at this gateway.')
    return access


def fueler_subjects(gateway):
    users = node_preview_candidates(gateway, 'scorpion')
    results = []
    for user in users:
        try:
            _fueler_access(gateway, user)
        except PermissionError:
            continue
        results.append(user)
    return results


def driver_preview(gateway, user, part):
    from app.neonodes.neoscorpion.vendor_routes import driver_access, driver_screen_context, vendor_fingerprint, waiting_context
    from app.services.neoscorpion import current_sort_operation
    from app.services.neoscorpion_vendors import require_approved
    if user is None:
        operation = current_sort_operation(gateway)
        if operation and operation.archived_at_utc:
            operation = None
        account = SimpleNamespace(user_id=None, gateway=gateway, gateway_id=gateway.id)
        status = 'AWAITING DISPATCHER APPROVAL' if operation else 'NO ACTIVE SORT'
        return waiting_context(account, operation, status, revision_only=part == 'revision')
    if not _eligible_vendor(gateway, user, False):
        raise PermissionError('The selected account cannot open Fuel Truck Driver at this gateway.')
    account = user.scorpion_vendor
    if part == 'revision':
        operation, status = driver_access(account)
        if status:
            return waiting_context(account, operation, status, revision_only=True)
        require_approved(account, operation)
        return {'fingerprint': vendor_fingerprint(account, operation, include_sort_missions=True)}
    return driver_screen_context(account, user)


def supervisor_preview(gateway, user, part):
    if user is not None:
        if not _eligible_vendor(gateway, user, True):
            raise PermissionError('The selected account cannot open Vendor Supervisor at this gateway.')
        require_supervisor(user.scorpion_vendor)
    return supervisor_gateway_context(gateway, revision_only=part == 'revision')


def fueler_preview(gateway, user, part):
    from app.services.neoscorpion import fueler_context, neoscorpion_live_revision
    from app.services.neoscorpion_assets import fueler_on_break
    from app.services.neoscorpion_tail_notes import tail_notes_revision
    access = _fueler_access(gateway, user) if user is not None else None
    if part == 'revision':
        fingerprint = neoscorpion_live_revision(gateway, include_remaining=True)
        fingerprint['fueler_on_break'] = bool(user and fueler_on_break(fingerprint['operation_id'], user.id))
    else:
        subject = user or SimpleNamespace(id=None, display_name='Fueler')
        context = fueler_context(gateway, subject, truck_id=None if user else -1, include_remaining=True)
        operation = context['operation']
        fingerprint = {'operation_id': operation.id if operation else None, 'revision': context['fuel_assignments_revision']}
    fingerprint['tail_notes_revision'] = tail_notes_revision(gateway)
    if part == 'revision':
        return {'fingerprint': fingerprint}
    return dict(context, fingerprint=fingerprint, effective_edit=access['can_edit'] if access else None)


def _can_view_load_planner(gateway, user):
    return bool(user.email_verified_at and user_can_access_node(user, gateway.code, 'rain')
                and user_can('neorain.load_planner.view', user=user))


def planner_subjects(gateway):
    from app.neonodes.neorain.services import linked_load_planner_account_ids
    from app.services.staffing_identity import ID

    users = node_preview_candidates(gateway, 'rain', linked_load_planner_account_ids())
    return [user for user in users if ID.fullmatch((user.employee_id or '').strip())
            and _can_view_load_planner(gateway, user)]


def _planner_subject(gateway, user):
    from app.neonodes.neorain.services import linked_load_planner

    person = linked_load_planner(user) if _can_view_load_planner(gateway, user) else None
    if person is None:
        raise PermissionError('The selected account cannot open Load Planner at this gateway.')
    return person


def planner_preview(gateway, user, _part):
    from app.neonodes.neorain.routes import load_planner_workspace

    context = load_planner_workspace(gateway, _planner_subject(gateway, user), read_only=True)
    operation = context['operation']
    return dict(context, planner_revision_url=url_for('auth.view_as_live', key='load-planner',
        part='revision', user=user.id, automatic=1, operation_id=operation.id if operation else None))


def planner_preview_revision(gateway, user):
    from app.neonodes.neorain.routes import load_planner_workspace

    return load_planner_workspace(gateway, _planner_subject(gateway, user), read_only=True, partial=True)


@dataclass(frozen=True)
class PreviewInterface:
    label: str
    template: str
    subjects: Callable
    context: Callable
    panel: str | None = None
    revision: Callable | None = None
    requires_subject: bool = False


# An interface registers its established read model and templates here.
INTERFACES = {
    'fuel-truck-driver': PreviewInterface('Fuel Truck Driver', 'neonodes/neoscorpion/vendor_truck.html', driver_subjects, driver_preview),
    'vendor-supervisor': PreviewInterface('Vendor Supervisor', 'neonodes/neoscorpion/vendor_supervisor.html', supervisor_subjects, supervisor_preview),
    'fueler': PreviewInterface('NeoScorpion Fueler', 'neonodes/neoscorpion/fueler.html', fueler_subjects, fueler_preview,
                               'neonodes/neoscorpion/_fueler_panel.html'),
    'load-planner': PreviewInterface('NeoRain Load Planner', 'neoaccounts/view_as_load_planner.html',
        planner_subjects, planner_preview, revision=planner_preview_revision, requires_subject=True),
}


@bp.get(VIEW_AS_PREFIX)
@preview_only
def view_as_index(gateway):
    return render_template('neoaccounts/view_as.html', gateway=gateway,
                           interfaces=[(key, view, view.subjects(gateway)) for key, view in INTERFACES.items()],
                           **_tabs('view-as'))


def _selection(key):
    interface = INTERFACES.get(key)
    if interface is None:
        abort(404)
    selected = request.args.get('user', '')
    subject = None
    if selected:
        selected_id = request.args.get('user', type=int)
        if selected_id is None or not 0 < selected_id <= 2**31 - 1:
            abort(400)
        subject = db.get_or_404(User, selected_id)
    if interface.requires_subject and subject is None:
        abort(400)
    return interface, subject


@bp.get(VIEW_AS_PREFIX + '/<key>')
@preview_only
def view_as_screen(gateway, key):
    from app.services.page_assets import page_stylesheets
    from app.neonodes.neoscorpion.vendor_routes import vendor_refresh_windows
    interface, subject = _selection(key)
    context = interface.context(gateway, subject, 'screen')
    g.view_as_screen = True
    subject_id = subject.id if subject else None
    return render_template(
        interface.template, **context, gateway=gateway, can_edit=False, view_as=True,
        refresh_windows=vendor_refresh_windows(gateway) if not interface.panel and not interface.revision else [],
        view_as_label=interface.label, view_as_subject=subject.display_name if subject else 'Role preview',
        view_as_revision_url=url_for('auth.view_as_live', key=key, part='revision', user=subject_id),
        view_as_panel_url=url_for('auth.view_as_live', key=key, part='panel', user=subject_id) if interface.panel else None,
        view_as_screen_url=url_for('auth.view_as_screen', key=key, user=subject_id),
        view_as_storage_scope=f'preview:{current_user.id}:{key}:{subject_id or "role"}',
        view_as_fueler=key == 'fueler', view_as_stylesheets=page_stylesheets('neoscorpion') if key == 'fueler' else (),
    )


@bp.get(VIEW_AS_PREFIX + '/<key>/live/<part>')
@preview_only
def view_as_live(gateway, key, part):
    interface, subject = _selection(key)
    if part != 'revision' and (part != 'panel' or not interface.panel):
        abort(404)
    if part == 'revision' and interface.revision:
        return interface.revision(gateway, subject)
    context = interface.context(gateway, subject, part)
    fingerprint = context.get('fingerprint') or context['waiting_fingerprint']
    if part == 'revision':
        return jsonify(ok=True, **fingerprint) if interface.panel else jsonify(fingerprint)
    from app.services.neoscorpion_dispatch_fragments import panel_content
    html = render_template(interface.panel, **context, can_edit=False, view_as=True)
    return jsonify(ok=True, **fingerprint, **panel_content(html))

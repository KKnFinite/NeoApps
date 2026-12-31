"""Application-owned policy and role screens over shared authorization services."""
from flask import abort,g,redirect,render_template,request,url_for
from sqlalchemy import or_
from flask_login import current_user,login_required
from sqlalchemy.exc import SQLAlchemyError
from app.services.auth_session_security import admin_change_committed
from app.auth import bp
from app.extensions import db
from app.models import NeoNode,User,AccountAuthorizationState
from app.services.account_authority import Scope
from app.services.account_scope_runtime import PATH_NODES,scoped_active,can_administer,can_configure
from app.services.access_control import get_current_gateway, is_restricted_driver
from app.services import scoped_access_management as management
from app.services.accounts_workspace import review_token, review_tokens
from app.neoaccounts.navigation import destinations, origin
from app.neoaccounts import legacy
from app.services.account_foundation import AccountConflict,FoundationNotActivated
from app.services.permission_thresholds import THRESHOLD_ROLES, threshold_field
from app.services.account_security import guard_node_change, may_manage_permission, platform_grandmaster
from app.services.auth_rate_limits import client_ip_for_request,login_is_limited,record_login_failure
from app.services.grandmaster_commissioning import ReauthenticationFailed,may_initiate_commissioning
from app.services.form_feedback import contextual_form_error, flash_form_feedback
from app.services.request_cache import request_cached


def _resolve_scope(owner, *, application=False):
    if owner == 'neoapps':
        return Scope('neoapps')
    if owner == 'neostaffing' or (owner == 'neogateway' and application):
        return Scope('application', owner)
    if owner != 'neogateway' and owner not in PATH_NODES:
        return None
    gateway = get_current_gateway()
    if not gateway.is_active:
        return None
    if owner == 'neogateway':
        return Scope('gateway', 'neogateway', gateway.id)
    node_id = request_cached('navigation.admin_node', (owner,), lambda: db.session.query(NeoNode.id)
                             .filter_by(code=PATH_NODES[owner], is_active=True).scalar())
    return Scope('node', 'neogateway', gateway.id, node_id) if node_id else None


def scope_for(owner, *, application=False):
    if request.endpoint.startswith("auth.neoaccounts_"):
        from flask import current_app
        application = application or request.args.get("kind") == "application" or owner == "neostaffing"
        gateway = "" if application or owner == "neoapps" else current_app.config["DEFAULT_GATEWAY_CODE"]
        for destination in destinations().values():
            if (destination.owner == owner and destination.gateway == request.args.get("gateway", gateway)
                    and application == (destination.scope.kind == "application")):
                return destination.scope
        abort(403)
    scope = _resolve_scope(owner, application=application)
    if scope is None:
        abort(404)
    return scope


def _can_open_scope(scope):
    # Before cutover only platform oversight can review the new pages.
    return (scope is not None and (scoped_active() or platform_grandmaster(current_user))
            and can_administer(current_user, scope))


def _guard(scope):
    if request.endpoint.startswith("auth.neoaccounts_") and scope.key in destinations():
        return
    if not _can_open_scope(scope):
        abort(403)


def _error(error, retry_form=None):
    db.session.rollback()
    if isinstance(error,ReauthenticationFailed):
        try:
            record_login_failure(client_ip_for_request(request),current_user.email);db.session.commit()
        except SQLAlchemyError:
            db.session.rollback();abort(503)
    message = str(error) if isinstance(error, ValueError) else "Nothing saved. Please retry."
    status = 409 if isinstance(error, (AccountConflict, FoundationNotActivated)) else 400 if isinstance(error, ValueError) else 503
    if retry_form is not None:
        field = "current_password" if isinstance(error, ReauthenticationFailed) else getattr(error, "field", None)
        if field:
            return retry_form(message, field), status
    if g.get("contextual_form_key"):
        return contextual_form_error(error, message, status)
    from app.neoaccounts.accounts import _tabs
    return render_template('neoaccounts/conflict.html',target_user=None,
        error=message,
        draft={k:v for k,v in request.form.items() if 'password' not in k.lower() and k not in {'csrf_token','review_token','policy_token'}},
        **_tabs('')), status


def _subjects(scope):
    query=management.scoped_roles(scope)
    search=request.args.get('q','').strip()[:100]
    if search:
        pattern='%'+search.replace('%','\\%').replace('_','\\_')+'%'
        target_id=int(search) if search.isdecimal() and len(search)<=10 and int(search)<=2147483647 else None
        query=query.filter(or_(User.first_name.ilike(pattern,escape='\\'),User.last_name.ilike(pattern,escape='\\'),
                              User.id==target_id if target_id is not None else False))
    return query.paginate(page=max(1,request.args.get('page',1,type=int)),per_page=25,error_out=False)


@bp.app_context_processor
def scoped_navigation():
    def local_admin_link():
        target = origin()
        return target.url() if target else None

    return dict(local_scope_admin_link=local_admin_link, scoped_authorization_active=scoped_active)


@bp.route("/neoaccounts/<owner>/permissions", methods=["GET", "POST"], endpoint="neoaccounts_permissions")
@bp.route('/<owner>/permissions',methods=['GET','POST'])
@login_required
def scoped_permissions(owner):
    scope=scope_for(owner);_guard(scope)
    standalone = request.endpoint.startswith("auth.neoaccounts_")
    original = standalone and not scoped_active()
    if request.method=='POST':
        try:
            updates=[(int(id_),request.form.get('minimum_role_'+id_)) for id_ in request.form.getlist('rule_ids')]
            if original:
                legacy.set_policy(scope)
            else:
                management.set_policy(scope,request.form.get('policy_token',''),updates)
            db.session.commit()
            admin_change_committed()
        except (ValueError,SQLAlchemyError) as error:return _error(error)
        flash_form_feedback("scoped-permissions", "Scoped permission rules saved.")
        return redirect(request.full_path if standalone else url_for('auth.scoped_permissions',owner=owner))
    active = scoped_active()
    rules = management.rules_for(scope)
    def editable(rule):
        if original:
            return may_manage_permission(current_user, rule.permission_key)
        return active and can_configure(current_user, scope, rule.permission_key)
    return render_template('neoaccounts/scoped_permissions.html',scoped_workspace=True,owner=owner,scope=scope,
        active=active, original=original, can_save=any(map(editable, rules)), rules=rules,policy_token=management.policy_review(scope),
        threshold_roles=THRESHOLD_ROLES,
        threshold=lambda rule: threshold_field(
            rule.permission_key, rule.minimum_role if original else management.effective_minimum(scope,rule),
            scoped=not original, may_edit=editable(rule),
        ),
        browser_tab_title=f'{owner} Permissions | NeoApps')


@bp.route("/neoaccounts/<owner>/roles", methods=["GET", "POST"], endpoint="neoaccounts_roles")
@bp.route('/<owner>/roles',methods=['GET','POST'])
@login_required
def scoped_roles(owner):
    scope=scope_for(owner);_guard(scope)
    standalone = request.endpoint.startswith("auth.neoaccounts_")
    original = standalone and not scoped_active()
    if standalone and (scope.kind == "application" or original and scope.kind != "node"):
        abort(403)
    if request.method=='POST':
        try:
            if original:
                legacy.set_role(scope)
            else:
                management.set_role(request.form.get("user_id", type=int), scope, request.form.get("role", ""),
                                    request.form.get("review_token", ""), request.form.get("reason", ""))
            db.session.commit()
            admin_change_committed()
        except (ValueError,SQLAlchemyError) as error:return _error(error)
        flash_form_feedback(f"scoped-role-{request.form.get('user_id', type=int)}", "Scoped role saved; affected sessions invalidated.")
        if standalone:
            return redirect(request.full_path)
        return redirect(url_for('auth.scoped_roles', owner=owner, q=request.args.get("q"), page=request.args.get("page")))
    rows=[];page=_subjects(scope)
    existing_by_user = management.directory_roles(page.items, scope)
    tokens = review_tokens(page.items)
    protected = set() if platform_grandmaster(current_user) else management.protected_parents(page.items, scope)
    node = db.session.get(NeoNode, scope.node_id) if original and scope.kind == "node" else None
    for user in page.items:
        existing=existing_by_user.get(user.id);choices=[]
        for choice in management.NODE_CHOICES:
            if user.id == current_user.id or (original and node is None):
                continue
            try:
                if original:
                    guard_node_change(current_user, user, node, existing, choice, protected=protected)
                else:
                    management.role_guard(current_user, user, scope, existing, choice, protected=protected)
            except ValueError:continue
            choices.append(choice)
        selected = (existing.role if existing.is_active else "disabled") if existing else (
            management.DEFAULT_NODE_ROLE if scope.kind == "node" else None
        )
        rows.append(dict(user=user,existing=existing,selected=selected,choices=choices,review=tokens[user.id]))
    return render_template('neoaccounts/scoped_roles.html',scoped_workspace=True,owner=owner,scope=scope,rows=rows,page=page,
        active=scoped_active() or node is not None,browser_tab_title=f'{owner} Roles | NeoApps')


@bp.route("/neoaccounts/<owner>/accounts", methods=["GET", "POST"], endpoint="neoaccounts_application_access")
@bp.route('/<owner>/accounts',methods=['GET','POST'])
@login_required
def scoped_application_access(owner):
    if owner not in {'neogateway','neostaffing'}:abort(404)
    scope=scope_for(owner,application=True);_guard(scope)
    if request.endpoint == 'auth.neoaccounts_application_access' and not scoped_active():abort(403)
    if request.method=='POST':
        try:
            management.decide_application(request.form.get('user_id',type=int),scope,request.form.get('role',''),request.form.get('outcome',''),request.form.get('review_token',''),request.form.get('reason',''));db.session.commit()
            admin_change_committed()
        except (ValueError,SQLAlchemyError) as error:return _error(error)
        flash_form_feedback(f"scoped-app-{request.form.get('user_id', type=int)}", "Application decision saved.")
        if request.endpoint == 'auth.neoaccounts_application_access':
            return redirect(request.full_path)
        return redirect(url_for('auth.scoped_application_access', owner=owner, q=request.args.get("q"), page=request.args.get("page")))
    rows=[];page=_subjects(scope)
    attempts = management.pending_attempts(page.items, scope)
    existing_by_user = management.directory_roles(page.items, scope)
    tokens = review_tokens(page.items)
    for user in page.items:
        existing=existing_by_user.get(user.id);choices=[]
        for choice in ('watcher','operator','simulator','master'):
            try:management.role_guard(current_user,user,scope,existing,choice)
            except ValueError:continue
            if user.id!=current_user.id:choices.append(choice)
        rows.append(dict(user=user,existing=existing,choices=choices,review=tokens[user.id],
            attempts=attempts.get(user.id, ())))
    return render_template('neoaccounts/scoped_app_access.html',scoped_workspace=True,owner=owner,scope=scope,rows=rows,page=page,
        active=scoped_active(),browser_tab_title=f'{owner} Access | NeoApps')


@bp.route('/accounts/security/scoped-cutover',methods=['GET','POST'])
@login_required
def scoped_cutover():
    if not may_initiate_commissioning(current_user):abort(403)
    from app.services.account_scope_cutover import review,activate,rollback,rollback_review
    state=db.session.get(AccountAuthorizationState,1)
    if request.method=='POST':
        if login_is_limited(client_ip_for_request(request),current_user.email):abort(429)
        try:
            is_rollback = request.form.get("action") == "rollback"
            action = rollback if is_rollback else activate
            action(request.form.get("review_token", ""), request.form.get("current_password", ""),
                   request.form.get("confirmation", ""))
            db.session.commit()
            admin_change_committed()
        except (ValueError, SQLAlchemyError) as error:
            def retry(message, field):
                return render_template(
                    "neoaccounts/scoped_cutover.html", retry_form=True, is_rollback=is_rollback,
                    reviewed_token=request.form.get("review_token", ""),
                    confirmation_draft=request.form.get("confirmation", ""),
                    form_error=message, form_field=field,
                    browser_tab_title="Scoped Authorization Cutover | NeoApps",
                )
            return _error(error, retry)
        flash_form_feedback("scoped-cutover", "Protected authorization change committed.")
        return redirect(url_for('auth.scoped_cutover'))
    return render_template('neoaccounts/scoped_cutover.html',plan=review() if state is None else None,state=state,
        rollback=rollback_review(),
        browser_tab_title='Scoped Authorization Cutover | NeoApps')


@bp.route("/neoaccounts/<owner>/commission-scope", methods=["GET", "POST"], endpoint="neoaccounts_commission")
@bp.route('/<owner>/commission-scope',methods=['GET','POST'])
@login_required
def scoped_commission(owner):
    if not may_initiate_commissioning(current_user):abort(403)
    scope=scope_for(owner,application=request.values.get('kind')=='application')
    if scope.kind not in {'application','gateway'}:abort(404)
    target=db.get_or_404(User,request.values.get('user_id',type=int))
    if request.method=='POST':
        if login_is_limited(client_ip_for_request(request),current_user.email):abort(429)
        try:
            management.commission_scope(target.id,scope,request.form.get('review_token',''),request.form.get('current_password',''),
                request.form.get('confirmation',''),request.form.get('reason',''))
            db.session.commit()
            admin_change_committed()
        except (ValueError, SQLAlchemyError) as error:
            def retry(message, field):
                return render_template(
                    "neoaccounts/scoped_commission.html", scoped_workspace=True, owner=owner, scope=scope,
                    target_user=target, active=True,
                    review=request.form.get("review_token", ""), form_error=message, form_field=field,
                    reason_draft=request.form.get("reason", ""), confirmation_draft=request.form.get("confirmation", ""),
                )
            return _error(error, retry)
        flash_form_feedback("scoped-commission", "Scoped Grandmaster commissioned; existing platform role preserved.")
        if request.endpoint == "auth.neoaccounts_commission":
            destination = destinations().get(scope.key)
            if not destination:
                abort(403)
            return redirect(destination.url("application_access" if scope.kind == "application" else "roles"))
        return redirect(url_for('auth.scoped_roles',owner=owner))
    return render_template('neoaccounts/scoped_commission.html',scoped_workspace=True,owner=owner,scope=scope,target_user=target,
        review=review_token(target),active=scoped_active(),)

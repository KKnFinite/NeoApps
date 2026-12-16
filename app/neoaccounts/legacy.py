"""Bridge the standalone editors to the live pre-cutover writers."""
from flask import request
from flask_login import current_user

from app.auth import routes
from app.models import User
from app.services.account_foundation import AccountConflict
from app.services.account_scope_runtime import scoped_active
from app.services.account_security import lock_administration, record_security_change
from app.services.accounts_workspace import verify_review
from app.services.auth_session_security import rotate_user_session_version
from app.services import scoped_access_management as management
from app.neoaccounts.navigation import destinations


def _lock(scope):
    lock_administration()
    if scoped_active() or scope.key not in destinations():
        raise AccountConflict("Administrative scope changed. Reload before editing.")


def set_policy(scope):
    _lock(scope)
    management.verify_policy_review(scope, request.form.get("policy_token", ""))
    routes._apply_permission_rule_form(scope=scope)


def set_role(scope):
    _lock(scope)
    if scope.kind != "node":
        raise ValueError("Only node roles use this editor.")
    target = management._target(request.form.get("user_id", type=int))
    verify_review(target, request.form.get("review_token", ""))
    if target.id == current_user.id or not management.scoped_roles(scope).filter(User.id == target.id).first():
        raise ValueError("Review a different active account in this scope.")
    reason = request.form.get("reason", "").strip()
    selected = request.form.get("role", "")
    if not 3 <= len(reason) <= 2000 or selected not in management.NODE_CHOICES:
        raise ValueError("Choose a valid role and enter a reason of 3–2000 characters.")
    member = routes._current_gateway_membership_for_user(target, routes.get_current_gateway())
    routes._apply_node_role_form(target, member, updates={f"node_{scope.node_id}": selected})
    record_security_change("node_role_review", target, scope=scope.key, role=selected, reason=reason)
    rotate_user_session_version(target)

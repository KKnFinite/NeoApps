"""A separate idle clock for account and permission mutations only."""
from flask import jsonify, render_template, request, session
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError

from app.auth import bp
from app.extensions import db
from app.services.auth_rate_limits import client_ip_for_request, login_is_limited, record_login_failure
from app.services.auth_session_security import admin_seconds_left, record_admin_activity


# Commissioning and scoped cutover already verify the current password on
# every submission. Keep those stronger requirements even after a fresh login.
ADMIN_WRITES = frozenset({
    "auth.account_action", "auth.account_type_decision", "auth.delete_account",
    "auth.staffing_id_resolution", "auth.fuel_driver_identity",
    "auth.permission_rules", "auth.user_roles", "auth.update_portal_app_access",
    "auth.resend_user_verification_email", "auth.change_user_account_type",
    "auth.edit_user", "auth.update_user_gateway_membership",
    "auth.approve_access_request", "auth.deny_access_request",
    "auth.emergency_reset_user_password", "neostaffing.permissions",
    "auth.scoped_roles", "auth.scoped_permissions", "auth.scoped_application_access",
    "auth.neoaccounts_roles", "auth.neoaccounts_permissions", "auth.neoaccounts_application_access",
})
ADMIN_PAGES = ADMIN_WRITES | {
    "auth.account_profile", "auth.accounts_requests", "auth.staffing_id_errors",
    "auth.accounts_people", "auth.user_detail", "auth.portal_management",
    "auth.users", "auth.access_requests", "auth.pending_users",
}


def require_recent_admin():
    if request.method != "POST":
        return
    if request.endpoint not in ADMIN_WRITES and not (
        request.endpoint == "scorpion_vendor.manage" and request.form.get("action") in {"enable", "disable"}
    ):
        return
    if not current_user.is_authenticated or admin_seconds_left(session):
        return
    # Never store or replay the rejected request, particularly reset passwords.
    if request.headers.get("X-NeoApps-Contextual-Form") or request.form.get("dispatch_assets_workspace"):
        return jsonify(ok=False, error="Confirm your password and submit again. Nothing changed.",
                       admin_reauth=True), 403
    return render_template("auth/admin_reauth.html"), 403


@bp.app_context_processor
def admin_prompt():
    if request.endpoint in ADMIN_PAGES or request.endpoint in {"scorpion_vendor.manage", "neoscorpion.fuel_dispatch"}:
        return {"admin_remaining": admin_seconds_left(session),
                "admin_page": request.endpoint in ADMIN_PAGES}
    return {}


@bp.post("/account/confirm-admin")
@login_required
def confirm_admin():
    # The actor is always the signed-in identity. No login, grant or navigation changes.
    def reply(error="", status=200):
        if request.headers.get("Accept") == "application/json":
            response = jsonify(ok=not error, error=error, remaining=admin_seconds_left(session))
            response.headers["Cache-Control"] = "no-store"
            return response, status
        return render_template("auth/admin_reauth.html", confirmed=not error, error=error), status

    ip = client_ip_for_request(request)
    identifier = current_user.email or current_user.username
    password = request.form.get("current_password", "")
    try:
        if login_is_limited(ip, identifier):
            return reply("Too many attempts. Please wait before trying again.", 429)
        if not password or len(password) > 1024 or not current_user.check_password(password):
            record_login_failure(ip, identifier)
            db.session.commit()
            return reply("Your current password was not accepted.", 403)
    except SQLAlchemyError:
        db.session.rollback()
        return reply("Verification unavailable. No changes were made.", 503)
    record_admin_activity(session)
    return reply()

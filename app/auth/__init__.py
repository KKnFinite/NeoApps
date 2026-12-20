import sys

from flask import Blueprint

from app.services.form_feedback import register_contextual_posts


bp = Blueprint("auth", __name__)

from app.auth import admin_reauth, routes  # noqa: E402,F401
# Preserve all existing endpoints and imports, including legacy extension hooks.
from app.neoaccounts import accounts, staffing_ids, fuel_driver_accounts, scoped_access, view_as  # noqa: E402

for module in (accounts, staffing_ids, fuel_driver_accounts, scoped_access, view_as):
    sys.modules[f"{__name__}.{module.__name__.split('.')[-1]}"] = module

register_contextual_posts(bp, {
    "account_action",
    "delete_account",
    "fuel_driver_signup_invitation",
    "my_account_preferences",
    "my_account_request",
    "permission_rules",
    "resend_user_verification_email",
    "scoped_application_access",
    "scoped_permissions",
    "scoped_roles",
    "neoaccounts_roles",
    "neoaccounts_permissions",
    "neoaccounts_application_access",
    "staffing_id_resolution",
    "user_roles",
})

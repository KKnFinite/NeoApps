from flask import Blueprint

from app.services.form_feedback import register_contextual_posts


bp = Blueprint("auth", __name__)

from app.auth import routes  # noqa: E402,F401
from app.auth import accounts  # noqa: E402,F401
from app.auth import staffing_ids  # noqa: E402,F401
from app.auth import fuel_driver_accounts  # noqa: E402,F401
from app.auth import scoped_access  # noqa: E402,F401
from app.auth import view_as  # noqa: E402,F401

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
    "staffing_id_resolution",
    "user_roles",
})

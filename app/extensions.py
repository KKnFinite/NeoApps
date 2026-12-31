from flask_login import LoginManager
from flask_sqlalchemy import SQLAlchemy
from flask_sqlalchemy.session import Session


class NeoAppsSession(Session):
    def get_bind(self, *args, **kwargs):
        archive = self.info.get("ermac_archive_engine")
        if archive is not None:
            return archive
        return super().get_bind(*args, **kwargs)


db = SQLAlchemy(session_options={"class_": NeoAppsSession})
login_manager = LoginManager()
login_manager.login_view = "auth.login"


@login_manager.user_loader
def load_user(user_id):
    from flask import has_request_context, request, session
    from app.services.auth_session_security import session_fingerprint
    from app.models.user import User
    from sqlalchemy.orm import defer, joinedload, load_only
    from app.services.operational_request_policy import sektor_state_read

    try:
        # Session validation does not need credentials or administrative notes.
        # Explicit account-management reads can still load those fields on demand.
        options = (
            defer(User.password_hash), defer(User.mfa_secret), defer(User.access_reason),
            defer(User.last_password_reset_reason),
        )
        lookup = db.select(User).where(User.id == int(user_id))
        fingerprint = session_fingerprint(session) if has_request_context() else None
        if fingerprint:
            # The indexed subject lookup is part of the existing account SELECT.
            from app.models import AccountSecurityEvent as Event
            revoked = db.select(Event.id).where(
                Event.subject_user_id == int(user_id), Event.action == "browser_logout",
                Event.details["fingerprint"].as_string() == fingerprint,
            ).exists()
            lookup = lookup.where(~revoked)
        if sektor_state_read() or (has_request_context() and request.method in {"GET", "HEAD"}
                                   and request.endpoint == "neosektor.driver_routing_version"):
            # Recheck session and vendor isolation together on every Sektor read.
            # Keep identity, revocation and login gates, defer profile details.
            from app.models import NeoScorpionVendorAccount
            from app.services.request_cache import set_request_cached
            user = db.session.scalar(
                lookup.options(
                    load_only(User.id, User.role, User.is_active, User.email_verified_at,
                              User.password_reset_required, User.password_policy_update_required,
                              User.auth_session_version, User.temporary_password_expires_at,
                              User.mfa_required, User.mfa_enabled),
                    joinedload(User.scorpion_vendor).load_only(NeoScorpionVendorAccount.user_id)
                ).execution_options(populate_existing=True)
            )
            if user is not None:
                set_request_cached("auth.vendor_boundary", user.id, user.scorpion_vendor)
            return user
        if fingerprint:
            return db.session.scalar(lookup.options(*options))
        return db.session.get(User, int(user_id), options=options)
    except (TypeError, ValueError):
        return None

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
    from flask import has_request_context, request
    from app.models.user import User
    from sqlalchemy.orm import defer, joinedload

    try:
        # Session validation does not need credentials or administrative notes.
        # Explicit account-management reads can still load those fields on demand.
        options = (
            defer(User.password_hash), defer(User.mfa_secret), defer(User.access_reason),
            defer(User.last_password_reset_reason),
        )
        if (has_request_context() and request.method in {"GET", "HEAD"}
                and request.endpoint == "neosektor.driver_routing_version"):
            # One fresh session + vendor-boundary read per hint, including
            # absence. The subsequent Gateway authority still excludes drivers.
            from app.models import NeoScorpionVendorAccount
            from app.services.request_cache import set_request_cached
            user = db.session.scalar(
                db.select(User).where(User.id == int(user_id)).options(
                    *options, joinedload(User.scorpion_vendor).load_only(NeoScorpionVendorAccount.user_id)
                ).execution_options(populate_existing=True)
            )
            if user is not None:
                set_request_cached("auth.vendor_boundary", user.id, user.scorpion_vendor)
            return user
        return db.session.get(User, int(user_id), options=options)
    except (TypeError, ValueError):
        return None

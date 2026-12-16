import os
from datetime import datetime

from app.extensions import db
from app.models import GatewayMembership, GatewayNodeRole, NeoNode, StaffingUnit, User
from app.services.access_control import (
    backfill_default_gateway_node_roles,
    ensure_default_gateway_and_nodes,
)
from app.services.permission_rules import ensure_default_permission_rules, neosubzero_management_minimums
from app.services.password_policy import set_user_password
from app.services.schema_sync import sync_database_schema
from app.services.database_startup_retry import run_startup_database_action
from app.services.neosektor_sheets_compat import ensure_sheets_compatibility_setting
from app.services.google_motherbrain_live_polling import (
    ensure_google_motherbrain_live_polling_setting,
)


BOOTSTRAP_USERNAME_ENV = "BOOTSTRAP_ADMIN_USERNAME"
BOOTSTRAP_EMAIL_ENV = "BOOTSTRAP_ADMIN_EMAIL"
BOOTSTRAP_PASSWORD_ENV = "BOOTSTRAP_ADMIN_PASSWORD"

DEFAULT_BOOTSTRAP_USERNAME = "Kessler"
DEFAULT_BOOTSTRAP_EMAIL = "bootstrap-admin@local.neoapps"
LOCAL_SQLITE_FALLBACK_PASSWORD = "LocalDevPassphrase2026!"


def bootstrap_database(app=None):
    """Canonical explicit schema compatibility, verification and seed pipeline."""
    if app is None:
        from app import create_app

        app = create_app(auto_bootstrap=False)

    with app.app_context():
        username, email, password, used_fallback = _resolve_bootstrap_credentials(app)
        return run_startup_database_action(
            app,
            lambda: _bootstrap_database_once(
                app,
                username,
                email,
                password,
                used_fallback,
            ),
            action_name="database bootstrap and schema synchronization",
        )


def _create_application_tables():
    """Batch the existing-table check on the isolated PostgreSQL release connection."""
    from sqlalchemy import inspect
    from sqlalchemy.engine import Connection

    bind = db.engine
    if (isinstance(bind, Connection) and bind.dialect.name == "postgresql"
            and set(db.metadatas) == {None}
            and all(table.schema is None for table in db.metadata.tables.values())):
        existing = set(inspect(bind).get_table_names())
        if existing.issuperset(db.metadata.tables):
            # An empty creation list still runs metadata events, including the
            # recovery guards. Missing tables use the complete dependency order.
            db.metadata.create_all(bind=bind, tables=[])
            return
    db.create_all()


def _bootstrap_database_once(app, username, email, password, used_fallback, *, retained=None):
    _create_application_tables()
    sync_database_schema(app)
    from app.services.account_foundation_schema import ensure_account_history_guards

    ensure_account_history_guards(db.session.connection())
    if not _is_sqlite_database(app):
        # Sync owns additive DDL; verify in the same transaction before seeds.
        # Do not replay the former worker-startup ALTER/CREATE ensures here.
        from app.services.neoscorpion_spear_schema import _verify_spear_schema_contract

        _verify_spear_schema_contract(db.session.connection())
        from app.services.neosubzero_schema import verify_neosubzero_schema_contract

        verify_neosubzero_schema_contract(db.session.connection())
    gateway = ensure_default_gateway_and_nodes()
    if retained is not None and (
        gateway.id, gateway.code, gateway.name, gateway.is_active
    ) != (retained.gateway_id, retained.code, retained.name, retained.is_active):
        raise ValueError("Bootstrap Gateway changed during synchronization")
    prior_subzero_minimums = neosubzero_management_minimums()
    ensure_default_permission_rules(bootstrap=True)
    subzero_minimums = neosubzero_management_minimums()
    ensure_sheets_compatibility_setting(gateway)
    ensure_google_motherbrain_live_polling_setting(gateway)
    _ensure_staffing_sort_roots()
    from app.services.neostaffing import repair_shift_door_finals
    shift_door_finals_corrected = repair_shift_door_finals()
    from app.services.gateway_matrix import current_gateway_local_datetime
    from app.services.neostaffing_discipline import backfill_legacy_workdays
    backfill_legacy_workdays(current_gateway_local_datetime(gateway).date())
    from app.services.neostaffing_timecards import backfill_retained_attendance
    backfill_retained_attendance(current_gateway_local_datetime(gateway).date())

    user, created_user = _find_or_create_bootstrap_user(username, email)
    if retained is not None and (
        created_user or user.id != retained.admin_id or user.username != retained.username
        or user.email != retained.email or not user.is_active or user.role != "grandmaster"
    ):
        raise ValueError("Bootstrap administrator changed during synchronization")
    if created_user:
        user.username = username
        user.email = email
        user.first_name = username
        user.last_name = ""
        user.full_name = username
        user.employee_id = "BOOTSTRAP"
        user.supervisor_name = "System Bootstrap"
        user.work_area = "NeoGateway"
        user.access_reason = "Initial NeoGateway Grandmaster bootstrap."
        user.role = "grandmaster"
        user.is_active = True
        user.email_verified_at = datetime.utcnow()
        user.password_reset_required = False
        user.mfa_required = False
        user.mfa_enabled = False
        set_user_password(user, password)

    password_applied = created_user
    db.session.flush()

    # Provision grants only for a newly initialized identity. Missing or
    # revoked grants on an existing account are not a startup recovery signal.
    membership = (backfill_default_gateway_node_roles(user, role="grandmaster")
                  if created_user else GatewayMembership.query.filter_by(
                      user_id=user.id, gateway_id=gateway.id,
                  ).first())

    db.session.commit()
    from app.services.node_watcher_provisioning import reconcile_watcher_nodes

    watcher_reconciliation, watcher_verification = reconcile_watcher_nodes(user, gateway)
    if watcher_reconciliation:
        db.session.commit()
    from app.services.staffing_identity_reconciliation import reconcile_accounts
    identity_receipt = reconcile_accounts(user, gateway)
    if identity_receipt:
        db.session.commit()
    app.logger.info("NeoStaffing Door Final repair: corrected=%s", shift_door_finals_corrected)

    return {
        "username": user.username,
        "staffing_identity_reconciliation": identity_receipt,
        "watcher_reconciliation": watcher_reconciliation,
        "watcher_verification": watcher_verification,
        "shift_door_finals_corrected": shift_door_finals_corrected,
        "neosubzero_management_minimums": subzero_minimums,
        "neosubzero_management_rule_changes": {
            key: (prior_subzero_minimums.get(key), role)
            for key, role in subzero_minimums.items()
            if prior_subzero_minimums.get(key) != role
        },
        "email": user.email,
        "gateway_code": gateway.code,
        "created_user": created_user,
        "password_applied": password_applied,
        "used_fallback_password": used_fallback,
        "node_count": NeoNode.query.filter_by(is_active=True).count(),
        "membership_count": GatewayMembership.query.filter_by(user_id=user.id).count(),
        "grandmaster_role_count": GatewayNodeRole.query.filter_by(
            gateway_membership_id=membership.id if membership else None,
            role="grandmaster",
            is_active=True,
        ).count(),
    }


def _ensure_staffing_sort_roots():
    """Seed requested empty Sort roots; never alter an existing organization.

    This is deployment seed data, not an attendance pairing/order definition.
    Workday configuration must use real configured Sort IDs and chronology.
    """
    existing = {
        row.name.strip().casefold()
        for row in StaffingUnit.query.filter_by(unit_type="sort", parent_id=None).all()
    }
    for name in ("Twilight", "Day", "Sunrise", "Preload"):
        if name.casefold() not in existing:
            db.session.add(StaffingUnit(unit_type="sort", name=name, active=True))


def _resolve_bootstrap_credentials(app):
    username = os.getenv(BOOTSTRAP_USERNAME_ENV, DEFAULT_BOOTSTRAP_USERNAME).strip()
    email = os.getenv(BOOTSTRAP_EMAIL_ENV, DEFAULT_BOOTSTRAP_EMAIL).strip().lower()
    password = os.getenv(BOOTSTRAP_PASSWORD_ENV)

    if not username:
        username = DEFAULT_BOOTSTRAP_USERNAME
    if not email:
        email = DEFAULT_BOOTSTRAP_EMAIL

    if password:
        return username, email, password, False

    if _is_sqlite_database(app):
        return username, email, LOCAL_SQLITE_FALLBACK_PASSWORD, True

    raise RuntimeError(f"Set {BOOTSTRAP_PASSWORD_ENV} before bootstrapping a non-SQLite database.")


def _find_or_create_bootstrap_user(username, email):
    with db.session.no_autoflush:
        user = User.query.filter_by(username=username).first()
        if not user:
            user = User.query.filter_by(email=email).first()

        existing_email_user = User.query.filter(
            User.email == email,
            User.id != getattr(user, "id", None),
        ).first()

    if existing_email_user:
        raise RuntimeError("Bootstrap email belongs to a different user.")

    if user:
        return user, False

    user = User(username=username)
    db.session.add(user)
    return user, True


def _is_sqlite_database(app):
    database_uri = str(app.config.get("SQLALCHEMY_DATABASE_URI", ""))
    return database_uri.startswith("sqlite:")

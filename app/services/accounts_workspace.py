"""Current-authority UI services. Staged scoped roles remain inactive.

Request attempts/decisions reuse Phase 2 history. Entitlements are still changed
only by the existing, Phase 1 protected application/membership services.
"""
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
import json
from uuid import UUID, uuid4

from flask import current_app
from flask_login import current_user
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.extensions import db
from app.services.form_feedback import FormFieldError
from app.models import AccountAccessDecision, AccountAccessRequest, AccountSecurityEvent, GatewayMembership, GatewayNodeRole, PortalAppAccess, User, FuelDriverIdentity, FuelVendorMembership, FuelVendorCompany
from app.models.account_preference import AccountPreference
from app.services.account_foundation import AccountConflict, atomic_account_change
from app.services.account_security import lock_administration, record_security_change
from app.services.access_control import (
    get_current_gateway, is_restricted_driver, portal_app_definitions, user_has_app_access, user_has_gateway_access,
)
from app.services.permission_rules import user_can


CRYOCHECK_URL = "https://cryocheck.onrender.com"


def available_applications():
    return [app for app in portal_app_definitions() if not app.get("coming_soon")]


def require_available_app(code):
    if code not in {app["code"] for app in available_applications()}:
        raise ValueError("This application is not available for requests or approvals.")


def authorized_applications(user, *, read_only=False):
    if not user.is_active or is_restricted_driver(user):
        return []
    from app.services.request_cache import request_cached

    def read():
        from app.services.permission_rules import preload_permission_rules
        permissions = {"neogateway": "neogateway.landing.view", "neostaffing": "neostaffing.board.view"}
        if read_only:
            preload_permission_rules(("neoapps.portal.view", "neoapps.user_management.view"))
        gateway_code = current_app.config["DEFAULT_GATEWAY_CODE"]
        return [app for app in available_applications()
                if user_has_app_access(user, app["code"], read_only=read_only)
                and user_can(permissions[app["code"]], user=user)
                and (app["code"] != "neogateway" or user_has_gateway_access(user, gateway_code))]

    return request_cached("navigation.authorized_applications", (user.id, read_only), read)


def preference(user):
    return db.session.get(AccountPreference, user.id)


def _snapshots(user_ids):
    """Read persisted fields once per table. Keep the original per-account digest and ordering."""
    from app.models import AccountAuthorizationState, AccountScopedRole

    if not user_ids:
        return {}

    def rows(model, key, ids, order):
        if not ids:
            return ()
        statement = model.__table__.select().where(key.in_(ids)).order_by(order)
        return db.session.execute(statement).mappings()

    def by_user(model):
        grouped = defaultdict(list)
        for row in rows(model, model.user_id, user_ids, model.id):
            grouped[row["user_id"]].append(dict(row))
        return grouped

    identities = {r["id"]: dict(r) for r in rows(User, User.id, user_ids, User.id)}
    memberships = by_user(GatewayMembership)
    owners = {m["id"]: uid for uid, group in memberships.items() for m in group}
    grants = defaultdict(list)
    for grant in rows(GatewayNodeRole, GatewayNodeRole.gateway_membership_id, owners.keys(), GatewayNodeRole.id):
        grants[owners[grant["gateway_membership_id"]]].append(dict(grant))
    apps = by_user(PortalAppAccess)
    scopes = by_user(AccountScopedRole)
    attempts = by_user(AccountAccessRequest)
    preferences = {r["user_id"]: dict(r) for r in rows(
        AccountPreference, AccountPreference.user_id, user_ids, AccountPreference.user_id)}
    drivers = {r["user_id"]: dict(r) for r in rows(
        FuelDriverIdentity, FuelDriverIdentity.user_id, user_ids, FuelDriverIdentity.user_id)}
    affiliations = by_user(FuelVendorMembership)
    company_ids = {uid: sorted({m["company_id"] for m in group}) for uid, group in affiliations.items()}
    companies = {r["id"]: dict(r) for r in rows(
        FuelVendorCompany, FuelVendorCompany.id, {cid for ids in company_ids.values() for cid in ids}, FuelVendorCompany.id)}
    state = db.session.get(AccountAuthorizationState, 1)
    snapshots = {}
    for uid, identity in identities.items():
        # Last-login changes do not make an administrator's independent review stale.
        identity.pop("last_login", None)
        payload = [(state.active, state.version) if state else None, identity, memberships[uid], grants[uid],
                   apps[uid], attempts[uid], preferences.get(uid), drivers.get(uid), affiliations[uid],
                   [companies[cid] for cid in company_ids.get(uid, ())], scopes[uid]]
        snapshots[uid] = sha256(json.dumps(payload, default=str, sort_keys=True).encode()).hexdigest()
    return snapshots


def review_tokens(users):
    """Sign the current directory page without per-subject reads or cross-request caching."""
    snapshots = _snapshots([user.id for user in users])
    serializer = URLSafeTimedSerializer(current_app.secret_key, salt="accounts-workspace-v1")
    return {uid: serializer.dumps({"actor": current_user.id, "session": current_user.auth_session_version,
                                   "target": uid, "state": digest}) for uid, digest in snapshots.items()}


def review_token(target):
    return review_tokens([target])[target.id]


def verify_review(target, token):
    from app.services.account_deletion import receipt
    if receipt(target.id):
        raise AccountConflict("This account was deleted. Its historical identity is read-only.")
    try:
        value = URLSafeTimedSerializer(current_app.secret_key, salt="accounts-workspace-v1").loads(token, max_age=1200)
    except (BadSignature, SignatureExpired, TypeError):
        raise AccountConflict("This review expired. Reload and review the current account before retrying.") from None
    if value != {"actor": current_user.id, "session": current_user.auth_session_version,
                 "target": target.id, "state": _snapshots([target.id]).get(target.id)}:
        raise AccountConflict("The account or request changed. No changes saved; review the current state.")


def lock_self():
    user_id, version = current_user.id, current_user.auth_session_version
    # Same serialization order as legacy account/request writers.
    actor = lock_administration()
    if actor.id != user_id or actor.auth_session_version != version:
        raise AccountConflict("Your session changed. Sign in again.")
    return actor


def gateway_membership_needs_review(user):
    """An app entitlement never substitutes for an approved gateway membership."""
    gateway = get_current_gateway()
    if not gateway or not gateway.is_active:
        return False
    membership = GatewayMembership.query.filter_by(user_id=user.id, gateway_id=gateway.id).first()
    return not membership or membership.status != 'approved' or not membership.is_active


def new_attempt(user, code, reason, key=None, *, registration=False):
    require_available_app(code)
    reason = str(reason or "").strip()
    if not 3 <= len(reason) <= 2000:
        raise FormFieldError("reason", "Enter an access reason of 3–2000 characters.")
    try:
        key = str(UUID(key)) if key else str(uuid4())
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid request identifier.") from None
    prior = AccountAccessRequest.query.filter_by(user_id=user.id, request_key=key).first()
    if prior:
        if prior.app_code == code and prior.reason == reason:
            return prior
        raise AccountConflict("Request identifier already used.")
    if AccountAccessRequest.query.filter_by(user_id=user.id, app_code=code, state="pending").first():
        raise AccountConflict("An open request already exists for this application.")
    live = PortalAppAccess.query.filter_by(user_id=user.id, app_code=code).first()
    gateway_review = bool(not registration and code == 'neogateway' and live and live.status == 'approved'
                          and live.is_active and gateway_membership_needs_review(user))
    if not registration and live and (live.status == "pending" and live.is_active or live.status == "approved" and live.is_active) and not gateway_review:
        raise AccountConflict("This application already has access or a pending request.")
    attempt = AccountAccessRequest(user_id=user.id, app_code=code, reason=reason, request_key=key)
    db.session.add(attempt)
    db.session.flush()
    previous = None
    if live and live.status == "denied":
        # Preserve the actual legacy decision as observed now, without inventing
        # an earlier request attempt or assigning a fictional decision date.
        previous = {"status": live.status, "denied_at": str(live.denied_at) if live.denied_at else None,
            "denied_by": live.denied_by_user_id, "denial_notes": live.denial_notes}
    db.session.add(AccountSecurityEvent(actor_user_id=user.id, subject_user_id=user.id,
        action="access_request_created", details={"request_id": attempt.id, "app_code": code,
            "origin": "registration" if registration else "my_account", "effective_access_changed": False,
            "previous_legacy_decision_observed": previous,
            "gateway_membership_review": get_current_gateway().id if gateway_review else None}))
    return attempt


def application_decision_reason(outcome, reason):
    """Approval/denial explanations are optional; revocation keeps its guard."""
    reason = str(reason or "").strip()
    if len(reason) > 2000:
        raise FormFieldError("reason", "Decision reason must be at most 2000 characters.")
    if outcome not in {"approved", "denied", "change_role"} and len(reason) < 3:
        raise FormFieldError("reason", "Enter a decision reason of 3–2000 characters.")
    return reason


def close_open_attempt(user, code, outcome, reason):
    """Legacy and new writers close the same open attempt once, in their transaction."""
    attempt = AccountAccessRequest.query.filter_by(user_id=user.id, app_code=code, state="pending").with_for_update().first()
    if not attempt:
        return
    attempt.state = outcome
    attempt.version += 1
    event = AccountSecurityEvent(actor_user_id=current_user.id, subject_user_id=user.id,
        action="access_request_decided", details={"request_id": attempt.id, "app_code": code,
            "outcome": outcome, "version": attempt.version, "reason": reason or "Administrator decision",
            "entitlement_source": "existing_authorization"})
    db.session.add(event)
    db.session.flush()
    db.session.add(AccountAccessDecision(request_id=attempt.id, outcome=outcome,
        reason=reason or "Administrator decision", security_event_id=event.id))


@atomic_account_change
def save_preferences(token, preferred_app, show_cryocheck):
    actor = lock_self()
    verify_review(actor, token)
    selected = preferred_app or None
    if selected and selected not in {app["code"] for app in authorized_applications(actor)}:
        raise ValueError("Choose an application you can currently access, or turn the preference off.")
    row = preference(actor)
    before = {"preferred_app": row.preferred_app, "show_cryocheck": row.show_cryocheck} if row else None
    if row is None:
        row = AccountPreference(user_id=actor.id)
        db.session.add(row)
    else:
        row.version += 1
    row.preferred_app = selected
    row.show_cryocheck = bool(show_cryocheck)
    record_security_change("account_preferences_changed", actor, before=before,
        after={"preferred_app": selected, "show_cryocheck": bool(show_cryocheck)})
    db.session.flush()

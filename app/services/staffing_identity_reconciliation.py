"""Single deployment reconciliation with a private receipt and aggregate diagnostics."""

from collections import Counter

from flask import current_app
from sqlalchemy import select
from sqlalchemy.orm import aliased
from app.extensions import db
from app.models import (
    AccountScopedRole,
    AccountSecurityEvent,
    GatewayMembership,
    GatewayNodeRole,
    NeoNode,
    PortalAppAccess,
    User,
)
from app.services.staffing_identity import active_identity_account, lock, synchronize

ACTION = "staffing_identity_population_reconciled"
INACTIVE_CLAIMS_ACTION = "staffing_identity_inactive_claims_reconciled"


def _access_records():
    snapshots = {
        "accounts": db.session.execute(
            select(User.id, User.role, User.is_active).order_by(User.id)
        ).all()
    }
    for model in (PortalAppAccess, GatewayMembership, GatewayNodeRole, AccountScopedRole):
        table = model.__table__
        snapshots[table.name] = db.session.execute(table.select().order_by(*table.primary_key)).all()
    return snapshots


def reconcile_accounts(actor, gateway):
    lock(db.session)
    prior = AccountSecurityEvent.query.filter_by(action=ACTION).first()
    if prior:
        return _reconcile_inactive_claims(actor)
    before = _access_records()
    states = synchronize(db.session, actor_id=actor.id)
    db.session.flush()
    if before != _access_records():
        raise RuntimeError(
            "Access records changed during staffing reconciliation. Retry the transaction."
        )

    apps = {r.user_id: r for r in PortalAppAccess.query.filter_by(app_code="neogateway")}
    memberships = {r.user_id: r for r in GatewayMembership.query.filter_by(gateway_id=gateway.id)}
    grants = dict(
        db.session.query(GatewayNodeRole.gateway_membership_id, GatewayNodeRole.is_active)
        .join(NeoNode)
        .filter(NeoNode.code == "sektor", NeoNode.is_active.is_(True))
        .all()
    )
    # Evaluate the ordinary authorization service only for explicit active grants.
    # This avoids implicit legacy grant creation while checking the deployed rules.
    from app.services.permission_rules import user_can

    approved_types = {
        row.subject_user_id
        for row in AccountSecurityEvent.query.filter_by(action="account_type_decided")
        if (row.details or {}).get("outcome") == "approved"
        and (row.details or {}).get("selected") == "full"
    }
    review = {}
    for user_id, _, active in before["accounts"]:
        application = apps.get(user_id)
        member = memberships.get(user_id)
        if states[user_id] == "excluded":
            status = "restricted"
        elif not active:
            status = "account_inactive"
        elif application is None or not application.is_active or application.status != "approved":
            status = "gateway_application_" + (
                application.status if application and application.is_active else "absent_or_inactive"
            )
        elif not member or not member.is_active or member.status != "approved":
            status = "gateway_membership_ineligible"
        elif not grants.get(member.id):
            status = "sektor_assignment_absent_or_inactive"
        else:
            user = db.session.get(User, user_id)
            with current_app.test_request_context("/neosektor/live-counts"):
                if not user_can("neogateway.landing.view", user=user):
                    status = "gateway_landing_restricted"
                elif not user_can("neosektor.dashboard.view", user=user):
                    status = "sektor_navigation_restricted"
                elif not user_can("neosektor.live_counts.view", user=user):
                    status = "sektor_live_counts_restricted"
                else:
                    status = "sektor_live_counts_authorized"
        if user_id in approved_types and status.startswith("gateway_application_"):
            status = "full_type_approved_" + status
        review[user_id] = {"identity": states[user_id], "access": status}

    if before != _access_records():
        raise RuntimeError("Access records changed during Watcher verification.")
    counts = dict(Counter(states.values()))
    access = dict(Counter(item["access"] for item in review.values()))
    receipt = {
        "accounts": len(states),
        "identities": counts,
        "gateway_access": access,
        "preserved": {key: len(value) for key, value in before.items()},
    }
    db.session.add(
        AccountSecurityEvent(
            actor_user_id=actor.id,
            subject_user_id=actor.id,
            action=ACTION,
            details={"summary": receipt, "accounts": review},
        )
    )
    _record_inactive_claims(actor, {"covered_by_initial_reconciliation": True})
    # Private deployment output uses only account keys and outcomes, never
    # employee numbers, names, contact details or credential material.
    return dict(receipt, account_outcomes=review)


def _record_inactive_claims(actor, details):
    db.session.add(AccountSecurityEvent(actor_user_id=actor.id, subject_user_id=actor.id,
                                       action=INACTIVE_CLAIMS_ACTION, details=details))


def _reconcile_inactive_claims(actor):
    """Recheck only active accounts whose old evidence could contain a retired claimant."""
    if AccountSecurityEvent.query.filter_by(action=INACTIVE_CLAIMS_ACTION).first():
        return None
    inactive = aliased(User)
    overlapping_claim = select(inactive.id).where(
        inactive.is_active.is_(False),
        db.func.trim(inactive.employee_id) == db.func.trim(User.employee_id),
    ).exists()
    ids = db.session.scalars(select(User.id).where(
        active_identity_account(), User.employee_id.is_not(None), overlapping_claim,
    )).all()
    before = _access_records() if ids else None
    states = synchronize(db.session, ids, actor_id=actor.id) if ids else {}
    if before is not None:
        db.session.flush()
        if before != _access_records():
            raise RuntimeError("Access changed while reconciling inactive employee ID claims.")
    summary = {"rechecked_active_accounts": len(ids), "identities": dict(Counter(states.values()))}
    _record_inactive_claims(actor, summary)
    return dict(summary, account_outcomes={})

"""Account-to-person evidence. Never write authorization or personnel history here."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
import re

from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session
from flask import has_request_context
from flask_login import current_user

from app.extensions import db
from app.models import (
    User,
    StaffingPerson,
    PortalAppAccess,
    GatewayMembership,
    FuelDriverIdentity,
    NeoScorpionVendorAccount,
    AccountSecurityEvent,
)
from app.models.staffing_account_identity import StaffingAccountIdentity as Identity

ERRORS = ("missing", "invalid", "unmatched", "ambiguous", "conflicting")
ID = re.compile(r"(?:[0-9]{7}|[0-9]{10})")
# Match str.strip() for bound lookups and duplicate counts in PostgreSQL and SQLite.
ID_WHITESPACE = "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
FIELDS = {
    User: ("employee_id", "first_name", "last_name", "full_name", "is_active"),
    StaffingPerson: ("employee_id", "first_name", "last_name"),
    PortalAppAccess: ("status", "is_active"),
    GatewayMembership: ("status", "is_active"),
    FuelDriverIdentity: ("account_type", "requested_driver"),
    NeoScorpionVendorAccount: ("user_id",),
}


def valid_id(value):
    value = (value or "").strip()
    if not ID.fullmatch(value):
        raise ValueError("Employee ID must contain exactly 7 or 10 digits.")
    return value


def normalized_id_column(column):
    return db.func.trim(column, ID_WHITESPACE)


def lock(session):
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(724198234)"))


def name(first, last):
    return " ".join((first + " " + last).casefold().split()) if first and last else ""


def active_identity_account():
    """Identify accounts eligible to contribute claims in staffing reconciliation."""
    return User.is_active.is_(True)


def actionable_identity_errors():
    return Identity.query.join(Identity.user).filter(active_identity_account(), Identity.state.in_(ERRORS))


def linked_person(user):
    if not user or not user.id or not user.is_active:
        return None
    return (
        db.session.query(StaffingPerson)
        .join(Identity, Identity.person_id == StaffingPerson.id)
        .filter(
            Identity.user_id == user.id,
            Identity.state == "linked",
            StaffingPerson.active.is_(True),
        )
        .one_or_none()
    )


def synchronize(session, user_ids=None, keys=(), actor_id=None, person_ids=()):
    """Resolve one transaction's affected accounts, or audit the entire population."""
    lock(session)
    users = session.query(
        User.id, User.employee_id, User.first_name, User.last_name, User.full_name,
        active_identity_account().label("active"),
    )
    if user_ids is not None:
        conditions = [User.id.in_(user_ids), normalized_id_column(User.employee_id).in_(keys)]
        if person_ids:
            conditions.append(
                User.id.in_(session.query(Identity.user_id).filter(Identity.person_id.in_(person_ids)))
            )
        users = users.filter(db.or_(*conditions))
    users = users.order_by(User.id).all()
    results = {user.id: "inactive" for user in users if not user.active}
    active_users = [user for user in users if user.active]
    ids = [user.id for user in active_users]
    if not ids:
        return results
    keys = {(user.employee_id or "").strip() for user in active_users} - {""}
    people = defaultdict(list)
    for p in session.query(
        StaffingPerson.id,
        StaffingPerson.employee_id,
        StaffingPerson.first_name,
        StaffingPerson.last_name,
    ).filter(normalized_id_column(StaffingPerson.employee_id).in_(keys)):
        people[p.employee_id.strip()].append(p)
    owners = Counter(
        k
        for k, in session.query(normalized_id_column(User.employee_id)).filter(
            active_identity_account(), normalized_id_column(User.employee_id).in_(keys)
        )
    )
    restricted = {
        i
        for i, in session.query(NeoScorpionVendorAccount.user_id).filter(
            NeoScorpionVendorAccount.user_id.in_(ids)
        )
    }
    restricted.update(
        i
        for i, in session.query(FuelDriverIdentity.user_id).filter(
            FuelDriverIdentity.user_id.in_(ids),
            db.or_(
                FuelDriverIdentity.requested_driver.is_(True),
                FuelDriverIdentity.account_type.in_(("fuel_driver", "vendor_supervisor")),
            ),
        )
    )
    approved = set()
    for model in (PortalAppAccess, GatewayMembership):
        approved.update(
            i
            for i, in session.query(model.user_id).filter(
                model.user_id.in_(ids), model.status == "approved", model.is_active.is_(True)
            )
        )
    undecided = set(ids) - approved - restricted
    if undecided:
        for account, details in (
            session.query(AccountSecurityEvent.subject_user_id, AccountSecurityEvent.details)
            .filter(
                AccountSecurityEvent.subject_user_id.in_(undecided),
                AccountSecurityEvent.action == "account_type_decided",
            )
            .order_by(AccountSecurityEvent.id)
        ):
            if details.get("outcome") == "approved" and details.get("selected") == "full":
                approved.add(account)
            else:
                approved.discard(account)
    # Inactive accounts do not claim a directory number, but a saved person
    # reservation still protects historical ownership and its unique FK.
    links = (
        session.query(Identity)
        .populate_existing()
        .filter(
            db.or_(
                Identity.user_id.in_(ids),
                Identity.person_id.in_([p.id for group in people.values() for p in group]),
            )
        )
        .all()
    )
    by_user = {row.user_id: row for row in links}
    reserved = {row.person_id: row.user_id for row in links if row.person_id}
    for user in active_users:
        row = by_user.get(user.id)
        if user.id in restricted:
            if row:
                session.delete(row)
            results[user.id] = "excluded"
            continue
        key = (user.employee_id or "").strip()
        matches = people.get(key, ())
        person = matches[0] if len(matches) == 1 else None
        label = name(user.first_name, user.last_name) or " ".join(
            (user.full_name or "").casefold().split()
        )
        evidence = sha256(
            json.dumps(
                [
                    key,
                    label,
                    owners[key],
                    sorted((p.id, name(p.first_name, p.last_name), reserved.get(p.id) if reserved.get(p.id) != user.id else None) for p in matches),
                ]
            ).encode()
        ).hexdigest()
        decision = row.decision if row and row.evidence == evidence else None
        previous = row.person_id if row else None
        if not key:
            state = "missing"
        elif not ID.fullmatch(key):
            state = "invalid"
        elif owners[key] != 1 or len(matches) > 1:
            state = "ambiguous"
        elif not person:
            state = "unmatched"
        elif reserved.get(person.id, user.id) != user.id or previous not in (None, person.id):
            state = "conflicting"
        elif not (
            decision == "confirmed" or label and label == name(person.first_name, person.last_name)
        ):
            state = "conflicting"
        elif user.id not in approved:
            state = "pending"
        else:
            state = "linked"
        if decision == "accepted":
            state = "accepted"
        target = person.id if state == "linked" else previous
        if not row:
            row = Identity(user_id=user.id)
            session.add(row)
        if row.state != state or row.person_id != target or row.evidence != evidence:
            if actor_id and (row.state == "linked" or state == "linked"):
                session.add(
                    AccountSecurityEvent(
                        actor_user_id=actor_id,
                        subject_user_id=user.id,
                        action="staffing_link_reconciled",
                        details=dict(state=state, previous_person_id=previous, person_id=target),
                    )
                )
            row.state, row.person_id, row.evidence, row.decision = state, target, evidence, decision
        results[user.id] = state
    return results


@event.listens_for(Session, "before_flush")
def track_changes(session, context, instances):
    changes = []
    for obj in session.new.union(session.dirty).union(session.deleted):
        fields = FIELDS.get(type(obj))
        if not fields:
            continue
        attrs = inspect(obj).attrs
        if (
            obj not in session.new
            and obj not in session.deleted
            and not any(attrs[k].history.has_changes() for k in fields)
        ):
            continue
        old_keys = list(attrs.employee_id.history.deleted) if "employee_id" in fields else []
        changes.append((obj, old_keys))
    if changes:
        lock(session)
        # An expired ORM attribute can lose its previous ID when assigned. Include
        # the persisted key so formerly ambiguous accounts are reconsidered too.
        for model in (User, StaffingPerson):
            previous = {
                obj.id: old
                for obj, old in changes
                if isinstance(obj, model)
                and inspect(obj).persistent
                and inspect(obj).attrs.employee_id.history.has_changes()
            }
            if previous:
                for pk, key in session.query(model.id, model.employee_id).filter(model.id.in_(previous)):
                    previous[pk].append(key)
        session.info["staffing_identity_changes"] = changes


@event.listens_for(Session, "after_flush_postexec")
def apply_changes(session, context):
    changes = session.info.pop("staffing_identity_changes", ())
    if not changes:
        return
    ids, keys, person_ids = set(), set(), set()
    for obj, old in changes:
        if inspect(obj) not in context.states:
            continue
        if isinstance(obj, (User, StaffingPerson)):
            keys.update(v.strip() for v in (*old, obj.employee_id) if v)
        if isinstance(obj, User):
            ids.add(obj.id)
        elif isinstance(obj, StaffingPerson):
            person_ids.add(obj.id)
        else:
            ids.add(obj.user_id)
    actor = current_user.get_id() if has_request_context() and current_user.is_authenticated else None
    synchronize(session, ids, keys, actor, person_ids)


@event.listens_for(Session, "after_soft_rollback")
def forget_changes(session, transaction):
    session.info.pop("staffing_identity_changes", None)

"""Administrator review of staffing identity, independent of account access."""

from flask import abort, g, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import contains_eager

from app.services.auth_session_security import admin_change_committed
from app.auth import bp
from app.neoaccounts.accounts import _tabs
from app.extensions import db
from app.models import StaffingPerson, User
from app.services.account_security import lock_administration, record_security_change
from app.services.account_types import administrator
from app.services.fuel_driver_accounts import guard_identity_unique
from app.services.form_feedback import FormFieldError, contextual_form_error, flash_form_feedback, parse_form_field
from app.services.staffing_identity import (
    Identity, actionable_identity_errors, active_identity_account, lock, name,
    normalized_id_column, synchronize, valid_id,
)


def candidates(row, people):
    user = row.user
    label = name(user.first_name, user.last_name) or " ".join((user.full_name or "").casefold().split())
    return [
        p
        for p in people
        if p.id == row.person_id
        or (user.employee_id and p.employee_id.strip() == user.employee_id.strip())
        or (label and name(p.first_name, p.last_name) == label)
    ]


@bp.get("/accounts/id-errors")
@login_required
def staffing_id_errors():
    if not administrator(current_user):
        abort(403)
    rows = (
        actionable_identity_errors().options(contains_eager(Identity.user))
        .order_by(Identity.user_id)
        .all()
    )
    people = (
        db.session.query(
            StaffingPerson.id,
            StaffingPerson.first_name,
            StaffingPerson.last_name,
            StaffingPerson.employee_id,
        )
        .order_by(StaffingPerson.id)
        .all()
        if rows
        else []
    )
    lookup_user = request.args.get("account", type=int)
    lookup_id = request.args.get("staffing_id", "").strip()
    choices = []
    for row in rows:
        matches = candidates(row, people)
        if row.user_id == lookup_user and lookup_id:
            matches.extend(p for p in people if p.employee_id == lookup_id and p not in matches)
        choices.append((row, matches))
    return render_template("neoaccounts/id_errors.html", entries=choices, **_tabs("id-errors", identity_error_count=len(rows)))


@bp.post("/accounts/id-errors/<int:user_id>")
@login_required
def staffing_id_resolution(user_id):
    if not administrator(current_user):
        abort(403)
    try:
        actor = lock_administration()
        if not administrator(actor):
            abort(403)
        lock(db.session)
        synchronize(db.session, {user_id})
        db.session.flush()
        row = actionable_identity_errors().filter(Identity.user_id == user_id).one_or_none()
        if row is None or request.form.get("evidence") != row.evidence:
            abort(409)
        user = row.user
        if request.form.get("action") != "accept" and (
            user.id == actor.id or user.role == "grandmaster"
        ):
            raise ValueError("Protected administrator identities require separate review.")
        action = request.form.get("action")
        previous = row.person_id
        changes = {}
        if action == "account":
            value = parse_form_field(request.form, "employee_id", valid_id)
            guard_identity_unique(value, user.id)
            changes = dict(previous_employee_id=user.employee_id, employee_id=value)
            user.employee_id = value
        elif action in ("staffing", "confirm"):
            person = db.get_or_404(StaffingPerson, request.form.get("person_id", type=int))
            if person.employee_id != request.form.get("previous_id") or (
                action == "confirm" and not candidates(row, [person])
            ):
                abort(409)
            if (person.first_name, person.last_name) != (
                request.form.get("previous_first"),
                request.form.get("previous_last"),
            ):
                abort(409)
            owner = Identity.query.filter_by(person_id=person.id).first()
            if owner and owner.user_id != user_id:
                raise ValueError("Another account holds this staffing identity.")
            if action == "staffing":
                value = parse_form_field(request.form, "employee_id", valid_id)
                if value != user.employee_id:
                    raise FormFieldError("employee_id", "The corrected staffing ID must match this account.")
                if User.query.filter(
                    active_identity_account(), User.id != user_id,
                    normalized_id_column(User.employee_id) == person.employee_id.strip()
                ).first():
                    raise ValueError(
                        "Another account claims this staffing employee ID. Review that account first."
                    )
                duplicate = StaffingPerson.query.filter(
                    StaffingPerson.id != person.id, normalized_id_column(StaffingPerson.employee_id) == value
                ).first()
                if duplicate:
                    raise FormFieldError("employee_id", "Another staffing person already has this employee ID.")
                changes = dict(
                    staffing_person_id=person.id,
                    previous_employee_id=person.employee_id,
                    employee_id=value,
                )
                person.employee_id = value
            else:
                if valid_id(user.employee_id) != person.employee_id.strip():
                    raise ValueError("Correct the employee ID before confirming this person.")
                row.person_id = person.id
                row.decision = "confirmed"
        elif action == "accept":
            row.person_id = None
            row.decision = "accepted"
        else:
            abort(400)
        db.session.flush()
        synchronize(db.session, {user_id}, actor_id=actor.id)
        db.session.flush()
        if action == "confirm" and row.state not in ("linked", "pending"):
            raise ValueError("Resolve the duplicate or conflicting identity before confirming.")
        record_security_change(
            "staffing_identity_reviewed",
            user,
            resolution=action,
            state=row.state,
            previous_person_id=previous,
            person_id=row.person_id,
            **changes
        )
        db.session.commit()
        admin_change_committed()
        flash_form_feedback("staffing-id-resolution", "Staffing identity decision saved.")
    except (ValueError, IntegrityError) as exc:
        db.session.rollback()
        message = str(exc) if isinstance(exc, ValueError) else "Employee ID is already in use."
        if g.get("contextual_form_key"):
            return contextual_form_error(exc, message, 400)
        flash_form_feedback("staffing-id-resolution", message, "error")
    return redirect(url_for("auth.staffing_id_errors"))

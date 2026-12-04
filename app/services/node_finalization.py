"""Durable opt-in MotherBrain node lifecycle. No tables join application bootstrap."""

from datetime import timedelta

from sqlalchemy import (JSON, BigInteger, Boolean, Column, DateTime, Index, Integer, LargeBinary, MetaData, String, Table,
                        and_, insert, select, text, update)

from app.extensions import db


DURATIONS = (5, 10, 15, 30, 45, 60)
PROVISIONAL_MINUTES = 15
SCHEMA = MetaData()
EPOCH = Table("node_finalization_pilot_epochs", SCHEMA,
    Column("scope", BigInteger, primary_key=True), Column("revision", BigInteger, nullable=False))
SETTINGS = Table("node_finalization_pilot_settings", SCHEMA,
    Column("gateway_id", Integer, primary_key=True), Column("node", String(32), primary_key=True),
    Column("sort_name", String(32), primary_key=True), Column("minutes", Integer, nullable=False),
    Column("changed_at", DateTime, nullable=False), Column("changed_by", Integer, nullable=False))
STATE = Table("node_finalization_pilot_state", SCHEMA,
    Column("operation_id", Integer, primary_key=True), Column("node", String(32), primary_key=True),
    Column("gateway_id", Integer, nullable=False), Column("phase", String(16), nullable=False),
    Column("generation", Integer, nullable=False), Column("deadline", DateTime),
    Column("qualified_at", DateTime), Column("opens_at", DateTime, nullable=False),
    Column("closes_at", DateTime, nullable=False),
    Column("final_generation", Integer), Column("evidence", JSON, nullable=False),
    Column("continuity_broken", Boolean, nullable=False, server_default=text("false")))
Index("ix_node_finalization_pilot_pending", STATE.c.node, STATE.c.closes_at,
      postgresql_where=STATE.c.deadline.is_not(None))
AUDIT = Table("node_finalization_pilot_audit", SCHEMA,
    Column("operation_id", Integer, primary_key=True), Column("node", String(32), primary_key=True),
    Column("generation", Integer, primary_key=True), Column("kind", String(32), nullable=False),
    Column("actor_id", Integer), Column("recorded_at", DateTime, nullable=False),
    Column("details", JSON, nullable=False))
CAPSULE = Table("node_finalization_pilot_capsules", SCHEMA,
    Column("operation_id", Integer, primary_key=True), Column("node", String(32), primary_key=True),
    Column("generation", Integer, primary_key=True), Column("gateway_id", Integer, nullable=False),
    Column("sort_date", String(10), nullable=False), Column("sort_name", String(32), nullable=False),
    Column("created_at", DateTime, nullable=False), Column("sha256", String(64), nullable=False),
    Column("codec", String(20), nullable=False), Column("payload", LargeBinary, nullable=False))


class StaleTransition(ValueError):
    pass


def _key(table, operation_id, node):
    return and_(table.c.operation_id == operation_id, table.c.node == node)


def gate(gateway_id, node):
    # Shared with application writes to master/lineup/operation before they commit.
    if db.session.get_bind().dialect.name == "postgresql":
        db.session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:scope), :gateway)").execution_options(ermac_internal=True),
                           {"scope": "node-finalization:" + node, "gateway": gateway_id})


def configured_duration(gateway_id, node, sort_name):
    return db.session.scalar(select(SETTINGS.c.minutes).where(
        SETTINGS.c.gateway_id == gateway_id, SETTINGS.c.node == node, SETTINGS.c.sort_name == sort_name
    )) or PROVISIONAL_MINUTES


def current_state(operation_id, node):
    return db.session.execute(select(STATE).where(_key(STATE, operation_id, node))).mappings().one_or_none()


def change_duration(gateway_id, node, sort_name, minutes, actor, at):
    if minutes not in DURATIONS:
        raise ValueError("Choose a listed finalization period.")
    gate(gateway_id, node)
    scope = dict(gateway_id=gateway_id, node=node, sort_name=sort_name)
    values = dict(minutes=minutes, changed_by=actor, changed_at=at)
    criteria = and_(*(SETTINGS.c[key] == value for key, value in scope.items()))
    if not db.session.execute(update(SETTINGS).where(criteria).values(**values)).rowcount:
        db.session.execute(insert(SETTINGS).values(**scope, **values))


def record_missed_deadlines(gateway_id, node, now):
    """Called in an already authorized physical window under the gateway gate.

    A past cutoff (or an explicitly abandoned deadline) is evidence that the
    scheduled evaluation was missed. It is not evidence of flight completion.
    """
    rows = db.session.execute(select(STATE).where(
        STATE.c.gateway_id == gateway_id, STATE.c.node == node, STATE.c.deadline <= now,
        (STATE.c.phase == "suspended") | ((STATE.c.phase.in_(("grace", "reopened"))) & (STATE.c.closes_at <= now)),
    ).order_by(STATE.c.operation_id).with_for_update()).mappings().all()
    for row in rows:
        scope = dict(operation_id=row["operation_id"], node=node)
        generation = row["generation"] + 1
        db.session.execute(update(STATE).where(_key(STATE, **scope)).values(
            phase="suspended", generation=generation, deadline=None))
        db.session.execute(insert(AUDIT).values(**scope, generation=generation, kind="finalization_missed",
            recorded_at=now, details={"from": row["phase"], "scheduled_for": row["deadline"].isoformat(),
                "scheduled_generation": row["generation"], "sort_close": row["closes_at"].isoformat()}))
    return len(rows)


def advance(operation, gateway_id, node, now, opens_at, closes_at, qualify, capture, *,
            actor=None, expected_generation=None, writer=False, prepare_deadline=None):
    """Caller owns the transaction, scope gate, window and authorization."""
    state = current_state(operation.id, node)
    old = dict(state) if state else dict(phase="live", generation=0, deadline=None,
                                       qualified_at=None, final_generation=None, evidence={},
                                       opens_at=opens_at, closes_at=closes_at)
    phase, deadline = old["phase"], old["deadline"]
    if actor is not None and (phase != "finalized" or old["generation"] != expected_generation):
        raise StaleTransition("The node changed. Reload Settings before reopening.")
    if phase == "suspended":
        return old

    evidence = qualify()
    eligible = not evidence["blockers"]
    ready_since = old["qualified_at"] if eligible else None
    if eligible and ready_since is None:
        ready_since = now
    kind = None

    if actor is not None:
        phase, kind = "reopened", "manually_reopened"
        deadline = now + timedelta(minutes=configured_duration(gateway_id, node, operation.sort_name))
    elif phase == "reopened":
        if deadline < now and eligible and old["evidence"].get("blockers"):
            # The hold expired without verified eligibility. A late callback must
            # not backdate the new qualifying evidence to the end of that hold.
            phase, kind, ready_since = "grace", "qualified_after_hold", now
            deadline = now + timedelta(minutes=configured_duration(gateway_id, node, operation.sort_name))
        elif deadline <= now and (not writer or not eligible):
            phase, kind = ("finalized", "hold_expired_finalized") if eligible else ("live", "hold_expired")
            deadline = None
    elif old.get("continuity_broken") and eligible and phase in ("grace", "finalized"):
        phase, kind, ready_since = "grace", "qualification_interrupted", now
        deadline = now + timedelta(minutes=configured_duration(gateway_id, node, operation.sort_name))
    elif phase == "grace":
        if not eligible:
            phase, kind, deadline = "live", "qualification_lost", None
        elif deadline <= now and not writer:
            phase, kind, deadline = "finalized", "grace_expired_finalized", None
    elif phase == "finalized":
        if not eligible:
            phase, kind, deadline = "live", "finalization_invalidated", None
        elif old["evidence"].get("required") != evidence["required"]:
            # A new eligible flight/changed R-LC changes the archived evidence.
            phase, kind = "grace", "finalization_changed"
            ready_since = now
            deadline = now + timedelta(minutes=configured_duration(gateway_id, node, operation.sort_name))
    elif eligible:
        phase, kind = "grace", "qualified"
        deadline = now + timedelta(minutes=configured_duration(gateway_id, node, operation.sort_name))

    if (kind is None and state is not None and old["evidence"] == evidence
            and old["opens_at"] == opens_at and old["closes_at"] == closes_at):
        return old
    generation = old["generation"] + int(kind is not None)
    suspend_reason = None
    if prepare_deadline and deadline and (
            kind or state is None or old["opens_at"] != opens_at or old["closes_at"] != closes_at):
        accepted = prepare_deadline(generation, deadline) if deadline < closes_at else None
        if accepted is None:
            suspend_reason = "physical_cutoff" if deadline >= closes_at else "deadline_ownership_uncertain"
        elif kind:
            # A slow pre-commit acknowledgment cannot consume a new grace or reopen period.
            deadline += accepted - now
            if ready_since == now:
                ready_since = accepted
            now = accepted
            if deadline >= closes_at:
                suspend_reason = "physical_cutoff"
        if suspend_reason:
            # Seal the abandoned deadline alongside the successful operational
            # write. Other workers and restarted processes must see direct mode.
            generation = old["generation"] + 1
            phase, kind = "suspended", "finalization_suspended"
    final_generation = old["final_generation"]
    if kind and phase == "finalized":
        capture(generation, now)
        final_generation = generation
    values = dict(gateway_id=gateway_id, phase=phase, generation=generation, deadline=deadline, continuity_broken=False,
                  qualified_at=ready_since, final_generation=final_generation, evidence=evidence,
                  opens_at=opens_at, closes_at=closes_at)
    scope = dict(operation_id=operation.id, node=node)
    if state:
        db.session.execute(update(STATE).where(_key(STATE, **scope)).values(**values))
    else:
        db.session.execute(insert(STATE).values(**scope, **values))
    if kind:
        db.session.execute(insert(AUDIT).values(**scope, generation=generation, kind=kind, actor_id=actor,
            recorded_at=now, details={"from": old["phase"], "to": phase, "qualification": evidence,
                "qualified_at": ready_since.isoformat() if ready_since else None,
                "deadline": deadline.isoformat() if deadline else None,
                "sort_close": closes_at.isoformat(), "final_generation": final_generation,
                **({"reason": suspend_reason} if suspend_reason else {})}))
    return {**scope, **values, "transition": kind}

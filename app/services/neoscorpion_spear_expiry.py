"""Scope optional SPEAR learning to the owning operation's physical Sort."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import aliased

from app.extensions import db
from app.models import (Gateway, GatewaySortMatrix, NeoScorpionSpearFleetObservation as Fleet,
                        NeoScorpionSpearObservation as Observation, NeoScorpionTopOffEvent,
                        SortDateOperation as Operation, SortTimelineSettings, SortTimelineSortSetting as Window)
from app.services.gateway_matrix import DAY_OPTIONS, configured_sort_times_utc, gateway_timezone


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _zone():
    try:
        return ZoneInfo(gateway_timezone())
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return None


def _timeline(query, gateway_id):
    return (query.join(Gateway, Gateway.id == Window.gateway_id)
            .join(SortTimelineSettings, SortTimelineSettings.id == Window.settings_id)
            .where(Window.gateway_id == gateway_id, Window.gateway_code == Gateway.code,
                   SortTimelineSettings.gateway_id == gateway_id))


def open_operations(gateway_id, at=None):
    """Operation id -> exclusive UTC close. A concurrent Sort never extends another."""
    zone = _zone()
    if zone is None:
        return {}
    at = at or utcnow()
    today = at.replace(tzinfo=timezone.utc).astimezone(zone).date()
    yesterday = today - timedelta(days=1)
    matrix = GatewaySortMatrix
    query = _timeline(select(Operation.id, Operation.sort_date, Window.sort_window_start_local,
                             Window.sort_window_end_local).select_from(Window), gateway_id)
    rows = db.session.execute(query.join(Operation, and_(
        Operation.gateway_code == Gateway.code, Operation.sort_name == Window.sort_name))
        .join(matrix, and_(matrix.gateway_id == Gateway.id, matrix.gateway_code == Gateway.code,
                           matrix.sort_name == Window.sort_name))
        .where(Gateway.is_active.is_(True), Operation.archived_at_utc.is_(None),
               or_(Operation.gateway_id.is_(None), Operation.gateway_id == gateway_id),
               matrix.is_active.is_(True),
               or_(*(and_(Operation.sort_date == day, matrix.day_of_week == DAY_OPTIONS[day.weekday()][0])
                     for day in (yesterday, today)))))
    active = {}
    for operation_id, day, start, end in rows:
        first, last = configured_sort_times_utc(day, start, end, zone)
        if first and first.replace(tzinfo=None) <= at < last.replace(tzinfo=None):
            active[operation_id] = last.replace(tzinfo=None)
    return active


def closed_operations(gateway_id, at):
    """Select only operations whose configured close has definitely passed."""
    zone = _zone()
    if zone is None:
        return None
    today = at.replace(tzinfo=timezone.utc).astimezone(zone).date()
    rows = db.session.execute(_timeline(select(Window.sort_name, Window.gateway_code,
        Window.sort_window_start_local, Window.sort_window_end_local), gateway_id))
    conditions = []
    for name, code, start, end in rows:
        if not start or not end or start == end:
            continue
        # Older operations have certainly ended. For the two dates that can
        # intersect today use the configured instant, including DST validation.
        cutoff = today - timedelta(days=2)
        days = [Operation.sort_date <= cutoff]
        for day in (today - timedelta(days=1), today):
            _, close = configured_sort_times_utc(day, start, end, zone)
            if close:
                # At a repeated local hour, stop delivery at the canonical close
                # but leave unfinished evidence until both possible closes pass.
                latest = close.astimezone(zone).replace(fold=1).astimezone(timezone.utc)
                if at >= max(close, latest).replace(tzinfo=None):
                    days.append(Operation.sort_date == day)
        conditions.append(and_(Operation.gateway_code == code, Operation.sort_name == name, or_(*days)))
    if conditions:
        return select(Operation.id).where(or_(Operation.gateway_id == gateway_id, Operation.gateway_id.is_(None)),
                                          or_(*conditions))
    return None


def for_operations(model, operations):
    if model is Observation:
        return Observation.operation_id.in_(operations)
    return Fleet.sent_event_id.in_(select(NeoScorpionTopOffEvent.id).where(
        NeoScorpionTopOffEvent.sort_date_operation_id.in_(operations)))


def pending(model, gateway_id, operations):
    return (model.gateway_id == gateway_id, model.delivered_at.is_(None),
            model.verified_at.is_(None), for_operations(model, operations))


def discardable(model, gateway_id, operations):
    # A saved outcome/reason can still need its parent in the historical scorecard.
    child = aliased(model)
    if model is Observation:
        parent_kind = 'decision'
        link = and_(child.assignment_id == model.assignment_id, child.kind.in_(('reason', 'outcome')),
                    child.payload['payload']['decision_id'].as_string() == model.id)
    else:
        parent_kind = 'fleet'
        link = and_(child.audit_id == model.audit_id, child.kind == 'fleet_outcome')
    # A committed claim may be writing its verification receipt concurrently.
    # Discard failed children first; the parent can go on a subsequent safety scan.
    protected_child = select(child.id).where(child.gateway_id == gateway_id, link,
        or_(child.attempts > 0, child.delivered_at.is_not(None), child.verified_at.is_not(None))).correlate(model).exists()
    return (*pending(model, gateway_id, operations), or_(model.kind != parent_kind, ~protected_child))


def has_pending(gateway_id, operations, *, unattempted_only=False):
    if operations is None:
        return False
    checks = []
    for model in (Observation, Fleet):
        if unattempted_only:
            query = select(model.id).where(*pending(model, gateway_id, operations), model.attempts == 0)
        else:
            query = select(model.id).where(*discardable(model, gateway_id, operations))
        checks.append(query.exists())
    return db.session.scalar(select(or_(*checks)))


def discard_expired(gateway_id, *, now_utc=None, limit=400):
    """Remove local unfinished copies on existing safety scans. Never touch the vault."""
    operations = closed_operations(gateway_id, now_utc or utcnow())
    if operations is None:
        return 0
    count = 0
    for model in (Observation, Fleet):
        scope = discardable(model, gateway_id, operations)
        ids = select(model.id).where(*scope).order_by(model.created_at, model.id).limit(limit).with_for_update(skip_locked=True)
        count += db.session.execute(delete(model).where(model.id.in_(ids), model.verified_at.is_(None),
            model.delivered_at.is_(None)).execution_options(synchronize_session=False)).rowcount
    db.session.commit()
    if count:
        current_app.logger.info('SPEAR expired learning copies discarded: gateway_id=%s count=%s', gateway_id, count)
    return count

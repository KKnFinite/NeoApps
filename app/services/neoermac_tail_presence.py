from collections import Counter, defaultdict
from datetime import datetime, timezone
import re

from app.extensions import db
from app.models import SortDateGoogleMissionLink, SortDateMission


TAIL_PRESENCE_TBD = "tail_tbd"
TAIL_PRESENCE_ASSUMED_HERE = "assumed_here"
TAIL_PRESENCE_ARRIVED = "arrived"
TAIL_PRESENCE_NOT_ARRIVED = "not_arrived"

_STATUS_OVERRIDE_ALLOWED = {"", "scheduled"}

PRESENCE_EVIDENCE_ACTUAL_BLOCK_IN = "actual_block_in"
PRESENCE_EVIDENCE_GOOGLE_HERE = "google_here"
PRESENCE_EVIDENCE_API_ASSUMED_ARRIVED = "api_assumed_arrived"

_EVIDENCE_PRIORITY = {
    None: 0,
    PRESENCE_EVIDENCE_API_ASSUMED_ARRIVED: 1,
    PRESENCE_EVIDENCE_GOOGLE_HERE: 2,
    PRESENCE_EVIDENCE_ACTUAL_BLOCK_IN: 3,
}


def arrival_presence_by_tail(
    operation,
    now=None,
    *,
    arrivals=None,
    departures=None,
    google_links=None,
):
    """Build current-operation arrival presence without caching tail assignments."""
    if not operation:
        return {}

    now_utc = _utc_naive(now) or datetime.now(timezone.utc).replace(tzinfo=None)
    if arrivals is None:
        arrivals = SortDateMission.query.filter_by(
            sort_date_operation_id=operation.id,
            mission_type="arrival",
        ).all()
    links_by_tail, last_slots = _visit_context(operation, google_links, departures)
    presence = {}
    arrivals = list(arrivals)
    tail_counts = Counter(normalize_tail_number(row.assigned_tail_number) for row in arrivals)
    arrival_ids = {row.id for row in arrivals}
    for arrival in arrivals:
        tail = normalize_tail_number(arrival.assigned_tail_number)
        if not tail:
            continue
        arrival_evidence = _arrival_presence_evidence(
            arrival,
            tail,
            (link for link in links_by_tail.get(tail, ())
             if link.sort_date_mission_id == arrival.id or
             (link.sort_date_mission_id not in arrival_ids and tail_counts[tail] == 1)),
            now_utc,
        )
        evidence = arrival_evidence["presence_evidence"]
        state = presence.setdefault(
            tail,
            {
                "last_departure_slot": last_slots.get(tail),
                "has_matching_arrival": True,
                "has_actual_block_in": False,
                "has_google_here": False,
                "has_api_assumed_arrived": False,
                "presence_evidence": None,
            },
        )
        state["has_actual_block_in"] |= arrival_evidence["has_actual_block_in"]
        state["has_google_here"] |= arrival_evidence["has_google_here"]
        state["has_api_assumed_arrived"] |= arrival_evidence[
            "has_api_assumed_arrived"
        ]
        state.setdefault("arrival_events", []).append(
            {
                **arrival_evidence,
                "chronology_at": _mission_chronology_at(arrival, arrival=True),
                "scheduled_at": _utc_naive(arrival.planned_datetime_utc),
                "cancelled": arrival.arrival_status == "cancelled",
                "mission_id": arrival.id,
            }
        )
        current_evidence = state["presence_evidence"]
        if _EVIDENCE_PRIORITY[evidence] > _EVIDENCE_PRIORITY[current_evidence]:
            state["presence_evidence"] = evidence
    return presence


def departure_tail_presence(mission, arrivals_by_tail=None):
    tail = normalize_tail_number(getattr(mission, "assigned_tail_number", None))
    if not tail:
        return _presence_payload(
            TAIL_PRESENCE_TBD,
            tail="",
            is_present=False,
            has_matching_arrival=False,
            has_actual_block_in=False,
        )

    arrival = _arrival_evidence_before_departure(
        mission,
        (arrivals_by_tail or {}).get(tail),
    )
    if arrival is None:
        return _presence_payload(
            TAIL_PRESENCE_ASSUMED_HERE,
            tail=tail,
            is_present=True,
            has_matching_arrival=False,
            has_actual_block_in=False,
        )

    has_actual_block_in = bool(arrival.get("has_actual_block_in"))
    presence_evidence = arrival.get("presence_evidence")
    is_present = presence_evidence is not None
    return _presence_payload(
        TAIL_PRESENCE_ARRIVED if is_present else TAIL_PRESENCE_NOT_ARRIVED,
        tail=tail,
        is_present=is_present,
        has_matching_arrival=True,
        has_actual_block_in=has_actual_block_in,
        arrival_mission_id=arrival.get("mission_id"),
        evidence_mission_id=arrival.get("evidence_mission_id", arrival.get("mission_id")),
    )


def tail_presence_status_override(mission, presence):
    if not presence:
        return None
    status = str(getattr(mission, "departure_status", "") or "").strip().lower()
    if status not in _STATUS_OVERRIDE_ALLOWED:
        return None
    if presence["state"] == TAIL_PRESENCE_TBD:
        return "TAIL TBD"
    if presence["state"] == TAIL_PRESENCE_NOT_ARRIVED:
        return "TAIL NOT ARRIVED"
    return None


def normalize_tail_number(value):
    return re.sub(r"\s+", "", str(value or "")).upper()


def _arrival_presence_evidence(arrival, tail, google_links, now_utc):
    has_actual_block_in = arrival.actual_block_in_datetime_utc is not None
    has_google_here = any(
        _link_confirms_google_here(link, arrival, tail) for link in google_links
    )
    assumed_arrived_at = _utc_naive(arrival.api_assumed_arrived_time_utc)
    has_api_assumed_arrived = (
        assumed_arrived_at is not None and assumed_arrived_at <= now_utc
    )
    if has_actual_block_in:
        presence_evidence = PRESENCE_EVIDENCE_ACTUAL_BLOCK_IN
    elif has_google_here:
        presence_evidence = PRESENCE_EVIDENCE_GOOGLE_HERE
    elif has_api_assumed_arrived:
        presence_evidence = PRESENCE_EVIDENCE_API_ASSUMED_ARRIVED
    else:
        presence_evidence = None
    return {
        "has_actual_block_in": has_actual_block_in,
        "has_google_here": has_google_here,
        "has_api_assumed_arrived": has_api_assumed_arrived,
        "presence_evidence": presence_evidence,
    }


def matches_departure_visit(*, scheduled_in, inbound_at, scheduled_out, departure_at,
                            block_out, last_slot, separate_return=False):
    """Timetable pairs a delayed visit. Actual departure closes it irrevocably.

    On repeated tails an inbound crossing an earlier departure can be the
    intervening return. Retain that boundary even if its original STA was early.
    A slipping ETD must likewise not pull a later return into an earlier visit.
    """
    if inbound_at is None:
        return True
    if block_out is not None:
        return inbound_at <= block_out
    slot = scheduled_out or departure_at
    if slot is None:
        return True
    if scheduled_in and scheduled_in > slot and (inbound_at > slot or separate_return):
        return False
    if last_slot and last_slot > slot and inbound_at > slot and not separate_return:
        return False
    if departure_at is None or inbound_at <= departure_at:
        return True
    return scheduled_in is not None and scheduled_in <= slot


def _arrival_evidence_before_departure(mission, arrival):
    """Resolve the visit before ranking physical and replacement evidence."""
    if arrival is None:
        return None
    events = tuple(arrival.get("arrival_events") or ())
    if not events:
        return arrival

    departure_at = _mission_chronology_at(mission, arrival=False)
    scheduled_out = _utc_naive(getattr(mission, "planned_datetime_utc", None))
    block_out = _utc_naive(getattr(mission, "actual_block_out_datetime_utc", None))
    last_slot = arrival.get("last_departure_slot")
    # A distinct scheduled return between two outbounds leaves the earlier
    # inbound paired with its original departure, even when it runs late.
    separate_return = bool(scheduled_out and last_slot and any(
        not event.get("cancelled") and event.get("scheduled_at")
        and scheduled_out < event["scheduled_at"] <= last_slot for event in events
    ))
    candidates = [
        event for event in events if matches_departure_visit(
            scheduled_in=event.get("scheduled_at"), inbound_at=event.get("chronology_at"),
            scheduled_out=scheduled_out, departure_at=departure_at, block_out=block_out,
            last_slot=last_slot, separate_return=separate_return,
        )
    ]
    if not candidates:
        return None
    # A retired timetable row can share a visit with its live replacement.
    # Keep a cancelled-only visit in the chronology, and retain physical evidence.
    active_slots = defaultdict(list)
    for event in candidates:
        if not event.get("cancelled") and event.get("scheduled_at") is not None:
            active_slots[event["scheduled_at"]].append(event)
    replaced_slots = {event.get("scheduled_at") for event in candidates
                      if event.get("cancelled") and event.get("scheduled_at") in active_slots}
    physical_slots = {event.get("scheduled_at") for event in candidates
                      if event.get("has_actual_block_in") or event.get("has_google_here")}
    candidates = [event for event in candidates if event.get("scheduled_at") not in replaced_slots
                  or event.get("has_actual_block_in") or event.get("has_google_here")
                  or (not event.get("cancelled") and event.get("scheduled_at") not in physical_slots)]
    selected = max(
        candidates,
        key=lambda event: (
            event.get("chronology_at") or datetime.min,
            _EVIDENCE_PRIORITY.get(event.get("presence_evidence"), 0),
            not event.get("cancelled"),
            event.get("mission_id") or 0,
        ),
    )
    # Display the unique active replacement, but keep the physical time on
    # the mission that actually recorded it.
    replacements = active_slots.get(selected.get("scheduled_at"), ())
    if selected.get("cancelled") and len(replacements) == 1:
        return {**selected, "mission_id": replacements[0]["mission_id"],
                "evidence_mission_id": selected["mission_id"]}
    return selected


def _mission_chronology_at(mission, *, arrival):
    attributes = (
        ("actual_block_in_datetime_utc", "eta_datetime_utc", "estimated_datetime_utc", "planned_datetime_utc")
        if arrival
        else ("actual_block_out_datetime_utc", "eta_datetime_utc", "estimated_datetime_utc", "planned_datetime_utc")
    )
    for attribute in attributes:
        value = _utc_naive(getattr(mission, attribute, None))
        if value is not None:
            return value
    return None


def _visit_context(operation, links, departures):
    """Reuse board rows. Scoped views need the same boundaries as full boards."""
    last_slots = {}
    if departures is not None:
        for row in departures:
            if (row.mission_type != "departure" or row.departure_status == "cancelled"
                    or row.master_retirement):
                continue
            tail = normalize_tail_number(row.assigned_tail_number)
            slot = _utc_naive(row.planned_datetime_utc or row.eta_datetime_utc)
            if tail and slot:
                last_slots[tail] = max(slot, last_slots.get(tail, slot))
    if links is None:
        link = SortDateGoogleMissionLink
        query = db.select(link.sort_date_mission_id, link.last_tail_number, link.last_status_raw,
                          db.cast(db.null(), db.DateTime).label("last_slot")).where(
            link.sort_date_operation_id == operation.id, link.mission_type == "arrival")
        if departures is None:
            # Fueler and planner lists may omit the later departure. Include only
            # repeated-tail boundaries in the existing HERE evidence round trip.
            m = SortDateMission
            query = query.union_all(db.select(
                db.null(), m.assigned_tail_number, db.null(),
                db.func.max(db.func.coalesce(m.planned_datetime_utc, m.eta_datetime_utc)),
            ).where(m.sort_date_operation_id == operation.id, m.mission_type == "departure",
                    m.assigned_tail_number.isnot(None), m.master_retirement.is_(None),
                    m.departure_status.is_distinct_from("cancelled"))
                .group_by(m.assigned_tail_number).having(db.func.count() > 1))
        links = db.session.execute(query)
    by_tail = {}
    for link in links:
        if getattr(link, "last_slot", None) is not None:
            last_slots[normalize_tail_number(link.last_tail_number)] = _utc_naive(link.last_slot)
            continue
        # Current-operation tail identity is the Motherbrain authority. Import
        # reconciliation can replace an arrival row while retaining its HERE
        # evidence on the prior link row, so an exact mission-id match is too
        # strict. This remains bounded and only considers the same tail.
        tail = normalize_tail_number(link.last_tail_number)
        if tail:
            by_tail.setdefault(tail, []).append(link)
    return by_tail, last_slots


def _link_confirms_google_here(link, arrival, tail):
    return (
        str(link.last_status_raw or "").strip().upper() == "HERE"
        and normalize_tail_number(link.last_tail_number) == tail
        and normalize_tail_number(arrival.assigned_tail_number) == tail
    )


def _utc_naive(value):
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _presence_payload(
    state,
    *,
    tail,
    is_present,
    has_matching_arrival,
    has_actual_block_in,
    arrival_mission_id=None,
    evidence_mission_id=None,
):
    return {
        "state": state,
        "tail": tail,
        "is_present": is_present,
        "has_matching_arrival": has_matching_arrival,
        "has_actual_block_in": has_actual_block_in,
        "arrival_mission_id": arrival_mission_id,
        "evidence_mission_id": evidence_mission_id,
        "show_door_parking": is_present,
    }

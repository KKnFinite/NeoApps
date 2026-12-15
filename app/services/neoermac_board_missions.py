"""Read-only flight evidence shared by the Ermac board projections."""

from app.extensions import db
from app.models import SortDateMission


def board_missions(operation, *, include_arrivals=False):
    if operation is None:
        return []
    m = SortDateMission
    # Keep retired and cancelled identities for ambiguity checks. Writers use
    # their own ORM reads and locks, never these untracked result rows.
    query = db.select(
        m.id, m.sort_date_operation_id, m.mission_type, m.master_flight_schedule_id,
        m.master_retirement, m.flight_number, m.destination, m.assigned_tail_number,
        m.wave, m.timezone, m.planned_datetime_local, m.planned_datetime_utc,
        m.eta_datetime_utc, m.departure_status, m.actual_block_out_datetime_utc,
        m.pure_pull_time_local, m.mix_pull_time_local,
        m.actual_pure_pull_time_local, m.actual_mix_pull_time_local,
    ).where(m.sort_date_operation_id == operation.id)
    if include_arrivals:
        query = query.add_columns(
            m.arrival_status, m.actual_block_in_datetime_utc, m.api_assumed_arrived_time_utc,
        )
    else:
        query = query.where(m.mission_type == "departure")
    return db.session.execute(query.order_by(m.planned_datetime_utc, m.id)).all()

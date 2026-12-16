from datetime import datetime, timedelta, time


NIGHT_SORT_MORNING_CUTOFF = time(12, 0)


def night_sort_time_key(time_value, sort_name):
    if time_value is None:
        return (2, 0)

    minutes = time_value.hour * 60 + time_value.minute
    if str(sort_name or "").strip().lower() == "night" and time_value < NIGHT_SORT_MORNING_CUTOFF:
        minutes += 24 * 60

    return (0, minutes)


def sort_datetime_for_local_time(sort_date, sort_name, time_value):
    local_datetime = datetime.combine(sort_date, time_value)
    if str(sort_name or "").strip().lower() == "night" and time_value < NIGHT_SORT_MORNING_CUTOFF:
        return local_datetime + timedelta(days=1)
    return local_datetime


def operation_clock_bounds(operation):
    """Use physical Sort hours only, never planning or polling hours."""
    from app.services.gateway_matrix import _sort_timeline_sort_setting
    from app.services.operation_lifecycle import resolved_operational_sort_setting

    gateway = operation.gateway
    if gateway is None:
        return None, None
    setting = resolved_operational_sort_setting(gateway, operation.sort_name)
    if setting is None:
        setting = _sort_timeline_sort_setting(gateway, operation.sort_name)
    if setting is None:
        return None, None
    return setting.sort_window_start_local, setting.sort_window_end_local


def operation_local_datetime(operation, clock, *, bounds=None, supplied=None):
    """Resolve a local clock before UTC conversion. A dated feed can stamp
    the Sort date on both sides of midnight. Only repair that specific day.
    """
    day = operation.sort_date
    if supplied is not None and supplied.date() != day:
        return supplied
    start, end = bounds if bounds is not None else operation_clock_bounds(operation)
    if start and end and start != end:
        if start > end and clock < end:
            return datetime.combine(day + timedelta(days=1), clock)
        if start <= clock < end or (start > end and clock >= start):
            return datetime.combine(day, clock)
    # Outside the configured span, keep dated input and legacy clock policy.
    if supplied is not None:
        return supplied
    return sort_datetime_for_local_time(day, operation.sort_name, clock)


def mission_board_sort_key(mission):
    return (
        mission.mission_type or "",
        night_sort_time_key(_mission_display_time(mission), mission.sort_name),
        mission.flight_number or "",
    )


def master_schedule_sort_key(master_schedule):
    return (
        master_schedule.gateway_code or "",
        master_schedule.mission_type or "",
        night_sort_time_key(master_schedule.planned_time_local, master_schedule.sort_name),
        master_schedule.sort_name or "",
        master_schedule.flight_number or "",
    )


def _mission_display_time(mission):
    value = None
    if mission.mission_type == "arrival" and mission.eta_datetime_utc:
        value = mission.eta_datetime_utc
    else:
        value = mission.planned_datetime_local

    if hasattr(value, "time"):
        return value.time()
    return value

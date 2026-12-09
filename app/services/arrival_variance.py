"""Canonical arrival timing shared by the Rain and Raiden mission boards."""
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.services.gateway_matrix import configured_sort_window_utc, gateway_timezone
from app.services.neorain_performance import ARRIVAL_COMPLETE, mission_status
from app.services.operation_lifecycle import resolved_operational_sort_setting
from app.services.sort_date_operations import _planned_datetime_utc


def arrival_planned_utc(mission):
    planned = mission.planned_datetime_utc
    if planned is None and mission.planned_datetime_local is not None:
        return _planned_datetime_utc(mission.planned_datetime_local, mission.timezone)
    return planned


def arrival_sort_window(gateway, operation):
    try:
        zone = ZoneInfo(gateway_timezone(gateway))
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return None, None, None
    setting = resolved_operational_sort_setting(gateway, operation.sort_name)
    start, end = configured_sort_window_utc(gateway, operation.sort_date, operation.sort_name, zone,
                                             sort_setting=setting)
    return zone, start, end


def utc_instant(value):
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def overnight_arrival_sta(instant, window):
    zone, start, end = window
    if start is None or instant >= start:
        return instant
    local = instant.astimezone(zone)
    if local.date() != start.astimezone(zone).date():
        return instant
    # Legacy imports sometimes date a post-midnight STA on the Sort's first day.
    next_day = local + timedelta(days=1)
    shifted = utc_instant(next_day)
    alternate = utc_instant(next_day.replace(fold=1))
    if start <= shifted < end or start <= alternate < end:
        return shifted if shifted == alternate else None
    return instant


def arrival_variance_minutes(mission, planned, window):
    status = mission_status(mission)
    if status in {"en_route", "on_ground"}:
        observed = getattr(mission, "actual_block_in_datetime_utc", None) or mission.eta_datetime_utc
    elif status in ARRIVAL_COMPLETE:
        observed = mission.actual_block_in_datetime_utc
    else:
        return None
    if planned is None or observed is None:
        return None
    if mission.planned_datetime_utc is None:
        # A wall-clock-only STA in a DST gap or fold cannot identify an instant.
        try:
            local = mission.planned_datetime_local.replace(tzinfo=ZoneInfo(mission.timezone or "America/Chicago"), fold=0)
        except ZoneInfoNotFoundError:
            return None
        if local.utcoffset() != local.replace(fold=1).utcoffset():
            return None
    sta = overnight_arrival_sta(utc_instant(planned), window)
    return int((utc_instant(observed) - sta).total_seconds() / 60) if sta is not None else None

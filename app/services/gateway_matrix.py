from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app, has_request_context, request
from sqlalchemy import and_

from app.extensions import db
from app.models import Gateway, GatewaySortMatrix, SortDateOperation, SortTimelineSortSetting
from app.services.operational_request_policy import (
    current_request_is_lightweight_live_state,
    operation_read_options,
    sektor_state_read,
)
from app.services.request_cache import get_request_cached, request_cached, set_request_cached
from app.services.sort_date_operations import generate_sort_date_operation_from_master


DAY_OPTIONS = (
    ("monday", "Monday"),
    ("tuesday", "Tuesday"),
    ("wednesday", "Wednesday"),
    ("thursday", "Thursday"),
    ("friday", "Friday"),
    ("saturday", "Saturday"),
    ("sunday", "Sunday"),
)

SORT_OPTIONS = (
    ("sunrise", "Sunrise"),
    ("day", "Day"),
    ("twilight", "Twilight"),
    ("night", "Night"),
)

DAY_VALUES = {value for value, _label in DAY_OPTIONS}
SORT_VALUES = {value for value, _label in SORT_OPTIONS}
SORT_ORDER = {value: index for index, (value, _label) in enumerate(SORT_OPTIONS)}


def gateway_timezone(gateway=None):
    return current_app.config.get("DEFAULT_GATEWAY_TIMEZONE", "America/Chicago")


def current_gateway_local_datetime(gateway=None, now=None):
    if now is None:
        now = current_app.config.get("CURRENT_GATEWAY_LOCAL_DATETIME_OVERRIDE")
    timezone = gateway_timezone(gateway)
    if now is not None:
        if now.tzinfo:
            try:
                return now.astimezone(ZoneInfo(timezone)).replace(tzinfo=None)
            except ZoneInfoNotFoundError:
                return now.replace(tzinfo=None)
        return now
    try:
        return datetime.now(ZoneInfo(timezone)).replace(tzinfo=None)
    except ZoneInfoNotFoundError:
        return _fallback_gateway_now(timezone)


def current_gateway_local_date(gateway=None, now=None):
    return current_gateway_local_datetime(gateway, now=now).date()


def matrix_entries_for_gateway(gateway):
    entries = GatewaySortMatrix.query.filter_by(gateway_id=gateway.id).all()
    return {
        (entry.day_of_week, entry.sort_name): entry
        for entry in entries
    }


def matrix_state_for_gateway(gateway):
    entries = matrix_entries_for_gateway(gateway)
    return {
        day: {
            sort_name: entries.get((day, sort_name)).is_active
            if entries.get((day, sort_name))
            else False
            for sort_name, _label in SORT_OPTIONS
        }
        for day, _label in DAY_OPTIONS
    }


def save_gateway_matrix(gateway, active_cells):
    existing_entries = matrix_entries_for_gateway(gateway)
    active_cells = {
        (_normalize_day(day), _normalize_sort(sort_name))
        for day, sort_name in active_cells
        if _normalize_day(day) in DAY_VALUES and _normalize_sort(sort_name) in SORT_VALUES
    }

    for day, _day_label in DAY_OPTIONS:
        for sort_name, _sort_label in SORT_OPTIONS:
            key = (day, sort_name)
            entry = existing_entries.get(key)
            if not entry:
                entry = GatewaySortMatrix(
                    gateway_id=gateway.id,
                    gateway_code=gateway.code,
                    day_of_week=day,
                    sort_name=sort_name,
                )
                db.session.add(entry)

            entry.gateway_code = gateway.code
            entry.is_active = key in active_cells

    db.session.commit()


def _active_matrix(gateway):
    def read():
        rows = db.session.query(GatewaySortMatrix.day_of_week, GatewaySortMatrix.sort_name,
                                GatewaySortMatrix.gateway_code).filter_by(gateway_id=gateway.id, is_active=True)
        return {(row.day_of_week, row.sort_name): row.gateway_code for row in rows}

    return request_cached("active_gateway_matrix", gateway.id, read)


def active_sorts_for_gateway_date(gateway, sort_date):
    day = sort_date.strftime("%A").lower()
    if has_request_context() and request.method in {"GET", "HEAD"}:
        entries = _active_matrix(gateway)
        return [name for name, _ in SORT_OPTIONS if (day, name) in entries]
    entries = (
        GatewaySortMatrix.query.filter_by(
            gateway_id=gateway.id,
            day_of_week=day,
            is_active=True,
        )
        .order_by(GatewaySortMatrix.sort_name.asc())
        .all()
    )
    active_sort_names = {entry.sort_name for entry in entries}
    return [
        sort_name
        for sort_name, _label in SORT_OPTIONS
        if sort_name in active_sort_names
    ]


def ensure_sort_operations_for_gateway_date(
    gateway,
    sort_date=None,
    generated_by_user_id=None,
    now=None,
):
    local_now = current_gateway_local_datetime(gateway, now=now)
    sort_date = sort_date or local_now.date()
    active_previous_sort_names = previous_day_active_sort_names(gateway, sort_date, local_now)
    created_operations = []
    existing_operations = []
    errors = []

    for sort_name in active_sorts_for_gateway_date(gateway, sort_date):
        if sort_name in active_previous_sort_names:
            continue
        existing_operation = SortDateOperation.query.filter_by(
            sort_date=sort_date,
            gateway_code=gateway.code,
            sort_name=sort_name,
        ).first()
        if existing_operation:
            existing_operations.append(existing_operation)
            continue

        try:
            operation = generate_sort_date_operation_from_master(
                sort_date=sort_date,
                gateway_code=gateway.code,
                sort_name=sort_name,
                generated_by_user_id=generated_by_user_id,
            )
            created_operations.append(operation)
        except ValueError as error:
            db.session.rollback()
            errors.append(f"{sort_name}: {error}")

    return {
        "sort_date": sort_date,
        "created": created_operations,
        "existing": existing_operations,
        "errors": errors,
    }


def current_operations_for_gateway(gateway, now=None):
    local_now = current_gateway_local_datetime(gateway, now=now)
    current_date = local_now.date()
    previous_date = current_date - timedelta(days=1)

    def resolve_operations():
        if not current_request_is_lightweight_live_state():
            return (
                SortDateOperation.query.options(*operation_read_options(gateway.id)).filter(
                    SortDateOperation.gateway_code == gateway.code,
                    SortDateOperation.archived_at_utc.is_(None),
                    SortDateOperation.sort_date.in_((current_date, previous_date)),
                )
                .all()
            )

        options = operation_read_options(gateway.id)
        if sektor_state_read():
            from sqlalchemy.orm import load_only
            setting = SortTimelineSortSetting
            options += (load_only(setting.gateway_code, setting.sort_name,
                                  setting.sort_window_start_local, setting.sort_window_end_local,
                                  setting.ops_window_start_local, setting.ops_window_end_local,
                                  setting.planning_start_local),)
        rows = (
            db.session.query(SortDateOperation, SortTimelineSortSetting).options(*options)
            .outerjoin(
                SortTimelineSortSetting,
                and_(
                    SortTimelineSortSetting.gateway_id == gateway.id,
                    SortTimelineSortSetting.sort_name == SortDateOperation.sort_name,
                ),
            )
            .filter(
                db.or_(
                    SortDateOperation.gateway_id == gateway.id,
                    SortDateOperation.gateway_code == gateway.code,
                ),
                SortDateOperation.archived_at_utc.is_(None),
                SortDateOperation.sort_date.in_((current_date, previous_date)),
            )
            .all()
        )
        for operation, setting in rows:
            set_request_cached(
                "sort_timeline_sort_setting",
                (gateway.id, operation.sort_name.strip().lower()),
                setting,
            )
        # Lifecycle selection also needs ID-matched legacy operations. Share the
        # unfiltered candidates, not this resolver's visible/current selection.
        set_request_cached(
            "gateway.existing_operation_candidates",
            (gateway.id, gateway.code, current_date),
            [operation for operation, _setting in rows],
        )
        return [operation for operation, _setting in rows if operation.gateway_code == gateway.code]

    if current_request_is_lightweight_live_state():
        operations = request_cached(
            "gateway.current_operations",
            (gateway.id, gateway.code, current_date),
            resolve_operations,
        )
    elif get_request_cached("neosektor.locked_operation_scope", (gateway.id, gateway.code)) is True:
        # Sektor mutation POST opted in only after locking. Re-evaluate visible/window
        # selection below; cache neither a selected sort nor lifecycle results.
        operations = request_cached(
            "gateway.locked_operation_candidates", (gateway.id, gateway.code, current_date),
            resolve_operations,
        )
    elif (
        has_request_context()
        and request.method == "GET"
        and request.endpoint in {
            "neosektor.tunnel_conductor", "neosektor.ebm", "neosektor.wbm",
            "neosektor.driver_routing", "neoermac.manage_employees",
        }
    ):
        # Initial state and, in Ermac, the door scope and attendance roster
        # read identical candidates.
        # Share only these code-scoped rows, not the time-dependent selection or
        # the lifecycle resolver's broader ID-or-code candidates. Commit/rollback
        # invalidates the existing request cache; nothing survives the request.
        operations = request_cached(
            "gateway.initial_page_operation_candidates",
            (gateway.id, gateway.code, current_date),
            resolve_operations,
        )
    elif (
        has_request_context()
        and request.method in {"GET", "POST"}
        and request.endpoint in {"neosektor.discharge", "neosektor.discharge_send"}
    ):
        # Queue rendering and response refresh inspect the same raw candidates.
        # Commit/rollback clears this existing request cache: a send response
        # resolves anew AFTER commit, never reusing the pre-write sort snapshot.
        # Window/current selection is still evaluated below on every call.
        operations = request_cached(
            "gateway.discharge_operation_candidates",
            (gateway.id, gateway.code, current_date),
            resolve_operations,
        )
    else:
        operations = resolve_operations()
    visible_operations = [
        operation
        for operation in operations
        if operation.sort_date == current_date
        or operation_is_active_at(operation, local_now, gateway)
    ]
    return sorted(
        visible_operations,
        key=lambda operation: (
            0 if operation_is_active_at(operation, local_now, gateway) else 1,
            operation.sort_date,
            SORT_ORDER.get(operation.sort_name, len(SORT_ORDER)),
        ),
    )


def previous_day_active_sort_names(gateway, sort_date, local_now):
    previous_date = sort_date - timedelta(days=1)
    previous_operations = (
        SortDateOperation.query.filter_by(
            gateway_code=gateway.code,
            sort_date=previous_date,
        )
        .filter(SortDateOperation.archived_at_utc.is_(None))
        .all()
    )
    return {
        operation.sort_name
        for operation in previous_operations
        if operation_is_active_at(operation, local_now, gateway)
    }


def operation_is_active_at(operation, local_now, gateway=None):
    if not operation or not local_now:
        return False
    start_local, end_local = sort_lookup_window_for_operation(operation, gateway)
    return bool(start_local and end_local and start_local <= local_now < end_local)


def sort_lookup_window_for_operation(operation, gateway=None):
    sort_setting = _sort_timeline_sort_setting(gateway or operation.gateway, operation.sort_name)
    start_time = sort_setting.sort_window_start_local if sort_setting else None
    end_time = sort_setting.sort_window_end_local if sort_setting else None
    start_time = start_time or time(0, 0)
    end_time = end_time or time(23, 59)
    return _sort_window_for_date(operation.sort_date, start_time, end_time)


def _sort_window_for_date(sort_date, start_time, end_time):
    start_local = datetime.combine(sort_date, start_time)
    end_local = datetime.combine(sort_date, end_time)
    if end_local <= start_local:
        end_local += timedelta(days=1)
    return start_local, end_local


def configured_sort_window_utc(gateway, sort_date, sort_name, zone, *, sort_setting=None):
    """Explicit Sort Timeline hours, with no fallback for ambiguous configuration."""
    setting = sort_setting or _sort_timeline_sort_setting(gateway, sort_name)
    start_time = getattr(setting, "sort_window_start_local", None)
    end_time = getattr(setting, "sort_window_end_local", None)
    return configured_sort_times_utc(sort_date, start_time, end_time, zone)


def configured_sort_times_utc(sort_date, start_time, end_time, zone):
    if not start_time or not end_time or start_time == end_time:
        return None, None
    start, end = _sort_window_for_date(sort_date, start_time, end_time)
    start_utc = start.replace(tzinfo=zone).astimezone(timezone.utc)
    end_utc = end.replace(tzinfo=zone).astimezone(timezone.utc)
    if (
        start_utc >= end_utc
        or start_utc.astimezone(zone).replace(tzinfo=None) != start
        or end_utc.astimezone(zone).replace(tzinfo=None) != end
    ):
        return None, None
    return start_utc, end_utc


def physical_poll_windows(gateway, sort_date, sort_name, *, follow_matrix=False, within_ops=False, now=None):
    """UTC millisecond intervals for the selected operation and scheduled screen wakes."""
    if gateway is None or not gateway.is_active or not gateway.code:
        return []
    try:
        zone = ZoneInfo(gateway_timezone(gateway))
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return []
    local_now = current_gateway_local_datetime(gateway, now=now)
    today = local_now.date()
    candidates = set()
    entries = _active_matrix(gateway)
    if sort_date and sort_name and today - timedelta(days=1) <= sort_date <= today + timedelta(days=1):
        if entries.get((DAY_OPTIONS[sort_date.weekday()][0], sort_name)) == gateway.code:
            candidates.add((sort_date, sort_name))
    if follow_matrix:
        for offset in range(-1, 8):
            day = today + timedelta(days=offset)
            weekday = DAY_OPTIONS[day.weekday()][0]
            for name, _ in SORT_OPTIONS:
                if entries.get((weekday, name)) == gateway.code:
                    candidates.add((day, name))
    now_utc = local_now.replace(tzinfo=zone).astimezone(timezone.utc)
    periods = []
    for day, name in sorted(candidates):
        setting = _sort_timeline_sort_setting(gateway, name)
        if not setting or setting.gateway_code != gateway.code:
            continue
        start, end = configured_sort_window_utc(gateway, day, name, zone, sort_setting=setting)
        if not start:
            continue
        if within_ops and setting.ops_window_start_local and setting.ops_window_end_local:
            ops_start, ops_end = _sort_window_for_date(day, setting.ops_window_start_local, setting.ops_window_end_local)
            start = max(start, ops_start.replace(tzinfo=zone).astimezone(timezone.utc))
            end = min(end, ops_end.replace(tzinfo=zone).astimezone(timezone.utc))
        if end > max(now_utc, start):
            periods.append([int(start.timestamp() * 1000), int(end.timestamp() * 1000)])
    return sorted(periods)


def screen_poll_windows(gateway=None):
    """Physical network windows for gateway-wide live screens. Never initialize a gateway."""
    if gateway is None:
        code = current_app.config.get("DEFAULT_GATEWAY_CODE", "RFD").upper()
        gateway = request_cached("screen_poll_gateway", code, lambda: Gateway.query.filter_by(code=code).first())
    return physical_poll_windows(gateway, None, None, follow_matrix=True)


def ops_window_for_operation(operation, gateway=None):
    """Return the node-online window, falling back only for legacy config.

    Existing gateways may not have both Ops boundaries populated. In that case
    live screens retain their previous behavior by using the complete Sort
    lookup window. A partial Ops window is never mixed with a Sort boundary.
    """
    sort_setting = _sort_timeline_sort_setting(
        gateway or operation.gateway,
        operation.sort_name,
    )
    if not (
        sort_setting
        and sort_setting.ops_window_start_local
        and sort_setting.ops_window_end_local
    ):
        return sort_lookup_window_for_operation(operation, gateway)

    start_local = datetime.combine(
        operation.sort_date,
        sort_setting.ops_window_start_local,
    )
    end_local = datetime.combine(
        operation.sort_date,
        sort_setting.ops_window_end_local,
    )
    if end_local <= start_local:
        end_local += timedelta(days=1)
    return start_local, end_local


def _sort_timeline_sort_setting(gateway, sort_name):
    if not gateway:
        return None
    sort_name = str(sort_name or "").strip().lower()
    return request_cached(
        "sort_timeline_sort_setting",
        (gateway.id, sort_name),
        lambda: SortTimelineSortSetting.query.filter_by(
            gateway_id=gateway.id,
            sort_name=sort_name,
        ).first(),
    )


def operations_for_gateway_date(gateway, sort_date):
    operations = (
        SortDateOperation.query.filter_by(
            gateway_code=gateway.code,
            sort_date=sort_date,
        )
        .all()
    )
    return sorted(
        operations,
        key=lambda operation: SORT_ORDER.get(operation.sort_name, len(SORT_ORDER)),
    )


def _normalize_day(day):
    return str(day or "").strip().lower()


def _normalize_sort(sort_name):
    return str(sort_name or "").strip().lower()


def _fallback_gateway_now(timezone):
    now_utc = datetime.utcnow()
    if timezone != "America/Chicago":
        return now_utc

    standard_local = now_utc - timedelta(hours=6)
    if _is_us_central_daylight_time(standard_local):
        return now_utc - timedelta(hours=5)
    return standard_local


def _is_us_central_daylight_time(local_datetime):
    year = local_datetime.year
    dst_start = _nth_weekday_of_month(year, 3, 6, 2).replace(hour=2)
    dst_end = _nth_weekday_of_month(year, 11, 6, 1).replace(hour=2)
    return dst_start <= local_datetime < dst_end


def _nth_weekday_of_month(year, month, weekday, occurrence):
    candidate = datetime(year, month, 1)
    days_until_weekday = (weekday - candidate.weekday()) % 7
    return candidate + timedelta(days=days_until_weekday + (occurrence - 1) * 7)

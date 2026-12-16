"""Server-side execution of the enabled locked MotherBrain live Google poll."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app

from app.extensions import db
from app.models import SortDateOperation, SortTimelineSortSetting
from app.services.gateway_matrix import (
    active_sorts_for_gateway_date,
    configured_sort_window_utc,
    current_gateway_local_datetime,
    gateway_timezone,
)
from app.services.google_motherbrain_import import (
    GOOGLE_MOTHERBRAIN_GATEWAY_CODE,
    GOOGLE_MOTHERBRAIN_SORT_NAME,
)
from app.services.google_motherbrain_live_missions import (
    apply_google_motherbrain_live_rows,
)
from app.services.google_motherbrain_live_poll_lease import (
    acquire_google_motherbrain_live_poll_lease,
    complete_google_motherbrain_live_poll_failure,
    stage_google_motherbrain_live_poll_success,
    peek_google_motherbrain_live_poll_state,
)
from app.services.google_motherbrain_live_polling import (
    google_motherbrain_live_polling_enabled,
)
from app.services.google_motherbrain_sheets import read_google_motherbrain_live_rows, safe_poll_failure
from app.services.google_rain_live_milestones import (
    apply_google_rain_departure_milestones,
)
from app.services.google_rain_rollover_gate import gate_google_rain_rollover_rows
from app.services.google_rain_sheets import read_google_rain_outbound_milestones
from app.services.google_rain_integration_mode import (
    GOOGLE_PRIMARY,
    operation_mode,
)
from app.services.operation_lifecycle import ensure_operational_sort_operations
from app.services.memory_diagnostics import memory_diagnostics
from app.services.sort_timeline import ensure_sort_timeline_settings, sort_settings_by_name


GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_HEADER = "X-Neo-Google-Live-Poll-Client"
# Older inline clients keep scheduling in hidden tabs. Their next POST
# receives the existing terminal 410 before any identity or database lookup.
GOOGLE_LIVE_POLL_HEARTBEAT_CLIENT_VERSION = "3"


@memory_diagnostics("google_motherbrain_live_poll")
def execute_google_motherbrain_live_poll(
    gateway,
    now=None,
    *,
    reader=None,
    applier=None,
    rain_reader=None,
    rain_applier=None,
):
    """Run one server-resolved live poll without accepting client scope input."""
    preflight = google_motherbrain_live_poll_preflight(gateway, now=now)
    if preflight["status"] != "eligible":
        return {"status": preflight["status"]}

    coordination = peek_google_motherbrain_live_poll_state(
        gateway.id,
        GOOGLE_MOTHERBRAIN_SORT_NAME,
        preflight["sort_date"],
        now=now,
    )
    if coordination.status in {"not_due", "in_progress"}:
        return {"status": coordination.status}

    lifecycle = ensure_operational_sort_operations(
        gateway,
        now=now,
        local_now=preflight["local_now"],
        sort_settings=preflight["sort_settings"],
        active_sorts_by_date=preflight["active_sorts_by_date"],
    )
    if lifecycle["errors"]:
        db.session.rollback()
        return {"status": "lifecycle_error"}

    # The lifecycle generator commits newly created operations itself. Avoid an
    # additional empty transaction before the authoritative lease acquisition.
    operation = _polling_window_operation(
        gateway,
        lifecycle,
        now=now,
        candidate_sort_date=preflight["sort_date"],
    )
    if operation is None:
        return {"status": "outside_window"}

    operation_id = operation.id
    acquired = acquire_google_motherbrain_live_poll_lease(operation, now=now)
    if not acquired.acquired:
        return {"status": acquired.status, "operation_id": operation_id}

    applier = applier or apply_google_motherbrain_live_rows
    try:
        live_rows = reader() if reader is not None else read_google_motherbrain_live_rows(
            expected_sort_date=operation.sort_date,
        )
        inbound_rows = live_rows.get("inbound_rows", ())
        if live_rows.get("inbound_source_cancellations"):
            source_cancellations = _same_sort_source_cancellations(
                live_rows, operation, gateway, preflight["sort_settings"].get(operation.sort_name),
            )
            inbound_rows = [*inbound_rows, *source_cancellations]
        # SQLite legacy transaction mode doesn't BEGIN on SELECT. Ensure the
        # applier's row savepoints belong to a real outer transaction there too.
        connection = db.session.connection()
        if (
            connection.dialect.name == "sqlite"
            and not connection.connection.driver_connection.in_transaction
        ):
            connection.exec_driver_sql("BEGIN")
        application = applier(
            operation,
            inbound_rows=inbound_rows,
            outbound_rows=live_rows.get("outbound_rows", ()),
            now=now,
        )
        db.session.flush()
        if not stage_google_motherbrain_live_poll_success(acquired.lease, now=now):
            _rollback_poll_safely(operation_id)
            current_app.logger.warning(
                "Google MotherBrain live poll lost lease before commit: operation_id=%s", operation_id,
            )
            return {"status": "lease_lost", "operation_id": operation_id}
        db.session.commit()
    except Exception as error:
        rolled_back = _rollback_poll_safely(operation_id)
        current_app.logger.warning(
            "Google MotherBrain live poll failed safely: operation_id=%s error=%s diagnostics=%s",
            operation_id,
            type(error).__name__,
            safe_poll_failure(error),
        )
        try:
            # Never let a bookkeeping commit include unrolled-back mission work.
            if rolled_back:
                complete_google_motherbrain_live_poll_failure(acquired.lease, error, now=now)
        except Exception as bookkeeping_error:
            _rollback_poll_safely(operation_id)
            current_app.logger.warning(
                "Google poll failure bookkeeping failed: operation_id=%s error=%s",
                operation_id, type(bookkeeping_error).__name__,
            )
        return {"status": "failed", "operation_id": operation_id}
    rain_result = _run_google_rain_best_effort(
        operation,
        operation_id=operation_id,
        gateway=gateway,
        now=now,
        reader=rain_reader,
        applier=rain_applier,
    )
    return {
        "status": "success",
        "operation_id": operation_id,
        "applied_count": application.get("applied_count", 0),
        "skipped_count": application.get("skipped_count", 0),
        "rain_status": rain_result["status"],
        "rain_mode": rain_result.get("mode", GOOGLE_PRIMARY),
        "rain_applied_count": rain_result.get("applied_count", 0),
        "rain_skipped_count": rain_result.get("skipped_count", 0),
    }


def _same_sort_source_cancellations(live_rows, operation, gateway, setting):
    candidates = live_rows.get("inbound_source_cancellations", ())
    if not candidates or not setting or live_rows.get("inbound_source_sort_date") != operation.sort_date:
        return []
    try:
        zone = ZoneInfo(gateway_timezone(gateway))
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return []
    start, end = configured_sort_window_utc(
        gateway, operation.sort_date, operation.sort_name, zone, sort_setting=setting,
    )
    if start is None:
        return []
    return [row for row in candidates if start <= row["source_scheduled_utc"].replace(tzinfo=timezone.utc) < end]


def google_motherbrain_live_poll_preflight(gateway, now=None):
    """Resolve the two cheap gates before lifecycle or lease work.

    The persistent ON/OFF switch is checked first so an idle gateway performs
    only that indexed lookup.  When enabled, the configured physical Sort
    Window is checked without ensuring operations or creating timeline rows.
    """
    if str(getattr(gateway, "code", "") or "").strip().upper() != (
        GOOGLE_MOTHERBRAIN_GATEWAY_CODE
    ):
        return {"status": "outside_window", "sort_date": None}

    if not google_motherbrain_live_polling_enabled(
        gateway,
        GOOGLE_MOTHERBRAIN_SORT_NAME,
    ):
        return {"status": "disabled", "sort_date": None}

    sort_settings = {
        str(setting.sort_name or "").strip().lower(): setting
        for setting in SortTimelineSortSetting.query.filter_by(
            gateway_id=gateway.id,
        ).all()
    }
    sort_setting = sort_settings.get(GOOGLE_MOTHERBRAIN_SORT_NAME)
    if not sort_setting:
        return {"status": "outside_window", "sort_date": None}

    try:
        zone = ZoneInfo(gateway_timezone(gateway))
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        return {"status": "outside_window", "sort_date": None}
    local_now = current_gateway_local_datetime(gateway, now=now)
    now_utc = local_now.replace(tzinfo=zone).astimezone(timezone.utc)
    for sort_date in (local_now.date() - timedelta(days=1), local_now.date()):
        start, end = configured_sort_window_utc(
            gateway, sort_date, GOOGLE_MOTHERBRAIN_SORT_NAME, zone, sort_setting=sort_setting,
        )
        if start and start <= now_utc < end:
            active_sorts = active_sorts_for_gateway_date(
                gateway,
                sort_date,
            )
            if GOOGLE_MOTHERBRAIN_SORT_NAME not in active_sorts:
                return {"status": "outside_window", "sort_date": None}
            return {
                "status": "eligible",
                "sort_date": sort_date,
                "local_now": local_now,
                "sort_end_ms": int(end.timestamp() * 1000),
                "sort_settings": sort_settings,
                "active_sorts_by_date": {sort_date: active_sorts},
            }

    return {"status": "outside_window", "sort_date": None}


def _rollback_poll_safely(operation_id):
    """Cleanup must not mask the original failure or load expired ORM state."""
    try:
        db.session.rollback()
        return True
    except Exception as rollback_error:
        current_app.logger.warning(
            "Google poll rollback failed: operation_id=%s error=%s",
            operation_id, type(rollback_error).__name__,
        )
        return False


def _run_google_rain_best_effort(
    operation,
    *,
    operation_id,
    gateway=None,
    now=None,
    reader=None,
    applier=None,
):
    """Run Rain after the primary poll is durable; never undo that success."""
    try:
        mode = operation_mode(operation, lock=True)
        if mode != GOOGLE_PRIMARY:
            db.session.rollback()  # Release the shared authority lock.
            return {
                "status": "skipped_neo_authoritative",
                "mode": mode,
                "applied_count": 0,
                "skipped_count": 0,
            }
        if current_app.config.get("TESTING") and reader is None and applier is None:
            db.session.rollback()
            return {"status": "not_run", "mode": mode}

        # The MotherBrain read or the authority lock may have outlasted the Sort.
        preflight = google_motherbrain_live_poll_preflight(gateway or operation.gateway, now=now)
        if preflight["status"] != "eligible" or preflight["sort_date"] != operation.sort_date:
            db.session.rollback()
            return {"status": "outside_window", "mode": mode}
        reader = reader or read_google_rain_outbound_milestones
        applier = applier or apply_google_rain_departure_milestones
        rows = reader()
        rollover = gate_google_rain_rollover_rows(operation, rows=rows, now=now)
        application = applier(
            operation,
            rows=rollover["rows"],
            now=now,
            apply_milestones=True,
        )
        db.session.commit()
        return {
            "status": "success",
            "mode": mode,
            "applied_count": application.get("applied_count", 0),
            "skipped_count": application.get("skipped_count", 0),
            "rollover_status": rollover["status"],
            "rollover_baseline_count": rollover["baseline_count"],
            "rollover_released_count": rollover["released_count"],
        }
    except Exception as error:
        _rollback_poll_safely(operation_id)
        current_app.logger.warning(
            "Google Rain milestone poll failed safely: operation_id=%s error=%s",
            operation_id,
            type(error).__name__,
        )
        return {"status": "failed"}


def _polling_window_operation(
    gateway,
    lifecycle,
    now=None,
    *,
    candidate_sort_date=None,
):
    """Return the locked workbook operation while its physical Sort Window is live."""
    if str(gateway.code or "").strip().upper() != GOOGLE_MOTHERBRAIN_GATEWAY_CODE:
        return None

    if candidate_sort_date is not None:
        for window in lifecycle.get("eligible", ()):
            operation = window.get("operation")
            operation_was_created = operation in lifecycle.get("created", ())
            if (
                window.get("sort_date") == candidate_sort_date
                and window.get("sort_name") == GOOGLE_MOTHERBRAIN_SORT_NAME
                and operation is not None
                and (
                    operation_was_created
                    or operation.archived_at_utc is None
                )
            ):
                return operation
        return (
            SortDateOperation.query.filter(
                SortDateOperation.gateway_code == gateway.code,
                SortDateOperation.sort_name == GOOGLE_MOTHERBRAIN_SORT_NAME,
                SortDateOperation.sort_date == candidate_sort_date,
                SortDateOperation.archived_at_utc.is_(None),
            )
            .order_by(SortDateOperation.id.desc())
            .first()
        )

    local_now = lifecycle.get("local_now") or current_gateway_local_datetime(gateway, now=now)
    settings = ensure_sort_timeline_settings(gateway)
    candidate_dates = (local_now.date() - timedelta(days=1), local_now.date())
    operations = (
        SortDateOperation.query.filter(
            SortDateOperation.gateway_code == gateway.code,
            SortDateOperation.sort_name == GOOGLE_MOTHERBRAIN_SORT_NAME,
            SortDateOperation.sort_date.in_(candidate_dates),
            SortDateOperation.archived_at_utc.is_(None),
        )
        .order_by(SortDateOperation.sort_date.desc(), SortDateOperation.id.desc())
        .all()
    )
    for operation in operations:
        if operation.sort_name not in active_sorts_for_gateway_date(
            gateway,
            operation.sort_date,
        ):
            continue
        start_local, end_local = google_polling_window_for_operation(operation, settings)
        if start_local and end_local and start_local <= local_now < end_local:
            return operation
    return None


def google_polling_window_for_operation(operation, settings):
    """Resolve the physical Sort Window used by both Google read adapters."""
    sort_name = str(operation.sort_name or "").strip().lower()
    sort_setting = sort_settings_by_name(settings).get(sort_name)
    return _physical_sort_window(operation.sort_date, sort_setting)


def _physical_sort_window(sort_date, sort_setting):
    start_time = getattr(sort_setting, "sort_window_start_local", None)
    end_time = getattr(sort_setting, "sort_window_end_local", None)
    if not start_time or not end_time:
        return None, None

    start_local = datetime.combine(sort_date, start_time)
    end_local = datetime.combine(sort_date, end_time)
    if end_local <= start_local:
        end_local += timedelta(days=1)
    return start_local, end_local

"""At-most-once Load/Unload acquisitions for each configured RFD Night Sort."""
from datetime import datetime, time, timedelta, timezone
from functools import partial
from zoneinfo import ZoneInfo

from flask import current_app
from sqlalchemy import select
from sqlalchemy.orm import load_only

from app.extensions import db
from app.models import (Gateway, GatewaySortMatrix, MotherBrainGoogleIntegrationSetting as Setting,
                        SortDateOperation as Operation, SortTimelineSortSetting as Timeline)
from app.models.motherbrain_google_integration_setting import NeoRainIntegrationEvent
from app.services.gateway_matrix import configured_sort_times_utc, gateway_timezone
from app.services.google_diagnostic_transport import bounded_auth_request, close_google_clients, diagnostic_http_client
from app.services.google_motherbrain_live_polling import ensure_google_motherbrain_live_polling_setting
from app.services.google_motherbrain_sheets import _as_bool, _configured_reader_inputs, _create_gspread_client
from app.services.neostaffing_raiden_sync import DISPLAY_TITLE, RAIDEN_WORKBOOK_ID

CENTRAL = ZoneInfo("America/Chicago")
UTC = timezone.utc
PAYROLL_WORKBOOK_ID = "1ZSJbPrfv_EwkpmFmNuSgvK_RE6gp8yzR2iqn-xgnjeo"
PAYROLL_CELL = "'STATS'!J3"
CELL = f"'{DISPLAY_TITLE}'!P23"


def _source(payroll):
    return (PAYROLL_WORKBOOK_ID, PAYROLL_CELL) if payroll else (RAIDEN_WORKBOOK_ID, CELL)


def utcnow():
    return datetime.now(UTC)


def runtime_enabled():
    return _as_bool(current_app.config.get("GOOGLE_MOTHERBRAIN_READER_ENABLED", False))


def set_reads(gateway, value, actor_id):
    if gateway.code != "RFD" or value not in {"0", "1"}:
        raise ValueError("Choose ON or OFF for RFD Night Load/Unload Staffing reads.")
    setting = ensure_google_motherbrain_live_polling_setting(gateway, "night")
    setting = Setting.query.filter_by(id=setting.id).populate_existing().with_for_update().one()
    enabled = value == "1"
    if setting.ramp_staffing_reads_enabled == enabled:
        return
    setting.ramp_staffing_reads_enabled = enabled
    db.session.add(NeoRainIntegrationEvent(
        gateway_id=gateway.id, sort_name="night", actor_user_id=actor_id, action="ramp_reads_" + ("on" if enabled else "off"),
        previous_mode=setting.rain_integration_mode, mode=setting.rain_integration_mode,
        previous_writes=setting.rain_mirror_writes_enabled, writes=setting.rain_mirror_writes_enabled,
        detail="Google Load/Unload payroll and worked reads " + ("enabled" if enabled else "disabled"),
    ))


def slots(day):
    """Gap minutes do not exist. A repeated local time gets its first occurrence."""
    midnight = datetime.combine(day, time.min)
    for hour in (0, 1, 2):
        wall = midnight + timedelta(hours=hour, minutes=30)
        at = wall.replace(tzinfo=CENTRAL, fold=0).astimezone(UTC)
        if at.astimezone(CENTRAL).replace(tzinfo=None) == wall:
            yield at


def _scope(gateway_id, at, *, through=None, lock=False):
    through = through or at
    day = at.astimezone(CENTRAL).date()
    dates = {day - timedelta(days=1), day, through.astimezone(CENTRAL).date()}
    query = (select(Operation, Setting, Timeline.sort_window_start_local, Timeline.sort_window_end_local,
                    GatewaySortMatrix.day_of_week)
        .join(Gateway, Gateway.id == Operation.gateway_id)
        .join(Setting, (Setting.gateway_id == Gateway.id) & (Setting.sort_name == Operation.sort_name))
        .join(Timeline, (Timeline.gateway_id == Gateway.id) & (Timeline.sort_name == Operation.sort_name))
        .join(GatewaySortMatrix, (GatewaySortMatrix.gateway_id == Gateway.id)
              & (GatewaySortMatrix.sort_name == Operation.sort_name))
        .where(Gateway.id == gateway_id, Gateway.code == "RFD", Gateway.is_active.is_(True),
               Operation.gateway_code == "RFD", Operation.sort_name == "night", Operation.archived_at_utc.is_(None),
               Operation.sort_date.in_(dates), Setting.gateway_code == "RFD",
               Setting.live_polling_enabled.is_(True), Setting.ramp_staffing_reads_enabled.is_(True),
               Timeline.gateway_code == "RFD", GatewaySortMatrix.gateway_code == "RFD",
               GatewaySortMatrix.is_active.is_(True),
               GatewaySortMatrix.day_of_week.in_([date.strftime("%A").lower() for date in dates])))
    query = query.options(load_only(Operation.id, Operation.sort_date, Operation.generated_at_utc, Operation.ramp_staffing_observation),
                          load_only(Setting.id, Setting.updated_at))
    if lock:
        query = query.with_for_update(of=(Operation, Setting)).execution_options(populate_existing=True)
    for operation, setting, start, end, weekday in db.session.execute(query):
        if weekday != operation.sort_date.strftime("%A").lower():
            continue
        opening, closing = configured_sort_times_utc(operation.sort_date, start, end, CENTRAL)
        if opening and opening <= through and at < closing:
            return operation, setting, opening, closing
    return None


def _payroll_due(operation, opening, closing):
    receipt = (operation.ramp_staffing_observation or {}).get("payroll", {})
    if receipt.get("status") == "queued":
        due = max(opening, operation.generated_at_utc.replace(tzinfo=UTC))
        if due < closing:
            return due
    return None


def deadlines(gateway_id, at, horizon, *, payroll_queued=True):
    """Use one scoped lookup for both sources on the existing heartbeat."""
    if not runtime_enabled() or gateway_timezone() != CENTRAL.key:
        return {}
    now, horizon = at.replace(tzinfo=UTC), horizon.replace(tzinfo=UTC)
    days = sorted({now.astimezone(CENTRAL).date(), horizon.astimezone(CENTRAL).date()})
    candidates = [slot for day in days for slot in slots(day)
                  if now < slot + timedelta(minutes=1) and slot <= horizon]
    if not payroll_queued and not candidates:
        return {}
    scope = _scope(gateway_id, now, through=horizon)
    if not scope:
        return {}
    operation, setting, opening, closing = scope
    result = {}
    payroll = _payroll_due(operation, opening, closing)
    if payroll is not None and payroll <= horizon:
        result["load_unload_payroll"] = payroll.replace(tzinfo=None)
    receipt = operation.ramp_staffing_observation or {}
    for slot in candidates:
        if (opening <= slot < closing and receipt.get("slot", "") < slot.isoformat()
                and receipt.get("attempts", 0) < 3 and setting.updated_at <= slot.replace(tzinfo=None)):
            result["ramp_staffing"] = slot.replace(tzinfo=None)
            break
    return result


def read_cell(check_slot, *, payroll=False):
    config = current_app.config
    credentials, _ = _configured_reader_inputs(config)
    # A 401 consumes the slot. The ordinary Google auth transport can replay requests.
    client = _create_gspread_client(credentials, config, http_client=partial(
        diagnostic_http_client, maximum=64 * 1024, max_refresh_attempts=0))
    try:
        # Token exchange may take us past closing time, or an administrator may
        # retire the source while it is in progress. Check again at dispatch.
        client.http_client.auth.refresh(bounded_auth_request)
        if not check_slot():
            raise ValueError("Load/Unload staffing slot closed before the Sheets request.")
        workbook, cell = _source(payroll)
        response = client.http_client.values_get(workbook, cell, params={"valueRenderOption": "UNFORMATTED_VALUE"})
        values = response.get("values") or []
        return values[0][0] if values and values[0] else None
    finally:
        close_google_clients([client])


def acquire(gateway_id, *, clock=utcnow, reader=None, payroll=False):
    now = clock()
    slot = now.replace(second=0, microsecond=0).astimezone(UTC)
    if not runtime_enabled() or gateway_timezone() != CENTRAL.key or (not payroll and slot not in slots(slot.astimezone(CENTRAL).date())):
        return
    scope = _scope(gateway_id, now, lock=True)
    if not scope:
        db.session.rollback()
        return
    operation, setting, opening, closing = scope
    observations = operation.ramp_staffing_observation or {}
    auth_version = setting.updated_at
    if payroll:
        due = _payroll_due(operation, opening, closing)
        if due is None or now < due:
            db.session.rollback()
            return
        # Use the opening/creation minute, including commit notification
        # latency. A restart later in the Sort cannot sample a later J3 value.
        expires = min(closing, due + timedelta(minutes=1))
        authorization_changed = auth_version > due.replace(tzinfo=None)
        if now >= expires or authorization_changed:
            reason = "authorization changed" if authorization_changed else "creation or opening window passed"
            operation.ramp_staffing_observation = {
                **observations, "payroll": {"status": "missed", "reason": reason, "due": due.isoformat(), "attempts": 0},
            }
            db.session.commit()
            return
        slot = now.astimezone(UTC)
        receipt = {"due": due.isoformat()}
    else:
        if (not opening <= slot < closing or observations.get("slot", "") >= slot.isoformat()
                or observations.get("attempts", 0) >= 3 or auth_version > slot.replace(tzinfo=None)):
            db.session.rollback()
            return
        expires = min(closing, slot + timedelta(minutes=1))
        receipt = {key: value for key, value in observations.items() if key != "payroll"}
    workbook, cell = _source(payroll)
    receipt.update(slot=slot.isoformat(), status="pending", attempts=receipt.get("attempts", 0) + 1,
                   workbook_id=workbook, range=cell)
    operation.ramp_staffing_observation = {**observations, **({"payroll": receipt} if payroll else receipt)}
    op_id = operation.id
    if clock() >= expires:
        db.session.rollback()
        return
    db.session.commit()  # A dead worker consumes its slot; another worker cannot retry it.
    def may_read():
        instant = clock()
        if not runtime_enabled() or not slot <= instant < expires:
            return False
        current = _scope(gateway_id, instant)
        allowed = bool(current and current[0].id == op_id and current[1].updated_at == auth_version)
        db.session.rollback()  # No checked-out database connection during the Sheets request.
        return allowed

    try:
        value = read_cell(may_read, payroll=payroll) if reader is None else reader()
        if value is None or value == "":
            status = "missing"
        elif type(value) in (int, float) and 0 <= value <= 999999999 and value == int(value):
            status = "valid"
        else:
            status = "invalid"
    except Exception as error:
        current_app.logger.warning("Load/Unload staffing read failed: %s", type(error).__name__)
        status = "failed"
    finished = clock()
    scope = _scope(gateway_id, finished, lock=True) if runtime_enabled() else None
    if (not scope or scope[0].id != op_id or scope[1].updated_at != auth_version
            or finished >= expires):
        db.session.rollback()
        return
    observations = scope[0].ramp_staffing_observation or {}
    latest = observations.get("payroll", {}) if payroll else observations
    if latest.get("slot") != slot.isoformat():
        db.session.rollback()
        return
    receipt["status"] = status
    receipt["observed_at"] = finished.astimezone(UTC).isoformat()
    if status == "valid":
        following = None if payroll else next((s for s in slots(slot.astimezone(CENTRAL).date()) if slot < s < closing), None)
        receipt.update(value=int(value), valid_slot=slot.isoformat(), valid_observed_at=receipt["observed_at"],
                       next_slot=following.isoformat() if following else None)
    scope[0].ramp_staffing_observation = {**observations, **({"payroll": receipt} if payroll else receipt)}
    db.session.commit()


def queued_payroll_expression(gateway_id, at):
    day = at.replace(tzinfo=UTC).astimezone(CENTRAL).date()
    return select(Operation.id).where(
        Operation.gateway_id == gateway_id, Operation.gateway_code == "RFD", Operation.sort_name == "night",
        Operation.archived_at_utc.is_(None), Operation.sort_date.between(day - timedelta(days=1), day + timedelta(days=1)),
        Operation.ramp_staffing_observation["payroll"]["status"].as_string() == "queued",
    ).exists()


def authorized_expression(gateway_id):
    return select(Setting.id).where(Setting.gateway_id == gateway_id, Setting.gateway_code == "RFD",
        Setting.sort_name == "night", Setting.ramp_staffing_reads_enabled.is_(True),
        Setting.live_polling_enabled.is_(True)).exists()


def projection(operation, *, authorized, now=None, payroll=False, current=True):
    if not operation or operation.gateway_code != "RFD" or operation.sort_name != "night" or not operation.gateway_id:
        return {"value": None, "source": "Unavailable"}
    receipt = operation.ramp_staffing_observation or {}
    if payroll:
        receipt = receipt.get("payroll", {})
    enabled = runtime_enabled() and authorized
    value = receipt.get("value")
    next_slot = receipt.get("next_slot")
    status = receipt.get("status", "unavailable")
    if status == "pending":
        # Claiming consumes the slot. Once publication is impossible, don't
        # imply a dead worker can still deliver this observation.
        start = receipt.get("due") if payroll else receipt.get("slot")
        if not current or (start and (now or utcnow()) >= datetime.fromisoformat(start) + timedelta(minutes=1)):
            status = "missed"
    if next_slot and not payroll and current and receipt.get("valid_slot"):
        # An in-progress Sort can retain a pre-migration 15-minute deadline.
        valid_slot = datetime.fromisoformat(receipt["valid_slot"])
        remaining = [s for s in slots(valid_slot.astimezone(CENTRAL).date()) if s > valid_slot]
        if not remaining:
            next_slot = None
        elif datetime.fromisoformat(next_slot) not in remaining:
            next_slot = remaining[0].isoformat()
    if not enabled:
        note = "reads off"
    elif value is None:
        note = status
        if note == "missed" and receipt.get("reason"):
            note += " · " + receipt["reason"]
        elif note == "queued" and not current:
            note = "no payroll observation"
        elif note == "pending":
            note = "claimed · awaiting verified result"
    elif status != "valid" or (next_slot and
            (now or utcnow()) >= datetime.fromisoformat(next_slot) + timedelta(minutes=1)):
        note = "stale · " + (status if status != "valid" else "missed slot")
    else:
        note = "final" if not next_slot else "observed"
    notice = None
    if value is not None and (not enabled or note.startswith("stale")):
        notice = "Reads off" if not enabled else "Stale"
    if value is not None:
        stamp = datetime.fromisoformat(receipt.get("valid_observed_at") or receipt["valid_slot"]).astimezone(CENTRAL)
        note += f" · {stamp:%H:%M %Z}"
    source = "RFD RAMP HOURS LOG STATS!J3" if payroll else "Raiden Display!P23"
    return {"value": value, "source": source + " · " + note, "notice": notice}

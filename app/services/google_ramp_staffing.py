"""One durable RFD Night receipt for the read-only Raiden Load/Unload Actual Worked cell."""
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
CELL = f"'{DISPLAY_TITLE}'!P23"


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
        detail="Google Raiden Display!P23 reads " + ("enabled" if enabled else "disabled"),
    ))


def slots(day):
    """Gap minutes do not exist. A repeated local time gets its first occurrence."""
    midnight = datetime.combine(day, time.min)
    for index in range(1, 13):
        wall = midnight + timedelta(minutes=index * 15)
        at = wall.replace(tzinfo=CENTRAL, fold=0).astimezone(UTC)
        if at.astimezone(CENTRAL).replace(tzinfo=None) == wall:
            yield at


def _scope(gateway_id, at, *, lock=False):
    day = at.astimezone(CENTRAL).date()
    query = (select(Operation, Setting, Timeline.sort_window_start_local, Timeline.sort_window_end_local,
                    GatewaySortMatrix.day_of_week)
        .join(Gateway, Gateway.id == Operation.gateway_id)
        .join(Setting, (Setting.gateway_id == Gateway.id) & (Setting.sort_name == Operation.sort_name))
        .join(Timeline, (Timeline.gateway_id == Gateway.id) & (Timeline.sort_name == Operation.sort_name))
        .join(GatewaySortMatrix, (GatewaySortMatrix.gateway_id == Gateway.id)
              & (GatewaySortMatrix.sort_name == Operation.sort_name))
        .where(Gateway.id == gateway_id, Gateway.code == "RFD", Gateway.is_active.is_(True),
               Operation.gateway_code == "RFD", Operation.sort_name == "night", Operation.archived_at_utc.is_(None),
               Operation.sort_date.in_((day - timedelta(days=1), day)), Setting.gateway_code == "RFD",
               Setting.live_polling_enabled.is_(True), Setting.ramp_staffing_reads_enabled.is_(True),
               Timeline.gateway_code == "RFD", GatewaySortMatrix.gateway_code == "RFD",
               GatewaySortMatrix.is_active.is_(True),
               GatewaySortMatrix.day_of_week.in_((day.strftime("%A").lower(),
                                                  (day - timedelta(days=1)).strftime("%A").lower()))))
    query = query.options(load_only(Operation.id, Operation.sort_date, Operation.ramp_staffing_observation),
                          load_only(Setting.id, Setting.updated_at))
    if lock:
        query = query.with_for_update(of=(Operation, Setting)).execution_options(populate_existing=True)
    for operation, setting, start, end, weekday in db.session.execute(query):
        if weekday != operation.sort_date.strftime("%A").lower():
            continue
        opening, closing = configured_sort_times_utc(operation.sort_date, start, end, CENTRAL)
        if opening and opening <= at < closing:
            return operation, setting, closing
    return None


def next_deadline(gateway_id, at, horizon):
    """Piggyback on the heartbeat. Add a wake only for a configured physical slot."""
    if not runtime_enabled() or gateway_timezone() != CENTRAL.key:
        return None
    now = at.replace(tzinfo=UTC)
    for slot in slots(now.astimezone(CENTRAL).date()):
        if slot + timedelta(minutes=1) <= now or slot > horizon.replace(tzinfo=UTC):
            continue
        scope = _scope(gateway_id, slot)
        if scope:
            operation, setting, _ = scope
            receipt = operation.ramp_staffing_observation or {}
            if (receipt.get("slot", "") < slot.isoformat() and receipt.get("attempts", 0) < 12
                    and setting.updated_at <= slot.replace(tzinfo=None)):
                return slot.replace(tzinfo=None)
    return None


def read_cell(check_slot):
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
        response = client.http_client.values_get(RAIDEN_WORKBOOK_ID, CELL, params={"valueRenderOption": "UNFORMATTED_VALUE"})
        values = response.get("values") or []
        return values[0][0] if values and values[0] else None
    finally:
        close_google_clients([client])


def acquire(gateway_id, *, clock=utcnow, reader=None):
    now = clock()
    slot = now.replace(second=0, microsecond=0).astimezone(UTC)
    if not runtime_enabled() or gateway_timezone() != CENTRAL.key or slot not in slots(slot.astimezone(CENTRAL).date()):
        return
    scope = _scope(gateway_id, now, lock=True)
    if not scope:
        db.session.rollback()
        return
    operation, setting, closing = scope
    receipt = dict(operation.ramp_staffing_observation or {})
    auth_version = setting.updated_at
    if (receipt.get("slot", "") >= slot.isoformat() or receipt.get("attempts", 0) >= 12
            or auth_version > slot.replace(tzinfo=None)):
        db.session.rollback()
        return
    receipt.update(slot=slot.isoformat(), status="pending", attempts=receipt.get("attempts", 0) + 1)
    operation.ramp_staffing_observation = receipt
    op_id = operation.id
    if clock() >= min(closing, slot + timedelta(minutes=1)):
        db.session.rollback()
        return
    db.session.commit()  # A dead worker consumes its slot; another worker cannot retry it.
    def may_read():
        instant = clock()
        if not runtime_enabled() or not slot <= instant < min(closing, slot + timedelta(minutes=1)):
            return False
        current = _scope(gateway_id, instant)
        allowed = bool(current and current[0].id == op_id and current[1].updated_at == auth_version)
        db.session.rollback()  # No checked-out database connection during the Sheets request.
        return allowed

    try:
        value = read_cell(may_read) if reader is None else reader()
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
            or finished >= slot + timedelta(minutes=1)
            or (scope[0].ramp_staffing_observation or {}).get("slot") != slot.isoformat()):
        db.session.rollback()
        return
    receipt["status"] = status
    if status == "valid":
        following = next((s for s in slots(slot.astimezone(CENTRAL).date()) if slot < s < closing), None)
        receipt.update(value=int(value), valid_slot=slot.isoformat(), next_slot=following.isoformat() if following else None)
    scope[0].ramp_staffing_observation = receipt
    db.session.commit()


def authorized_expression(gateway_id):
    return select(Setting.id).where(Setting.gateway_id == gateway_id, Setting.gateway_code == "RFD",
        Setting.sort_name == "night", Setting.ramp_staffing_reads_enabled.is_(True),
        Setting.live_polling_enabled.is_(True)).exists()


def projection(operation, *, authorized, now=None):
    if not operation or operation.gateway_code != "RFD" or operation.sort_name != "night" or not operation.gateway_id:
        return {"value": None, "source": "Unavailable"}
    receipt = operation.ramp_staffing_observation or {}
    enabled = runtime_enabled() and authorized
    value = receipt.get("value")
    if not enabled:
        note = "reads off"
    elif value is None:
        note = receipt.get("status", "unavailable")
    elif receipt["status"] != "valid" or (receipt.get("next_slot") and
            (now or utcnow()) >= datetime.fromisoformat(receipt["next_slot"]) + timedelta(minutes=1)):
        note = "stale · " + (receipt["status"] if receipt["status"] != "valid" else "missed slot")
    else:
        note = "final" if not receipt.get("next_slot") else "observed"
    notice = None
    if value is not None and (not enabled or note.startswith("stale")):
        notice = "Reads off" if not enabled else "Stale"
    if value is not None:
        stamp = datetime.fromisoformat(receipt["valid_slot"]).astimezone(CENTRAL)
        note += f" · {stamp:%H:%M %Z}"
    return {"value": value, "source": "Raiden Display!P23 · " + note, "notice": notice}

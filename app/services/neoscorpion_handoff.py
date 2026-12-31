"""Evidence for one same-aircraft physical handoff. No database or inventory effects."""
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from app.services.neoscorpion_fuel_math import consumed_lbs, uplift_allowance_lbs

KEY = "fuel_handoff"


def evidence(work):
    return (getattr(work, "performance_context", None) or {}).get(KEY)


def attach(work, record):
    if record:
        work.performance_context = {**(work.performance_context or {}), KEY: record}


def inherited(parent, readings, mission, operation, activation):
    """Freeze the origin once. Never use a posting timestamp or the previous NEO."""
    code = parent.apu_source_tank_code
    rate = parent.applied_apu_rate_thousand_lbs_per_hour
    off = parent.off_at_utc
    record = dict(parent=parent.id, cycle=parent.physical_cycle_number, tail=parent.tail_number,
                  mission=mission.id, actual=dict(readings), source=code, fresh={}, manual=False,
                  activated=activation.isoformat(), off=off.isoformat() if off else None,
                  running=parent.apu_running, rate=str(rate) if rate is not None else None)
    if parent.apu_running is False:
        record["elapsed"] = "0"
    elif not parent.apu_running or rate is None or not off or off > activation or readings.get(code) is None:
        record["uncertain"] = "Incomplete preceding ON, OFF, rate or source evidence"
    else:
        record = _through(record, activation)
        if mission.planned_datetime_utc:
            end = mission.planned_datetime_utc + timedelta(minutes=int(operation.window_minutes or 0))
            record["projected"] = str(consumed_lbs(activation, end, rate))
    return record


def _through(record, end):
    elapsed = consumed_lbs(datetime.fromisoformat(record["off"]), end, record["rate"])
    source = record["actual"][record["source"]]
    # Do not infer a shutdown time or draw from a different tank.
    return dict(record, elapsed=str(min(elapsed, source)), through=end.isoformat(),
                depleted=elapsed >= source)


def remaining(record):
    values = record["actual"].copy()
    code = record["source"]
    if record.get("through") and code not in record["fresh"]:
        # The editable field accepts 10-lb increments. Keep the unrounded
        # deduction for demand and replay, never quantize a measured reading.
        estimate = Decimal(values[code]) - Decimal(record["elapsed"])
        values[code] = int((estimate / 10).to_integral_value(rounding=ROUND_HALF_UP)) * 10
    return values


def revise(record, submitted, now, running, source):
    """Advance the original clock at most once, never from a rounded estimate."""
    fresh = record["fresh"].copy()
    for code in record["actual"]:
        if "remaining_" + code in submitted and code not in fresh:
            fresh[code] = now.isoformat()
    result = dict(record, fresh=fresh)
    code = record["source"]
    if running is not None and "confirmed" not in record:
        result["confirmed"] = now.isoformat()
        if record.get("through") and code not in fresh:
            if running and now >= datetime.fromisoformat(record["activated"]):
                result = _through(result, now)
            elif not running:
                result["uncertain"] = "Shutdown time unknown. Burn estimated through uplift activation."
    if code in fresh:
        result.pop("uncertain", None)
    return result


def budget(elapsed, forward, applied):
    """Planning pounds above pre-burn gross, including the physical target floor."""
    return uplift_allowance_lbs(elapsed + max(forward, Decimal(applied)))


def demand_baseline(record, gross, applied):
    """Return (onboard, extra target) relative to the *same* reference time."""
    if not record or gross is None:
        return gross, applied or 0
    source = record["source"]
    if applied is None and "confirmed" not in record and "projected" in record:
        applied = uplift_allowance_lbs(Decimal(record["projected"]))
    if source in record["fresh"] or not record.get("through"):
        return gross, applied or 0
    original = gross - remaining(record)[source] + record["actual"][source]
    elapsed = Decimal(record["elapsed"])
    # A manual override is the forward budget itself. Preserve its precision.
    if not elapsed:
        return gross, applied or 0
    forward = Decimal(applied or 0)
    if not record.get("manual"):
        forward = Decimal(record.get("forward" if "confirmed" in record else "projected", forward))
    return original, budget(elapsed, forward, applied or 0)

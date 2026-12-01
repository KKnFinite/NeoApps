"""Canonical completion and lateness rules for NeoRain boards and reports."""
from app.services.sort_date_operations import normalize_wave

ARRIVAL_COMPLETE = {"arrived", "unloaded"}


def mission_status(mission):
    value = mission.arrival_status if mission.mission_type == "arrival" else mission.departure_status
    return str(value or "").strip().lower()


def mission_cancelled(mission):
    return mission_status(mission) == "cancelled"


def late_inclusion(mission):
    if mission_cancelled(mission):
        return {"included": False, "source": "cancelled"}
    override = mission.late_metrics_included_override
    if override is not None:
        return {"included": bool(override), "source": "override"}
    return {"included": normalize_wave(mission.wave) in {"1", "2"}, "source": "default"}


def eligible_for_performance(mission):
    """An unfinished flight remains in coverage unless cancelled or excluded."""
    return mission.planned_datetime_utc is not None and late_inclusion(mission)["included"]


def completed_actual(mission):
    status = mission_status(mission)
    if mission.mission_type == "arrival" and status in ARRIVAL_COMPLETE:
        return mission.actual_block_in_datetime_utc
    if mission.mission_type == "departure" and status == "departed":
        return mission.actual_block_out_datetime_utc
    return None


def completed_variance_minutes(mission):
    actual, scheduled = completed_actual(mission), mission.planned_datetime_utc
    return int((actual - scheduled).total_seconds() / 60) if actual and scheduled else None


def average_lateness(missions):
    """Average positive completed variances, first overall and then with exclusions applied."""
    completed = [(mission, minutes) for mission in missions if not mission_cancelled(mission)
                 if (minutes := completed_variance_minutes(mission)) is not None]

    def average(variances):
        if not variances:
            return None
        late = [minutes for minutes in variances if minutes > 0]
        return sum(late) / len(late) if late else 0.0

    return {
        "overall": average([minutes for _, minutes in completed]),
        "included": average([minutes for mission, minutes in completed if eligible_for_performance(mission)]),
    }


def late_average_display(minutes, count):
    if not count:
        return "0"
    quotient, remainder = divmod(minutes, count)
    return str(quotient) if remainder == 0 else f"{minutes / count:.1f}"


def flight_lateness_comparison(evidence):
    """Compare the standard and included averages for the same recorded wave evidence."""
    waves = {"1": [], "2": []}
    all_waves = []
    for mission, minutes in evidence:
        if minutes is None:
            continue
        entry = (minutes, late_inclusion(mission)["included"])
        all_waves.append(entry)
        wave = normalize_wave(mission.wave)
        if wave in waves:
            waves[wave].append(entry)

    def late_totals(values):
        late = [value for value in values if value > 0]
        return len(late), sum(late)

    def wave_summary(entries):
        if not entries:
            return None
        count, minutes = late_totals(value for value, _ in entries)
        included = [value for value, keep in entries if keep]
        kept_count, kept_minutes = late_totals(included)
        return dict(aircraft_late=count, late_minutes=minutes, average=late_average_display(minutes, count),
                    with_removed=late_average_display(kept_minutes, kept_count) if included else None)

    def comparison_average(values):
        if not values:
            return None
        count, minutes = late_totals(values)
        return minutes / count if count else 0.0

    return (
        dict(overall=comparison_average([value for value, _ in all_waves]),
             included=comparison_average([value for value, keep in all_waves if keep])),
        dict(first_wave=wave_summary(waves["1"]), second_wave=wave_summary(waves["2"]),
             combined=wave_summary(waves["1"] + waves["2"])),
    )

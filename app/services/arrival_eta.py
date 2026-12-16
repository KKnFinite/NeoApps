"""Priority for arrival estimates. Actual Block-In is a separate fact."""

_PRIORITY = {"manual": 4, "alp": 3, "api": 2, "google_motherbrain": 1}


def priority(source):
    return _PRIORITY.get((source or "").strip().lower(), 0)


def accepts_eta(mission, source):
    return (mission.actual_block_in_datetime_utc is None
            and (mission.eta_datetime_utc is None
                 or priority(source) >= priority(mission.eta_source)))


def apply_arrival_eta(mission, value, source):
    if value is not None and accepts_eta(mission, source):
        mission.eta_datetime_utc = value
        mission.eta_source = source

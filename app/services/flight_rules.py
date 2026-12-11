import re

WIDEBODY_AIRCRAFT_TYPES = {"A300", "767", "747"}
NARROWBODY_AIRCRAFT_TYPES = {"757", "727"}

WIDEBODY_CREW_SECTIONS = ("topside", "front_p", "rear_p", "ab")
NARROWBODY_CREW_SECTIONS = ("topside", "belly_31", "belly_34")
UNKNOWN_CREW_SECTIONS = ("topside", "other")


# Store the operational family unless the subtype changes a configured layout.
_UPS_AIRCRAFT_BY_SERIES = {
    "1": "A300", "3": "767", "4": "757", "5": "747-400", "6": "747-8", "9": "767",
}
_UPS_REGISTRATION = re.compile(
    r"N([" + "".join(_UPS_AIRCRAFT_BY_SERIES) + r"])[0-9]{2}UP"
)
_DERIVED_TYPE_REGISTRATIONS = {
    aircraft: re.compile(r"N([" + "".join(
        series for series, value in _UPS_AIRCRAFT_BY_SERIES.items() if value == aircraft
    ) + r"])[0-9]{2}UP")
    for aircraft in set(_UPS_AIRCRAFT_BY_SERIES.values())
}


def resolve_ups_aircraft_type(tail_number):
    match = _UPS_REGISTRATION.fullmatch(str(tail_number or "").strip().upper())
    return _UPS_AIRCRAFT_BY_SERIES[match[1]] if match else "unknown"


def aircraft_family(value):
    """Adapt stored API/manual models and canonical types to operational families."""
    model = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
    if model in ("", "UNKNOWN", "UNCONFIGURED"):
        return "unknown"
    for family, aliases in (
        ("A300", ("A300", "A306")), ("747", ("747", "B744", "B748")),
        ("757", ("757", "B752", "B753")), ("767", ("767", "B762", "B763", "B764")),
        ("727", ("727", "B721", "B722")),
    ):
        if any(alias in model for alias in aliases):
            return family
    return str(value).strip()


def detailed_aircraft_type(value):
    family = aircraft_family(value)
    if family == "747":
        model = re.sub(r"[^A-Z0-9]", "", str(value).upper())
        if "7474" in model or "B744" in model:
            return "B747-400"
        if "7478" in model or "B748" in model:
            return "B747-8"
    return {"A300": "A300", "757": "B757", "767": "B767ER"}.get(family, "UNCONFIGURED")


def derive_aircraft_type_from_tail_number(tail_number):
    """Registration-only callers without a Sort use the same classifier."""
    return aircraft_family(resolve_ups_aircraft_type(tail_number))


def _legacy_derived_type(tail_state):
    if tail_state and tail_state.aircraft_type_source == "derived" and tail_state.aircraft_type:
        expected = _DERIVED_TYPE_REGISTRATIONS.get(tail_state.aircraft_type)
        tail = str(tail_state.tail_number or "").strip().upper()
        # Known valid classifications never go through the registration resolver.
        if expected is None or not expected.fullmatch(tail):
            return resolve_ups_aircraft_type(tail)
    return None


def resolve_aircraft_type_for_tail_state(tail_state):
    """Read canonical evidence, including corrections to legacy derived values."""
    return _legacy_derived_type(tail_state) or getattr(tail_state, "aircraft_type", None) or "unknown"


def classify_tail_state(tail_state, *, api_model=None, repair_legacy=True):
    """Initialize once, or apply authoritative evidence to the same physical tail."""
    if tail_state.aircraft_type_source == "manual" and tail_state.aircraft_type:
        return tail_state
    model = str(api_model or "").strip()
    if model and aircraft_family(model) != "unknown":
        if len(model) > 32:
            detail = detailed_aircraft_type(model)
            model = detail if detail != "UNCONFIGURED" else aircraft_family(model)
        if len(model) <= 32 and (tail_state.aircraft_type, tail_state.aircraft_type_source) != (model, "api"):
            tail_state.aircraft_type = model
            tail_state.aircraft_type_source = "api"
        return tail_state
    if tail_state.aircraft_type_source == "api" and tail_state.aircraft_type:
        return tail_state
    legacy = _legacy_derived_type(tail_state) if repair_legacy else None
    if legacy or not tail_state.aircraft_type:
        aircraft = legacy or resolve_ups_aircraft_type(tail_state.tail_number)
        tail_state.aircraft_type = aircraft
        tail_state.aircraft_type_source = "derived" if aircraft != "unknown" else "unknown"
    return tail_state


def default_required_crew_sections(aircraft_type):
    normalized_type = aircraft_family(aircraft_type).upper()

    if normalized_type in WIDEBODY_AIRCRAFT_TYPES:
        return WIDEBODY_CREW_SECTIONS

    if normalized_type in NARROWBODY_AIRCRAFT_TYPES:
        return NARROWBODY_CREW_SECTIONS

    return UNKNOWN_CREW_SECTIONS


def crew_sections_for_tail_swap(current_sections, old_aircraft_type, new_aircraft_type):
    current_sections = tuple(current_sections or ())
    old_group = _aircraft_group(old_aircraft_type)
    new_group = _aircraft_group(new_aircraft_type)

    if old_group == new_group and old_group in {"widebody", "narrowbody"}:
        keep = current_sections
    else:
        keep = tuple(section for section in current_sections if section == "topside")

    rebuild = tuple(section for section in current_sections if section not in keep)
    return {"keep": keep, "rebuild": rebuild}


def is_deice_complete(tail_state):
    return bool(
        getattr(tail_state, "pretreat_status", False)
        or getattr(tail_state, "deice_status", None) == "cleared"
    )


def is_mission_crew_covered(assignments):
    for assignment in assignments:
        if not getattr(assignment, "required", True):
            continue

        crew = getattr(assignment, "crew", None)
        if not crew or not getattr(crew, "active", False):
            return False

    return True


def match_api_flight_number(api_flight_number, stored_flight_numbers):
    api_number = _clean_flight_number(api_flight_number)
    stored_numbers = [_clean_flight_number(number) for number in stored_flight_numbers]

    for stored_number in stored_numbers:
        if stored_number == api_number:
            return stored_number

    if not api_number or api_number.startswith("0"):
        return None

    for stored_number in stored_numbers:
        if stored_number.startswith("0") and stored_number.lstrip("0") == api_number:
            return stored_number

    return None


def _aircraft_group(aircraft_type):
    normalized_type = aircraft_family(aircraft_type).upper()

    if normalized_type in WIDEBODY_AIRCRAFT_TYPES:
        return "widebody"

    if normalized_type in NARROWBODY_AIRCRAFT_TYPES:
        return "narrowbody"

    return "unknown"


def _clean_flight_number(flight_number):
    if flight_number is None:
        return ""

    return str(flight_number).strip()

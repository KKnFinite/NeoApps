PARKING_AIRCRAFT_TYPE_OPTIONS = ("A300", "747", "757", "767")
UNKNOWN_PARKING_AIRCRAFT_TYPE = "UNKNOWN"

def resolve_parking_aircraft_type_from_tail(tail_number):
    """Registration-only preview without an associated Sort state."""
    from app.services.flight_rules import derive_aircraft_type_from_tail_number
    return derive_aircraft_type_from_tail_number(tail_number).upper()


def normalize_parking_aircraft_type(value, allow_unknown=True):
    text = str(value or "").strip().upper().replace("-", "")
    if text == "A300":
        return "A300"
    if text in {"747", "757", "767"}:
        return text
    if allow_unknown and text == UNKNOWN_PARKING_AIRCRAFT_TYPE:
        return UNKNOWN_PARKING_AIRCRAFT_TYPE
    return ""

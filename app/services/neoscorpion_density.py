"""Immutable lb/US gal evidence for Scorpion completions."""
from decimal import Decimal, InvalidOperation

from app.models import NeoScorpionSettings

DEFAULT_FUEL_DENSITY_LBS_PER_GALLON = 6.7


def with_density(query, gateway_id):
    # Unique per gateway. Keep FOR UPDATE limited to the existing operational rows.
    return query.outerjoin(NeoScorpionSettings, NeoScorpionSettings.gateway_id == gateway_id).add_columns(
        NeoScorpionSettings.id, NeoScorpionSettings.fuel_density_lbs_per_gallon
    )


def _positive(value):
    try:
        density = Decimal(str(value))
    except InvalidOperation:
        return None
    return str(density) if density.is_finite() and density > 0 else None


def density_evidence(settings_id, value):
    # Same Decimal(str(value)) input as the converters, without display rounding.
    if settings_id is None:
        value, source = DEFAULT_FUEL_DENSITY_LBS_PER_GALLON, "fallback"
    else:
        source = "configured"
    density = _positive(value)
    return {"fuel_density_lbs_per_gallon": density,
            "fuel_density_source": source if density else "unavailable"}


def recorded_density(value, source):
    if source in ("configured", "fallback"):
        density = _positive(value)
        if density:
            return density, source
    return None, "unavailable" if source == "unavailable" else "unknown"


def density_label(snapshot):
    facts = snapshot or {}
    density, source = recorded_density(facts.get("fuel_density_lbs_per_gallon"), facts.get("fuel_density_source"))
    return f"{density} lb/US gal ({source})" if density else source.capitalize()

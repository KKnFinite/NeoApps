"""Radio confirmation is independent of immutable treatment/CLEAR evidence."""

import re


def radio_pending(event):
    return bool(event and event.status == 'cleared' and event.radio_state == 'pending')


def radio_complete(event):
    return bool(event and event.radio_state == 'complete'
                and event.radio_completed_at_utc and event.radio_completed_by_user_id)


def pilot_readback(*, gateway_code, flight, tail, fluid, local_start):
    """Build plain text and the same segments used to emphasize recorded values."""
    product = (fluid["name"] or "").strip()
    concentration = fluid["concentration"]
    fluid_type = fluid["type"]
    if (not product or type(concentration) is not int or not 1 <= concentration <= 100
            or fluid_type not in {"Type I", "Type IV"}
            or (fluid_type == "Type IV" and concentration != 100)):
        return None
    clock = local_start.replace(":", "")
    if gateway_code == "RFD":
        matches = re.findall(r"\btype\s+(IV|I|4|1)\b", product, flags=re.IGNORECASE)
        expected = {"i", "1"} if fluid_type == "Type I" else {"iv", "4"}
        if any(match.casefold() not in expected for match in matches):
            return None
        product_label = product if matches else f"{product} {fluid_type}"
        opening = "The post de-ice check is complete. Your aircraft has been de-iced with "
        if fluid_type == "Type IV":
            opening += "Type 1, then anti-iced with "
        segments = (opening, f"{concentration}% {product_label}", ". Your start time is ", clock,
                    " local. You're clear to follow our marshaller. Rockford De-ice.")
    else:
        # Preserve the existing local readback at other gateways.
        label = fluid_type if product.casefold() == fluid_type.casefold() else f"{fluid_type} ({product})"
        segments = (f"{flight} deice complete: ", f"{concentration}% {label}", ", Start Time ", clock, " local.")
    return dict(flight=flight, tail=tail, fluid=product, concentration=concentration,
                start=local_start, text="".join(segments), segments=segments)

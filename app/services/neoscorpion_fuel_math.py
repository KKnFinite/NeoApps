"""Prospective fuel arithmetic. Inputs and outputs are pounds except configured K-lb/h."""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR


def consumed_lbs(start, end, rate):
    rate = Decimal(str(rate))
    if not rate.is_finite() or rate < 0:
        raise ValueError("APU rate cannot be negative.")
    delta = end - start
    micros = (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds
    return rate * max(0, micros) / 3600000


def allowance_lbs(consumption):
    return int((consumption / Decimal(100)).to_integral_value(rounding=ROUND_CEILING)) * 100


def final_neo_lbs(actual, allowance):
    if actual is None or allowance is None:
        return None
    net = Decimal(actual) - Decimal(allowance)
    return int((net / 100).to_integral_value(rounding=ROUND_FLOOR)) * 100

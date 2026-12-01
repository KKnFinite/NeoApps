"""Bounded per-worker protection for live-state endpoints."""

from collections import OrderedDict
from math import ceil
from threading import Lock
from time import monotonic

from flask import after_this_request, current_app, jsonify, request
from flask_login import current_user

from app.services.live_screen_refresh import LIVE_SCREEN_REFRESH_ALLOWED_SECONDS
from app.services.live_screen_registry import RAIDEN_REFRESH_KEY, live_screen_for_refresh_request


_MAX_KEYS = 4096
_last_requests = OrderedDict()
_lock = Lock()


def _raiden_next_slot(now, slots, cadence, minimum):
    # A timing hint only. Every returning viewer still passes the admission guard.
    # Leave room for network jitter between neighboring screens. Bound the horizon
    # so abandoned pages or ignored hints cannot build an indefinite waiting list.
    spacing = minimum + 0.5
    slots = tuple(slot for slot in slots if slot > now)
    if len(slots) >= 8:
        return slots, None
    target = now + max(cadence, minimum)
    for slot in slots:
        if target + spacing <= slot:
            break
        target = max(target, slot + spacing)
    return tuple(sorted((*slots, target))), ceil((target - now) * 1000)


def enforce_live_refresh_request_cadence():
    route_values = dict(request.view_args or {})
    route_values.update(request.args)
    screen = live_screen_for_refresh_request(request.endpoint, route_values)
    if screen is None or request.method not in {"GET", "HEAD"}:
        return None
    if current_app.testing and not current_app.config.get("TEST_LIVE_REFRESH_RATE_LIMIT_ENABLED"):
        return None

    try:
        configured_minimum = float(
            current_app.config.get("LIVE_REFRESH_SERVER_MIN_INTERVAL_SECONDS", 5)
        )
    except (TypeError, ValueError):
        configured_minimum = 5.0
    minimum = max(5.0, configured_minimum)
    identity = getattr(current_user, "id", None) or request.remote_addr or "anonymous"
    key = (str(identity), screen.screen_key)
    cadence = None
    if screen.screen_key == RAIDEN_REFRESH_KEY and request.headers.get("X-Raiden-Automatic") == "1":
        cadence = request.headers.get("X-Raiden-Cadence", type=int)
    now = monotonic()
    with _lock:
        previous, slots = _last_requests.get(key, (None, ()))
        delay_ms = None
        if cadence and cadence in LIVE_SCREEN_REFRESH_ALLOWED_SECONDS:
            slots, delay_ms = _raiden_next_slot(now, slots, cadence, minimum)
        if previous is not None and now - previous < minimum:
            retry_after = max(1, int(minimum - (now - previous) + 0.999))
            response = jsonify({
                "ok": False,
                "error": "Live refresh is cooling down.",
                "retry_after_seconds": retry_after,
            })
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
            if delay_ms is not None:
                _last_requests[key] = (previous, slots)
                response.headers["X-Raiden-Next-Ms"] = str(delay_ms)
            response.headers["Cache-Control"] = "no-store"
            return response
        _last_requests[key] = (now, slots)
        _last_requests.move_to_end(key)
        while len(_last_requests) > _MAX_KEYS:
            _last_requests.popitem(last=False)
    if delay_ms is not None and delay_ms > cadence * 1000:
        @after_this_request
        def advise_next_slot(response):
            if response.status_code in (200, 304):
                response.headers["X-Raiden-Next-Ms"] = str(delay_ms)
            return response
    return None


def reset_live_refresh_guard_for_testing():
    with _lock:
        _last_requests.clear()

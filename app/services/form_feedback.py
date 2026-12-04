"""Feedback attached to a named form or action on the response page."""
import re

from flask import flash, g, jsonify, request, session


class FormFieldError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def parse_form_field(form, name, parse, *args):
    try:
        return parse(form.get(name), *args)
    except ValueError as error:
        raise FormFieldError(name, str(error)) from error


def flash_form_feedback(key, message, state="success"):
    flash(message, f"form:{key}:{state}")


def flash_form_error(error, message):
    """Preserve the validator's field for opt-in forms and the native fallback."""
    g.contextual_form_field = getattr(error, "field", None)
    flash(message, "error")


def contextual_form_error(error, message, status):
    if g.get("contextual_form_key"):
        return jsonify(ok=False, error=message, field=getattr(error, "field", None)), status
    return message, status


def register_contextual_posts(blueprint, actions):
    """Keep native POST semantics and translate confirmed receipts for opt-in forms."""
    @blueprint.before_request
    def remember_form_receipts():
        endpoint = request.endpoint.rsplit(".", 1)[-1] if request.endpoint else ""
        key = request.headers.get("X-NeoApps-Contextual-Form", "")
        if request.method == "POST" and endpoint in actions and re.fullmatch(r"[a-z0-9-]{1,56}", key):
            g.contextual_form_key = key
            g.previous_form_receipts = list(session.get("_flashes", ()))

    @blueprint.after_request
    def contextual_post_reply(response):
        key = g.get("contextual_form_key")
        if not key or response.is_json or response.status_code not in (302, 303):
            return response
        previous = g.previous_form_receipts
        messages = list(session.get("_flashes", ()))[len(previous):]
        successes = [message for category, message in messages if category == "success"]
        if successes:
            session["_flashes"] = previous + [
                (f"form:{key}:success", message) if category == "success" else (category, message)
                for category, message in messages
            ]
            return jsonify(ok=True, redirect=response.location)
        errors = [message for category, message in messages if category in {"error", "warning"}]
        if errors:
            session["_flashes"] = previous
            reply = jsonify(ok=False, error=" ".join(errors), field=g.get("contextual_form_field"))
            reply.status_code = 422
            return reply
        # A navigation-only response is not a save acknowledgment. Keep its
        # destination, including normal reauthentication and redirects.
        return jsonify(ok=True, redirect=response.location)

"""Feedback attached to a named form or action on the response page."""
from flask import flash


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

"""Feedback attached to a named form or action on the response page."""
from flask import flash


class FormFieldError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def flash_form_feedback(key, message, state="success"):
    flash(message, f"form:{key}:{state}")

"""Render the actual panels after a concurrent change removes a form."""
from datetime import date
from pathlib import Path
from unittest import TestCase

from flask import Flask, flash, render_template
from jinja2 import ChainableUndefined, ChoiceLoader, DictLoader


class MissingRowFeedbackTest(TestCase):
    def setUp(self):
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "app/templates"))
        app.secret_key = "fixture"
        app.jinja_loader = ChoiceLoader([DictLoader({
            "base.html": "{% block content %}{% endblock %}",
            "neomotherbrain/_manage_sort_sidebar.html": "",
        }), app.jinja_loader])
        app.jinja_env.undefined = ChainableUndefined
        app.jinja_env.globals.update(user_can=lambda _: False, url_for=lambda *a, **kw: "/",
                                     csrf_field=lambda: "", csp_nonce=lambda: "")
        self.enterContext(app.test_request_context())

    def test_locked_archive(self):
        html = render_template("neomotherbrain/operation_detail.html",
                               operation=dict(sort_date=date.today(), generated_by_user_id=1, locked_at_utc=True),
                               can_archive_test_sort=True, archive_error="Sort locked")
        self.assertEqual(html.count("Sort locked"), 1)
        self.assertNotIn("Archive test Sort</button>", html)

    def test_departed_tail(self):
        flash("Status applied", "form:parking-tail:N999:success")
        html = render_template("neomotherbrain/parking_plan.html", operation={"id": 1}, tail_rows=[],
                               parking_feedback=dict(action="tail-status", tail="N888", error="No matching tail"))
        self.assertEqual(html.count("No matching tail"), 1)
        self.assertEqual(html.count("Status applied"), 1)

    def test_callout_with_and_without_action(self):
        flash("Membership changed", "form:subzero-callout-19:error")
        for available in (True, False, None):
            rows = [] if available is None else [dict(person=dict(id=19), available=available)]
            html = render_template("neonodes/neosubzero/_deicer_management_panel.html",
                                   operation=dict(id=1), tab="callouts", can_edit=True,
                                   candidates=rows, callouts=[])
            self.assertEqual(html.count("Membership changed"), 1, available)
